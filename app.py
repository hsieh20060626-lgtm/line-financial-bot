import os
import re
import time
import hmac
import logging
import hashlib
import threading
import json
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date, timedelta

import requests
import yfinance as yf
import pandas as pd

from shared_cache import get_cached, set_cached, yahoo_failure_ttl
from flask import Flask, request, abort

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    MulticastRequest,
    PushMessageRequest,
    TextMessage,
    FlexMessage,
    FlexContainer,
    QuickReply,
    QuickReplyItem,
    MessageAction,
    PostbackAction,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent, PostbackEvent

from news import fetch_news, news_card, query_news, news_recipients
from usage import describe_command
from chips import fetch_top_institutional, fetch_market_summary
from market_analysis import run_market_analysis, format_market_analysis
from google_sheet_registry import register_customer


# ==================================================
# 1. 基本設定
# ==================================================

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def require_env(name):
    """金鑰只從環境變數讀取，沒設定就直接報錯，避免誤用或外洩。"""
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"缺少環境變數：{name}")
    return value


from dotenv import load_dotenv

load_dotenv()

LINE_CHANNEL_ACCESS_TOKEN = require_env("LINE_CHANNEL_ACCESS_TOKEN")
LINE_CHANNEL_SECRET = require_env("LINE_CHANNEL_SECRET")
FINMIND_TOKEN = os.getenv("FINMIND_TOKEN", "")
# 新聞推播：CRON_SECRET 是排程呼叫 /push_news 時的密碼（收件名單由 Google 試算表讀取）
CRON_SECRET = os.getenv("CRON_SECRET", "")
# 管理員 LINE User ID：只允許此帳號透過 LINE 指令發送公告
ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()

# 客戶回饋輸入狀態（僅暫存等待中的輸入；正式回饋會持久化到 Google 試算表）。
_feedback_pending = {}
_feedback_pending_lock = threading.Lock()
_FEEDBACK_PENDING_TTL = 10 * 60


configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

DISCLAIMER = "※ 資料僅供參考，非投資建議。"
SLOW_TEXT = "資料來源回應比較慢，川投顧還在背景幫你查。請過 30 秒再傳一次同樣的指令，通常就會秒回！"

# 台灣習慣：紅色＝上漲／買超，綠色＝下跌／賣超
COLOR_UP = "#C0392B"
COLOR_DOWN = "#1E8449"
COLOR_FLAT = "#7F8C8D"
COLOR_INFO = "#2C3E50"


# ==================================================
# 2. 共用工具函式
# ==================================================

# ---- 簡易快取：減少 yfinance 被限流、加快回覆速度 ----
def cache_get(key, ttl):
    found, value = get_cached(key, ttl)
    return value if found else None


def cache_set(key, value, ttl=None):
    set_cached(key, value, ttl)


def fetch_history(symbol, ttl=300, **kwargs):
    """取得歷史價格；成功資料共用快取，短暫失敗也短暫快取以避免連續撞 API。"""
    key = ("yahoo_history", symbol, tuple(sorted({"auto_adjust": False, **kwargs}.items())))
    found, cached = get_cached(key, ttl)
    if found:
        return cached

    try:
        hist = yf.Ticker(symbol).history(auto_adjust=False, timeout=10, **kwargs)
    except Exception as exc:
        cooldown = yahoo_failure_ttl(exc, transient_ttl=60)
        logger.warning("Yahoo 歷史行情查詢失敗 (%s, cooldown=%ss)：%s", symbol, int(cooldown), type(exc).__name__)
        hist = pd.DataFrame()
        cache_set(key, hist, ttl=cooldown)
        return hist

    if hist.empty or "Close" not in hist.columns:
        cache_set(key, pd.DataFrame(), ttl=60)
        return hist.iloc[0:0]
    hist = hist.dropna(subset=["Close"])
    if not hist.empty:
        cache_set(key, hist)
    return hist


def fetch_asset_history(symbol, **kwargs):
    """同 fetch_history；日圓若直接查不到，改用 USD/TWD ÷ USD/JPY 推算。"""
    hist = fetch_history(symbol, **kwargs)
    if hist.empty and symbol == "JPYTWD=X":
        usd_twd = fetch_history("USDTWD=X", **kwargs)
        usd_jpy = fetch_history("JPY=X", **kwargs)
        if not usd_twd.empty and not usd_jpy.empty:
            cross = (usd_twd["Close"] / usd_jpy["Close"]).dropna()
            if not cross.empty:
                hist = cross.to_frame("Close")
    return hist


def get_info(symbol):
    """取得公司資訊；與 AI 基本面共用快取，失敗結果依錯誤類型退避快取避免連續請求。"""
    key = ("info", symbol)
    found, info = get_cached(key, 3600)
    if found:
        return info
    cooldown = 60
    try:
        info = yf.Ticker(symbol).info or {}
    except Exception as exc:
        cooldown = yahoo_failure_ttl(exc, transient_ttl=60)
        logger.warning("Yahoo 公司資訊查詢失敗 (%s, cooldown=%ss)：%s", symbol, int(cooldown), type(exc).__name__)
        info = {}
    cache_set(key, info, ttl=3600 if info else cooldown)
    return info


def get_quarterly(symbol):
    """取得季度損益表；與 AI 基本面共用快取。"""
    key = ("quarterly", symbol)
    found, data = get_cached(key, 6 * 3600)
    if found:
        return data
    cooldown = 120
    try:
        data = yf.Ticker(symbol).quarterly_income_stmt
    except Exception as exc:
        cooldown = yahoo_failure_ttl(exc, transient_ttl=120)
        logger.warning("取得季度財報失敗 (%s, cooldown=%ss)：%s", symbol, int(cooldown), type(exc).__name__)
        data = None
    cache_set(key, data, ttl=6 * 3600 if data is not None and not data.empty else cooldown)
    return data


# ---- 台股代碼（含 ETF，例如 2330、0050、00981A）----
TW_CODE_RE = re.compile(r"\d{4,6}[A-Z]?")


def is_tw_code(symbol):
    return bool(TW_CODE_RE.fullmatch(symbol.strip().upper()))


# 常見台股名稱先用固定對照，其他公司再交由 Yahoo Finance 搜尋。
# 代碼為台灣上市櫃市場常用代碼；搜尋服務仍負責處理其他公司名稱。
_TW_STOCK_NAME_ALIASES = {
    "台積電": "2330", "台灣積體電路": "2330",
    "聯發科": "2454", "聯發科技": "2454",
    "南亞科": "2408", "鴻海": "2317", "台達電": "2308",
    "國巨": "2327", "日月光投控": "3711", "緯創": "3231",
    "廣達": "2382", "華碩": "2357", "長榮": "2603",
    "陽明": "2609", "中鋼": "2002", "南亞": "1303",
    "台塑": "1301", "台泥": "1101", "中華電": "2412",
}


def resolve_tw_stock_code(name):
    """將台股中文名稱解析成代碼；只接受 .TW/.TWO 股票或 ETF，避免誤配海外標的。"""
    query = str(name or "").strip()
    if not query or is_tw_code(query):
        return query.upper() if is_tw_code(query) else None

    known_code = _TW_STOCK_NAME_ALIASES.get(query)
    if known_code:
        return known_code

    cache_key = ("tw_name_search", query.casefold())
    found, cached = get_cached(cache_key, 600)
    if found:
        return cached

    cooldown = 120
    try:
        search = yf.Search(query, max_results=10, news_count=0, timeout=8)
        quotes = getattr(search, "quotes", []) or []
        matches = []
        for item in quotes:
            symbol = str(item.get("symbol", "")).upper()
            if not re.fullmatch(r"\d{4,6}[A-Z]?\.TWO?", symbol):
                continue
            quote_type = str(item.get("quoteType", "")).upper()
            if quote_type and quote_type not in ("EQUITY", "ETF"):
                continue

            names = [
                str(item.get("shortname", "")),
                str(item.get("longname", "")),
                str(item.get("displayName", "")),
            ]
            normalized = [re.sub(r"[\s股份有限公司、（）()]+", "", value).casefold()
                          for value in names if value]
            needle = re.sub(r"[\s股份有限公司、（）()]+", "", query).casefold()
            if not needle:
                continue

            if needle in normalized:
                score = 3
            elif any(needle in value for value in normalized):
                score = 2
            elif any(value in needle for value in normalized if len(value) >= 2):
                score = 1
            else:
                continue
            matches.append((score, symbol))

        if matches:
            best_score = max(score for score, _ in matches)
            best_symbols = sorted({symbol for score, symbol in matches if score == best_score})
            resolved = best_symbols[0] if len(best_symbols) == 1 else None
        else:
            resolved = None
    except Exception as exc:
        cooldown = yahoo_failure_ttl(exc, transient_ttl=120)
        logger.warning("台股名稱搜尋失敗 (%s, cooldown=%ss)：%s", query, int(cooldown), type(exc).__name__)
        resolved = None

    # 成功快取 10 分鐘，失敗依錯誤類型短暫快取，避免永久鎖住查不到的名稱。
    cache_set(cache_key, resolved, ttl=600 if resolved else cooldown)
    return resolved


def normalize_ticker(symbol):
    """
    台股（含 ETF）代碼自動補上 Yahoo Finance 後綴，使用者不用自己加 .TW。
    上市用 .TW、上櫃用 .TWO：先試 .TW，沒資料再試 .TWO。
    """
    symbol = symbol.strip().upper()
    if not is_tw_code(symbol):
        return symbol

    cache_key = ("resolved_symbol", symbol)
    found, cached = get_cached(cache_key, 3600)
    if found and isinstance(cached, tuple) and cached:
        return cached[0]

    for suffix in (".TW", ".TWO"):
        candidate = symbol + suffix
        try:
            if not fetch_history(candidate, period="5d").empty:
                cache_set(cache_key, (candidate, "TW"), ttl=3600)
                return candidate
        except Exception:
            continue

    cache_set(cache_key, (symbol + ".TW", "TW"), ttl=60)
    return symbol + ".TW"  # 都查不到時沿用原本行為，由後續流程回報查無資料


def to_number(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def get_latest_row(data):
    """從 FinMind 回傳的陣列中取出日期最新的一筆資料。"""
    if not data:
        return None
    valid_rows = [row for row in data if isinstance(row, dict) and row.get("date")]
    if not valid_rows:
        return None
    return max(valid_rows, key=lambda row: str(row["date"]))


def get_finmind_data(dataset, stock_id=None, start_date=None):
    params = {"dataset": dataset}
    if FINMIND_TOKEN:
        params["token"] = FINMIND_TOKEN
    if stock_id:
        params["data_id"] = stock_id
    if start_date:
        params["start_date"] = start_date

    key = ("finmind", tuple(sorted(params.items())))
    hit = cache_get(key, 300)
    if hit is not None:
        return hit

    try:
        response = requests.get(
            "https://api.finmindtrade.com/api/v4/data",
            params=params,
            timeout=10,
        )
        response.raise_for_status()
        result = response.json()
        data = result.get("data", [])
        if data:
            cache_set(key, data)
        return data
    except Exception as exc:
        logger.warning("FinMind 查詢失敗 (%s)：%s", dataset, exc)
        return []


def get_tw_stock_name(code):
    """用 FinMind 查台股／ETF 的中文名稱（快取 24 小時），查不到回傳 None。"""
    code = code.strip().upper()
    key = ("twname", code)
    hit = cache_get(key, 86400)
    if hit:
        return hit
    for row in get_finmind_data("TaiwanStockInfo", stock_id=code):
        name = row.get("stock_name") if isinstance(row, dict) else None
        if name:
            cache_set(key, name)
            return name
    return None


def stock_meta(upper_code, symbol):
    """回傳 (名稱, 幣別)。"""
    if is_tw_code(upper_code):
        name = get_tw_stock_name(upper_code)
        if not name:
            info = get_info(symbol)
            name = info.get("shortName") or info.get("longName") or upper_code
        return name, "TWD"
    info = get_info(symbol)
    name = info.get("shortName") or info.get("longName") or upper_code
    return name, info.get("currency", "")


def stock_display(upper_code, symbol=None):
    """標題用的「名稱（代碼）」。"""
    symbol = symbol or normalize_ticker(upper_code)
    name, _ = stock_meta(upper_code, symbol)
    return f"{name}（{upper_code}）" if name != upper_code else upper_code


# ==================================================
# 3. LINE 訊息與快速選單
# ==================================================

def build_quick(items):
    """items：[(按鈕文字, 送出的指令), ...]"""
    return [
        QuickReplyItem(action=MessageAction(label=label[:20], text=command))
        for label, command in items
    ]


def quick_reply_items():
    """聊天室底部預設快速選單。"""
    return build_quick([
        ("完整選單", "選單"),
        ("即時股價", "2330"),
        ("法人籌碼", "籌碼 2330"),
        ("本益比/EPS", "本益比 2330"),
        ("歷史股價", "歷史 2330"),
        ("財經新聞", "新聞"),
        ("全球指數", "全球指數"),
        ("其他資訊", "other_info"),
    ])


def period_quick(alias, include_today=False):
    """查詢股價／匯率後的時間單位選單。"""
    items = []
    if include_today:
        items.append(("今日漲跌", alias))
    items += [
        ("一週", f"{alias} 一週"),
        ("一個月", f"{alias} 一個月"),
        ("三個月", f"{alias} 三個月"),
        ("年初至今", f"{alias} 年初至今"),
        ("自訂時間", f"自訂 {alias}"),
        ("完整選單", "選單"),
    ]
    return build_quick(items)


def build_message(content, quick_replies=None):
    """content 可以是純文字，或 make_card() 產生的卡片。"""
    quick = QuickReply(items=quick_replies) if quick_replies else None

    if isinstance(content, dict):
        try:
            return FlexMessage(
                alt_text=str(content["alt"])[:400],
                contents=FlexContainer.from_dict(content["bubble"]),
                quick_reply=quick,
            )
        except Exception:
            logger.exception("卡片建立失敗，改用純文字")
            content = content.get("text", "查詢完成，但顯示卡片時發生問題。")

    return TextMessage(text=str(content)[:4900], quick_reply=quick)


def send_reply(reply_token, content, quick_replies=None):
    """Send exactly one Reply API request; callers must never retry an invalid reply token."""
    message = build_message(content, quick_replies)

    with ApiClient(configuration) as api_client:
        api = MessagingApi(api_client)
        api.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[message],
            )
        )


def _log_reply_failure(context, exc):
    """Log only non-sensitive diagnostics; never log reply tokens or response bodies."""
    status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    logger.error(
        "LINE Reply API 失敗（context=%s, status=%s, error=%s）",
        context,
        status if isinstance(status, int) else "unknown",
        type(exc).__name__,
    )


# ==================================================
# 4. 表格卡片（Flex Message）
# ==================================================

SEP = "SEP"


def R(label, value, big=False, color=None):
    """卡片中的一列：左邊標題、右邊數值。"""
    return {"label": label, "value": str(value), "big": big, "color": color}


def trend_color(value):
    if value is None:
        return COLOR_FLAT
    if value > 0:
        return COLOR_UP
    if value < 0:
        return COLOR_DOWN
    return COLOR_FLAT


def make_card(title, subtitle, color, rows, footer=None, chart_url=None):
    """產生像表格一樣的卡片：彩色標題、中間資料列、底部小字。"""
    footer = footer or []
    contents = []

    for row in rows:
        if row == SEP:
            contents.append({"type": "separator", "margin": "lg"})
            continue

        big = row["big"]
        contents.append({
            "type": "box",
            "layout": "horizontal",
            "margin": "lg" if big else "md",
            "contents": [
                {
                    "type": "text",
                    "text": row["label"],
                    "size": "lg" if big else "md",
                    "weight": "bold" if big else "regular",
                    "color": "#555555",
                    "flex": 4,
                    "gravity": "center",
                    "wrap": True,
                },
                {
                    "type": "text",
                    "text": row["value"],
                    "size": "xl" if big else "md",
                    "weight": "bold",
                    "color": row["color"] or "#222222",
                    "align": "end",
                    "flex": 5,
                    "gravity": "center",
                    "wrap": True,
                },
            ],
        })

    if chart_url:
        contents.append({"type": "separator", "margin": "lg"})
        contents.append({
            "type": "image",
            "url": chart_url,
            "size": "full",
            "aspectRatio": "20:9",
            "aspectMode": "fit",
            "margin": "lg",
        })

    if footer:
        contents.append({"type": "separator", "margin": "lg", "color": "#FFFFFF"})
        for line in footer:
            contents.append({
                "type": "text",
                "text": line,
                "size": "xs",
                "color": "#888888",
                "align": "center",
                "margin": "sm",
                "wrap": True,
            })

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": color,
            "paddingAll": "lg",
            "contents": [
                {
                    "type": "text",
                    "text": title,
                    "color": "#FFFFFF",
                    "weight": "bold",
                    "size": "xl",
                    "wrap": True,
                },
                {
                    "type": "text",
                    "text": subtitle,
                    "color": "#FFFFFF",
                    "size": "sm",
                    "margin": "sm",
                    "wrap": True,
                },
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "lg",
            "contents": contents,
        },
    }

    # 純文字版本：Flex 顯示失敗時備用
    plain_lines = [title, subtitle, "━━━━━━━━━━━━━━"]
    plain_lines += [f"{r['label']}：{r['value']}" for r in rows if r != SEP]
    plain_lines += footer

    return {
        "bubble": bubble,
        "alt": f"{title}｜{subtitle}",
        "text": "\n".join(plain_lines),
    }


# ==================================================
# 5. 查詢標的：股票／ETF 與 黃金、外匯、比特幣
# ==================================================

ASSETS = {
    "USD": {"name": "美元", "symbol": "USDTWD=X", "pair": "USD/TWD", "kind": "fx", "icon": "💱", "decimals": 4, "currency": ""},
    "JPY": {"name": "日圓", "symbol": "JPYTWD=X", "pair": "JPY/TWD", "kind": "fx", "icon": "💱", "decimals": 4, "currency": ""},
    "EUR": {"name": "歐元", "symbol": "EURTWD=X", "pair": "EUR/TWD", "kind": "fx", "icon": "💱", "decimals": 4, "currency": ""},
    "CNY": {"name": "人民幣", "symbol": "CNYTWD=X", "pair": "CNY/TWD", "kind": "fx", "icon": "💱", "decimals": 4, "currency": ""},
    "GOLD": {"name": "黃金", "symbol": "GC=F", "pair": "美元／盎司", "kind": "commodity", "icon": "🥇", "decimals": 2, "currency": "USD"},
    "BTC": {"name": "比特幣", "symbol": "BTC-USD", "pair": "BTC/USD", "kind": "crypto", "icon": "₿", "decimals": 2, "currency": "USD"},
    # ---- 各國指數 ----
    "TWII": {"name": "加權指數", "symbol": "^TWII", "pair": "TAIEX", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "N225": {"name": "日經", "symbol": "^N225", "pair": "Nikkei 225", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "KOSPI": {"name": "韓股", "symbol": "^KS11", "pair": "KOSPI", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "SSEC": {"name": "A股", "symbol": "000001.SS", "pair": "上證指數", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "SZI": {"name": "深證", "symbol": "399001.SZ", "pair": "深證成指", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "CSI300": {"name": "滬深300", "symbol": "000300.SS", "pair": "CSI 300", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "SPX": {"name": "標普500", "symbol": "^GSPC", "pair": "S&P 500", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "DJI": {"name": "道瓊", "symbol": "^DJI", "pair": "Dow Jones", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "IXIC": {"name": "那斯達克", "symbol": "^IXIC", "pair": "NASDAQ", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
    "SOX": {"name": "費半", "symbol": "^SOX", "pair": "費城半導體", "kind": "index", "icon": "📊", "decimals": 2, "currency": ""},
}

ASSET_ALIASES = {
    "美元": "USD", "美金": "USD", "usd": "USD",
    "日圓": "JPY", "日元": "JPY", "jpy": "JPY",
    "歐元": "EUR", "eur": "EUR",
    "人民幣": "CNY", "cny": "CNY",
    "黃金": "GOLD", "gold": "GOLD",
    "比特幣": "BTC", "btc": "BTC", "bitcoin": "BTC",
    "加權": "TWII", "加權指數": "TWII", "大盤": "TWII", "twii": "TWII", "taiex": "TWII",
    "日經": "N225", "日經225": "N225", "日股": "N225", "n225": "N225", "nikkei": "N225",
    "韓股": "KOSPI", "韓國": "KOSPI", "kospi": "KOSPI",
    "a股": "SSEC", "上證": "SSEC", "上證指數": "SSEC", "陸股": "SSEC",
    "深證": "SZI", "深證成指": "SZI",
    "滬深300": "CSI300", "csi300": "CSI300",
    "標普": "SPX", "標普500": "SPX", "sp500": "SPX", "spx": "SPX",
    "道瓊": "DJI", "道瓊工業": "DJI", "dji": "DJI",
    "那斯達克": "IXIC", "納斯達克": "IXIC", "nasdaq": "IXIC", "ixic": "IXIC",
    "費半": "SOX", "費城半導體": "SOX", "sox": "SOX",
}


def alias_for(token):
    """快速選單按鈕使用的名稱：資產用中文名，股票用大寫代碼。"""
    code = ASSET_ALIASES.get(token.strip().lower())
    if code:
        return ASSETS[code]["name"]
    return token.strip().upper()


def resolve_target(token):
    """把使用者輸入轉成查詢資訊（代碼、標題、幣別、小數位數…）。"""
    token = token.strip()
    code = ASSET_ALIASES.get(token.lower())

    if code:
        a = ASSETS[code]
        return {
            "is_asset": True,
            "kind": a["kind"],
            "symbol": a["symbol"],
            "display": f"{a['icon']} {a['name']}（{a['pair']}）",
            "currency": a["currency"],
            "decimals": a["decimals"],
            "code": a["pair"],
        }

    upper = token.upper()
    if not is_tw_code(upper) and re.search(r"[\u4e00-\u9fff]", token):
        resolved_code = resolve_tw_stock_code(token)
        if not resolved_code:
            raise ValueError(f"找不到「{token}」的台股代號，請確認公司名稱或改輸入股票代碼。")
        upper = resolved_code
    symbol = normalize_ticker(upper)
    name, currency = stock_meta(upper, symbol)
    return {
        "is_asset": False,
        "kind": "stock",
        "symbol": symbol,
        "display": f"{name}（{upper}）" if name != upper else upper,
        "currency": currency,
        "decimals": 2,
        "code": upper,
    }


def card_title(target, change=None):
    if target["is_asset"]:
        return target["display"]
    icon = "📉" if (change is not None and change < 0) else "📈"
    return f"{icon} {target['display']}"


def quote_card(target, hist):
    """今日漲跌卡片。"""
    d = target["decimals"]
    is_fx = target["kind"] == "fx"
    cur = f" {target['currency']}" if target["currency"] else ""

    price = float(hist.iloc[-1]["Close"])
    previous = float(hist.iloc[-2]["Close"]) if len(hist) >= 2 else price
    change = price - previous
    change_pct = (change / previous * 100) if previous else 0
    color = trend_color(change)

    rows = [
        R("最新匯率" if is_fx else "最新價格", f"{price:,.{d}f}{cur}"),
        R("前一日匯率" if is_fx else "前一交易日收盤", f"{previous:,.{d}f}{cur}"),
        SEP,
        R("今日漲跌幅", f"{change_pct:+.2f}%", big=True, color=color),
        R("漲跌金額", f"{change:+,.{d}f}", color=color),
    ]

    footer = [
        f"資料日期：{hist.index[-1].strftime('%Y-%m-%d')}",
        f"資料代碼：{target['symbol']}",
    ]
    if is_fx:
        footer.insert(0, f"1 單位外幣 ≈ {price:.4f} 新台幣")

    return make_card(card_title(target, change), "今日漲跌幅", color, rows, footer)


def build_history_chart_url(hist, series_label="收盤價", decimals=2):
    """將歷史收盤價、指數或匯率轉成 LINE Flex 可載入的走勢圖圖片網址。"""
    if hist is None or hist.empty or "Close" not in hist.columns:
        return None

    points = hist.dropna(subset=["Close"])
    if points.empty:
        return None

    decimals = max(0, min(int(decimals), 6))

    # 依整段時間跨度決定 X 軸日期格式，避免跨年度時只顯示月/日而重複。
    # 一年內顯示月/日；1～6 年顯示年/月；超過 6 年只顯示年份。
    try:
        span_days = (points.index[-1] - points.index[0]).days
    except (AttributeError, TypeError):
        span_days = 0
    use_year_only = span_days > 365 * 6
    use_year_month = 365 < span_days <= 365 * 6

    # 控制圖片網址長度；長區間均勻抽樣，保留整段走勢輪廓。
    max_points = 24
    if len(points) > max_points:
        positions = [
            round(i * (len(points) - 1) / (max_points - 1))
            for i in range(max_points)
        ]
        points = points.iloc[positions]

    labels = []
    values = []
    for timestamp, row in points.iterrows():
        try:
            labels.append(timestamp.strftime("%Y" if use_year_only else ("%Y/%m" if use_year_month else "%m/%d")))
        except AttributeError:
            labels.append(str(timestamp)[:4] if use_year_only else (str(timestamp)[:7].replace("-", "/") if use_year_month else str(timestamp)[:10]))
        values.append(round(float(row["Close"]), decimals))

    # 以完整查詢區間的實際股價計算 Y 軸範圍，避免 Chart.js 自動刻度出現負數。
    # 股票價格不會低於 0；短區間仍保留適度上下留白，不強制所有圖表從 0 起跳。
    all_prices = [float(value) for value in points["Close"].dropna()]
    price_min = min(all_prices)
    price_max = max(all_prices)
    price_range = price_max - price_min
    min_pad = 10 ** (-decimals) if decimals > 0 else 1
    y_padding = price_range * 0.08 if price_range > 0 else max(abs(price_max) * 0.08, min_pad)
    y_min = round(max(0.0, price_min - y_padding), decimals + 1)
    y_max = round(price_max + y_padding, decimals + 1)

    chart_config = {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [{
                "label": series_label,
                "data": values,
                "borderColor": "#2463EB",
                "backgroundColor": "rgba(36, 99, 235, 0.12)",
                "borderWidth": 3,
                "pointRadius": [0] * (len(values) - 1) + [4],
                "pointBackgroundColor": "#2463EB",
                "pointBorderWidth": 0,
                "fill": True,
                "tension": 0.22,
            }],
        },
        "options": {
            "responsive": False,
            "plugins": {"legend": {"display": False}},
            "scales": {
                "x": {
                    "grid": {"display": False},
                    "ticks": {
                        "font": {"size": 23},
                        "color": "#374151",
                        "maxTicksLimit": 6,
                        "maxRotation": 0,
                        "autoSkip": True,
                    },
                },
                "y": {
                    "min": y_min,
                    "max": y_max,
                    "ticks": {
                        "font": {"size": 23},
                        "color": "#374151",
                        "maxTicksLimit": 5,
                    },
                },
            },
        },
    }

    # LINE Flex Message 的圖片 URL 上限為 2,000 字元。
    # 若資料點較多導致網址接近上限，就逐步均勻減少資料點，
    # 避免 LINE 拒絕整張行情卡片，造成使用者完全收不到回覆。
    while True:
        config = json.dumps(chart_config, ensure_ascii=False, separators=(",", ":"))
        chart_url = (
            "https://quickchart.io/chart?width=900&height=405&devicePixelRatio=2"
            "&format=png&backgroundColor=white&version=4&c="
            + quote(config, safe="")
        )
        if len(chart_url) <= 1900:
            return chart_url

        current_labels = chart_config["data"]["labels"]
        current_values = chart_config["data"]["datasets"][0]["data"]
        if len(current_labels) <= 8:
            logger.warning("歷史走勢圖網址仍過長，取消附圖以確保行情卡片可正常回覆")
            return None

        next_count = max(8, len(current_labels) - 4)
        positions = [
            round(i * (len(current_labels) - 1) / (next_count - 1))
            for i in range(next_count)
        ]
        chart_config["data"]["labels"] = [current_labels[i] for i in positions]
        chart_config["data"]["datasets"][0]["data"] = [current_values[i] for i in positions]
        chart_config["data"]["datasets"][0]["pointRadius"] = [0] * (next_count - 1) + [4]


def period_card(target, hist, subtitle):
    """區間漲跌卡片；股票歷史區間附收盤價走勢圖。"""
    d = target["decimals"]
    is_fx = target["kind"] == "fx"

    first_price = float(hist.iloc[0]["Close"])
    last_price = float(hist.iloc[-1]["Close"])
    change = last_price - first_price
    change_pct = (change / first_price * 100) if first_price else 0
    color = trend_color(change)

    rows = [
        R("起始匯率" if is_fx else "起始參考價", f"{first_price:,.{d}f}"),
        R("最新匯率" if is_fx else "最新收盤價", f"{last_price:,.{d}f}"),
        SEP,
        R("區間漲跌幅", f"{change_pct:+.2f}%", big=True, color=color),
        R("漲跌金額", f"{change:+,.{d}f}", color=color),
    ]

    footer = [
        f"起始日期：{hist.index[0].strftime('%Y-%m-%d')}",
        f"資料更新日：{hist.index[-1].strftime('%Y-%m-%d')}",
        f"資料代碼：{target['symbol']}",
    ]

    # 今日漲跌由 quote_card 顯示；歷史區間支援個股、全球指數與外匯走勢圖。
    chart_url = None
    if not target["is_asset"] or target["kind"] in ("index", "fx"):
        series_label = "匯率" if is_fx else ("指數點位" if target["kind"] == "index" else "收盤價")
        chart_url = build_history_chart_url(hist, series_label=series_label, decimals=d)
    return make_card(
        card_title(target, change),
        subtitle,
        color,
        rows,
        footer,
        chart_url=chart_url,
    )


# ==================================================
# 6. 完整功能選單／幫助說明
# ==================================================

def help_text():
    return """📊 川投顧｜完整功能指南

金融資訊一站查，讓查詢變得更簡單！

輸入指令，就能快速掌握各種金融市場資訊。

⸻

📈 1. 即時股價與歷史行情

輸入股票或 ETF 代碼，即可查詢行情與漲跌幅。

・台股代碼：2330、0050、00981A
・台股名稱：台積電、聯發科、南亞科
・美股：AAPL
・也支援：分析 台積電、籌碼 聯發科、本益比 南亞科

查詢後可選擇一週、一個月、三個月、年初至今或自訂時間。

📊 波段市場訊號分析

輸入「分析 2330」或「分析 AAPL」，先選擇「已經持有／尚未持有」，再依持有狀態提供加碼／持有／減碼，或買進／觀望／暫不買進的相對支持度評分。

🏦 2. 三大法人與籌碼

查詢個股法人動向，或查看全市場買賣超排行。

・個股查詢：籌碼 2330、外資 2330
・全市場資訊：三大法人
・法人及外資、投信買超／賣超前五名：輸入對應的排行榜指令，例如 法人買超前五、外資賣超前五

🧮 3. 本益比與 EPS

查詢台股、美股的本益比與每股盈餘。

・範例：本益比 2330、本益比 AAPL

🥇 4. 黃金行情

查詢國際黃金價格與漲跌資訊。

・輸入：黃金

💱 5. 外匯匯率

查詢美元、日圓、歐元、人民幣等貨幣匯率，也能查看不同期間的變化。

・範例：美元、日圓 一個月

₿ 6. 比特幣行情

查詢比特幣最新價格與漲跌資訊。

・輸入：比特幣 或 BTC

🌍 7. 各國市場指數

掌握台灣、美國、日本、韓國、中國及全球主要市場指數。

包含加權指數、台指期、美股四大指數、標普 500、費半、日經及 A 股等。

・範例：日經 一個月、標普500、費半

📰 8. 財經新聞

掌握最新財經消息與市場動態。

・輸入：新聞
・每天早上自動推播給已訂閱的使用者。

⸻

💡 使用小提醒

1. 股票代碼或台股中文名稱都能直接輸入查詢。
2. 個股指令支援中文名稱，例如 籌碼 聯發科、本益比 台積電。
3. 查詢個股資訊時，指令與標的之間記得加空格。
4. 不知道怎麼使用時，輸入 功能說明 即可查看本指南。

📝 9. 客戶回饋
・輸入「回饋」後，依提示輸入建議內容。
・輸入「取消回饋」可取消。

📊 川投顧｜讓金融資訊查詢更簡單。

※ 金融資料可能有更新時間差，實際數據以資料來源為準。本服務提供資訊查詢，不構成投資建議。"""


def other_info_text():
    return (
        "🌐 川投顧｜其他金融資訊\n\n"
        "🥇 黃金：輸入「黃金」\n"
        "💱 美元：輸入「美元」\n"
        "💱 日圓：輸入「日圓」\n"
        "₿ 比特幣：輸入「比特幣」\n\n"
        "📌 其他功能請輸入「選單」。"
    )


CUSTOM_MIN_DATE = "2000-01-01"


def custom_picker_card(token, start=None, warning=None):
    """
    自訂日期卡片：用 LINE 的日期選擇器選日期，不用手打。
    第 1 步選開始日期（資料帶 cs|代碼），第 2 步選結束日期（資料帶 ce|代碼|開始日期）。
    """
    alias = alias_for(token)
    today = date.today().isoformat()
    max_date = (date.today() + timedelta(days=1)).isoformat()  # 多給一天，避免時區差造成選不到今天

    if start is None:
        step_text = "第 1 步：請選擇開始日期"
        label = "選擇開始日期"
        data = f"cs|{token}"
        min_date = CUSTOM_MIN_DATE
        initial = (date.today() - timedelta(days=30)).isoformat()
    else:
        step_text = f"開始日期：{start}\n第 2 步：請選擇結束日期"
        label = "選擇結束日期"
        data = f"ce|{token}|{start}"
        min_date = start
        initial = min(max(start, today), max_date)

    example_end = date.today()
    example_start = example_end - timedelta(days=30)
    typed_hint = f"自訂 {alias} {example_start.isoformat()} {example_end.isoformat()}"

    body = []
    if warning:
        body.append({"type": "text", "text": warning, "size": "sm", "color": COLOR_UP, "wrap": True})
    body += [
        {"type": "text", "text": step_text, "size": "md", "weight": "bold", "color": "#222222", "wrap": True},
        {
            "type": "button",
            "style": "primary",
            "color": COLOR_INFO,
            "action": {
                "type": "datetimepicker",
                "label": label,
                "data": data,
                "mode": "date",
                "initial": initial,
                "min": min_date,
                "max": max_date,
            },
        },
        {
            "type": "text",
            "text": f"電腦版 LINE 沒有日期選擇器，請改輸入：\n{typed_hint}",
            "size": "xs",
            "color": "#888888",
            "wrap": True,
        },
    ]

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": COLOR_INFO,
            "paddingAll": "lg",
            "contents": [
                {"type": "text", "text": "📅 自訂日期區間", "color": "#FFFFFF", "weight": "bold", "size": "xl"},
                {"type": "text", "text": alias, "color": "#FFFFFF", "size": "sm", "margin": "sm", "wrap": True},
            ],
        },
        "body": {"type": "box", "layout": "vertical", "paddingAll": "lg", "spacing": "md", "contents": body},
    }

    plain = (
        "📅 自訂時間查詢\n"
        "請依下列格式輸入（日期格式 YYYY-MM-DD）：\n\n"
        f"自訂 {alias} 開始日期 結束日期\n\n"
        f"範例：\n{typed_hint}"
    )
    return {"bubble": bubble, "alt": f"📅 自訂日期區間｜{alias}", "text": plain}


def custom_period_prompt(token):
    """使用者按「自訂時間」：先顯示選開始日期的卡片。"""
    return custom_picker_card(token)


# ==================================================
# 7. 即時股價（含 ETF、黃金、外匯、比特幣）：今日漲跌
# ==================================================

def query_today(token):
    try:
        target = resolve_target(token)
        hist = fetch_asset_history(target["symbol"], period="5d")

        if hist.empty:
            if target["is_asset"]:
                return f"{target['display']} 報價暫時無法取得。"
            return f"查不到 {target['symbol']} 的股價資料，請確認代碼是否正確。"

        return quote_card(target, hist)
    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        logger.exception("今日行情查詢錯誤")
        return f"查詢失敗：{type(exc).__name__}"


# ==================================================
# 8. 歷史股價與期間漲跌
# ==================================================

PERIOD_MAP = {
    "當天": "1d",
    "一天": "1d",
    "一週": "5d",
    "一個月": "1mo",
    "三個月": "3mo",
    "半年": "6mo",
    "一年": "1y",
}


def query_period(token, period_name):
    try:
        target = resolve_target(token)
        today = date.today()

        if period_name.upper() in ("年初至今", "今年", "YTD"):
            label = "年初至今"
            hist = fetch_asset_history(
                target["symbol"],
                start=date(today.year, 1, 1).isoformat(),
                end=(today + timedelta(days=1)).isoformat(),
            )
        else:
            label = period_name
            hist = fetch_asset_history(
                target["symbol"], period=PERIOD_MAP.get(period_name, "1mo")
            )

        if hist.empty:
            return f"查不到 {target['code']} 的歷史股價。"

        return period_card(target, hist, f"查詢區間：{label}")
    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        logger.exception("期間查詢錯誤")
        return f"歷史股價查詢失敗：{type(exc).__name__}"


def query_custom_period(token, start_date, end_date):
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except ValueError:
        return "日期格式錯誤，請使用 YYYY-MM-DD。"

    if start >= end:
        return "日期格式錯誤：開始日期必須早於結束日期。"

    try:
        target = resolve_target(token)
        hist = fetch_asset_history(
            target["symbol"],
            start=start.isoformat(),
            end=(end + timedelta(days=1)).isoformat(),
        )

        if hist.empty:
            return "這個日期區間沒有查到股價資料。"

        return period_card(target, hist, f"自訂區間：{start} 至 {end}")
    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        logger.exception("自訂區間查詢錯誤")
        return f"歷史股價查詢失敗：{type(exc).__name__}"


# ==================================================
# 9. 本益比與 EPS：最新股價 ÷ 最近四季 EPS
# ==================================================

def query_valuation(stock_id):
    stock_id = stock_id.strip().upper()
    if not is_tw_code(stock_id) and re.search(r"[\u4e00-\u9fff]", stock_id):
        stock_id = resolve_tw_stock_code(stock_id)
        if not stock_id:
            return "找不到這個台股名稱，請確認公司名稱或輸入股票代碼。"

    try:
        # 台股（含 ETF）自動判斷 .TW / .TWO；美股直接使用股票代號
        ticker_symbol = normalize_ticker(stock_id)

        # 1. 取得最近可用的股價
        hist = fetch_history(ticker_symbol, period="5d")

        if hist.empty:
            return (
                f"⚠️【{stock_id} 本益比查詢】\n"
                "目前無法取得股價，請稍後再試。"
            )

        latest_price = float(hist.iloc[-1]["Close"])
        price_date = hist.index[-1].strftime("%Y-%m-%d")

        # 2. 取得公司名稱與幣別
        company_name, currency = stock_meta(stock_id, ticker_symbol)
        currency_text = f" {currency}" if currency else ""
        title = f"⚖️ {company_name}（{stock_id}）" if company_name != stock_id else f"⚖️ {stock_id}"

        # 3. 取得最近四季財報
        quarterly = get_quarterly(ticker_symbol)

        eps_values = []

        if quarterly is not None and not quarterly.empty:
            # Yahoo Finance 不同股票的 EPS 欄位名稱可能不同
            possible_rows = ["Diluted EPS", "Basic EPS"]

            eps_row_name = None
            for row_name in possible_rows:
                if row_name in quarterly.index:
                    eps_row_name = row_name
                    break

            if eps_row_name is not None:
                # 由最新季度排到最舊季度
                columns = sorted(
                    quarterly.columns,
                    key=lambda col: str(col),
                    reverse=True,
                )

                for col in columns:
                    value = to_number(quarterly.loc[eps_row_name, col])
                    if value is None:
                        continue

                    eps_values.append(value)

                    if len(eps_values) == 4:
                        break

        # 4. 必須取得四季 EPS，才自行計算 PE
        if len(eps_values) < 4:
            rows = [
                R("最新可用股價", f"{latest_price:,.2f}{currency_text}"),
                R("最近四季 EPS", "資料不足"),
                SEP,
                R("本益比（PE）", "無法計算", big=True, color=COLOR_FLAT),
            ]
            footer = [
                f"股價資料日期：{price_date}",
                "原因：Yahoo Finance 未提供足夠的季度 EPS（ETF 通常沒有 EPS）。",
            ]
            return make_card(title, "估值（本益比與 EPS）", COLOR_INFO, rows, footer)

        # 5. 加總最近四季 EPS
        eps_ttm = sum(eps_values)

        # EPS 必須大於 0，才顯示一般正本益比
        if eps_ttm > 0:
            pe = latest_price / eps_ttm
            pe_text = f"{pe:.2f} 倍"
        elif eps_ttm < 0:
            pe_text = "不適用（EPS 為負）"
        else:
            pe_text = "不適用（EPS 為零）"

        rows = [
            R("最新可用股價", f"{latest_price:,.2f}{currency_text}"),
            R("最近四季 EPS 合計", f"{eps_ttm:.2f}"),
        ]
        for i, value in enumerate(eps_values):
            rows.append(R(f"　第{i + 1}季 EPS", f"{value:.2f}"))
        rows += [
            SEP,
            R("本益比（PE）", pe_text, big=True, color=COLOR_INFO),
        ]

        footer = [
            f"股價資料日期：{price_date}",
            "計算方式：最新可用股價 ÷ 最近四季 EPS 合計",
            "EPS 與股價的資料日期可能不同，請以各自公布日期為準。",
        ]
        return make_card(title, "估值（本益比與 EPS）", COLOR_INFO, rows, footer)

    except Exception as exc:
        logger.exception("估值查詢錯誤")
        return (
            f"⚠️ 查詢 {stock_id} 的估值時發生錯誤："
            f"{type(exc).__name__}"
        )


# ==================================================
# 10. 三大法人與籌碼
# ==================================================

def format_net_buy(net):
    if net is None:
        return "目前無資料"
    net_lots = net / 1000
    if net_lots > 0:
        return f"買超 +{net_lots:,.0f} 張"
    elif net_lots < 0:
        return f"賣超 {net_lots:,.0f} 張"
    else:
        return "持平 0 張"


def net_color(net):
    if net is None:
        return None
    return trend_color(net)


def query_institutional(symbol):
    try:
        stock_id = symbol.strip().upper()
        if not is_tw_code(stock_id) and re.search(r"[\u4e00-\u9fff]", stock_id):
            stock_id = resolve_tw_stock_code(stock_id) or ""
        if not is_tw_code(stock_id):
            return "籌碼查詢目前僅支援台股代碼，例如：籌碼 2330。"

        start_date = (date.today() - timedelta(days=30)).isoformat()
        institutional_data = get_finmind_data(
            "TaiwanStockInstitutionalInvestorsBuySell",
            stock_id=stock_id,
            start_date=start_date,
        )

        institutional_date = None
        foreign_net, trust_net, dealer_net = None, None, None

        latest_inst = get_latest_row(institutional_data)
        if latest_inst:
            latest_date = str(latest_inst["date"])
            latest_rows = [
                row for row in institutional_data
                if isinstance(row, dict) and str(row.get("date", "")) == latest_date
            ]
            institutional_date = latest_date

            f_b, f_s, t_b, t_s, d_b, d_s = 0, 0, 0, 0, 0, 0
            has_f, has_t, has_d = False, False, False

            for row in latest_rows:
                name = str(row.get("name", ""))
                buy = to_number(row.get("buy"))
                sell = to_number(row.get("sell"))
                if buy is None or sell is None:
                    continue
                if "Foreign" in name and "Self" not in name:
                    f_b += buy
                    f_s += sell
                    has_f = True
                elif "Investment_Trust" in name:
                    t_b += buy
                    t_s += sell
                    has_t = True
                elif "Dealer" in name:
                    d_b += buy
                    d_s += sell
                    has_d = True

            if has_f:
                foreign_net = f_b - f_s
            if has_t:
                trust_net = t_b - t_s
            if has_d:
                dealer_net = d_b - d_s

        nets = [v for v in (foreign_net, trust_net, dealer_net) if v is not None]
        total_net = sum(nets) if nets else None

        shareholding_data = get_finmind_data(
            "TaiwanStockShareholding", stock_id=stock_id, start_date=start_date
        )
        shareholding = get_latest_row(shareholding_data)
        foreign_ratio = (
            to_number(shareholding.get("ForeignInvestmentSharesRatio"))
            if shareholding else None
        )
        ratio_text = (
            f"{foreign_ratio:.2f}%" if foreign_ratio is not None else "目前無資料"
        )

        streaks = institutional_streaks(institutional_data)

        rows = [
            R("外資買賣超", format_net_buy(foreign_net), color=net_color(foreign_net)),
            R("投信買賣超", format_net_buy(trust_net), color=net_color(trust_net)),
            R("自營商買賣", format_net_buy(dealer_net), color=net_color(dealer_net)),
            SEP,
            R("三大法人合計", format_net_buy(total_net), big=True, color=net_color(total_net)),
            SEP,
            R("外資持股比例", ratio_text),
            SEP,
            R("外資連續", streak_text(streaks["foreign"]), color=streak_color(streaks["foreign"])),
            R("投信連續", streak_text(streaks["trust"]), color=streak_color(streaks["trust"])),
        ]
        footer = [
            f"資料日期：{institutional_date or '目前無資料'}",
            "連續天數以近 30 天資料計算",
        ]

        return make_card(
            f"🏦 {stock_display(stock_id)}",
            "三大法人與籌碼",
            COLOR_INFO,
            rows,
            footer,
        )
    except Exception:
        logger.exception("籌碼查詢錯誤")
        return "查詢籌碼時發生異常。"


def query_foreign_shareholding(symbol):
    stock_id = symbol.strip().upper()
    if not is_tw_code(stock_id) and re.search(r"[\u4e00-\u9fff]", stock_id):
        stock_id = resolve_tw_stock_code(stock_id) or ""
    if not is_tw_code(stock_id):
        return "外資持股查詢目前僅支援台股名稱或代碼，例如：外資 台積電。"

    data = get_finmind_data(
        "TaiwanStockShareholding",
        stock_id=stock_id,
        start_date=(date.today() - timedelta(days=30)).isoformat(),
    )
    row = get_latest_row(data)
    if not row:
        return f"🌐 {stock_id} 外資持股目前無資料。"

    ratio = to_number(row.get("ForeignInvestmentSharesRatio"))
    ratio_text = f"{ratio:.2f}%" if ratio is not None else "目前無資料"

    rows = [R("外資持股比例", ratio_text, big=True, color=COLOR_INFO)]
    footer = [f"資料日期：{row.get('date', '目前無資料')}"]
    return make_card(
        f"🌐 {stock_display(stock_id)}", "外資持股", COLOR_INFO, rows, footer
    )


# ==================================================
# 9.5 各國指數總覽與台指期
# ==================================================

INDEX_GROUPS = {
    "us": ("🌎 美股指數", ["SPX", "DJI", "IXIC", "SOX"]),
    "asia": ("🌏 亞股指數", ["TWII", "N225", "KOSPI", "SSEC"]),
    "global": ("🌐 全球指數", ["TWII", "N225", "KOSPI", "SSEC", "SPX", "DJI", "IXIC", "SOX"]),
}

INDEX_GROUP_ALIASES = {
    "美股": "us", "美股指數": "us",
    "亞股": "asia", "亞股指數": "asia",
    "全球指數": "global", "指數": "global", "世界指數": "global",
}

FUTURES_ALIASES = ("台指期", "台指", "大台", "txf")

_index_executor = ThreadPoolExecutor(max_workers=8)


def index_quick():
    """指數相關查詢後的選單。"""
    return build_quick([
        ("美股", "美股"),
        ("加權指數", "加權指數"),
        ("台指期", "台指期"),
        ("日經", "日經"),
        ("韓股", "韓股"),
        ("A股", "A股"),
        ("全球指數", "全球指數"),
        ("完整選單", "選單"),
    ])


def _index_quote(code):
    """取得單一指數的最新收盤、漲跌幅與日期；查不到回傳 None。"""
    try:
        hist = fetch_asset_history(ASSETS[code]["symbol"], period="5d")
        if hist.empty:
            return None
        price = float(hist.iloc[-1]["Close"])
        previous = float(hist.iloc[-2]["Close"]) if len(hist) >= 2 else price
        pct = (price - previous) / previous * 100 if previous else 0.0
        return {"price": price, "pct": pct, "date": hist.index[-1].strftime("%m/%d")}
    except Exception as exc:
        logger.warning("指數查詢失敗 (%s)：%s", code, exc)
        return None


def query_index_overview(group):
    """多個指數一張卡片：最新收盤與漲跌幅（紅漲綠跌）。"""
    title, codes = INDEX_GROUPS[group]
    futures = [_index_executor.submit(_index_quote, code) for code in codes]

    rows, missing = [], []
    for code, future in zip(codes, futures):
        try:
            quote = future.result(timeout=15)
        except Exception:
            quote = None
        name = ASSETS[code]["name"]
        if not quote:
            missing.append(name)
            continue
        rows.append(R(
            f"{name}（{quote['date']}）",
            f"{quote['price']:,.2f}　{quote['pct']:+.2f}%",
            color=trend_color(quote["pct"]),
        ))

    if not rows:
        return "指數報價暫時無法取得，請稍後再試。"

    footer = ["各市場時區不同，日期以括號內為準；數字為最近一次收盤"]
    if missing:
        footer.append("暫時查不到：" + "、".join(missing))
    return make_card(title, "最新收盤與漲跌幅", COLOR_INFO, rows, footer)


def query_futures():
    """台指期（TX）近月合約日盤收盤。資料來源：FinMind（台灣期貨交易所）。"""
    try:
        start_date = (date.today() - timedelta(days=10)).isoformat()
        rows = get_finmind_data("TaiwanFuturesDaily", stock_id="TX", start_date=start_date)
        rows = [r for r in rows if isinstance(r, dict) and r.get("date")]
        if not rows:
            return "台指期資料暫時無法取得，請稍後再試。"

        latest = max(str(r["date"]) for r in rows)
        day = [r for r in rows if str(r["date"]) == latest]

        def is_month(r):  # 只取月份合約（排除週選與跨月價差）
            code = str(r.get("contract_date", "")).strip()
            return code.isdigit() and len(code) == 6

        regular = [
            r for r in day
            if is_month(r) and str(r.get("trading_session", "")).lower() in ("position", "regular", "")
        ]
        pool = regular or [r for r in day if is_month(r)]
        pool = [r for r in pool if (to_number(r.get("volume")) or 0) > 0] or pool
        if not pool:
            return "台指期資料暫時無法取得，請稍後再試。"

        front = min(pool, key=lambda r: str(r["contract_date"]))
        close = to_number(front.get("close"))
        spread = to_number(front.get("spread"))
        pct = to_number(front.get("spread_per"))
        if close is None:
            return "台指期資料暫時無法取得，請稍後再試。"
        if pct is None and spread is not None and close - spread:
            pct = spread / (close - spread) * 100

        color = trend_color(pct if pct is not None else spread)
        volume = to_number(front.get("volume"))
        rows_out = [
            R("收盤價", f"{close:,.0f}"),
            R("漲跌", f"{spread:+,.0f}" if spread is not None else "目前無資料", color=color),
            SEP,
            R("漲跌幅", f"{pct:+.2f}%" if pct is not None else "目前無資料", big=True, color=color),
            R("成交量", f"{volume:,.0f} 口" if volume is not None else "目前無資料"),
        ]
        footer = [
            f"資料日期：{latest}（日盤）",
            f"契約：臺股期貨 TX 近月 {front['contract_date']}",
            "資料來源：FinMind（台灣期貨交易所），盤後約 16:30 更新",
        ]
        icon = "📉" if (pct is not None and pct < 0) else "📈"
        return make_card(f"{icon} 台指期（近月）", "日盤收盤", color, rows_out, footer)
    except Exception:
        logger.exception("台指期查詢錯誤")
        return "查詢台指期時發生異常。"


def chip_quick():
    """籌碼相關查詢後的選單：切換各種買超／賣超排行。"""
    return build_quick([
        ("三大法人合計", "三大法人"),
        ("法人買超前五", "法人買超前五"),
        ("法人賣超前五", "法人賣超前五"),
        ("外資買超前五", "外資買超前五"),
        ("外資賣超前五", "外資賣超前五"),
        ("投信買超前五", "投信買超前五"),
        ("投信賣超前五", "投信賣超前五"),
        ("完整選單", "選單"),
    ])


# 指令 -> (排行種類, 買超或賣超)
RANK_COMMANDS = {
    "法人買超前五": ("total", "buy"), "買超前五": ("total", "buy"), "買超排行": ("total", "buy"),
    "法人賣超前五": ("total", "sell"), "賣超前五": ("total", "sell"), "賣超排行": ("total", "sell"),
    "外資買超前五": ("foreign", "buy"), "外資賣超前五": ("foreign", "sell"),
    "投信買超前五": ("trust", "buy"), "投信賣超前五": ("trust", "sell"),
}

# 排行種類 -> (名稱, 卡片副標題)
RANK_TITLES = {
    "total": ("法人", "三大法人合計買賣超"),
    "foreign": ("外資", "外陸資買賣超（不含外資自營商）"),
    "trust": ("投信", "投信買賣超"),
}


def format_amount(net):
    """買賣超金額（億元）的文字。"""
    if net is None:
        return "目前無資料"
    if net > 0:
        return f"買超 +{net:,.2f} 億元"
    if net < 0:
        return f"賣超 {net:,.2f} 億元"
    return "持平 0 億元"


def query_market_summary():
    """全市場三大法人買賣超金額（外資、投信、自營商、合計）。"""
    try:
        result = fetch_market_summary()
        if not result:
            return "查不到最近的三大法人買賣金額，請稍後再試。"

        total = result["total"]
        rows = [
            R("外資買賣超", format_amount(result["foreign"]), color=net_color(result["foreign"])),
            R("投信買賣超", format_amount(result["trust"]), color=net_color(result["trust"])),
            R("自營商買賣超", format_amount(result["dealer"]), color=net_color(result["dealer"])),
            SEP,
            R("三大法人合計", format_amount(total), big=True, color=net_color(total)),
        ]
        footer = [
            f"資料日期：{result['date']}",
            "資料來源：台灣證券交易所（上市市場）",
            "外資含外資自營商；自營商含自行買賣與避險",
        ]
        icon = "🔴" if total > 0 else "🟢" if total < 0 else "⚪"
        return make_card(
            f"{icon} 三大法人買賣超",
            "全市場（上市）買賣金額",
            trend_color(total),
            rows,
            footer,
        )
    except Exception:
        logger.exception("三大法人摘要查詢錯誤")
        return "查詢三大法人買賣金額時發生異常。"


def query_top_institutional(side, kind="total"):
    """全市場買超／賣超前五名（上市個股）。side：'buy' 或 'sell'；kind：'total'、'foreign'、'trust'。"""
    try:
        result = fetch_top_institutional(kind)
        if not result:
            return "查不到最近的法人買賣超排行，請稍後再試。"

        is_buy = side == "buy"
        items = result["buy"] if is_buy else result["sell"]
        if not items:
            return "這個交易日沒有符合條件的資料。"

        label, subtitle = RANK_TITLES[kind]
        rows = [
            R(f"{i}. {item['code']} {item['name']}", format_net_buy(item["net"]), color=net_color(item["net"]))
            for i, item in enumerate(items, start=1)
        ]
        footer = [
            f"資料日期：{result['date']}",
            "資料來源：台灣證券交易所（上市個股，不含 ETF）",
        ]
        return make_card(
            f"🔴 {label}買超前五名" if is_buy else f"🟢 {label}賣超前五名",
            subtitle,
            COLOR_UP if is_buy else COLOR_DOWN,
            rows,
            footer,
        )
    except Exception:
        logger.exception("法人排行查詢錯誤")
        return "查詢法人排行時發生異常。"


def _streak(values):
    """values：由新到舊的每日買賣超；回傳 (方向, 連續天數, 是否已用完所有資料)。"""
    values = [v for v in values if v is not None]
    if not values:
        return (None, 0, False)

    first = values[0]
    if first == 0:
        return ("flat", 0, False)

    direction = "buy" if first > 0 else "sell"
    days = 0
    for v in values:
        if v != 0 and (v > 0) == (first > 0):
            days += 1
        else:
            return (direction, days, False)
    return (direction, days, True)


def institutional_streaks(rows):
    """用 FinMind 近 30 天資料，算外資、投信最近連續買超／賣超幾個交易日。"""
    by_date = {}
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        buy = to_number(row.get("buy"))
        sell = to_number(row.get("sell"))
        if buy is None or sell is None:
            continue

        name = str(row.get("name", ""))
        bucket = by_date.setdefault(str(row["date"]), {"foreign": None, "trust": None})
        net = buy - sell
        if "Foreign" in name and "Self" not in name:
            bucket["foreign"] = (bucket["foreign"] or 0) + net
        elif "Investment_Trust" in name:
            bucket["trust"] = (bucket["trust"] or 0) + net

    dates = sorted(by_date, reverse=True)
    return {who: _streak([by_date[d][who] for d in dates]) for who in ("foreign", "trust")}


def streak_text(streak):
    direction, days, capped = streak
    if direction is None:
        return "目前無資料"
    if direction == "flat":
        return "無連續"
    word = "買超" if direction == "buy" else "賣超"
    return f"連續{word} {days} 日" + ("以上" if capped else "")


def streak_color(streak):
    if streak[0] == "buy":
        return COLOR_UP
    if streak[0] == "sell":
        return COLOR_DOWN
    return None


# ==================================================
# 10.5 財經新聞推播（新聞內容在 news.py）
# ==================================================

class LineQuotaExceededError(RuntimeError):
    """Raised when LINE Messaging API returns HTTP 429 (monthly push limit reached)."""


def push_news():
    """把今日新聞推播給 Google 試算表中的有效客戶，回傳結果說明文字。"""
    recipients = news_recipients()
    if not recipients:
        return "客戶名單目前沒有有效 UID，未推播。"

    items = fetch_news()
    if not items:
        return "沒有抓到新聞，未推播。"

    message = build_message(news_card(items))

    with ApiClient(configuration) as api_client:
        api = MessagingApi(api_client)
        for i in range(0, len(recipients), 500):
            try:
                api.multicast(MulticastRequest(to=recipients[i:i + 500], messages=[message]))
            except Exception as exc:
                status = getattr(exc, "status", None)
                if status is None:
                    status = getattr(exc, "status_code", None)
                if status == 429:
                    logger.warning("LINE 新聞推播已達本月額度上限（HTTP 429），已中止剩餘批次")
                    raise LineQuotaExceededError(
                        "LINE 官方帳號本月推播額度已達上限（HTTP 429），本次新聞未推播。"
                    ) from None
                raise

    return f"已推播 {len(items)} 則新聞給 {len(recipients)} 位。"


# LINE 個人檔案名稱快取：降低客戶管理分頁重複呼叫 API 的次數。
_line_profile_cache = {}
_line_profile_cache_lock = threading.Lock()
_LINE_PROFILE_CACHE_TTL = 60 * 60
_LINE_PROFILE_MISS_TTL = 10 * 60


def get_line_display_name(user_id):
    """取得 LINE 顯示名稱；無權限或使用者資料不可讀時回傳 None。"""
    now = time.time()
    with _line_profile_cache_lock:
        cached = _line_profile_cache.get(user_id)
        if cached and now - cached[0] < cached[1]:
            return cached[2]

    display_name = None
    try:
        with ApiClient(configuration) as api_client:
            profile = MessagingApi(api_client).get_profile(user_id)
        display_name = str(getattr(profile, "display_name", "") or "").strip() or None
    except Exception as exc:
        logger.info("無法取得 LINE 顯示名稱（%s）: %s", user_id[:5], type(exc).__name__)

    ttl = _LINE_PROFILE_CACHE_TTL if display_name else _LINE_PROFILE_MISS_TTL
    with _line_profile_cache_lock:
        if len(_line_profile_cache) > 1000:
            _line_profile_cache.clear()
        _line_profile_cache[user_id] = (now, ttl, display_name)
    return display_name


# ==================================================
# 11. 指令解析路由
#     回傳 (內容, 快速選單)；內容可以是文字或卡片
# ==================================================

PERIOD_WORDS = "當天|一天|一週|一個月|三個月|半年|一年|年初至今|今年|YTD"
SYMBOL_RE = re.compile(r"[A-Za-z0-9.^=_-]{1,20}")


def valid_target(token):
    return (
        token.lower() in ASSET_ALIASES
        or bool(SYMBOL_RE.fullmatch(token))
        or bool(re.fullmatch(r"[\u4e00-\u9fff]{2,16}", token))
    )


def handle_command(text, user_id=None):
    default_quick = quick_reply_items()

    text = text.strip()
    if not text:
        return "請輸入指令，輸入「選單」查看完整功能。", default_quick

    command = text.lower()

    # 管理員專用入口：只有 ADMIN_USER_ID 可以開啟。
    if command == "管理員":
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此選單僅限管理員使用。", default_quick
        return (
            "🔐 川投顧管理員選單\n請選擇要執行的管理功能：",
            build_quick([
                ("波段選股", "波段選股"),
                ("選股績效", "選股績效"),
                ("緊急檢查", "緊急檢查"),
                ("客戶管理", "客戶管理"),
                ("停用名單", "停用名單"),
                ("回饋列表", "回饋列表"),
                ("公告管理", "公告"),
            ])
        )

    # 管理員專屬測試功能：台股個股 Top-5 ＋ ETF Top-3 波段選股週報（驗證後再決定是否對外開放）。
    if command in ("波段選股", "選股", "週報"):
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此功能目前為管理員測試中，尚未對外開放。", default_quick
        try:
            from swing_scanner import run_swing_scan, format_swing_report, load_universe_frames
            import swing_tracker

            scan = run_swing_scan()
            frames = load_universe_frames()
            try:
                _event_executor.submit(swing_tracker.sync, scan, frames)
            except Exception:
                logger.warning("波段選股背景紀錄績效排程失敗（不影響選股回傳）", exc_info=True)
            return format_swing_report(scan), build_quick([
                ("選股績效", "選股績效"),
                ("緊急檢查", "緊急檢查"),
                ("返回管理員選單", "管理員"),
            ])
        except Exception as exc:
            logger.exception("管理員波段選股掃描失敗")
            return f"波段選股掃描暫時失敗：{type(exc).__name__}，請稍後再試。", default_quick

    # 管理員專屬測試功能：查看波段選股前瞻實戰勝率、淨報酬與同期 0050 比較。
    if command in ("選股績效", "績效", "選股成績"):
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此功能目前為管理員測試中，尚未對外開放。", default_quick
        try:
            from swing_scanner import load_universe_frames
            import swing_tracker

            synced = swing_tracker.sync(None, load_universe_frames())
            return swing_tracker.format_scorecard(synced["records"], sheet_ok=synced["sheet_ok"]), build_quick([
                ("波段選股", "波段選股"),
                ("緊急檢查", "緊急檢查"),
                ("返回管理員選單", "管理員"),
            ])
        except Exception as exc:
            logger.exception("管理員選股績效查詢失敗")
            return f"選股績效讀取暫時失敗：{type(exc).__name__}，請稍後再試。", default_quick

    # 管理員專屬測試功能：盤前突發事件（黃燈）＋台股重點標的硬停損（紅燈）手動巡檢。
    if command in ("緊急檢查", "緊急預警"):
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此功能目前為管理員測試中，尚未對外開放。", default_quick
        try:
            from emergency_alert import check_emergency

            result = check_emergency(mode="all", force_report=True, respect_cooldown=False)
            return result["card"], build_quick([
                ("波段選股", "波段選股"),
                ("選股績效", "選股績效"),
                ("返回管理員選單", "管理員"),
            ])
        except Exception as exc:
            logger.exception("管理員緊急預警檢查失敗")
            return f"緊急預警檢查暫時失敗：{type(exc).__name__}，請稍後再試。", default_quick

    # 公告入口只提供操作說明；實際推播仍須明確輸入「公告確認 內容」。
    if command == "公告":
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此功能僅限管理員使用。", default_quick
        return (
            "📢 公告發送\n請輸入：公告確認 公告內容\n\n送出後會推播給有效客戶；停用客戶不會收到。請確認內容無誤再送出。",
            build_quick([("返回管理員選單", "管理員")])
        )

    # 管理員客戶管理：所有操作均再次驗證管理員身分，畫面僅顯示 LINE 名稱不暴露 UID。
    customer_page = re.fullmatch(r"客戶管理(?:\s+(\d+))?", text)
    customer_blocked_page = re.fullmatch(r"停用名單(?:\s+(\d+))?", text)
    customer_disable = re.fullmatch(r"客戶停用確認\s+(U[A-Za-z0-9]{9,})", text)
    customer_restore = re.fullmatch(r"客戶恢復確認\s+(U[A-Za-z0-9]{9,})", text)
    customer_delete_confirm = re.fullmatch(r"確認停用客戶\s+(U[A-Za-z0-9]{9,})", text)
    customer_restore_confirm = re.fullmatch(r"確認恢復客戶\s+(U[A-Za-z0-9]{9,})", text)
    if (customer_page or customer_blocked_page or customer_disable or customer_restore
            or customer_delete_confirm or customer_restore_confirm):
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此指令僅限管理員使用。", default_quick
        try:
            from google_sheet_registry import list_customers, delete_customer, restore_customer
            if customer_disable:
                uid = customer_disable.group(1)
                safe_name = get_line_display_name(uid) or "無法取得名稱"
                return (
                    f"⚠️ 確認停用這位客戶？\n客戶名稱：{safe_name}\n停用後會從有效名單及公告推播移除，且不會因再次傳訊而自動恢復。",
                    [
                        QuickReplyItem(action=PostbackAction(label="確認停用", data=f"adm|disable_ok|{uid}", display_text="確認停用")),
                        QuickReplyItem(action=MessageAction(label="取消", text="客戶管理")),
                    ],
                )
            if customer_restore:
                uid = customer_restore.group(1)
                safe_name = get_line_display_name(uid) or "無法取得名稱"
                return (
                    f"確認恢復這位客戶？\n客戶名稱：{safe_name}\n恢復後會重新加入有效名單及公告推播。",
                    [
                        QuickReplyItem(action=PostbackAction(label="確認恢復", data=f"adm|restore_ok|{uid}", display_text="確認恢復")),
                        QuickReplyItem(action=MessageAction(label="取消", text="停用名單")),
                    ],
                )
            if customer_delete_confirm:
                delete_customer(customer_delete_confirm.group(1))
                return "✅ 客戶已停用，已從有效客戶及公告推播名單移除。", build_quick([
                    ("客戶名單", "客戶管理"), ("停用名單", "停用名單")])
            if customer_restore_confirm:
                restore_customer(customer_restore_confirm.group(1))
                return "✅ 客戶已恢復，已重新加入有效客戶及公告推播名單。", build_quick([
                    ("客戶名單", "客戶管理"), ("停用名單", "停用名單")])

            data = list_customers()
            blocked_view = bool(customer_blocked_page)
            records = data["blocked_customers"] if blocked_view else data["customers"]
            match = customer_blocked_page or customer_page
            page = max(1, int(match.group(1) or 1))
            page_size = 8
            total_pages = max(1, (len(records) + page_size - 1) // page_size)
            page = min(page, total_pages)
            shown = records[(page - 1) * page_size:page * page_size]
            lines = [f"{'⛔ 已停用客戶' if blocked_view else '👥 有效客戶名單'}｜共 {len(records)} 位｜第 {page}/{total_pages} 頁"]
            quick_items = []
            # 每頁最多 8 位，平行取得 LINE 顯示名稱；失敗時不影響名單及管理操作。
            with ThreadPoolExecutor(max_workers=4) as executor:
                display_names = list(executor.map(get_line_display_name, shown))
            for offset, (uid, display_name) in enumerate(
                    zip(shown, display_names), start=(page - 1) * page_size + 1):
                safe_name = display_name or "無法取得名稱"
                lines.append(f"{offset}. {safe_name}")
                label = f"恢復 {offset}" if blocked_view else f"停用 {offset}"
                postback_data = f"adm|restore_ask|{uid}" if blocked_view else f"adm|disable_ask|{uid}"
                quick_items.append(
                    QuickReplyItem(
                        action=PostbackAction(label=label[:20], data=postback_data, display_text=label)
                    )
                )
            if not shown:
                lines.append("目前沒有客戶資料。")
            if page > 1:
                quick_items.append(
                    QuickReplyItem(action=MessageAction(label="上一頁", text=f"{'停用名單' if blocked_view else '客戶管理'} {page - 1}"))
                )
            if page < total_pages:
                quick_items.append(
                    QuickReplyItem(action=MessageAction(label="下一頁", text=f"{'停用名單' if blocked_view else '客戶管理'} {page + 1}"))
                )
            quick_items.append(
                QuickReplyItem(
                    action=MessageAction(
                        label="查看停用名單" if not blocked_view else "返回有效名單",
                        text="停用名單" if not blocked_view else "客戶管理",
                    )
                )
            )
            return "\n".join(lines), quick_items[:13]
        except Exception as exc:
            logger.exception("管理員客戶管理操作失敗")
            return f"客戶管理操作失敗：{type(exc).__name__}，請稍後再試。", default_quick

    # 客戶回饋：先輸入「回饋」，再輸入內容；管理指令只允許管理員使用。
    if command in ("回饋", "意見回饋", "feedback"):
        if not user_id:
            return "目前無法識別你的 LINE 帳號，請稍後再試。", default_quick
        with _feedback_pending_lock:
            _feedback_pending[user_id] = time.time()
        return "📝 請直接輸入你想提供的建議或遇到的問題（最多 2000 字）。\n輸入「取消回饋」可取消。", default_quick

    if command in ("取消回饋", "取消feedback"):
        if user_id:
            with _feedback_pending_lock:
                _feedback_pending.pop(user_id, None)
        return "已取消本次回饋。", default_quick

    admin_feedback_action = re.fullmatch(
        r"回饋(處理|評估|完成|不採用)\s+(FB-[A-Za-z0-9-]+)", text
    )
    feedback_list_commands = {
        "回饋列表": None, "回饋全部": None, "回饋待處理": "待處理",
        "回饋評估中": "評估中", "回饋已完成": "已完成", "回饋不採用": "不採用",
    }
    if command in feedback_list_commands or admin_feedback_action:
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此指令僅限管理員使用。", default_quick
        try:
            from google_sheet_registry import list_feedback, update_feedback

            def feedback_menu(records=None):
                items = [
                    ("待處理", "回饋待處理"), ("評估中", "回饋評估中"),
                    ("已完成", "回饋已完成"), ("不採用", "回饋不採用"),
                    ("全部", "回饋全部"),
                ]
                for record in (records or [])[:8]:
                    fid = str(record.get("feedbackId", "")).strip()
                    if fid.startswith("FB-"):
                        items.append((f"處理 {fid}", f"回饋處理 {fid}"))
                return build_quick(items[:13])

            if command in feedback_list_commands:
                records = list_feedback(100)
                wanted_status = feedback_list_commands[command]
                if wanted_status:
                    records = [item for item in records if item.get("status", "待處理") == wanted_status]
                elif command == "回饋列表":
                    records = records[:20]
                if not records:
                    return "目前沒有符合條件的客戶回饋。\n可點選下方按鈕切換回饋狀態。", feedback_menu()
                lines = ["📝 客戶回饋清單（最新在前）"]
                shown = records[:12]
                for item in shown:
                    lines.append(
                        f"\n{item.get('feedbackId', '')}｜{item.get('status', '待處理')}｜{item.get('createdAt', '')}\n"
                        f"分類：{item.get('category', '一般建議')}\n"
                        f"內容：{item.get('content', '')}\n"
                        f"備註：{item.get('adminNote', '') or '無'}"
                    )
                if len(records) > len(shown):
                    lines.append(f"\n目前顯示前 {len(shown)} 筆，共 {len(records)} 筆；可用下方狀態按鈕篩選。")
                return "\n".join(lines)[:4900], feedback_menu(shown)

            feedback_id = admin_feedback_action.group(2)
            action = admin_feedback_action.group(1)
            records = list_feedback(100)
            if action == "處理":
                item = next((row for row in records if row.get("feedbackId") == feedback_id), None)
                if not item:
                    return f"找不到回饋編號 {feedback_id}。", feedback_menu()
                detail = (
                    f"📝 回饋處理：{feedback_id}\n"
                    f"目前狀態：{item.get('status', '待處理')}\n"
                    f"提交時間：{item.get('createdAt', '')}\n"
                    f"分類：{item.get('category', '一般建議')}\n"
                    f"內容：{item.get('content', '')}\n"
                    f"備註：{item.get('adminNote', '') or '無'}\n\n"
                    "請直接點選要執行的狀態："
                )
                actions = [
                    ("設為評估中", f"回饋評估 {feedback_id}"),
                    ("標記已完成", f"回饋完成 {feedback_id}"),
                    ("標記不採用", f"回饋不採用 {feedback_id}"),
                    ("返回回饋列表", "回饋列表"),
                ]
                return detail[:4900], build_quick(actions)

            status_map = {"評估": "評估中", "完成": "已完成", "不採用": "不採用"}
            new_status = status_map[action]
            update_feedback(feedback_id, new_status)
            return f"✅ 已更新 {feedback_id}：{new_status}。", feedback_menu()
        except Exception as exc:
            logger.exception("管理員回饋操作失敗")
            return f"回饋操作失敗：{type(exc).__name__}，請檢查 Render Logs。", default_quick

    # 若使用者正在提交回饋，下一則文字會作為回饋內容。
    if user_id:
        with _feedback_pending_lock:
            pending_at = _feedback_pending.get(user_id)
            if pending_at and time.time() - pending_at > _FEEDBACK_PENDING_TTL:
                _feedback_pending.pop(user_id, None)
                pending_at = None
            if pending_at:
                _feedback_pending.pop(user_id, None)
        if pending_at:
            if len(text) > 2000:
                with _feedback_pending_lock:
                    _feedback_pending[user_id] = time.time()
                return "回饋內容超過 2000 字，請縮短後重新輸入，或輸入「取消回饋」。", default_quick
            try:
                from google_sheet_registry import add_feedback
                result = add_feedback(user_id, text)
                return f"✅ 回饋已收到！\n回饋編號：{result['feedbackId']}\n感謝你協助改善川投顧。", default_quick
            except Exception as exc:
                logger.exception("客戶回饋儲存失敗")
                return f"回饋儲存失敗：{type(exc).__name__}。請稍後重新輸入「回饋」。", default_quick

    # 管理員公告：僅允許 ADMIN_USER_ID 發送，指令格式「公告確認 內容」
    if text.startswith("公告確認 "):
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此指令僅限管理員使用。", default_quick
        announcement = text[len("公告確認 "):].strip()
        if not announcement:
            return "公告內容不可為空。", default_quick
        if len(announcement) > 4500:
            return "公告內容過長，請控制在 4500 字以內。", default_quick
        try:
            from google_sheet_registry import get_customer_list_details
            list_details = get_customer_list_details()
            recipients = list_details["user_ids"]
            total_rows = list_details["total_rows"]
            invalid_count = list_details["invalid_count"]
            duplicate_count = list_details["duplicate_count"]

            logger.info(
                "公告名單讀取完成：試算表UID列數=%d，有效唯一UID=%d，格式無效=%d，重複=%d",
                total_rows, len(recipients), invalid_count, duplicate_count
            )
            if not recipients:
                logger.warning("公告未推播：有效唯一UID為 0")
                return "客戶名單目前沒有有效 UID，未發送公告。", default_quick

            # 僅記錄不可逆的 UID 指紋，供管理員比對名單；不把完整 LINE UID 寫入 Render。
            recipient_fingerprints = {
                hashlib.sha256(
                    (LINE_CHANNEL_SECRET + "\\0" + uid).encode("utf-8")
                ).hexdigest()[:16]: uid
                for uid in recipients
            }
            for fingerprint in recipient_fingerprints:
                logger.info("公告收件名單 UID 指紋：%s", fingerprint)

            message = TextMessage(text=announcement)
            accepted_count = 0
            failed_count = 0
            batch_count = 0
            with ApiClient(configuration) as api_client:
                api = MessagingApi(api_client)
                for batch_number, start in enumerate(range(0, len(recipients), 500), start=1):
                    batch = recipients[start:start + 500]
                    batch_count += 1
                    try:
                        response = api.multicast(
                            MulticastRequest(to=batch, messages=[message])
                        )
                        accepted_count += len(batch)
                        response_messages = getattr(response, "sent_messages", None)
                        response_message_count = (
                            len(response_messages)
                            if isinstance(response_messages, (list, tuple))
                            else None
                        )
                        logger.info(
                            "公告批次 API 已接受：批次=%d，批次收件人=%d，回應訊息數=%s",
                            batch_number, len(batch),
                            response_message_count if response_message_count is not None else "未提供"
                        )
                    except Exception as batch_exc:
                        failed_count += len(batch)
                        logger.exception(
                            "公告批次 API 呼叫失敗：批次=%d，批次收件人=%d，錯誤類型=%s",
                            batch_number, len(batch), type(batch_exc).__name__
                        )

            logger.info(
                "公告推播請求統計：名單有效UID=%d，批次=%d，API接受批次涵蓋UID=%d，失敗批次涵蓋UID=%d",
                len(recipients), batch_count, accepted_count, failed_count
            )
            if failed_count:
                return (
                    f"公告推播部分失敗。名單 {len(recipients)} 位；"
                    f"LINE API 接受請求涵蓋 {accepted_count} 位；"
                    f"失敗批次涵蓋 {failed_count} 位。請查看 Render 紀錄。",
                    default_quick
                )
            return (
                f"公告已送出 LINE API。名單 {len(recipients)} 位；"
                f"API 接受請求涵蓋 {accepted_count} 位。"
                "注意：API 接受不等於每位使用者已實際收到。",
                default_quick
            )
        except Exception as exc:
            logger.exception("管理員公告推播失敗")
            return f"公告推播失敗：{type(exc).__name__}，請檢查系統紀錄。", default_quick

    if command in ("新聞", "財經新聞", "news"):
        return query_news(), default_quick

    if command in ("我的id", "myid", "id"):
        if not user_id:
            return "目前無法取得你的 LINE ID，請在一對一聊天室輸入「我的ID」。", default_quick
        return (
            "🆔 你的 LINE ID：\n"
            f"{user_id}\n\n"
            "想訂閱每天早上的財經新聞，請把這串 ID 傳給管理員加入名單。"
        ), default_quick

    if command in ("選單", "菜單", "menu", "help", "幫助", "說明", "功能", "功能說明", "功能指南", "指南", "功能選單", "完整選單", "使用說明"):
        return help_text(), default_quick

    if command in ("其他資訊", "其他", "other_info"):
        return other_info_text(), default_quick

    # 波段市場訊號分析：先讓使用者選擇持有狀態，再產生對應操作評分。
    analysis_choice = re.fullmatch(r"分析(持有|未持有)\s+([\w.^=_-]{1,20})", text, flags=re.IGNORECASE)
    if analysis_choice and valid_target(analysis_choice.group(2)):
        try:
            analysis_symbol = analysis_choice.group(2)
            if re.search(r"[\u4e00-\u9fff]", analysis_symbol):
                analysis_symbol = resolve_tw_stock_code(analysis_symbol)
                if not analysis_symbol:
                    return f"找不到「{analysis_choice.group(2)}」的台股代號，請確認公司名稱。", default_quick
            position = "held" if analysis_choice.group(1) == "持有" else "unheld"
            is_admin_user = bool(
                ADMIN_USER_ID and user_id and hmac.compare_digest(user_id, ADMIN_USER_ID)
            )
            result = run_market_analysis(analysis_symbol)
            return format_market_analysis(
                result, position=position, show_trade_plan=is_admin_user
            ), default_quick
        except Exception as exc:
            logger.exception("市場分析失敗")
            return f"市場分析暫時失敗：{type(exc).__name__}。請稍後再試。", default_quick

    analysis_match = re.fullmatch(r"分析\s+([\w.^=_-]{1,20})", text, flags=re.IGNORECASE)
    if analysis_match and valid_target(analysis_match.group(1)):
        analysis_symbol = analysis_match.group(1)
        if re.search(r"[\u4e00-\u9fff]", analysis_symbol):
            analysis_symbol = resolve_tw_stock_code(analysis_symbol)
            if not analysis_symbol:
                return f"找不到「{analysis_match.group(1)}」的台股代號，請確認公司名稱。", default_quick
        choice_quick = build_quick([
            ("已經持有", f"分析持有 {analysis_symbol}"),
            ("尚未持有", f"分析未持有 {analysis_symbol}"),
        ])
        return (
            f"準備分析 {analysis_symbol}。請先選擇目前的持有狀態：",
            choice_quick,
        )

    # 全市場 法人／外資／投信 買超、賣超前五名
    if command in RANK_COMMANDS:
        kind, side = RANK_COMMANDS[command]
        return query_top_institutional(side, kind), chip_quick()
    if command in ("三大法人", "三大法人買賣超", "三大法人買超賣超", "法人動向"):
        return query_market_summary(), chip_quick()
    if command in ("籌碼", "法人"):
        return "查個股請輸入「籌碼 2330」，或點下方按鈕看全市場法人買賣超。", chip_quick()

    # 各國指數總覽（美股、亞股、全球指數）與台指期
    if command in INDEX_GROUP_ALIASES:
        return query_index_overview(INDEX_GROUP_ALIASES[command]), index_quick()
    if command in FUTURES_ALIASES:
        return query_futures(), index_quick()

    # 黃金、外匯、比特幣、單一指數：先顯示今日漲跌，下方給時間單位按鈕
    if command in ASSET_ALIASES:
        return query_today(text), period_quick(alias_for(text))

    # 自訂日期（有給日期）
    custom_match = re.fullmatch(
        r"自訂\s+(\S+)\s+(\d{4}-\d{2}-\d{2})\s+(\d{4}-\d{2}-\d{2})", text
    )
    if custom_match and valid_target(custom_match.group(1)):
        token = custom_match.group(1)
        return (
            query_custom_period(token, custom_match.group(2), custom_match.group(3)),
            period_quick(alias_for(token), include_today=True),
        )

    # 自訂日期（只有代碼：提示輸入格式）
    custom_prompt_match = re.fullmatch(r"自訂\s+(\S+)", text)
    if custom_prompt_match and valid_target(custom_prompt_match.group(1)):
        token = custom_prompt_match.group(1)
        return custom_period_prompt(token), period_quick(alias_for(token), include_today=True)

    # 籌碼
    chip_match = re.fullmatch(r"(?:籌碼|法人|三大法人)\s+(\S+)", text, flags=re.IGNORECASE)
    if chip_match:
        return query_institutional(chip_match.group(1)), chip_quick()

    # 外資持股
    foreign_match = re.fullmatch(r"外資\s+(\S+)", text)
    if foreign_match:
        return query_foreign_shareholding(foreign_match.group(1)), default_quick

    # 本益比
    pe_match = re.fullmatch(r"(?:本益比|估值|EPS)\s+(\S+)", text, flags=re.IGNORECASE)
    if pe_match:
        return query_valuation(pe_match.group(1)), default_quick

    if text in ("本益比", "估值", "EPS", "eps"):
        return query_valuation("2330"), default_quick

    # 歷史
    history_match = re.fullmatch(r"歷史\s+(\S+)", text)
    if history_match and valid_target(history_match.group(1)):
        token = history_match.group(1)
        return query_period(token, "一個月"), period_quick(alias_for(token), include_today=True)

    # 期間查詢（股票、ETF、黃金、外匯、比特幣都適用）
    period_match = re.fullmatch(rf"(\S+)\s+({PERIOD_WORDS})", text, flags=re.IGNORECASE)
    if period_match and valid_target(period_match.group(1)):
        token = period_match.group(1)
        return (
            query_period(token, period_match.group(2)),
            period_quick(alias_for(token), include_today=True),
        )

    # 即時股價（股票或 ETF，大小寫皆可，不用加 .TW）
    if SYMBOL_RE.fullmatch(text) or (
        re.fullmatch(r"[\u4e00-\u9fff]{2,16}", text) and valid_target(text)
    ):
        if command in ("hi", "hello", "start", "開始"):
            return help_text(), default_quick
        return query_today(text), period_quick(alias_for(text))

    return "看不懂這個指令，請輸入「選單」查看完整功能。", default_quick


# ==================================================
# 11.5 使用紀錄：誰查了什麼（寫進 Logs，可選擇推播給管理員）
# ==================================================

def get_display_name(user_id):
    """用 LINE 取得使用者的顯示名稱（快取 24 小時），取不到就用 ID 末四碼代替。"""
    if not user_id:
        return "未知使用者"

    key = ("display_name", user_id)
    hit = cache_get(key, 86400)
    if hit:
        return hit

    try:
        with ApiClient(configuration) as api_client:
            profile = MessagingApi(api_client).get_profile(user_id)
        name = profile.display_name or f"使用者{user_id[-4:]}"
        cache_set(key, name)
        return name
    except Exception as exc:
        logger.warning("取得使用者名稱失敗：%s", exc)
        return f"使用者{user_id[-4:]}"


def record_usage(user_id, text):
    """
    只將使用者操作摘要寫入 Render Logs。
    不再透過 LINE 推播給管理員，避免干擾管理員聊天室及消耗訊息額度。
    """
    try:
        name = get_display_name(user_id)
        description, _ = describe_command(text)
        line = f"{name} {description}"
        logger.info("📝 使用紀錄：%s", line)
    except Exception:
        logger.exception("使用紀錄失敗")


# ==================================================
# 12. LINE Webhook
# ==================================================

@app.route("/", methods=["GET"])
def home():
    return "川投顧 LINE Bot is running."


def _is_valid_cron_request():
    """優先驗證 X-Cron-Secret 或 Authorization Bearer Header，減少密鑰出現在存取日誌。

    為相容既有排程，仍暫時支援 ?key= 查詢參數，但會記錄提醒建議改用 Header。
    """
    if not CRON_SECRET:
        return False

    header_key = (request.headers.get("X-Cron-Secret") or "").strip()
    if not header_key:
        auth = (request.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            header_key = auth[7:].strip()

    if header_key:
        return hmac.compare_digest(header_key.encode("utf-8"), CRON_SECRET.encode("utf-8"))

    query_key = request.args.get("key", "")
    if query_key and hmac.compare_digest(query_key.encode("utf-8"), CRON_SECRET.encode("utf-8")):
        logger.warning("排程端點仍使用 URL 查詢參數傳遞 CRON_SECRET，建議改為 X-Cron-Secret Header")
        return True
    return False


@app.route("/push_news", methods=["GET", "POST"])
def push_news_route():
    """給排程（例如 cron-job.org）每天早上呼叫；建議以 X-Cron-Secret Header 傳遞 CRON_SECRET。"""
    if not _is_valid_cron_request():
        abort(403)
    try:
        return push_news()
    except LineQuotaExceededError as exc:
        return str(exc), 429
    except Exception:
        logger.exception("新聞推播失敗")
        abort(500)


def _push_to_admin(content):
    """Push a single message strictly to ADMIN_USER_ID (never to regular customers)."""
    if not ADMIN_USER_ID:
        raise RuntimeError("尚未設定 ADMIN_USER_ID，無法推播管理員通知")
    message = build_message(content)
    with ApiClient(configuration) as api_client:
        api = MessagingApi(api_client)
        try:
            api.push_message(PushMessageRequest(to=ADMIN_USER_ID, messages=[message]))
        except Exception as exc:
            status = getattr(exc, "status", None)
            if status is None:
                status = getattr(exc, "status_code", None)
            if status == 429:
                logger.warning("LINE 管理員推播已達本月額度上限（HTTP 429）")
                raise LineQuotaExceededError(
                    "LINE 官方帳號本月推播額度已達上限（HTTP 429），本次未推播。"
                ) from None
            raise


@app.route("/push_swing", methods=["GET", "POST"])
def push_swing_route():
    """管理員專用排程：每週推送台股個股 Top-5 ＋ ETF Top-3 波段選股週報給 ADMIN_USER_ID。"""
    if not _is_valid_cron_request():
        abort(403)
    if not ADMIN_USER_ID:
        return {"status": "error", "message": "ADMIN_USER_ID 未設定，未推播。"}, 400
    try:
        from swing_scanner import run_swing_scan, format_swing_report, load_universe_frames
        import swing_tracker

        scan = run_swing_scan(force_refresh=True)
        tracked = {"new_count": 0, "changed_count": 0, "sheet_ok": False}
        try:
            tracked = swing_tracker.sync(scan, load_universe_frames())
        except Exception:
            logger.warning("排程波段週報自動紀錄績效失敗", exc_info=True)
        _push_to_admin(format_swing_report(scan))
        return {
            "status": "success",
            "as_of": scan["as_of"],
            "market_bull": scan["market_bull"],
            "top_stocks": [item["code"] for item in scan["top_stocks"]],
            "top_etfs": [item["code"] for item in scan["top_etfs"]],
            "tracked_new": tracked.get("new_count", 0),
            "tracked_sheet_ok": tracked.get("sheet_ok", False),
            "sent_to": "admin_only",
        }
    except LineQuotaExceededError as exc:
        return {"status": "quota_exceeded", "message": str(exc)}, 429
    except Exception as exc:
        logger.exception("管理員波段週報推播失敗")
        return {"status": "error", "error": type(exc).__name__}, 500


@app.route("/sync_swing", methods=["GET", "POST"])
def sync_swing_route():
    """靜音排程端點：台股開盤自動分析記帳（mode=open）或收盤結算（mode=settle），不推播 LINE。"""
    if not _is_valid_cron_request():
        abort(403)

    mode = (request.args.get("mode", "open") or "open").strip().lower()
    if mode not in ("open", "settle"):
        mode = "open"
    force = request.args.get("force", "").lower() in ("1", "true", "yes")

    try:
        if not force:
            from twse_calendar import check_twse_trading_day

            day_check = check_twse_trading_day()
            if not day_check["is_trading_day"]:
                return {
                    "status": "skipped",
                    "skipped": True,
                    "reason": day_check["reason"],
                    "date": day_check["date"],
                    "calendar_source": day_check["source"],
                    "mode": mode,
                    "sent": False,
                }

        from swing_scanner import run_swing_scan, format_swing_report, load_universe_frames
        import swing_tracker

        scan = run_swing_scan(force_refresh=True)
        frames = load_universe_frames()
        tracked = {"records": [], "new_count": 0, "changed_count": 0, "sheet_ok": False}
        try:
            tracked = swing_tracker.sync(scan if mode == "open" else None, frames)
        except Exception:
            logger.warning("靜音排程自動紀錄績效失敗", exc_info=True)

        def _pick_summary(item):
            return {
                "code": item["code"],
                "name": item["name"],
                "is_etf": item["is_etf"],
                "as_of": item["as_of"],
                "close": item["close"],
                "entry_low": item["entry_low"],
                "entry_high": item["entry_high"],
                "stop_loss": item["stop_loss"],
                "target_1": item["target_1"],
                "atr14": item["atr14"],
                "ma60": item["ma60"],
                "ret60_pct": item["ret60_pct"],
                "rs_score": item["rs_score"],
            }

        report = format_swing_report(scan)
        return {
            "status": "success",
            "mode": mode,
            "as_of": scan["as_of"],
            "market_bull": scan["market_bull"],
            "benchmark": {
                "code": "0050",
                "as_of": scan["benchmark"]["as_of"],
                "close": scan["benchmark"]["close"],
                "ma60": scan["benchmark"]["ma60"],
                "day_ret_pct": scan["benchmark"]["day_ret_pct"],
                "days_below_ma60": scan["benchmark"]["days_below_ma60"],
            },
            "top_stocks": [_pick_summary(item) for item in scan["top_stocks"]],
            "top_etfs": [_pick_summary(item) for item in scan["top_etfs"]],
            "weak_alerts": [
                {"code": i["code"], "name": i["name"], "close": i["close"], "reasons": i["weak_reasons"]}
                for i in scan["weak_alerts"]
            ],
            "stale_codes": scan.get("stale_codes") or [],
            "tracked_new": tracked.get("new_count", 0),
            "tracked_changed": tracked.get("changed_count", 0),
            "tracked_sheet_ok": tracked.get("sheet_ok", False),
            "stats": swing_tracker.compute_stats(tracked.get("records") or []),
            "report_text": report["text"],
            "sent": False,
        }
    except Exception as exc:
        logger.exception("靜音波段同步端點執行失敗")
        return {"status": "error", "error": type(exc).__name__}, 500


@app.route("/check_emergency", methods=["GET", "POST"])
def check_emergency_route():
    """管理員專用緊急預警排程（mode=premarket|close_stop|all）；非台股開盤日自動略過，沒出大事時靜音不發 LINE。"""
    if not _is_valid_cron_request():
        abort(403)
    if not ADMIN_USER_ID:
        return {"status": "error", "message": "ADMIN_USER_ID 未設定，未推播。"}, 400

    mode = request.args.get("mode", "all")
    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    try:
        if not force:
            from twse_calendar import check_twse_trading_day

            day_check = check_twse_trading_day()
            if not day_check["is_trading_day"]:
                return {
                    "status": "skipped",
                    "skipped": True,
                    "reason": day_check["reason"],
                    "date": day_check["date"],
                    "calendar_source": day_check["source"],
                    "mode": mode,
                    "triggered": False,
                    "sent": False,
                    "sent_to": "none",
                }

        from emergency_alert import check_emergency

        result = check_emergency(mode=mode, force_report=force, respect_cooldown=not force)
        if result["mode"] in ("close_stop", "all"):
            try:
                from swing_scanner import load_universe_frames
                import swing_tracker

                swing_tracker.sync(None, load_universe_frames())
            except Exception:
                logger.warning("尾盤排程自動更新選股績效失敗", exc_info=True)
        sent = False
        if result["should_send"]:
            _push_to_admin(result["card"])
            sent = True
        return {
            "status": "success",
            "mode": result["mode"],
            "level": result["level"],
            "triggered": result["triggered"],
            "sent": sent,
            "trigger_count": len(result["triggers"]),
            "sent_to": "admin_only" if sent else "none",
        }
    except LineQuotaExceededError as exc:
        return {"status": "quota_exceeded", "message": str(exc)}, 429
    except Exception as exc:
        logger.exception("管理員緊急預警檢查失敗")
        return {"status": "error", "error": type(exc).__name__}, 500


@app.route("/test_customer_list", methods=["GET"])
def test_customer_list_route():
    """管理者唯讀測試：只回報有效 UID 數量，不顯示 UID、不發送訊息。"""
    if not _is_valid_cron_request():
        abort(403)

    try:
        from google_sheet_registry import get_customer_ids

        recipients = get_customer_ids()
        return {
            "status": "success",
            "valid_unique_uid_count": len(recipients),
            "message": "僅讀取名單，未發送任何 LINE 訊息。"
        }
    except Exception as exc:
        logger.exception("客戶名單唯讀測試失敗")
        return {
            "status": "error",
            "error": type(exc).__name__,
            "message": "讀取失敗，未發送任何 LINE 訊息。"
        }, 500


@app.route("/test_announcement_dedupe", methods=["GET"])
def test_announcement_dedupe_route():
    """管理者防重複測試：只寫入測試紀錄，不讀取客戶名單、不發送 LINE 訊息。"""
    if not _is_valid_cron_request():
        abort(403)

    try:
        from google_sheet_registry import claim_announcement

        test_nonce = hashlib.sha256(str(time.time_ns()).encode("utf-8")).hexdigest()
        test_user_id = "U" + ("0" * 32)
        test_text = "川投顧防重複機制自動測試-" + test_nonce
        first_event_id = "dedupe-test-" + test_nonce
        second_event_id = "dedupe-test-content-" + test_nonce

        first_claim = claim_announcement(first_event_id, test_user_id, test_text)
        same_event_claim = claim_announcement(first_event_id, test_user_id, test_text)
        same_content_claim = claim_announcement(second_event_id, test_user_id, test_text)

        passed = (
            first_claim is True
            and same_event_claim is False
            and same_content_claim is False
        )
        return {
            "status": "success" if passed else "failed",
            "first_unique_event_claimed": first_claim,
            "same_event_rejected": same_event_claim is False,
            "same_content_with_new_event_rejected": same_content_claim is False,
            "line_messages_sent": 0,
            "note": "只新增測試紀錄至公告紀錄工作表；未讀取客戶名單、未發送 LINE 訊息。"
        }, (200 if passed else 500)
    except Exception as exc:
        logger.exception("公告防重複唯讀推播測試失敗")
        return {
            "status": "error",
            "error": type(exc).__name__,
            "line_messages_sent": 0,
            "note": "測試失敗，未發送 LINE 訊息。"
        }, 500


@app.route("/push_update", methods=["GET", "POST"])
def push_update_route():
    """舊版直接推播入口已停用，所有公告必須走 LINE 管理員指令與持久化防重複檢查。"""
    return {
        "status": "disabled",
        "message": "此舊版推播入口已停用；請使用 LINE 管理員指令，公告會先經過持久化防重複檢查。"
    }, 410


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)

    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        logger.warning("LINE 簽章驗證失敗")
        abort(400)
    except Exception:
        logger.exception("Webhook 處理失敗")
        abort(500)

    return "OK"


# LINE 的回覆權杖有時效，查詢拖太久就會失效（Invalid reply token）。
# 因此查詢交給背景執行緒，超過期限就先回覆，不讓使用者乾等。
REPLY_DEADLINE = 20
# Webhook 只負責驗證與排入背景工作，必須快速回 HTTP 200；
# 避免查詢或 LINE 回覆耗時，讓 LINE 判定逾時後重送同一事件。
_executor = ThreadPoolExecutor(max_workers=8)
_event_executor = ThreadPoolExecutor(max_workers=4)

# Webhook 防重複：避免 LINE 重送同一事件時再次執行指令。
# 管理員公告另以「管理員 ID + 公告內容」做短時間防重複。
# 注意：這是單一 Render process 的短期保護；跨重啟／多實例的持久化鎖需接資料庫。
_webhook_dedupe_lock = threading.Lock()
_webhook_event_seen = {}
_announcement_seen = {}
_WEBHOOK_DEDUPE_TTL = 10 * 60
_ANNOUNCEMENT_DEDUPE_TTL = 5 * 60
_DEDUPE_MAX_ITEMS = 5000


def _prune_dedupe_cache(cache, now, ttl):
    expired = [key for key, timestamp in cache.items() if now - timestamp > ttl]
    for key in expired:
        cache.pop(key, None)
    while len(cache) > _DEDUPE_MAX_ITEMS:
        cache.pop(next(iter(cache)))


def claim_webhook_event(event):
    """同一個 LINE webhook_event_id 在 TTL 內只允許處理一次。"""
    event_id = getattr(event, "webhook_event_id", None)
    if not event_id:
        return True
    now = time.time()
    with _webhook_dedupe_lock:
        _prune_dedupe_cache(_webhook_event_seen, now, _WEBHOOK_DEDUPE_TTL)
        if event_id in _webhook_event_seen:
            return False
        _webhook_event_seen[event_id] = now
        return True


def claim_admin_announcement(user_id, text):
    """阻擋管理員在短時間內重送完全相同的公告內容。"""
    digest = hashlib.sha256(
        (str(user_id) + "\\0" + text.strip()).encode("utf-8")
    ).hexdigest()
    now = time.time()
    with _webhook_dedupe_lock:
        _prune_dedupe_cache(_announcement_seen, now, _ANNOUNCEMENT_DEDUPE_TTL)
        if digest in _announcement_seen:
            return False
        _announcement_seen[digest] = now
        return True


@handler.add(MessageEvent, message=TextMessageContent)
def handle_message(event):
    """快速排入背景工作，讓 webhook 儘快回應 LINE。"""
    try:
        _event_executor.submit(_process_message_event, event)
    except Exception:
        # 不讓業務處理錯誤回傳 5xx，避免 LINE 重送造成副作用。
        logger.exception("LINE 訊息事件排程失敗")


def _is_admin_management_command(text):
    """Return True only for commands that a blocked administrator may still use."""
    value = str(text or "").strip()
    return bool(
        value in {"管理員", "公告", "波段選股", "選股", "週報", "選股績效", "績效", "選股成績", "緊急檢查", "緊急預警"}
        or re.fullmatch(r"客戶管理(?:\s+\d+)?", value)
        or re.fullmatch(r"停用名單(?:\s+\d+)?", value)
        or re.fullmatch(r"(?:客戶停用確認|客戶恢復確認|確認停用客戶|確認恢復客戶)\s+U[A-Za-z0-9]{9,}", value)
        or value in {"回饋列表", "回饋全部", "回饋待處理", "回饋評估中", "回饋已完成", "回饋不採用"}
        or re.fullmatch(r"回饋(?:處理|評估|完成|不採用)\s+FB-[A-Za-z0-9-]+", value)
        or value.startswith("公告確認 ")
    )


def _is_blocked_for_service(user_id):
    """Check the Google Sheets block list; fail closed if the check is unavailable."""
    if not user_id:
        return False
    try:
        from google_sheet_registry import is_customer_blocked
        return is_customer_blocked(user_id)
    except Exception:
        logger.exception("客戶停用狀態無法確認；基於安全原則拒絕一般服務")
        return True


def _process_message_event(event):
    user_text = event.message.text or ""
    user_id = getattr(event.source, "user_id", None)

    # LINE 重送相同 webhook_event_id 時，整個事件直接略過，避免公告再次執行。
    if not claim_webhook_event(event):
        logger.warning("忽略重複 LINE Webhook 事件")
        return

    is_admin = bool(
        user_id and ADMIN_USER_ID and hmac.compare_digest(user_id, ADMIN_USER_ID)
    )
    if _is_blocked_for_service(user_id) and not (
        is_admin and _is_admin_management_command(user_text)
    ):
        logger.info("停用客戶訊息已略過，未提供一般服務")
        return

    # 管理員公告必須先取得 Google 試算表的持久化鎖；失敗時採 fail-closed。
    if (
        is_admin
        and user_text.startswith("公告確認 ")
    ):
        announcement = user_text[len("公告確認 "):].strip()
        if not announcement:
            send_reply(event.reply_token, "公告內容不可為空。", quick_replies=quick_reply_items())
            return
        try:
            from google_sheet_registry import claim_announcement
            event_id = getattr(event, "webhook_event_id", None)
            claimed = claim_announcement(event_id, user_id, announcement)
        except Exception:
            logger.exception("公告持久化防重複檢查失敗；已阻止推播")
            send_reply(
                event.reply_token,
                "公告防重複紀錄目前無法確認，因此這次沒有發送公告。請稍後再試。",
                quick_replies=quick_reply_items(),
            )
            return
        if not claimed:
            logger.warning("Google 試算表已存在相同公告事件或近期公告")
            send_reply(
                event.reply_token,
                "這則公告已處理或正在處理，為避免重複推播，本次已取消。",
                quick_replies=quick_reply_items(),
            )
            return

    if user_id:
        _executor.submit(register_customer, user_id)

    # Separate command execution from LINE delivery. A Reply API failure (especially
    # Invalid reply token) must not trigger a second request with the same token.
    try:
        future = _executor.submit(handle_command, user_text, user_id=user_id)
        try:
            content, quick = future.result(timeout=REPLY_DEADLINE)
        except FutureTimeout:
            logger.warning("查詢超過 %d 秒，先回覆稍後再試", REPLY_DEADLINE)
            content, quick = SLOW_TEXT, quick_reply_items()
        except Exception as exc:
            logger.error("指令處理失敗（error=%s）", type(exc).__name__)
            content, quick = "系統暫時忙碌，請稍後再試。", quick_reply_items()

        try:
            send_reply(event.reply_token, content, quick_replies=quick)
        except Exception as exc:
            _log_reply_failure("message", exc)
    finally:
        record_usage(user_id, user_text)


def handle_postback_data(data, picked, user_id=None):
    """
    處理日期選擇器與管理員按鈕的回傳資料。回傳 (內容, 快速選單, 要記錄的文字或 None)。
    cs|代碼          ：使用者選好開始日期 -> 顯示選結束日期的卡片
    ce|代碼|開始日   ：使用者選好結束日期 -> 查詢並回覆
    adm|動作|UID     ：管理員停用／恢復客戶確認流程（僅限 ADMIN_USER_ID）
    """
    default_quick = quick_reply_items()
    parts = (data or "").split("|")

    if len(parts) == 3 and parts[0] == "adm":
        if not ADMIN_USER_ID or not user_id or not hmac.compare_digest(user_id, ADMIN_USER_ID):
            return "此操作僅限管理員使用。", default_quick, None
        sub_action, uid = parts[1], parts[2]
        if not re.fullmatch(r"U[A-Za-z0-9]{9,}", uid):
            return "客戶資料格式不正確，請重新開啟客戶管理。", default_quick, None
        try:
            from google_sheet_registry import delete_customer, restore_customer

            safe_name = get_line_display_name(uid) or "無法取得名稱"
            if sub_action == "disable_ask":
                return (
                    f"⚠️ 確認停用這位客戶？\n客戶名稱：{safe_name}\n停用後會從有效名單及公告推播移除，且不會因再次傳訊而自動恢復。",
                    [
                        QuickReplyItem(action=PostbackAction(label="確認停用", data=f"adm|disable_ok|{uid}", display_text="確認停用")),
                        QuickReplyItem(action=MessageAction(label="取消", text="客戶管理")),
                    ],
                    None,
                )
            if sub_action == "restore_ask":
                return (
                    f"確認恢復這位客戶？\n客戶名稱：{safe_name}\n恢復後會重新加入有效名單及公告推播。",
                    [
                        QuickReplyItem(action=PostbackAction(label="確認恢復", data=f"adm|restore_ok|{uid}", display_text="確認恢復")),
                        QuickReplyItem(action=MessageAction(label="取消", text="停用名單")),
                    ],
                    None,
                )
            if sub_action == "disable_ok":
                delete_customer(uid)
                return "✅ 客戶已停用，已從有效客戶及公告推播名單移除。", build_quick([
                    ("客戶名單", "客戶管理"), ("停用名單", "停用名單"),
                ]), None
            if sub_action == "restore_ok":
                restore_customer(uid)
                return "✅ 客戶已恢復，已重新加入有效客戶及公告推播名單。", build_quick([
                    ("客戶名單", "客戶管理"), ("停用名單", "停用名單"),
                ]), None
        except Exception as exc:
            logger.exception("管理員 Postback 客戶管理操作失敗")
            return f"客戶管理操作失敗：{type(exc).__name__}，請稍後再試。", default_quick, None
        return "這個操作已經失效，請重新輸入「管理員」。", default_quick, None

    if not picked or len(parts) < 2 or not valid_target(parts[1]):
        return "這個操作已經失效，請重新輸入「選單」。", default_quick, None

    action, token = parts[0], parts[1]
    quick = period_quick(alias_for(token), include_today=True)

    if action == "cs":
        return custom_picker_card(token, start=picked), quick, None

    if action == "ce" and len(parts) >= 3:
        start = parts[2]
        if picked <= start:
            warning = "結束日期要晚於開始日期，請重新選擇。"
            return custom_picker_card(token, start=start, warning=warning), quick, None
        return (
            query_custom_period(token, start, picked),
            quick,
            f"自訂 {token} {start} {picked}",
        )

    return "這個操作已經失效，請重新輸入「選單」。", default_quick, None


@handler.add(PostbackEvent)
def handle_postback(event):
    """快速排入背景工作，讓 webhook 儘快回應 LINE。"""
    try:
        _event_executor.submit(_process_postback_event, event)
    except Exception:
        logger.exception("LINE Postback 事件排程失敗")


def _process_postback_event(event):
    if not claim_webhook_event(event):
        logger.warning("忽略重複 LINE Postback 事件")
        return
    user_id = getattr(event.source, "user_id", None)
    data = event.postback.data or ""
    is_admin = bool(
        user_id and ADMIN_USER_ID and hmac.compare_digest(user_id, ADMIN_USER_ID)
    )
    if _is_blocked_for_service(user_id) and not (is_admin and data.startswith("adm|")):
        logger.info("停用客戶 Postback 已略過，未提供一般服務")
        return
    if user_id:
        _executor.submit(register_customer, user_id)
    picked = (event.postback.params or {}).get("date")
    log_text = None
    try:
        future = _executor.submit(handle_postback_data, data, picked, user_id=user_id)
        try:
            content, quick, log_text = future.result(timeout=REPLY_DEADLINE)
        except FutureTimeout:
            logger.warning("日期查詢超過 %d 秒，先回覆稍後再試", REPLY_DEADLINE)
            content, quick, log_text = SLOW_TEXT, quick_reply_items(), None
        except Exception as exc:
            logger.error("日期查詢處理失敗（error=%s）", type(exc).__name__)
            content, quick, log_text = "系統暫時忙碌，請稍後再試。", quick_reply_items(), None

        try:
            send_reply(event.reply_token, content, quick_replies=quick)
        except Exception as exc:
            _log_reply_failure("postback", exc)
    finally:
        if log_text:
            record_usage(user_id, log_text)


# ==================================================
# 13. 啟動（正式環境請用：gunicorn app:app）
# ==================================================

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 10000)))
