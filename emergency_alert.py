"""Two-tier emergency market & stop-loss alert engine (admin-only, zero manual holdings).

Tier 1 - Yellow (Premarket shock, weekday 08:25 Asia/Taipei):
  Detects overnight US market shocks (SOX <= -4%, NASDAQ <= -3%, NVDA/TSM <= -6%,
  VIX surge >= +20% with VIX >= 25 or VIX >= 32) and major shock news headlines
  (e.g. Jensen Huang / NVIDIA / TSMC / tariffs / bans), verified with at most one
  Gemini call to suppress noise. Includes the backtest discipline warning NOT to
  panic-dump at the 09:00 open.

Tier 2 - Red (Pre-close hard stop, weekday 13:05 Asia/Taipei):
  Automatically monitors 0050.TW, 2330.TW, and current swing leaders (Top-5 stocks +
  Top-3 ETFs) without requiring manual portfolio entry. Triggers on systemic 0050
  bearish breakdown or sharp crash / 3.5*ATR structural stop breach.

Silent when all clear: scheduled runs send 0 LINE messages unless triggered, with a
same-day deduplication cooldown so the admin is never spammed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import requests

from news import _fetch_search_items
from shared_cache import get_cached, set_cached
from swing_scanner import run_swing_scan

logger = logging.getLogger(__name__)
TW_TZ = timezone(timedelta(hours=8))

PREMARKET_TICKERS = {
    "SOX": "^SOX",
    "NASDAQ": "^IXIC",
    "NVDA": "NVDA",
    "TSM": "TSM",
    "VIX": "^VIX",
}

SHOCK_NEWS_QUERIES = [
    '(黃仁勳 OR 輝達 OR NVDA OR 台積電) (暴跌 OR 重挫 OR 禁令 OR 制裁 OR 關稅 OR 利空 OR 崩盤) when:1d',
    '(美股 OR 費半 OR 半導體 禁令 OR 關稅) (暴跌 OR 崩盤 OR 熔斷 OR 重挫) when:1d',
]

US_SHOCK_NEWS_QUERIES = [
    '(site:reuters.com OR site:cnbc.com OR site:bloomberg.com) (Nvidia OR NVDA OR TSMC OR TSM OR semiconductor) (plunge OR crash OR ban OR tariff OR sanction OR selloff) when:1d',
    '(site:reuters.com OR site:cnbc.com OR site:finance.yahoo.com) ("S&P 500" OR Nasdaq OR Fed OR tariff) (plunge OR crash OR "sell-off" OR halt OR emergency) when:1d',
]

_ALERT_LOCK = threading.Lock()
_SENT_ALERTS: dict[str, float] = {}
_YAHOO_CHART_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
_YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0"}


def _today_tw() -> str:
    return datetime.now(TW_TZ).strftime("%Y-%m-%d")


def _claim_daily_alert(mode: str, fingerprint: str) -> bool:
    """Return True only the first time a given alert fingerprint fires today."""
    key = f"{_today_tw()}|{mode}|{fingerprint}"
    with _ALERT_LOCK:
        today_prefix = _today_tw() + "|"
        for existing in list(_SENT_ALERTS):
            if not existing.startswith(today_prefix):
                _SENT_ALERTS.pop(existing, None)
        if key in _SENT_ALERTS:
            return False
        _SENT_ALERTS[key] = datetime.now(TW_TZ).timestamp()
        return True


def _fetch_single_yahoo_quote(label: str, symbol: str) -> tuple[str, dict[str, Any] | None]:
    """Fetch latest 2 daily closes via Yahoo v8 chart API (fast & crumb-free)."""
    encoded = quote(symbol, safe="")
    last_exc: Exception | None = None
    for host in _YAHOO_CHART_HOSTS:
        try:
            resp = requests.get(
                f"https://{host}/v8/finance/chart/{encoded}",
                params={"range": "10d", "interval": "1d"},
                headers=_YAHOO_HEADERS,
                timeout=5,
            )
            resp.raise_for_status()
            results = (resp.json().get("chart") or {}).get("result") or []
            if not results:
                continue
            item = results[0]
            timestamps = item.get("timestamp") or []
            raw_closes = ((item.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            valid = [
                (ts, float(c))
                for ts, c in zip(timestamps, raw_closes)
                if c is not None
            ]
            if len(valid) < 2:
                continue
            prev_c = valid[-2][1]
            last_ts, last_c = valid[-1]
            pct = (last_c / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
            as_of = datetime.fromtimestamp(last_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            return label, {
                "symbol": symbol,
                "close": round(last_c, 2),
                "change_pct": round(pct, 2),
                "as_of": as_of,
            }
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        logger.warning("盤前美股指標 %s 查詢失敗：%s", symbol, type(last_exc).__name__)
    return label, None


def _fetch_premarket_quotes() -> dict[str, dict[str, Any]]:
    """Fetch latest 2-bar closes for US shock benchmarks in parallel (cached 10m)."""
    cache_key = ("emergency_premarket_quotes",)
    found, cached = get_cached(cache_key, 600)
    if found:
        return cached

    quotes: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(PREMARKET_TICKERS)) as pool:
        futures = [
            pool.submit(_fetch_single_yahoo_quote, label, sym)
            for label, sym in PREMARKET_TICKERS.items()
        ]
        for fut in futures:
            try:
                label, data = fut.result(timeout=12)
                if data:
                    quotes[label] = data
            except Exception as exc:
                logger.warning("盤前美股指標平行任務失敗：%s", type(exc).__name__)

    set_cached(cache_key, quotes, ttl=600 if quotes else 60)
    return quotes


def _classify_shock_news_with_gemini(headlines: list[dict[str, Any]]) -> dict[str, Any]:
    """Use at most one Gemini call to verify whether matched headlines are a real major shock."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or not headlines:
        return {"is_major_shock": False, "summary": "", "affected_sectors": ""}

    model = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
    titles_text = "\n".join(
        f"- [{h.get('source', '新聞')}] {h['title']} ({h.get('published', '')})"
        for h in headlines[:8]
    )
    prompt = (
        "你是台股與美股風控助理。以下近 24 小時財經新聞標題可能為繁體中文（台灣媒體）或英文（美國主流媒體 Reuters/CNBC/Bloomberg/Yahoo Finance）。"
        "請判斷是否構成「重大突發利空黑天鵝」"
        "（例如黃仁勳／輝達／台積電重大利空、美國半導體禁令、重大關稅衝擊、Fed 緊急鷹派衝擊、美股熔斷暴跌）。"
        "一般日常漲跌、評論文章或單純嘴砲新聞不算重大衝擊。"
        "請只回傳 JSON object，欄位為："
        "is_major_shock（布林值）、summary（繁體中文 60 字內事件摘要）、affected_sectors（繁體中文受影響族群）。\n"
        f"新聞如下：\n{titles_text}"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        resp = requests.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "maxOutputTokens": 250,
                    "responseMimeType": "application/json",
                },
            },
            timeout=10,
        )
        resp.raise_for_status()
        candidates = resp.json().get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        raw = "".join(p.get("text", "") for p in parts).strip()
        parsed = json.loads(raw) if raw else {}
        raw_sectors = parsed.get("affected_sectors")
        if isinstance(raw_sectors, list):
            sectors_text = "、".join(str(x).strip() for x in raw_sectors if str(x).strip())
        else:
            sectors_text = str(raw_sectors or "").strip()
        return {
            "is_major_shock": bool(parsed.get("is_major_shock") is True),
            "summary": str(parsed.get("summary") or "").strip(),
            "affected_sectors": sectors_text,
        }
    except Exception as exc:
        logger.warning("緊急新聞 Gemini 判斷失敗：%s", type(exc).__name__)
        return {"is_major_shock": False, "summary": "", "affected_sectors": ""}


def _check_premarket_emergency() -> dict[str, Any]:
    quotes = _fetch_premarket_quotes()
    triggers = []

    sox = quotes.get("SOX")
    if sox and sox["change_pct"] <= -4.0:
        triggers.append(f"費半指數（SOX）重挫 {sox['change_pct']:+.2f}%")

    nasdaq = quotes.get("NASDAQ")
    if nasdaq and nasdaq["change_pct"] <= -3.0:
        triggers.append(f"那斯達克（NASDAQ）重挫 {nasdaq['change_pct']:+.2f}%")

    nvda = quotes.get("NVDA")
    if nvda and nvda["change_pct"] <= -6.0:
        triggers.append(f"輝達（NVDA）暴跌 {nvda['change_pct']:+.2f}%")

    tsm = quotes.get("TSM")
    if tsm and tsm["change_pct"] <= -6.0:
        triggers.append(f"台積電 ADR（TSM）暴跌 {tsm['change_pct']:+.2f}%")

    vix = quotes.get("VIX")
    if vix and (vix["close"] >= 32.0 or (vix["close"] >= 25.0 and vix["change_pct"] >= 20.0)):
        triggers.append(f"恐慌指數 VIX 飆升至 {vix['close']:.2f}（{vix['change_pct']:+.1f}%）")

    # Fetch TW + US English shock headlines (recent 24h) in parallel and interleave for Gemini
    query_specs = [
        (q, "緊急新聞雷達", "zh-TW") for q in SHOCK_NEWS_QUERIES
    ] + [
        (q, "美股即時新聞", "en-US") for q in US_SHOCK_NEWS_QUERIES
    ]
    tw_items: list[dict[str, Any]] = []
    us_items: list[dict[str, Any]] = []
    seen: set[str] = set()
    with ThreadPoolExecutor(max_workers=len(query_specs)) as pool:
        futures = [
            (lang, pool.submit(_fetch_search_items, query, label, 3, lang=lang))
            for query, label, lang in query_specs
        ]
        for lang, fut in futures:
            try:
                for item in fut.result(timeout=8):
                    dedupe_key = str(item.get("title") or "").casefold().strip()
                    if not dedupe_key or dedupe_key in seen:
                        continue
                    seen.add(dedupe_key)
                    if lang == "en-US":
                        us_items.append(item)
                    else:
                        tw_items.append(item)
            except Exception as exc:
                logger.warning("緊急新聞 RSS 查詢失敗 (%s)：%s", lang, type(exc).__name__)

    headlines: list[dict[str, Any]] = []
    for idx in range(max(len(tw_items), len(us_items))):
        if idx < len(tw_items):
            headlines.append(tw_items[idx])
        if idx < len(us_items):
            headlines.append(us_items[idx])

    news_verdict = {"is_major_shock": False, "summary": "", "affected_sectors": ""}
    if headlines:
        news_verdict = _classify_shock_news_with_gemini(headlines)
        if news_verdict["is_major_shock"]:
            summary = news_verdict["summary"] or headlines[0]["title"][:60]
            triggers.append(f"突發重大利空新聞：{summary}")

    return {
        "triggered": bool(triggers),
        "triggers": triggers,
        "quotes": quotes,
        "headlines": headlines[:4],
        "news_verdict": news_verdict,
    }


def _check_close_stop_emergency(require_today: bool = False) -> dict[str, Any]:
    try:
        scan = run_swing_scan(force_refresh=True)
    except Exception as exc:
        logger.warning("尾盤緊急停損掃描失敗：%s", type(exc).__name__)
        return {"triggered": False, "triggers": [], "error": type(exc).__name__}

    if require_today and scan.get("as_of") != _today_tw():
        # Holiday, or no fresh bar yet: never re-alert on yesterday's move.
        return {
            "triggered": False,
            "triggers": [],
            "as_of": scan.get("as_of"),
            "benchmark": scan.get("benchmark"),
            "skipped": "no_fresh_data",
        }

    triggers = []
    bench = scan["benchmark"]
    if bench.get("stale"):
        # Never alert on a stale 0050 bar (e.g. Yahoo missing today's ETF data).
        pass
    elif bench["day_ret_pct"] <= -3.0:
        triggers.append(f"0050 單日重挫 {bench['day_ret_pct']:+.2f}%（收 {bench['close']:.2f}）")
    elif bench["days_below_ma60"] == 2:
        triggers.append(f"0050 連續第 2 日跌破季線 MA60（收 {bench['close']:.2f} < {bench['ma60']:.2f}），大盤轉空警戒")

    # Monitor core anchor 2330 + active swing leaders without manual holdings
    monitored: dict[str, dict[str, Any]] = {}
    anchor = (scan.get("all_analyzed") or {}).get("2330.TW")
    if anchor:
        monitored["2330.TW"] = anchor
    for item in (scan.get("top_stocks") or []) + (scan.get("top_etfs") or []):
        monitored[item["ticker"]] = item

    for item in monitored.values():
        if item.get("stale"):
            continue
        crash_limit = -3.5 if item["is_etf"] else -6.0
        if item["day_ret_pct"] <= crash_limit and item["close"] < item["ma20"]:
            triggers.append(
                f"{item['code']} {item['name']} 單日重挫 {item['day_ret_pct']:+.1f}% 破月線（現 {item['close']:,.2f}）"
            )
        elif item["close"] < item["hard_breach_line"] and item["close"] < item["ma20"]:
            triggers.append(
                f"{item['code']} {item['name']} 跌破 3.5×ATR 硬停損防守（現 {item['close']:,.2f} < {item['hard_breach_line']:,.2f}）"
            )

    return {
        "triggered": bool(triggers),
        "triggers": triggers,
        "as_of": scan.get("as_of"),
        "benchmark": bench,
    }


def _txt(
    text: str,
    size: str = "sm",
    color: str = "#333333",
    weight: str = "regular",
    margin: str = "xs",
    align: str = "start",
) -> dict:
    return {
        "type": "text",
        "text": str(text),
        "size": size,
        "color": color,
        "weight": weight,
        "wrap": True,
        "margin": margin,
        "align": align,
    }


def _quote_tile(label: str, value: str, color: str) -> dict:
    return {
        "type": "box",
        "layout": "vertical",
        "flex": 1,
        "backgroundColor": "#F8FAFC",
        "cornerRadius": "md",
        "paddingAll": "sm",
        "contents": [
            _txt(label, "xxs", "#6B7280", "bold", "none", "center"),
            _txt(value, "xs", color, "bold", "xs", "center"),
        ],
    }


def format_emergency_card(
    level: str,
    mode: str,
    premarket: dict[str, Any] | None,
    close_stop: dict[str, Any] | None,
) -> dict[str, Any]:
    now_str = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M")
    mode_labels = {"premarket": "盤前突發預警", "close_stop": "尾盤硬停損檢查", "all": "完整雙層巡檢"}
    mode_zh = mode_labels.get(mode, mode)
    if level == "red":
        title = "🔴 緊急停損紅燈警報"
        color = "#B03A2E"
    elif level == "yellow":
        title = "🟡 盤前突發事件黃燈"
        color = "#D68910"
    else:
        title = "✅ 緊急風險巡檢正常"
        color = "#1E8449"

    body = []
    plain = [title, f"檢查項目：{mode_zh}｜{now_str}"]

    if premarket is not None:
        body.append(_txt("🌎 盤前美股與突發新聞警戒", "sm", "#1F2937", "bold", "sm"))
        plain.append("\n【盤前美股與突發新聞警戒】")
        q = premarket.get("quotes") or {}
        if q:
            tiles = []
            plain_parts = []
            for k in ("SOX", "NASDAQ", "NVDA", "TSM", "VIX"):
                if k not in q:
                    continue
                v = q[k]
                pct = v["change_pct"]
                if k == "VIX":
                    val_str = f"{v['close']:.1f}"
                    c = "#C0392B" if v["close"] >= 25 else "#374151"
                    plain_parts.append(f"VIX {v['close']:.1f}({pct:+.1f}%)")
                else:
                    val_str = f"{pct:+.2f}%"
                    c = "#C0392B" if pct > 0 else "#1E8449" if pct < 0 else "#6B7280"
                    plain_parts.append(f"{k} {pct:+.2f}%")
                tiles.append(_quote_tile(k, val_str, c))
            for row_start in range(0, len(tiles), 3):
                body.append({
                    "type": "box",
                    "layout": "horizontal",
                    "spacing": "xs",
                    "margin": "sm",
                    "contents": tiles[row_start:row_start + 3],
                })
            plain.append("｜".join(plain_parts))

        if premarket.get("triggers"):
            alert_lines = [_txt(f"• {t}", "xs", "#922B21", "bold", "xs") for t in premarket["triggers"]]
            for t in premarket["triggers"]:
                plain.append(f"・{t}")
            if (premarket.get("news_verdict") or {}).get("affected_sectors"):
                sec = f"受影響族群：{premarket['news_verdict']['affected_sectors']}"
                alert_lines.append(_txt(sec, "xs", "#7E5109", "regular", "xs"))
                plain.append(sec)
            body.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#FEF9E7",
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "sm",
                "spacing": "xs",
                "contents": alert_lines,
            })
            discipline = (
                "📌 風控紀律：回測顯示美股暴跌隔天 9:00 開盤恐慌市價殺出易砍在阿呆谷。"
                "建議先撤追買單，等盤中／尾盤確認防守價再減碼。"
            )
            body.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#EBF5FB",
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "sm",
                "contents": [_txt(discipline, "xs", "#1B4F72", "regular", "none")],
            })
            plain.append(discipline)
        else:
            body.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#EAFAF1",
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "sm",
                "contents": [_txt("✓ 無美股暴跌或重大突發利空新聞。", "xs", "#1E8449", "bold", "none")],
            })
            plain.append("・無美股暴跌或重大突發利空新聞。")

    if close_stop is not None:
        body.append(_txt("🛡️ 台股重點標的硬停損檢查", "sm", "#1F2937", "bold", "lg"))
        plain.append("\n【台股重點標的硬停損檢查】")
        if close_stop.get("triggers"):
            stop_lines = [_txt(f"• {t}", "xs", "#922B21", "bold", "xs") for t in close_stop["triggers"]]
            for t in close_stop["triggers"]:
                plain.append(f"・{t}")
            action_note = "📌 行動建議：收盤確認破線時執行減碼或停損，避免小虧變深套。"
            stop_lines.append(_txt(action_note, "xs", "#374151", "regular", "sm"))
            plain.append(action_note)
            body.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#FDEDEC",
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "sm",
                "spacing": "xs",
                "contents": stop_lines,
            })
        elif close_stop.get("error"):
            err = f"・台股資料暫時無法取得（{close_stop['error']}）。"
            body.append(_txt(err, "xs", "#B9770E", "regular", "xs"))
            plain.append(err)
        else:
            bench = close_stop.get("benchmark") or {}
            b_line = (
                f"✓ 0050（收 {bench.get('close', '-')}｜季線 {bench.get('ma60', '-')}）與重點標的未觸發硬停損。"
            )
            body.append({
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#EAFAF1",
                "cornerRadius": "md",
                "paddingAll": "sm",
                "margin": "sm",
                "contents": [_txt(b_line, "xs", "#1E8449", "bold", "none")],
            })
            plain.append(b_line)

    body.append({"type": "separator", "margin": "lg", "color": "#E5E7EB"})
    body.append(_txt("※ 管理員緊急風控測試版；僅供決策輔助，非投資建議。", "xxs", "#888888", "regular", "sm", "center"))

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": color,
            "paddingAll": "lg",
            "contents": [
                _txt(title, "lg", "#FFFFFF", "bold", "none"),
                _txt(f"{mode_zh}｜{now_str}", "xs", "#F3F4F6", "regular", "sm"),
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
        "alt": f"{title}（{now_str}）",
        "text": "\n".join(plain)[:4900],
    }


def check_emergency(
    mode: str = "all",
    force_report: bool = False,
    respect_cooldown: bool = True,
) -> dict[str, Any]:
    """Run emergency checks and decide whether to push an alert to ADMIN_USER_ID."""
    mode = (mode or "all").strip().lower()
    if mode not in ("premarket", "close_stop", "all"):
        mode = "all"

    premarket = _check_premarket_emergency() if mode in ("premarket", "all") else None
    close_stop = (
        _check_close_stop_emergency(require_today=(mode == "close_stop" and not force_report))
        if mode in ("close_stop", "all") else None
    )

    red_triggered = bool(close_stop and close_stop.get("triggered"))
    yellow_triggered = bool(premarket and premarket.get("triggered"))
    triggered = red_triggered or yellow_triggered
    level = "red" if red_triggered else ("yellow" if yellow_triggered else "ok")

    all_triggers = (
        (premarket.get("triggers") if premarket else [])
        + (close_stop.get("triggers") if close_stop else [])
    )
    fingerprint = hashlib.sha256("|".join(sorted(all_triggers)).encode("utf-8")).hexdigest()[:16]

    should_send = False
    if force_report:
        should_send = True
    elif triggered:
        should_send = _claim_daily_alert(mode, fingerprint) if respect_cooldown else True

    card = format_emergency_card(level, mode, premarket, close_stop)
    return {
        "triggered": triggered,
        "should_send": should_send,
        "level": level,
        "mode": mode,
        "triggers": all_triggers,
        "card": card,
    }
