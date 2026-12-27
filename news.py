"""
川投顧｜台股財經新聞模組

負責「抓新聞」和「產生 LINE 卡片」，不依賴 LINE SDK，可以單獨測試。
實際傳送（回覆、推播）由 app.py 處理。

新聞來源：Google 新聞 RSS，用 site: 指定各家財經媒體，只取標題與連結。
"""

import time
import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

TW_TZ = timezone(timedelta(hours=8))
COLOR_INFO = "#2C3E50"


# ==================================================
# 1. 新聞來源設定（想換媒體或關鍵字，改這裡就好）
# ==================================================

# (媒體名稱, Google 新聞搜尋語法)；when:1d 代表只找最近一天
NEWS_SOURCES = [
    ("鉅亨網", "site:news.cnyes.com 台股 when:1d"),
    ("經濟日報", "site:money.udn.com 台股 when:1d"),
    ("工商時報", "site:ctee.com.tw 台股 when:1d"),
    ("中央社", "site:cna.com.tw 台股 when:1d"),
]

PER_SOURCE = 1   # 每個媒體最多取幾則
TOTAL_LIMIT = 4  # 卡片最多顯示幾則
CACHE_SECONDS = 600


def _feed_url(query, lang="zh-TW"):
    locale = (
        "&hl=en-US&gl=US&ceid=US:en"
        if lang == "en-US"
        else "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    )
    return (
        "https://news.google.com/rss/search?q="
        + quote(query)
        + locale
    )


# ==================================================
# 2. 抓取新聞
# ==================================================

_cache = {"time": 0, "items": []}


def fetch_news():
    """回傳 [{'title': ..., 'link': ...}, ...]；單一來源失敗不影響其他來源。"""
    if _cache["items"] and time.time() - _cache["time"] < CACHE_SECONDS:
        return _cache["items"]

    items, seen = [], set()

    for source_name, query in NEWS_SOURCES:
        try:
            response = requests.get(
                _feed_url(query),
                timeout=10,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except Exception as exc:
            logger.warning("新聞來源讀取失敗（%s）：%s", source_name, exc)
            continue

        taken = 0
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if not title or not link.startswith("https://"):
                continue

            # 去掉標題尾端的「 - 媒體名稱」後再比對，避免同一則重複出現
            dedupe_key = title.rsplit(" - ", 1)[0]
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            items.append({"title": title, "link": link})
            taken += 1
            if taken >= PER_SOURCE:
                break

    items = items[:TOTAL_LIMIT]
    if items:
        _cache["time"] = time.time()
        _cache["items"] = items
    return items


# ==================================================
# 3. 產生卡片
# ==================================================

def news_card(items):
    """回傳 {'bubble': Flex 卡片, 'alt': 通知文字, 'text': 純文字備用版}。"""
    today = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    contents = []

    for i, item in enumerate(items):
        if i:
            contents.append({"type": "separator", "margin": "md"})
        contents.append({
            "type": "text",
            "text": f"{i + 1}. {item['title'][:90]}",
            "size": "sm",
            "wrap": True,
            "margin": "md",
            "color": "#1A5276",
            "action": {"type": "uri", "label": "閱讀", "uri": item["link"]},
        })

    contents.append({
        "type": "text",
        "text": "點標題閱讀全文｜來源：Google 新聞（鉅亨網、經濟日報、工商時報、中央社）",
        "size": "xs",
        "color": "#888888",
        "align": "center",
        "margin": "lg",
        "wrap": True,
    })

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": COLOR_INFO,
            "paddingAll": "lg",
            "contents": [
                {"type": "text", "text": "📰 台股財經新聞", "color": "#FFFFFF", "weight": "bold", "size": "xl"},
                {"type": "text", "text": today, "color": "#FFFFFF", "size": "sm", "margin": "sm"},
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "lg",
            "contents": contents,
        },
    }

    plain = [f"📰 台股財經新聞 {today}", "━━━━━━━━━━━━━━"]
    for i, item in enumerate(items):
        plain.append(f"{i + 1}. {item['title']}\n{item['link']}")

    return {
        "bubble": bubble,
        "alt": f"📰 台股財經新聞 {today}",
        "text": "\n\n".join(plain),
    }


def query_news():
    """給機器人指令用：回傳卡片，抓不到就回傳提示文字。"""
    items = fetch_news()
    if not items:
        return "📰 新聞暫時無法取得，請稍後再試。"
    return news_card(items)


# ==================================================
# 4. 推播名單
# ==================================================

def news_recipients():
    """每日新聞預設推播給 Google 試算表中所有有效、去重的川投顧客戶。

    名單讀取失敗時讓例外向上傳遞，由 /push_news 回報失敗並停止推播；
    不回退到手動環境變數名單，避免漏發或誤發。
    """
    from google_sheet_registry import get_customer_ids

    return get_customer_ids()


# ==================================================
# 個股新聞與國際總經新聞（AI 市場分析 v1）
# ==================================================
def _fetch_search_items(query, source_label, limit=5, lang="zh-TW"):
    """Google News RSS 搜尋；保留發布時間、連結與來源標籤。"""
    from email.utils import parsedate_to_datetime
    try:
        response = requests.get(_feed_url(query, lang=lang), timeout=12,
                                headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except Exception as exc:
        logger.warning("市場分析新聞讀取失敗（%s）：%s", source_label, exc)
        return []
    items, seen = [], set()
    now = datetime.now(TW_TZ)
    for node in root.iter("item"):
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        raw_date = (node.findtext("pubDate") or "").strip()
        if not title or not link.startswith("https://") or title in seen:
            continue
        seen.add(title)
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(TW_TZ)
            age = now - dt
            if age.total_seconds() < -3600 or age.days > 7:
                continue
            published = dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            continue
        items.append({"title": title, "link": link, "published": published,
                      "source": source_label})
        if len(items) >= limit:
            break
    return items


# 常見美股代碼對應公司名稱；名稱與代碼雙重查詢可降低同名誤配。
US_COMPANY_NAMES = {
    "AAPL": "Apple",
    "MSFT": "Microsoft",
    "NVDA": "NVIDIA",
    "AMZN": "Amazon",
    "GOOGL": "Alphabet",
    "GOOG": "Alphabet",
    "META": "Meta Platforms",
    "TSLA": "Tesla",
    "AVGO": "Broadcom",
    "AMD": "Advanced Micro Devices",
    "NFLX": "Netflix",
    "INTC": "Intel",
    "ORCL": "Oracle",
    "CRM": "Salesforce",
    "PLTR": "Palantir",
    "QQQ": "Invesco QQQ",
    "SPY": "SPDR S&P 500 ETF",
}


def _us_news_queries(token, company_name=None):
    """建立以美國主流財經媒體為主的個股新聞搜尋條件。"""
    identity = f'"{token}"'
    if company_name:
        identity = f'("{token}" OR "{company_name}")'
    return [
        f'site:reuters.com {identity} stock when:7d',
        f'site:finance.yahoo.com {identity} stock when:7d',
        f'site:cnbc.com {identity} stock when:7d',
        f'site:bloomberg.com {identity} stock when:7d',
    ]


def fetch_symbol_news(symbol, market="US", company_name=None):
    """取得近七日個股新聞；美股分來源搜尋，台股保留中英文代碼搜尋。"""
    token = str(symbol).strip().upper()
    if market == "TW":
        queries = [
            f'"{token}" 台股 when:7d',
            f'"{token}" 股價 when:7d',
        ]
        source_labels = ["Google News / 台灣財經媒體"]
    else:
        company_name = company_name or US_COMPANY_NAMES.get(token)
        queries = _us_news_queries(token, company_name)
        source_labels = ["Reuters", "Yahoo Finance", "CNBC", "Bloomberg"]

    results, seen = [], set()
    for index, query in enumerate(queries):
        label = source_labels[min(index, len(source_labels) - 1)]
        for item in _fetch_search_items(query, f"Google News / {label}", limit=3):
            # Keep source diversity but remove repeated syndicated headlines.
            key = item["title"].casefold().strip()
            if key not in seen:
                seen.add(key)
                results.append(item)
        if len(results) >= 8:
            break
    return results[:8]


def fetch_macro_news():
    """國際總經近七日新聞；保留發布時間及來源。"""
    queries = [
        "Federal Reserve inflation interest rates economy when:7d",
        "global economy oil geopolitics central banks when:7d",
    ]
    results, seen = [], set()
    for query in queries:
        for item in _fetch_search_items(query, "Google News / 國際總經", limit=3):
            if item["title"] not in seen:
                seen.add(item["title"])
                results.append(item)
        if len(results) >= 4:
            break
    return results[:4]
