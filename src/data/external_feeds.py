"""
Optional free-tier data feeds: Twelve Data (preferred), FMP, Finnhub, Tiingo.

Every function returns an empty DataFrame (never raises) when its key is missing
or the call fails, so callers can treat these as best-effort enrichment on top
of Yahoo.

  TWELVEDATA_API_KEY daily OHLCV fallback, earnings calendar with EPS estimates
  FMP_API_KEY       earnings calendar, economic calendar, analyst grades
  FINNHUB_API_KEY   company news, earnings calendar (fallback)
  TIINGO_API_KEY    daily OHLCV — fallback when Yahoo is blocked
"""
from __future__ import annotations

import os
from datetime import date, timedelta

import pandas as pd
import requests

_TD = "https://api.twelvedata.com"
_FMP = "https://financialmodelingprep.com/stable"
_FINNHUB = "https://finnhub.io/api/v1"
_TIINGO = "https://api.tiingo.com/tiingo/daily"


def _key(name: str) -> str:
    return os.getenv(name, "").strip()


def keys_status() -> dict[str, bool]:
    return {k: bool(_key(k)) for k in ("TWELVEDATA_API_KEY", "FMP_API_KEY", "FINNHUB_API_KEY",
                                       "TIINGO_API_KEY", "FRED_API_KEY")}


def _get(url: str, params: dict) -> list | dict | None:
    try:
        r = requests.get(url, params=params, timeout=10)
        if r.status_code == 200:
            return r.json()
        print(f"[feeds] {url.split('?')[0]} → HTTP {r.status_code}")
    except Exception as e:
        print(f"[feeds] {url}: {e}")
    return None


def _window(days_back: int, days_fwd: int) -> tuple[str, str]:
    t = date.today()
    return (t - timedelta(days=days_back)).isoformat(), (t + timedelta(days=days_fwd)).isoformat()


# ── Twelve Data ───────────────────────────────────────────────────────────────
def _td_get(path: str, params: dict) -> dict | None:
    """Twelve Data reports errors as HTTP 200 with status='error'."""
    k = _key("TWELVEDATA_API_KEY")
    if not k:
        return None
    data = _get(f"{_TD}/{path}", {**params, "apikey": k})
    if isinstance(data, dict) and data.get("status") == "error":
        print(f"[feeds] twelvedata {path}: {data.get('code')} {data.get('message')}")
        return None
    return data if isinstance(data, dict) else None


def twelvedata_daily(ticker: str, start: str) -> pd.DataFrame:
    """Daily OHLCV (Open/High/Low/Close/Volume, DatetimeIndex). Futures (=F) are not covered."""
    if "=" in ticker:
        return pd.DataFrame()
    sym = {"^VIX": "VIX", "^TNX": "TNX"}.get(ticker, ticker.replace("-", "."))
    data = _td_get("time_series", {"symbol": sym, "interval": "1day", "start_date": start, "outputsize": 5000})
    vals = (data or {}).get("values") or []
    if not vals:
        return pd.DataFrame()
    df = pd.DataFrame(vals)
    df.index = pd.to_datetime(df["datetime"])
    df = df.rename(columns=str.capitalize)
    df = df[[c for c in ("Open", "High", "Low", "Close", "Volume") if c in df]]
    return df.astype(float).sort_index()


def twelvedata_earnings_calendar(tickers: list[str] | None = None, days_fwd: int = 14) -> pd.DataFrame:
    """Columns matched to fmp_earnings_calendar: date, symbol, time, epsEstimated, epsActual."""
    f, t = _window(1, days_fwd)
    data = _td_get("earnings_calendar", {"start_date": f, "end_date": t})
    by_day = (data or {}).get("earnings") or {}
    rows = [{**r, "date": d} for d, items in by_day.items() for r in (items or [])]
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).rename(columns={"eps_estimate": "epsEstimated", "eps_actual": "epsActual"})
    if tickers:
        df = df[df["symbol"].isin(tickers)]
    return df.sort_values("date").reset_index(drop=True)


# ── FMP ───────────────────────────────────────────────────────────────────────
def fmp_earnings_calendar(tickers: list[str] | None = None, days_fwd: int = 14) -> pd.DataFrame:
    """Columns: date, symbol, epsEstimated, revenueEstimated, epsActual, revenueActual."""
    k = _key("FMP_API_KEY")
    if not k:
        return pd.DataFrame()
    f, t = _window(1, days_fwd)
    data = _get(f"{_FMP}/earnings-calendar", {"from": f, "to": t, "apikey": k})
    if not isinstance(data, list) or not data:
        return pd.DataFrame()
    df = pd.DataFrame(data)
    if tickers:
        df = df[df["symbol"].isin(tickers)]
    return df.sort_values("date").reset_index(drop=True)


def fmp_economic_calendar(days_back: int = 1, days_fwd: int = 7, country: str = "US",
                          impact: tuple[str, ...] = ("High", "Medium")) -> pd.DataFrame:
    """Columns: date (UTC), event, previous, estimate, actual, impact."""
    k = _key("FMP_API_KEY")
    if not k:
        return pd.DataFrame()
    f, t = _window(days_back, days_fwd)
    data = _get(f"{_FMP}/economic-calendar", {"from": f, "to": t, "apikey": k})
    if not isinstance(data, list) or not data:
        return pd.DataFrame()
    df = pd.DataFrame(data)
    if "country" in df:
        df = df[df["country"] == country]
    if "impact" in df and impact:
        df = df[df["impact"].isin(impact)]
    return df.sort_values("date").reset_index(drop=True)


def fmp_grades(tickers: list[str], days_back: int = 7) -> pd.DataFrame:
    """Analyst upgrades/downgrades in the last N days. One call per ticker (free tier: keep the list short)."""
    k = _key("FMP_API_KEY")
    if not k:
        return pd.DataFrame()
    since = (date.today() - timedelta(days=days_back)).isoformat()
    rows = []
    for t in tickers:
        data = _get(f"{_FMP}/grades", {"symbol": t, "apikey": k})
        if isinstance(data, list):
            rows += [r for r in data if str(r.get("date", "")) >= since]
    df = pd.DataFrame(rows)
    return df.sort_values("date", ascending=False).reset_index(drop=True) if not df.empty else df


# ── Finnhub ───────────────────────────────────────────────────────────────────
def finnhub_company_news(ticker: str, days_back: int = 3, limit: int = 15) -> pd.DataFrame:
    """Columns: datetime, headline, source, url, summary."""
    k = _key("FINNHUB_API_KEY")
    if not k:
        return pd.DataFrame()
    f, t = _window(days_back, 0)
    data = _get(f"{_FINNHUB}/company-news", {"symbol": ticker, "from": f, "to": t, "token": k})
    if not isinstance(data, list) or not data:
        return pd.DataFrame()
    df = pd.DataFrame(data)
    df["datetime"] = pd.to_datetime(df["datetime"], unit="s", utc=True).dt.tz_convert("Asia/Jerusalem")
    return df.sort_values("datetime", ascending=False).head(limit)[["datetime", "headline", "source", "url", "summary"]]


def finnhub_earnings_calendar(tickers: list[str] | None = None, days_fwd: int = 14) -> pd.DataFrame:
    """Fallback when FMP is not configured. Columns renamed to match fmp_earnings_calendar."""
    k = _key("FINNHUB_API_KEY")
    if not k:
        return pd.DataFrame()
    f, t = _window(1, days_fwd)
    data = _get(f"{_FINNHUB}/calendar/earnings", {"from": f, "to": t, "token": k})
    rows = (data or {}).get("earningsCalendar", []) if isinstance(data, dict) else []
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).rename(columns={"epsEstimate": "epsEstimated", "revenueEstimate": "revenueEstimated"})
    if tickers:
        df = df[df["symbol"].isin(tickers)]
    return df.sort_values("date").reset_index(drop=True)


def earnings_calendar(tickers: list[str] | None = None, days_fwd: int = 14) -> pd.DataFrame:
    for fn in (twelvedata_earnings_calendar, fmp_earnings_calendar, finnhub_earnings_calendar):
        df = fn(tickers, days_fwd)
        if not df.empty:
            return df
    return pd.DataFrame()


# ── Tiingo ────────────────────────────────────────────────────────────────────
def tiingo_daily(ticker: str, start: str) -> pd.DataFrame:
    """Adjusted daily OHLCV (Open/High/Low/Close/Volume, DatetimeIndex). Indices (^VIX) and futures are not covered."""
    k = _key("TIINGO_API_KEY")
    if not k or ticker.startswith("^") or "=" in ticker:
        return pd.DataFrame()
    data = _get(f"{_TIINGO}/{ticker.replace('.', '-')}/prices", {"startDate": start, "token": k})
    if not isinstance(data, list) or not data:
        return pd.DataFrame()
    df = pd.DataFrame(data)
    df.index = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df = df.rename(columns={"adjOpen": "Open", "adjHigh": "High", "adjLow": "Low",
                            "adjClose": "Close", "adjVolume": "Volume"})
    return df[["Open", "High", "Low", "Close", "Volume"]]
