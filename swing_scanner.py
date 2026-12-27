"""Taiwan Stock + ETF medium-swing RS scanner (admin preview).

Strategy parameters verified across a 10-year (2016-2026) 53-stock + 13-ETF backtest:
- Market regime filter (3-tier US+TW): 0050.TW Close > MA60 and S&P500 (^GSPC) > MA60.
  * Green (雙多積極): both above MA60.
  * Yellow (單多試單): exactly one above MA60 (half-size trial).
  * Red (雙空觀望): both below MA60 (28.6% win rate in 2016-2026 backtest).
- Composite relative strength: (0.5 * RET60 + 0.5 * RET120) / max(VOL20, floor).
- Stocks Top-5 (attack) and ETFs Top-3 (low-tax defensive) are ranked separately so
  lower-volatility ETFs do not crowd out high-momentum equity leaders.
- Defense levels: initial EOD stop 2.8*ATR, trailing stop 3.2*ATR from 20-day high,
  and MA60 lifeline.
"""
from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests
import ta
import yfinance as yf

from shared_cache import get_cached, set_cached, yahoo_failure_ttl

logger = logging.getLogger(__name__)
TW_TZ = timezone(timedelta(hours=8))

_SCAN_CACHE_TTL = 30 * 60  # 30 minutes
_BENCHMARK_SYMBOL = "0050.TW"

TW_STOCK_NAMES: dict[str, str] = {
    "2330.TW": "台積電", "2317.TW": "鴻海", "2454.TW": "聯發科", "2308.TW": "台達電",
    "2382.TW": "廣達", "3711.TW": "日月光投控", "2303.TW": "聯電", "2357.TW": "華碩",
    "3231.TW": "緯創", "2345.TW": "智邦", "3008.TW": "大立光", "3034.TW": "聯詠",
    "2379.TW": "瑞昱", "2327.TW": "國巨", "6669.TW": "緯穎", "3017.TW": "奇鋐",
    "2301.TW": "光寶科", "2395.TW": "研華", "2356.TW": "英業達", "2324.TW": "仁寶",
    "2353.TW": "宏碁", "4938.TW": "和碩", "2377.TW": "微星", "2376.TW": "技嘉",
    "3037.TW": "欣興", "2881.TW": "富邦金", "2882.TW": "國泰金", "2891.TW": "中信金",
    "2886.TW": "兆豐金", "2884.TW": "玉山金", "2885.TW": "元大金", "2880.TW": "華南金",
    "2892.TW": "第一金", "5880.TW": "合庫金", "2887.TW": "台新金", "2412.TW": "中華電",
    "3045.TW": "台灣大", "4904.TW": "遠傳", "1216.TW": "統一", "2912.TW": "統一超",
    "2207.TW": "和泰車", "2603.TW": "長榮", "2609.TW": "陽明", "2615.TW": "萬海",
    "2002.TW": "中鋼", "1101.TW": "台泥", "1301.TW": "台塑", "1303.TW": "南亞",
    "1326.TW": "台化", "6505.TW": "台塑化", "2409.TW": "友達", "3481.TW": "群創",
    "2498.TW": "宏達電",
}

TW_ETF_NAMES: dict[str, str] = {
    "0050.TW": "元大台灣50", "006208.TW": "富邦台50", "0052.TW": "富邦科技",
    "00881.TW": "國泰台灣5G+", "00891.TW": "中信關鍵半導體", "0056.TW": "元大高股息",
    "00713.TW": "元大台灣高息低波", "00878.TW": "國泰永續高股息", "00919.TW": "群益台灣精選高息",
    "00646.TW": "元大S&P500", "00662.TW": "富邦NASDAQ", "00757.TW": "統一FANG+",
    "00830.TW": "國泰費城半導體",
}


def _extract_ticker_frame(batch_df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    """Safely extract a clean OHLCV DataFrame for one ticker from yf.download output."""
    if batch_df is None or batch_df.empty:
        return pd.DataFrame()
    frame = None
    if isinstance(batch_df.columns, pd.MultiIndex):
        lvl0 = set(batch_df.columns.get_level_values(0))
        lvl1 = set(batch_df.columns.get_level_values(1))
        if ticker in lvl0:
            frame = batch_df[ticker].copy()
        elif ticker in lvl1:
            frame = batch_df.xs(ticker, axis=1, level=1).copy()
    else:
        frame = batch_df.copy()

    if frame is None or frame.empty:
        return pd.DataFrame()

    needed = ["Open", "High", "Low", "Close", "Volume"]
    if not all(col in frame.columns for col in needed):
        return pd.DataFrame()
    frame = frame[needed].apply(pd.to_numeric, errors="coerce").dropna(subset=["Close"])
    return frame[~frame.index.duplicated(keep="last")].sort_index()


def _download_universe(tickers: list[str]) -> pd.DataFrame:
    """Fetch 8 months of daily OHLCV for all tickers in one batched Yahoo call."""
    cache_key = ("swing_batch_ohlcv", tuple(sorted(tickers)))
    found, cached = get_cached(cache_key, _SCAN_CACHE_TTL)
    if found:
        return cached
    try:
        raw = yf.download(
            tickers=tickers,
            period="8mo",
            interval="1d",
            group_by="ticker",
            auto_adjust=True,
            threads=True,
            progress=False,
            timeout=10,
        )
        if raw is None or raw.empty:
            set_cached(cache_key, pd.DataFrame(), ttl=60)
            return pd.DataFrame()
        set_cached(cache_key, raw, ttl=_SCAN_CACHE_TTL)
        return raw
    except Exception as exc:
        cooldown = yahoo_failure_ttl(exc, transient_ttl=60)
        logger.warning("波段選股批次下載失敗 (cooldown=%ss)：%s", int(cooldown), type(exc).__name__)
        set_cached(cache_key, pd.DataFrame(), ttl=cooldown)
        return pd.DataFrame()


_TWSE_DAILY_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
_TWSE_MAX_REPAIR_DATES = 4


def _parse_twse_number(value: Any) -> float | None:
    text = str(value or "").replace(",", "").strip()
    if not text or text in {"--", "---", "X"}:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _fetch_twse_daily_quotes(date_str: str) -> dict[str, dict[str, float]] | None:
    """Fetch TWSE official OHLCV for ALL listed stocks/ETFs on one date (YYYYMMDD).

    Returns {} for non-trading days, None on network/format failure. Cached per date.
    """
    cache_key = ("twse_daily_quotes", date_str)
    found, cached = get_cached(cache_key, 12 * 3600)
    if found:
        return cached
    try:
        resp = requests.get(
            _TWSE_DAILY_URL,
            params={"date": date_str, "type": "ALLBUT0999", "response": "json"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=5,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logger.warning("證交所每日行情查詢失敗 (%s)：%s", date_str, type(exc).__name__)
        set_cached(cache_key, None, ttl=600)
        return None

    if payload.get("stat") != "OK":
        # Non-trading day (holiday/weekend) or data not yet published.
        set_cached(cache_key, {}, ttl=1800)
        return {}

    quotes: dict[str, dict[str, float]] = {}
    for table in payload.get("tables") or []:
        fields = table.get("fields") or []
        if not fields or fields[0] != "證券代號":
            continue
        try:
            idx = {name: fields.index(name) for name in ("開盤價", "最高價", "最低價", "收盤價", "成交股數")}
        except ValueError:
            continue
        for row in table.get("data") or []:
            code = str(row[0]).strip()
            o, h, l, c = (_parse_twse_number(row[idx[k]]) for k in ("開盤價", "最高價", "最低價", "收盤價"))
            vol = _parse_twse_number(row[idx["成交股數"]]) or 0.0
            if None in (o, h, l, c) or c <= 0:
                continue
            quotes[code] = {"Open": o, "High": h, "Low": l, "Close": c, "Volume": vol}
    set_cached(cache_key, quotes, ttl=12 * 3600)
    return quotes


def _index_days(df: pd.DataFrame | None) -> set[pd.Timestamp]:
    if df is None or df.empty:
        return set()
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    return set(idx.normalize())


def _is_known_non_trading(day: pd.Timestamp) -> bool:
    try:
        from twse_calendar import check_twse_trading_day

        return not check_twse_trading_day(day.date(), use_api=False)["is_trading_day"]
    except Exception:
        return day.weekday() >= 5


def _repair_dates(frames: dict[str, pd.DataFrame], now: datetime | None = None) -> list[pd.Timestamp]:
    """Recent trading dates that at least one ticker is missing (newest first)."""
    now = now or datetime.now(TW_TZ)
    recent: set[pd.Timestamp] = set()
    for df in frames.values():
        if df is not None and not df.empty:
            recent.update(sorted(_index_days(df))[-10:])
    # Yahoo may lag for every ticker: probe today's date only if today is a trading day after ~14:30.
    today_ts = pd.Timestamp(now.date())
    if (now.hour, now.minute) >= (14, 30) and not _is_known_non_trading(today_ts):
        recent.add(today_ts)
    if not recent:
        return []
    cutoff = max(recent) - pd.Timedelta(days=14)
    candidates = sorted((d for d in recent if d >= cutoff and not _is_known_non_trading(d)), reverse=True)
    missing = []
    for day in candidates:
        if any(day not in _index_days(df) for df in frames.values()):
            missing.append(day)
    return missing[:_TWSE_MAX_REPAIR_DATES]


def _repair_with_twse(frames: dict[str, pd.DataFrame], now: datetime | None = None) -> dict[str, pd.DataFrame]:
    """Fill bars Yahoo is missing using TWSE's official daily quotes in parallel."""
    dates = _repair_dates(frames, now)
    if not dates:
        return frames
    from concurrent.futures import ThreadPoolExecutor

    quotes_by_day: dict[pd.Timestamp, dict[str, dict[str, float]] | None] = {}
    with ThreadPoolExecutor(max_workers=min(4, len(dates))) as pool:
        future_map = {pool.submit(_fetch_twse_daily_quotes, d.strftime("%Y%m%d")): d for d in dates}
        for fut, day in future_map.items():
            try:
                quotes_by_day[day] = fut.result(timeout=7)
            except Exception as exc:
                logger.warning("證交所補齊並行查詢逾時 (%s)：%s", day.strftime("%m-%d"), type(exc).__name__)
                quotes_by_day[day] = None

    repaired = dict(frames)
    filled = 0
    for day in dates:
        quotes = quotes_by_day.get(day)
        if not quotes:
            continue
        for ticker, df in list(repaired.items()):
            code = ticker.split(".")[0]
            quote = quotes.get(code)
            if quote is None:
                continue
            base = df if df is not None else pd.DataFrame()
            if day in _index_days(base):
                continue
            row = pd.DataFrame([quote], index=[day])
            if not base.empty and base.index.tz is not None:
                row.index = row.index.tz_localize(base.index.tz)
            merged = pd.concat([base, row]) if not base.empty else row
            repaired[ticker] = merged[~merged.index.duplicated(keep="last")].sort_index()
            filled += 1
    if filled:
        logger.info("證交所官方行情補齊 Yahoo 缺漏：%s 筆（日期 %s）", filled, ",".join(d.strftime("%m-%d") for d in dates))
    return repaired


def load_universe_frames(force_refresh: bool = False) -> dict[str, pd.DataFrame]:
    """Return {ticker: OHLCV} for the full universe, Yahoo batch + TWSE gap repair (cached)."""
    cache_key = ("tw_swing_universe_frames",)
    if not force_refresh:
        found, cached = get_cached(cache_key, _SCAN_CACHE_TTL)
        if found:
            return cached
    all_tickers = list(dict.fromkeys(list(TW_STOCK_NAMES.keys()) + list(TW_ETF_NAMES.keys())))
    batch = _download_universe(all_tickers)
    if batch is None or batch.empty:
        return {}
    frames = {ticker: _extract_ticker_frame(batch, ticker) for ticker in all_tickers}
    frames = _repair_with_twse(frames)
    set_cached(cache_key, frames, ttl=_SCAN_CACHE_TTL)
    return frames


def _analyze_frame(ticker: str, name: str, df: pd.DataFrame, is_etf: bool) -> dict[str, Any] | None:
    if df is None or len(df) < 65:
        return None
    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    last_close = float(close.iloc[-1])
    prev_close = float(close.iloc[-2]) if len(close) >= 2 else last_close
    if not math.isfinite(last_close) or last_close <= 0:
        return None

    day_ret_pct = (last_close / prev_close - 1.0) * 100.0 if prev_close > 0 else 0.0
    ma10_s = close.rolling(10).mean()
    ma20_s = close.rolling(20).mean()
    ma60_s = close.rolling(60).mean()
    ma10 = float(ma10_s.iloc[-1]) if pd.notna(ma10_s.iloc[-1]) else last_close
    ma20 = float(ma20_s.iloc[-1]) if pd.notna(ma20_s.iloc[-1]) else last_close
    ma60 = float(ma60_s.iloc[-1]) if pd.notna(ma60_s.iloc[-1]) else None
    if ma60 is None or ma60 <= 0:
        return None

    ret60 = float(last_close / float(close.iloc[-61]) - 1.0) if len(close) >= 61 else None
    ret120 = float(last_close / float(close.iloc[-121]) - 1.0) if len(close) >= 121 else ret60
    if ret60 is None or ret120 is None:
        return None

    vol20_s = close.pct_change().rolling(20).std() * math.sqrt(252)
    vol20 = float(vol20_s.iloc[-1]) if pd.notna(vol20_s.iloc[-1]) else 0.25

    try:
        atr_s = ta.volatility.AverageTrueRange(
            high=high, low=low, close=close, window=14
        ).average_true_range()
        atr14 = float(atr_s.iloc[-1]) if pd.notna(atr_s.iloc[-1]) else last_close * 0.025
    except Exception:
        atr14 = last_close * 0.025
    if atr14 <= 0:
        atr14 = last_close * 0.025

    high20 = float(high.iloc[-20:].max())
    composite_mom = 0.5 * ret60 + 0.5 * ret120
    vol_floor = 0.12 if is_etf else 0.15
    rs_score = composite_mom / max(vol20, vol_floor)
    eligible = bool(last_close > ma60 and composite_mom > 0)

    pullback_anchor = min(ma10, last_close - 0.5 * atr14) if ma10 >= last_close else ma10
    entry_low = round(max(0.01, max(last_close - 1.5 * atr14, pullback_anchor)), 2)
    entry_high = round(last_close, 2)
    stop_loss = round(max(0.01, last_close - 2.8 * atr14), 2)
    target_1 = round(last_close + 3.5 * atr14, 2)
    trail_stop = round(max(0.01, max(last_close, high20) - 3.2 * atr14), 2)
    hard_breach_line = round(max(0.01, max(last_close, high20) - 3.5 * atr14), 2)

    # Detect recent breakdown / sell-warning conditions
    weak_reasons = []
    if last_close < ma60:
        recent_above = False
        lookback = min(6, len(close) - 1)
        for offset in range(2, lookback + 1):
            if pd.notna(ma60_s.iloc[-offset]) and float(close.iloc[-offset]) >= float(ma60_s.iloc[-offset]):
                recent_above = True
                break
        if recent_above:
            weak_reasons.append("剛跌破季線 MA60")

    if last_close < trail_stop and last_close < ma20:
        weak_reasons.append("跌破波段防守線（20日高 −3.2×ATR）")

    crash_threshold = -3.5 if is_etf else -6.0
    if day_ret_pct <= crash_threshold and last_close < ma20:
        weak_reasons.append(f"單日重挫 {day_ret_pct:+.1f}% 破月線")

    # Consecutive closes below MA60 (useful for benchmark regime checks)
    days_below_ma60 = 0
    for idx in range(len(close) - 1, -1, -1):
        if pd.notna(ma60_s.iloc[idx]) and float(close.iloc[idx]) < float(ma60_s.iloc[idx]):
            days_below_ma60 += 1
        else:
            break

    code = ticker.split(".")[0]
    as_of = str(df.index[-1].date()) if hasattr(df.index[-1], "date") else str(df.index[-1])[:10]
    return {
        "ticker": ticker,
        "code": code,
        "name": name,
        "is_etf": is_etf,
        "as_of": as_of,
        "close": round(last_close, 2),
        "day_ret_pct": round(day_ret_pct, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "atr14": round(atr14, 2),
        "high20": round(high20, 2),
        "ret60_pct": round(ret60 * 100.0, 1),
        "ret120_pct": round(ret120 * 100.0, 1),
        "rs_score": round(rs_score, 3),
        "eligible": eligible,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "stop_loss": stop_loss,
        "target_1": target_1,
        "trail_stop": trail_stop,
        "hard_breach_line": hard_breach_line,
        "days_below_ma60": days_below_ma60,
        "weak_reasons": weak_reasons,
    }


_US_REGIME_TICKERS: dict[str, str] = {
    "SP500": "^GSPC",
    "NASDAQ": "^IXIC",
    "SOX": "^SOX",
    "TSM": "TSM",
    "VIX": "^VIX",
}
_YAHOO_CHART_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
_YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0"}


def _fetch_us_regime_item(label: str, symbol: str) -> tuple[str, dict[str, Any] | None]:
    """Fetch 6-month daily closes for one US benchmark via Yahoo v8 chart API."""
    encoded = quote(symbol, safe="")
    last_exc: Exception | None = None
    for host in _YAHOO_CHART_HOSTS:
        try:
            resp = requests.get(
                f"https://{host}/v8/finance/chart/{encoded}",
                params={"range": "6mo", "interval": "1d"},
                headers=_YAHOO_HEADERS,
                timeout=6,
            )
            resp.raise_for_status()
            results = (resp.json().get("chart") or {}).get("result") or []
            if not results:
                continue
            item = results[0]
            tz_offset = int((item.get("meta") or {}).get("gmtoffset") or 0)
            timestamps = item.get("timestamp") or []
            raw_closes = ((item.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            valid = [
                (ts, float(c))
                for ts, c in zip(timestamps, raw_closes)
                if c is not None and math.isfinite(float(c)) and float(c) > 0
            ]
            if len(valid) < 2:
                continue
            prev_c = valid[-2][1]
            last_ts, last_c = valid[-1]
            change_pct = (last_c / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
            closes = [c for _, c in valid]
            ma60 = sum(closes[-60:]) / 60.0 if len(closes) >= 60 else None
            as_of = datetime.fromtimestamp(last_ts + tz_offset, tz=timezone.utc).strftime("%Y-%m-%d")
            return label, {
                "symbol": symbol,
                "close": round(last_c, 2),
                "change_pct": round(change_pct, 2),
                "ma60": round(ma60, 2) if ma60 is not None else None,
                "above_ma60": bool(last_c > ma60) if ma60 is not None else None,
                "as_of": as_of,
            }
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        logger.warning("波段美股基準 %s 查詢失敗：%s", symbol, type(last_exc).__name__)
    return label, None


def fetch_us_regime_snapshot(force_refresh: bool = False) -> dict[str, dict[str, Any]]:
    """Fetch latest US benchmarks in parallel (cached 30 min; fails open to {})."""
    cache_key = ("swing_us_regime_snapshot",)
    if not force_refresh:
        found, cached = get_cached(cache_key, _SCAN_CACHE_TTL)
        if found:
            return cached
    snapshot: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(_US_REGIME_TICKERS)) as pool:
        futures = [
            pool.submit(_fetch_us_regime_item, label, sym)
            for label, sym in _US_REGIME_TICKERS.items()
        ]
        for fut in futures:
            try:
                label, data = fut.result(timeout=10)
                if data:
                    snapshot[label] = data
            except Exception as exc:
                logger.warning("波段美股基準並行任務失敗：%s", type(exc).__name__)
    set_cached(cache_key, snapshot, ttl=_SCAN_CACHE_TTL if snapshot else 60)
    return snapshot


def classify_regime(tw_bull: bool, us_market: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Compute 3-tier US+TW regime (backtest-verified) and overnight open hint."""
    us = us_market or {}
    sp500 = us.get("SP500") or {}
    sp_above = sp500.get("above_ma60")
    us_as_of = sp500.get("as_of") or (us.get("SOX") or {}).get("as_of") or ""

    if sp_above is None:
        if tw_bull:
            level, label = "green", "台股多頭可操作"
            advice = "美股季線資料暫缺，僅依 0050 季線判斷：可依進場區間分批操作，以收盤防守價控管風險。"
        else:
            level, label = "red", "台股修正觀望"
            advice = "美股季線資料暫缺，僅依 0050 季線判斷：低於季線建議空手／控管部位，下方強勢股先列觀察。"
    elif tw_bull and sp_above:
        level, label = "green", "雙多積極"
        advice = "0050 與 S&P500 皆站穩季線：可依各股進場區間分批操作，以收盤防守價控管風險。"
    elif (not tw_bull) and sp_above:
        level, label = "yellow", "單多試單（台弱美強）"
        advice = "10 年回測「台弱美強」仍具正期望值：建議半倉／小部位分批試單，嚴守收盤防守價。"
    elif tw_bull and (not sp_above):
        level, label = "yellow", "單多試單（台強美弱）"
        advice = "美股暫處季線下、台股相對抗跌：建議半倉／小部位分批操作，留意美股波動。"
    else:
        level, label = "red", "雙空觀望"
        advice = "10 年回測「雙空」勝率僅 28.6%：建議嚴格空手觀望，下方強勢股先列觀察。"

    sox = us.get("SOX")
    tsm = us.get("TSM")
    overnight_hint = ""
    if (sox and sox["change_pct"] <= -2.0) or (tsm and tsm["change_pct"] <= -3.0):
        overnight_hint = "隔夜美股偏弱：開盤易開低，勿於 09:00 恐慌殺出；先撤追買單，觀察盤中／尾盤是否守住防守價。"
    elif (sox and sox["change_pct"] >= 2.0) or (tsm and tsm["change_pct"] >= 3.0):
        overnight_hint = "隔夜美股大漲：開盤易跳空開高，勿市價追高；建議等回測進場區間分批承接。"
    elif sox and sox["change_pct"] > 0:
        overnight_hint = "隔夜費半收紅（短線偏順風），依進場區間紀律操作即可。"
    elif sox:
        overnight_hint = "隔夜費半收黑（短線略逆風），留意開盤震盪、避免急追。"

    return {
        "level": level,
        "label": label,
        "advice": advice,
        "sp500_above_ma60": sp_above,
        "us_as_of": us_as_of,
        "overnight_hint": overnight_hint,
    }


def run_swing_scan(force_refresh: bool = False) -> dict[str, Any]:
    """Run Taiwan 53-stock + 13-ETF composite-RS scan; cached 30 minutes."""
    cache_key = ("tw_swing_scan_result",)
    if not force_refresh:
        found, cached = get_cached(cache_key, _SCAN_CACHE_TTL)
        if found:
            return cached

    frames = load_universe_frames(force_refresh=force_refresh)
    if not frames:
        raise RuntimeError("無法取得台股波段掃描行情資料（Yahoo Finance 暫時無回應），請稍後再試。")

    analyzed_stocks, analyzed_etfs = [], []
    all_analyzed: dict[str, dict[str, Any]] = {}

    for ticker, name in TW_STOCK_NAMES.items():
        item = _analyze_frame(ticker, name, frames.get(ticker), is_etf=False)
        if item:
            analyzed_stocks.append(item)
            all_analyzed[ticker] = item

    for ticker, name in TW_ETF_NAMES.items():
        item = _analyze_frame(ticker, name, frames.get(ticker), is_etf=True)
        if item:
            analyzed_etfs.append(item)
            all_analyzed[ticker] = item

    bench = all_analyzed.get(_BENCHMARK_SYMBOL)
    if not bench:
        raise RuntimeError("無法取得 0050 基準資料，暫停產出波段選股報告。")

    # Use the most common latest date as the report date; anything older is stale data
    # (e.g. Yahoo missing an ETF bar that TWSE could not repair) and must not drive
    # rankings, breakdown warnings or emergency alerts.
    latest_dates = [item["as_of"] for item in all_analyzed.values()]
    newest = max(latest_dates)
    if latest_dates.count(newest) * 2 >= len(latest_dates):
        as_of = newest
    else:  # a few tickers ran ahead (unusual) – trust the majority date
        as_of = max(set(latest_dates), key=lambda d: (latest_dates.count(d), d))
    stale_codes = []
    for item in all_analyzed.values():
        item["stale"] = item["as_of"] < as_of
        if item["stale"]:
            stale_codes.append(item["code"])

    stock_items = [item for item in analyzed_stocks if not item["stale"]]
    etf_items = [item for item in analyzed_etfs if not item["stale"]]

    market_bull = bool(bench["close"] > bench["ma60"])
    us_market = fetch_us_regime_snapshot(force_refresh=force_refresh)
    regime = classify_regime(market_bull, us_market)
    top_stocks = sorted(
        (item for item in stock_items if item["eligible"]),
        key=lambda x: -x["rs_score"],
    )[:5]
    top_etfs = sorted(
        (item for item in etf_items if item["eligible"]),
        key=lambda x: -x["rs_score"],
    )[:3]

    # Collect recent breakdowns prioritized by severity (multiple reasons or larger drop first)
    weak_pool = [item for item in (stock_items + etf_items) if item["weak_reasons"]]
    weak_alerts = sorted(
        weak_pool,
        key=lambda x: (-len(x["weak_reasons"]), x["day_ret_pct"]),
    )[:5]

    result = {
        "as_of": as_of,
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M"),
        "loaded_stocks": len(analyzed_stocks),
        "loaded_etfs": len(analyzed_etfs),
        "stale_codes": stale_codes,
        "market_bull": market_bull,
        "us_market": us_market,
        "regime": regime,
        "benchmark": bench,
        "top_stocks": top_stocks,
        "top_etfs": top_etfs,
        "weak_alerts": weak_alerts,
        "all_analyzed": all_analyzed,
    }
    set_cached(cache_key, result, ttl=_SCAN_CACHE_TTL)
    return result


def _text(
    text: str,
    size: str = "sm",
    color: str = "#333333",
    weight: str = "regular",
    margin: str = "xs",
    align: str = "start",
    flex: int | None = None,
) -> dict:
    node = {
        "type": "text",
        "text": str(text),
        "size": size,
        "color": color,
        "weight": weight,
        "wrap": True,
        "margin": margin,
        "align": align,
    }
    if flex is not None:
        node["flex"] = flex
    return node


def _mini_col(label: str, value: str, value_color: str = "#1F618D") -> dict:
    return {
        "type": "box",
        "layout": "vertical",
        "flex": 1,
        "contents": [
            _text(label, "xxs", "#6B7280", "regular", "none", "center"),
            _text(value, "xs", value_color, "bold", "xs", "center"),
        ],
    }


def _candidate_card(idx: int, item: dict[str, Any], is_etf: bool) -> dict:
    ret_color = "#C0392B" if item["ret60_pct"] >= 0 else "#1E8449"
    entry_str = f"{item['entry_low']:,.1f}~{item['entry_high']:,.1f}"
    stop_pct = (item["stop_loss"] / item["close"] - 1.0) * 100.0
    target_pct = (item["target_1"] / item["close"] - 1.0) * 100.0
    cols = [
        _mini_col("進場區間", entry_str, "#1F618D"),
        _mini_col(f"停損價 {stop_pct:.0f}%", f"{item['stop_loss']:,.2f}", "#1E8449"),
        _mini_col(f"目標價 +{target_pct:.0f}%", f"{item['target_1']:,.2f}", "#C0392B"),
    ]
    return {
        "type": "box",
        "layout": "vertical",
        "backgroundColor": "#F8FAFC",
        "cornerRadius": "md",
        "paddingAll": "sm",
        "margin": "sm",
        "spacing": "xs",
        "contents": [
            {
                "type": "box",
                "layout": "horizontal",
                "alignItems": "center",
                "contents": [
                    _text(f"{idx}. {item['code']} {item['name']}", "sm", "#111827", "bold", "none", "start", flex=6),
                    _text(f"{item['close']:,.2f}", "sm", "#111827", "bold", "none", "end", flex=3),
                    _text(f"{item['ret60_pct']:+.1f}%", "xs", ret_color, "bold", "none", "end", flex=3),
                ],
            },
            {"type": "separator", "color": "#E5E7EB", "margin": "xs"},
            {
                "type": "box",
                "layout": "horizontal",
                "spacing": "xs",
                "margin": "xs",
                "contents": cols,
            },
        ],
    }


def _us_quote_tile(label: str, value: str, color: str, sub: str = "") -> dict:
    contents = [
        _text(label, "xxs", "#6B7280", "bold", "none", "center"),
        _text(value, "xs", color, "bold", "xs", "center"),
    ]
    if sub:
        contents.append(_text(sub, "xxs", "#9CA3AF", "regular", "none", "center"))
    return {
        "type": "box",
        "layout": "vertical",
        "flex": 1,
        "backgroundColor": "#F8FAFC",
        "cornerRadius": "md",
        "paddingAll": "sm",
        "contents": contents,
    }


def format_swing_report(scan: dict[str, Any]) -> dict[str, Any]:
    """Format scan results into a clean, mobile-friendly LINE Flex Message card."""
    bench = scan["benchmark"]
    market_bull = bool(scan["market_bull"])
    us_market = scan.get("us_market") or {}
    regime = scan.get("regime") or classify_regime(market_bull, us_market)
    level = regime["level"]

    if level == "green":
        header_color, regime_bg, regime_color, badge_icon = "#B03A2E", "#EAFAF1", "#1E8449", "🟢"
    elif level == "yellow":
        header_color, regime_bg, regime_color, badge_icon = "#B7770D", "#FEF9E7", "#9A7D0A", "🟡"
    else:
        header_color, regime_bg, regime_color, badge_icon = "#2C3E50", "#FDEDEC", "#B03A2E", "🔴"

    sp500 = us_market.get("SP500")
    sp_part = ""
    if sp500 and sp500.get("ma60") is not None:
        sp_part = f"｜S&P500 {sp500['close']:,.0f}（季線 {sp500['ma60']:,.0f}）"
    tw_part = (
        f"0050 收 {bench['close']:.2f}（季線 {bench['ma60']:.2f}）"
        if market_bull else
        f"0050 收 {bench['close']:.2f}（低於季線 {bench['ma60']:.2f} 第 {bench['days_below_ma60']} 日）"
    )
    regime_badge = f"{badge_icon} {regime['label']}｜{tw_part}{sp_part}"
    if bench.get("stale"):
        regime_badge += f"（0050 資料僅至 {bench['as_of']}）"
    regime_advice = regime["advice"]

    body = [
        {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": regime_bg,
            "cornerRadius": "md",
            "paddingAll": "md",
            "spacing": "xs",
            "contents": [
                _text(regime_badge, "sm", regime_color, "bold", "none"),
                _text(regime_advice, "xs", "#4B5563", "regular", "xs"),
            ],
        },
    ]
    plain = [
        f"📈 川投顧｜台股波段選股週報（{scan['as_of']}）",
        regime_badge,
        regime_advice,
    ]

    if us_market:
        us_as_of = regime.get("us_as_of") or ""
        us_title = f"🌎 美股收盤速報（資料日 {us_as_of}）" if us_as_of else "🌎 美股收盤速報"
        body.append(_text(us_title, "xs", "#374151", "bold", "md"))
        plain.append("")
        plain.append(us_title)
        tiles = []
        plain_parts = []
        for key in ("SP500", "NASDAQ", "SOX", "TSM", "VIX"):
            item = us_market.get(key)
            if not item:
                continue
            pct = item["change_pct"]
            if key == "VIX":
                val_str = f"{item['close']:.1f}"
                c = "#C0392B" if item["close"] >= 25 else "#374151"
                sub = f"{pct:+.1f}%"
                plain_parts.append(f"VIX {val_str}({sub})")
            else:
                val_str = f"{pct:+.2f}%"
                c = "#C0392B" if pct > 0 else ("#1E8449" if pct < 0 else "#6B7280")
                sub = ("季線上" if item.get("above_ma60") else "季線下") if item.get("above_ma60") is not None else ""
                plain_parts.append(f"{key} {val_str}" + (f"({sub})" if sub else ""))
            tiles.append(_us_quote_tile(key, val_str, c, sub))
        for start in range(0, len(tiles), 3):
            body.append({
                "type": "box",
                "layout": "horizontal",
                "spacing": "xs",
                "margin": "xs",
                "contents": tiles[start:start + 3],
            })
        if plain_parts:
            plain.append("｜".join(plain_parts))
        if regime.get("overnight_hint"):
            hint = f"💡 {regime['overnight_hint']}"
            body.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#EBF5FB",
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "xs",
                "contents": [_text(hint, "xs", "#1B4F72", "regular", "none")],
            })
            plain.append(hint)

    body.append(_text("🔥 強勢個股 Top-5（攻擊型｜右欄為近60日漲跌）", "sm", "#1F2937", "bold", "lg"))
    plain += ["", "🔥 強勢個股 Top-5（攻擊型）"]

    if scan["top_stocks"]:
        for idx, item in enumerate(scan["top_stocks"], start=1):
            body.append(_candidate_card(idx, item, is_etf=False))
            plain.append(
                f"{idx}. {item['code']} {item['name']}｜收 {item['close']:,.2f}（60日 {item['ret60_pct']:+.1f}%）\n"
                f"　進場 {item['entry_low']:,.2f}~{item['entry_high']:,.2f}｜停損 {item['stop_loss']:,.2f}｜目標 {item['target_1']:,.2f}"
            )
    else:
        body.append(_text("目前沒有符合「站上季線且動能為正」的個股。", "xs", "#6B7280", "regular", "sm"))
        plain.append("目前沒有符合條件的個股。")

    body.append(_text("🛡️ 強勢 ETF Top-3（穩健低稅｜證交稅 0.1%）", "sm", "#1F2937", "bold", "lg"))
    plain += ["", "🛡️ 強勢 ETF Top-3（穩健低稅型）"]

    if scan["top_etfs"]:
        for idx, item in enumerate(scan["top_etfs"], start=1):
            body.append(_candidate_card(idx, item, is_etf=True))
            plain.append(
                f"{idx}. {item['code']} {item['name']}｜收 {item['close']:,.2f}（60日 {item['ret60_pct']:+.1f}%）\n"
                f"　進場 {item['entry_low']:,.2f}~{item['entry_high']:,.2f}｜停損 {item['stop_loss']:,.2f}｜目標 {item['target_1']:,.2f}"
            )
    else:
        body.append(_text("目前沒有符合條件的強勢 ETF。", "xs", "#6B7280", "regular", "sm"))
        plain.append("目前沒有符合條件的強勢 ETF。")

    body.append(_text("⚠️ 轉弱／破線警示（減碼或避開）", "sm", "#B03A2E", "bold", "lg"))
    plain += ["", "⚠️ 轉弱／破線警示"]

    if scan["weak_alerts"]:
        weak_rows = []
        for item in scan["weak_alerts"]:
            reason = "、".join(item["weak_reasons"])
            weak_rows.append({
                "type": "box",
                "layout": "vertical",
                "spacing": "none",
                "contents": [
                    {
                        "type": "box",
                        "layout": "horizontal",
                        "contents": [
                            _text(f"{item['code']} {item['name']}", "xs", "#7B241C", "bold", "none", "start", flex=7),
                            _text(f"收 {item['close']:,.2f}", "xs", "#374151", "bold", "none", "end", flex=4),
                        ],
                    },
                    _text(f"└ {reason}", "xxs", "#922B21", "regular", "xs"),
                ],
            })
            plain.append(f"・{item['code']} {item['name']}（收 {item['close']:,.2f}）：{reason}")
        body.append({
            "type": "box",
            "layout": "vertical",
            "backgroundColor": "#FDEDEC",
            "cornerRadius": "md",
            "paddingAll": "sm",
            "margin": "sm",
            "spacing": "sm",
            "contents": weak_rows,
        })
    else:
        body.append(_text("本週掃描標的未出現新增破線警示。", "xs", "#6B7280", "regular", "xs"))
        plain.append("本週掃描標的未出現新增破線警示。")

    stale_codes = scan.get("stale_codes") or []
    stale_note = (
        f"⏳ 資料延遲暫不評估：{'、'.join(stale_codes[:6])}{'…' if len(stale_codes) > 6 else ''}\n"
        if stale_codes else ""
    )
    footer_note = (
        f"掃描 {scan['loaded_stocks']} 檔台股＋{scan['loaded_etfs']} 檔 ETF｜更新 {scan['generated_at']}\n"
        f"{stale_note}"
        "※ 燈號：雙多積極、單多半倉試單、雙空觀望；停損以收盤價確認，達目標後改用「最高收盤 −3.2×ATR」移動停利。"
        "管理員測試版，非投資建議。"
    )
    body.append({"type": "separator", "margin": "lg", "color": "#E5E7EB"})
    body.append(_text(footer_note, "xxs", "#888888", "regular", "sm", "center"))
    plain += ["", footer_note]

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": header_color,
            "paddingAll": "lg",
            "contents": [
                _text("📈 台股波段選股週報（管理員版）", "lg", "#FFFFFF", "bold", "none"),
                _text(f"資料日期：{scan['as_of']}｜個股 Top-5 ＋ ETF Top-3", "xs", "#E5E7EB", "regular", "sm"),
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "md",
            "spacing": "xs",
            "contents": body,
        },
    }

    return {
        "bubble": bubble,
        "alt": f"📈 台股波段選股週報（{scan['as_of']}）｜{regime['label']}",
        "text": "\n".join(plain)[:4900],
    }
