"""Taiwan Stock + ETF medium-swing RS scanner (admin preview).

Strategy parameters verified across a 10-year (2016-2026) 53-stock + 13-ETF backtest:
- Market regime filter: 0050.TW Close > MA60.
- Composite relative strength: (0.5 * RET60 + 0.5 * RET120) / max(VOL20, floor).
- Stocks Top-5 (attack) and ETFs Top-3 (low-tax defensive) are ranked separately so
  lower-volatility ETFs do not crowd out high-momentum equity leaders.
- Defense levels: initial EOD stop 2.8*ATR, trailing stop 3.2*ATR from 20-day high,
  and MA60 lifeline.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd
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
            timeout=15,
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
        weak_reasons.append("跌破 3.2×ATR 移動停利")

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
        "trail_stop": trail_stop,
        "hard_breach_line": hard_breach_line,
        "days_below_ma60": days_below_ma60,
        "weak_reasons": weak_reasons,
    }


def run_swing_scan(force_refresh: bool = False) -> dict[str, Any]:
    """Run Taiwan 53-stock + 13-ETF composite-RS scan; cached 30 minutes."""
    cache_key = ("tw_swing_scan_result",)
    if not force_refresh:
        found, cached = get_cached(cache_key, _SCAN_CACHE_TTL)
        if found:
            return cached

    all_tickers = list(dict.fromkeys(list(TW_STOCK_NAMES.keys()) + list(TW_ETF_NAMES.keys())))
    batch = _download_universe(all_tickers)
    if batch is None or batch.empty:
        raise RuntimeError("無法取得台股波段掃描行情資料（Yahoo Finance 暫時無回應），請稍後再試。")

    stock_items, etf_items = [], []
    all_analyzed: dict[str, dict[str, Any]] = {}

    for ticker, name in TW_STOCK_NAMES.items():
        item = _analyze_frame(ticker, name, _extract_ticker_frame(batch, ticker), is_etf=False)
        if item:
            stock_items.append(item)
            all_analyzed[ticker] = item

    for ticker, name in TW_ETF_NAMES.items():
        item = _analyze_frame(ticker, name, _extract_ticker_frame(batch, ticker), is_etf=True)
        if item:
            etf_items.append(item)
            all_analyzed[ticker] = item

    bench = all_analyzed.get(_BENCHMARK_SYMBOL)
    if not bench:
        raise RuntimeError("無法取得 0050 基準資料，暫停產出波段選股報告。")

    market_bull = bool(bench["close"] > bench["ma60"])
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
        "as_of": bench["as_of"],
        "generated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M"),
        "loaded_stocks": len(stock_items),
        "loaded_etfs": len(etf_items),
        "market_bull": market_bull,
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
    if is_etf:
        cols = [
            _mini_col("進場區間", entry_str, "#1F618D"),
            _mini_col("移動防守", f"{item['trail_stop']:,.2f}", "#C0392B"),
            _mini_col("季線 MA60", f"{item['ma60']:,.2f}", "#374151"),
        ]
    else:
        cols = [
            _mini_col("進場區間", entry_str, "#1F618D"),
            _mini_col("收盤止損", f"{item['stop_loss']:,.2f}", "#C0392B"),
            _mini_col("移動停利", f"{item['trail_stop']:,.2f}", "#1E8449"),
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


def format_swing_report(scan: dict[str, Any]) -> dict[str, Any]:
    """Format scan results into a clean, mobile-friendly LINE Flex Message card."""
    bench = scan["benchmark"]
    market_bull = bool(scan["market_bull"])
    header_color = "#B03A2E" if market_bull else "#2C3E50"
    regime_bg = "#EAFAF1" if market_bull else "#FDEDEC"
    regime_color = "#1E8449" if market_bull else "#B03A2E"
    regime_badge = (
        f"🟢 大盤多頭可操作｜0050 收 {bench['close']:.2f}（季線 {bench['ma60']:.2f}）"
        if market_bull else
        f"🔴 大盤修正觀望｜0050 收 {bench['close']:.2f}（低於季線 {bench['ma60']:.2f} 第 {bench['days_below_ma60']} 日）"
    )
    regime_advice = (
        "站穩季線：可依各股進場區間分批操作，以收盤防守價控管風險。"
        if market_bull else
        "依 10 年回測紀律：大盤低於季線建議空手／控管部位，下方強勢股先列觀察。"
    )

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
        _text("🔥 強勢個股 Top-5（攻擊型｜右欄為60日漲跌）", "sm", "#1F2937", "bold", "lg"),
    ]
    plain = [
        f"📈 川投顧｜台股波段選股週報（{scan['as_of']}）",
        regime_badge,
        regime_advice,
        "",
        "🔥 強勢個股 Top-5（攻擊型）",
    ]

    if scan["top_stocks"]:
        for idx, item in enumerate(scan["top_stocks"], start=1):
            body.append(_candidate_card(idx, item, is_etf=False))
            plain.append(
                f"{idx}. {item['code']} {item['name']}｜收 {item['close']:,.2f}（60日 {item['ret60_pct']:+.1f}%）\n"
                f"　進場 {item['entry_low']:,.2f}~{item['entry_high']:,.2f}｜止損 {item['stop_loss']:,.2f}｜移停 {item['trail_stop']:,.2f}"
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
                f"　進場 {item['entry_low']:,.2f}~{item['entry_high']:,.2f}｜防守 {item['trail_stop']:,.2f}｜季線 {item['ma60']:,.2f}"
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
                "layout": "horizontal",
                "spacing": "sm",
                "contents": [
                    _text(f"{item['code']} {item['name']}", "xs", "#7B241C", "bold", "none", "start", flex=4),
                    _text(f"{item['close']:,.2f}", "xs", "#374151", "bold", "none", "end", flex=2),
                    _text(reason, "xxs", "#922B21", "regular", "none", "end", flex=5),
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

    footer_note = (
        f"掃描 {scan['loaded_stocks']} 檔台股＋{scan['loaded_etfs']} 檔 ETF｜更新 {scan['generated_at']}\n"
        "※ 管理員測試版；以收盤價確認停損，非投資建議。"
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
        "alt": f"📈 台股波段選股週報（{scan['as_of']}）｜{'大盤多頭' if market_bull else '大盤觀望'}",
        "text": "\n".join(plain)[:4900],
    }
