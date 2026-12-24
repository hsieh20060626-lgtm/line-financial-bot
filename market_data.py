"""Market data adapters for Taiwan and US swing analysis.

Yahoo Finance supplies daily OHLCV and global index benchmarks. Taiwan futures
are sourced from FinMind instead of the invalid Yahoo symbol TX=F.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd
import requests
import yfinance as yf

from shared_cache import get_cached, set_cached, yahoo_failure_ttl

TW_TZ = timezone(timedelta(hours=8))
TW_CODE_RE = __import__("re").compile(r"^\d{4,6}[A-Z]?$")
logger = logging.getLogger(__name__)
_HISTORY_TTL = 300
_FAILURE_TTL = 60


def normalize_symbol(symbol: str) -> tuple[str, str]:
    raw = symbol.strip().upper()
    if not TW_CODE_RE.fullmatch(raw):
        return raw, "US"

    key = ("resolved_symbol", raw)
    found, cached = get_cached(key, 3600)
    if found:
        return cached

    for suffix in (".TW", ".TWO"):
        candidate = raw + suffix
        hist_key = ("yahoo_history", candidate, tuple(sorted({"period": "5d", "auto_adjust": False}.items())))
        found, frame = get_cached(hist_key, _HISTORY_TTL)
        if not found:
            try:
                frame = yf.Ticker(candidate).history(
                    period="5d", auto_adjust=False, timeout=10
                )
                set_cached(hist_key, frame if frame is not None and not frame.empty else pd.DataFrame(), ttl=_HISTORY_TTL if frame is not None and not frame.empty else _FAILURE_TTL)
            except Exception as exc:
                ttl = yahoo_failure_ttl(exc, transient_ttl=_FAILURE_TTL)
                logger.warning("Yahoo 股票代碼辨識失敗 (%s, cooldown=%ss)：%s", candidate, int(ttl), type(exc).__name__)
                frame = pd.DataFrame()
                set_cached(hist_key, frame, ttl=ttl)
        if frame is not None and not frame.empty:
            result = (candidate, "TW")
            set_cached(key, result)
            return result

    # A short negative cache prevents repeated .TW/.TWO probes during an outage.
    result = (raw + ".TW", "TW")
    set_cached(key, result, ttl=_FAILURE_TTL)
    return result


def _clean_history(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame()
    result = frame.copy()
    if isinstance(result.columns, pd.MultiIndex):
        result.columns = [str(c[0]) for c in result.columns]
    required = ["Open", "High", "Low", "Close", "Volume"]
    if not all(c in result.columns for c in required):
        return pd.DataFrame()
    result = result[required].apply(pd.to_numeric, errors="coerce")
    result = result.dropna(subset=["Close"]).sort_index()
    return result[~result.index.duplicated(keep="last")]


def fetch_daily_history(symbol: str, period: str = "2y") -> dict[str, Any]:
    ticker, market = normalize_symbol(symbol)
    cache_key = ("yahoo_history", ticker, tuple(sorted({"period": period, "interval": "1d", "auto_adjust": False}.items())))
    found, raw = get_cached(cache_key, _HISTORY_TTL)
    if not found:
        try:
            raw = yf.Ticker(ticker).history(
                period=period, interval="1d", auto_adjust=False, timeout=12
            )
            set_cached(cache_key, raw if raw is not None and not raw.empty else pd.DataFrame(), ttl=_HISTORY_TTL if raw is not None and not raw.empty else _FAILURE_TTL)
        except Exception as exc:
            ttl = yahoo_failure_ttl(exc, transient_ttl=_FAILURE_TTL)
            logger.warning("Yahoo 日 K 查詢失敗 (%s, cooldown=%ss)：%s", ticker, int(ttl), type(exc).__name__)
            raw = pd.DataFrame()
            set_cached(cache_key, raw, ttl=ttl)
    frame = _clean_history(raw)
    if frame.empty:
        raise ValueError(f"無法取得 {symbol} 的日 K 資料（Yahoo Finance: {ticker}）；請稍後再試。")

    last_index = frame.index[-1]
    last_date = last_index.date().isoformat() if hasattr(last_index, "date") else str(last_index)
    now = datetime.now(TW_TZ if market == "TW" else timezone.utc)
    try:
        last_dt = pd.Timestamp(last_index)
        if last_dt.tzinfo is None:
            last_dt = last_dt.tz_localize("UTC")
        age_days = max(0, (now.date() - last_dt.date()).days)
    except Exception:
        age_days = None
    return {
        "symbol": ticker, "market": market, "history": frame,
        "as_of": last_date, "age_days": age_days,
        "stale": bool(age_days is not None and age_days > (4 if market == "TW" else 5)),
        "source": "Yahoo Finance / yfinance",
    }


def _fetch_finmind_taifex() -> dict[str, Any] | None:
    """Return the latest TX near-month daily benchmark from FinMind."""
    key = ("finmind_taifex_benchmark",)
    found, cached = get_cached(key, 300)
    if found:
        return cached

    params = {
        "dataset": "TaiwanFuturesDaily",
        "data_id": "TX",
        "start_date": (datetime.now(TW_TZ).date() - timedelta(days=14)).isoformat(),
    }
    token = os.getenv("FINMIND_TOKEN", "").strip()
    if token:
        params["token"] = token
    try:
        response = requests.get(
            "https://api.finmindtrade.com/api/v4/data", params=params, timeout=10
        )
        response.raise_for_status()
        rows = response.json().get("data", [])
    except Exception as exc:
        logger.warning("FinMind 台指期市場指標查詢失敗：%s", type(exc).__name__)
        set_cached(key, None, ttl=_FAILURE_TTL)
        return None

    by_date: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        contract = str(row.get("contract_date", "")).strip()
        session = str(row.get("trading_session", "")).lower()
        if not (contract.isdigit() and len(contract) == 6):
            continue
        if session not in ("", "position", "regular"):
            continue
        by_date.setdefault(str(row["date"]), []).append(row)

    dates = sorted(by_date)
    if not dates:
        set_cached(key, None, ttl=_FAILURE_TTL)
        return None

    def front_contract(day: str) -> dict[str, Any] | None:
        pool = by_date[day]
        liquid = [r for r in pool if float(r.get("volume") or 0) > 0]
        return min(liquid or pool, key=lambda r: str(r.get("contract_date", "")))

    latest = front_contract(dates[-1])
    if not latest:
        set_cached(key, None)
        return None
    try:
        close = float(latest.get("close"))
        pct = latest.get("spread_per")
        pct = float(pct) if pct not in (None, "") else None
        if pct is None and len(dates) >= 2:
            previous = front_contract(dates[-2])
            previous_close = float(previous.get("close")) if previous else 0
            pct = (close / previous_close - 1) * 100 if previous_close else None
        result = {
            "symbol": "TX (FinMind)", "close": close, "change_pct": pct,
            "as_of": dates[-1], "contract_date": latest.get("contract_date"),
            "source": "FinMind TaiwanFuturesDaily",
        }
    except (TypeError, ValueError, ZeroDivisionError):
        result = None
    set_cached(key, result, ttl=300 if result else _FAILURE_TTL)
    return result


def fetch_benchmarks(market: str) -> dict[str, Any]:
    cache_key = ("market_benchmarks", market.upper())
    found, cached = get_cached(cache_key, 300)
    if found:
        return cached

    symbols = ({"TAIEX": "^TWII", "SP500": "^GSPC", "NASDAQ": "^IXIC",
                "SOX": "^SOX", "VIX": "^VIX"}
               if market == "TW" else
               {"SP500": "^GSPC", "NASDAQ": "^IXIC", "SOX": "^SOX", "VIX": "^VIX"})
    result = {}
    for name, ticker in symbols.items():
        key = ("yahoo_history", ticker, tuple(sorted({"period": "10d", "auto_adjust": False}.items())))
        found, raw = get_cached(key, _HISTORY_TTL)
        if not found:
            try:
                raw = yf.Ticker(ticker).history(
                    period="10d", auto_adjust=False, timeout=10
                )
                set_cached(key, raw if raw is not None and not raw.empty else pd.DataFrame(), ttl=_HISTORY_TTL if raw is not None and not raw.empty else _FAILURE_TTL)
            except Exception as exc:
                ttl = yahoo_failure_ttl(exc, transient_ttl=_FAILURE_TTL)
                logger.warning("Yahoo 市場指標查詢失敗 (%s, cooldown=%ss)：%s", ticker, int(ttl), type(exc).__name__)
                raw = pd.DataFrame()
                set_cached(key, raw, ttl=ttl)
        hist = _clean_history(raw)
        if len(hist) >= 2:
            prev, last = float(hist.Close.iloc[-2]), float(hist.Close.iloc[-1])
            result[name] = {
                "symbol": ticker, "close": last,
                "change_pct": (last / prev - 1) * 100,
                "as_of": str(hist.index[-1].date()),
                "source": "Yahoo Finance / yfinance",
            }

    if market == "TW":
        taifex = _fetch_finmind_taifex()
        if taifex:
            result["TAIFEX"] = taifex

    set_cached(cache_key, result, ttl=300 if result else _FAILURE_TTL)
    return result
