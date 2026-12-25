"""Taiwan Stock Exchange (TWSE) trading-day calendar guard.

Combines three layers so scheduled alerts never fire on non-trading days:
1. Weekend check (Saturday / Sunday in Asia/Taipei).
2. Built-in 2026-2027 official TWSE non-trading dates (national holidays,
   make-up holidays, and Lunar New Year settlement-only days).
3. Live TWSE `holidaySchedule` API (cached 24 hours) for 2028+ and any
   mid-year schedule updates, while properly ignoring TWSE's active trading
   milestone rows ("開始交易日" / "最後交易日").
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests

from shared_cache import get_cached, set_cached

logger = logging.getLogger(__name__)
TW_TZ = timezone(timedelta(hours=8))

TWSE_HOLIDAY_SCHEDULE_URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
_API_CACHE_TTL = 24 * 3600
_API_FAIL_TTL = 10 * 60

# Authoritative 2026-2027 TWSE non-trading dates (source: TWSE holidaySchedule).
# Excludes active trading milestone dates such as 開始交易日 / 最後交易日.
TWSE_KNOWN_HOLIDAYS: dict[str, str] = {
    # 2026 (民國 115 年)
    "2026-01-01": "中華民國開國紀念日",
    "2026-02-12": "市場無交易，僅辦理結算交割作業",
    "2026-02-13": "市場無交易，僅辦理結算交割作業",
    "2026-02-15": "農曆除夕及春節",
    "2026-02-16": "農曆除夕及春節",
    "2026-02-17": "農曆除夕及春節",
    "2026-02-18": "農曆除夕及春節",
    "2026-02-19": "農曆除夕及春節",
    "2026-02-20": "農曆除夕及春節（補假）",
    "2026-02-27": "和平紀念日（補假）",
    "2026-02-28": "和平紀念日",
    "2026-04-03": "兒童節及民族掃墓節（補假）",
    "2026-04-04": "兒童節及民族掃墓節",
    "2026-04-05": "兒童節及民族掃墓節",
    "2026-04-06": "兒童節及民族掃墓節（補假）",
    "2026-05-01": "勞動節",
    "2026-06-19": "端午節",
    "2026-09-25": "中秋節",
    "2026-09-28": "孔子誕辰紀念日／教師節",
    "2026-10-09": "國慶日（補假）",
    "2026-10-10": "國慶日",
    "2026-10-25": "臺灣光復暨金門古寧頭大捷紀念日",
    "2026-10-26": "臺灣光復暨金門古寧頭大捷紀念日（補假）",
    "2026-12-25": "行憲紀念日",
    # 2027 (民國 116 年)
    "2027-01-01": "中華民國開國紀念日",
    "2027-02-02": "市場無交易，僅辦理結算交割作業",
    "2027-02-03": "市場無交易，僅辦理結算交割作業",
    "2027-02-04": "農曆除夕及春節",
    "2027-02-05": "農曆除夕及春節",
    "2027-02-06": "農曆除夕及春節",
    "2027-02-07": "農曆除夕及春節",
    "2027-02-08": "農曆除夕及春節",
    "2027-02-09": "農曆除夕及春節（補假）",
    "2027-02-10": "農曆除夕及春節（補假）",
    "2027-02-28": "和平紀念日",
    "2027-03-01": "和平紀念日（補假）",
    "2027-04-04": "兒童節及民族掃墓節",
    "2027-04-05": "兒童節及民族掃墓節",
    "2027-04-06": "兒童節及民族掃墓節（補假）",
    "2027-04-30": "勞動節（補假）",
    "2027-05-01": "勞動節",
    "2027-06-09": "端午節",
    "2027-09-15": "中秋節",
    "2027-09-28": "孔子誕辰紀念日／教師節",
    "2027-10-10": "國慶日",
    "2027-10-11": "國慶日（補假）",
    "2027-10-25": "臺灣光復暨金門古寧頭大捷紀念日",
    "2027-12-24": "行憲紀念日（補假）",
    "2027-12-25": "行憲紀念日",
    "2027-12-31": "117年中華民國開國紀念日（補假）",
}

_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")


def _parse_twse_date(raw: Any) -> str | None:
    """Normalize TWSE date string (YYYY-MM-DD, YYYY/MM/DD, or ROC YYY/MM/DD)."""
    text = str(raw or "").strip()
    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return None
    m_roc = re.fullmatch(r"(\d{2,3})[-/](\d{1,2})[-/](\d{1,2})", text)
    if m_roc:
        year, month, day = int(m_roc.group(1)) + 1911, int(m_roc.group(2)), int(m_roc.group(3))
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return None
    return None


def _is_non_trading_schedule_entry(name: str) -> bool:
    """Return True if a TWSE holidaySchedule row represents a non-trading day.

    TWSE's schedule includes active trading milestones like "國曆新年開始交易日",
    "農曆春節前最後交易日", and "農曆春節後開始交易日" which ARE open trading days.
    Settlement-only days ("市場無交易，僅辦理結算交割作業") are non-trading days.
    """
    label = str(name or "").strip()
    if not label:
        return False
    if "無交易" in label or "結算交割" in label:
        return True
    if "開始交易" in label or "最後交易" in label:
        return False
    return True


def fetch_twse_holidays(year: int) -> dict[str, str] | None:
    """Fetch official non-trading dates for a year from TWSE holidaySchedule API.

    Returns {YYYY-MM-DD: name}, or None if the upstream API is unavailable.
    """
    cache_key = ("twse_holiday_schedule", int(year))
    found, cached = get_cached(cache_key, _API_CACHE_TTL)
    if found:
        return cached

    try:
        resp = requests.get(
            TWSE_HOLIDAY_SCHEDULE_URL,
            params={"date": f"{int(year)}0101", "response": "json"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=6,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logger.warning("證交所 holidaySchedule API 查詢失敗 (%s)：%s", year, type(exc).__name__)
        set_cached(cache_key, None, ttl=_API_FAIL_TTL)
        return None

    if str(payload.get("stat", "")).lower() != "ok":
        set_cached(cache_key, None, ttl=_API_FAIL_TTL)
        return None

    holidays: dict[str, str] = {}
    for row in payload.get("data") or []:
        if not isinstance(row, list) or len(row) < 2:
            continue
        iso = _parse_twse_date(row[0])
        name = str(row[1] or "").strip()
        if iso and _is_non_trading_schedule_entry(name):
            holidays[iso] = name

    set_cached(cache_key, holidays, ttl=_API_CACHE_TTL)
    return holidays


def _coerce_date(target_date: date | datetime | str | None) -> date:
    if target_date is None:
        return datetime.now(TW_TZ).date()
    if isinstance(target_date, datetime):
        if target_date.tzinfo is not None:
            return target_date.astimezone(TW_TZ).date()
        return target_date.date()
    if isinstance(target_date, date):
        return target_date
    parsed = _parse_twse_date(target_date)
    if parsed:
        return date.fromisoformat(parsed)
    raise ValueError(f"無效的日期格式：{target_date!r}")


def check_twse_trading_day(
    target_date: date | datetime | str | None = None,
    use_api: bool = True,
) -> dict[str, Any]:
    """Check whether `target_date` (default: today in Asia/Taipei) is a TWSE trading day."""
    d = _coerce_date(target_date)
    iso = d.isoformat()

    if d.weekday() >= 5:
        return {
            "is_trading_day": False,
            "date": iso,
            "reason": f"週末休市（星期{_WEEKDAY_ZH[d.weekday()]}）",
            "source": "weekday",
        }

    if iso in TWSE_KNOWN_HOLIDAYS:
        return {
            "is_trading_day": False,
            "date": iso,
            "reason": f"台股休市（{TWSE_KNOWN_HOLIDAYS[iso]}）",
            "source": "builtin_2026_2027",
        }

    api_holidays = fetch_twse_holidays(d.year) if use_api else None
    if api_holidays is not None:
        if iso in api_holidays:
            return {
                "is_trading_day": False,
                "date": iso,
                "reason": f"台股休市（{api_holidays[iso]}）",
                "source": "twse_api",
            }
        return {
            "is_trading_day": True,
            "date": iso,
            "reason": "台股正常開盤日",
            "source": "twse_api",
        }

    return {
        "is_trading_day": True,
        "date": iso,
        "reason": "台股正常開盤日（證交所 API 暫時無法連線，依內建行事曆放行）",
        "source": "builtin_fallback",
    }
