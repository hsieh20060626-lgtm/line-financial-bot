"""Google Apps Script bridge for the existing LINE customer spreadsheet.

The Apps Script deployment URL is supplied through GOOGLE_SHEET_WEB_APP_URL.
Legacy contracts:
  POST {"action": "add", "userId": "<LINE user id>"} registers a user.
  POST {"action": "get"} returns {"userIds": ["U...", ...]} for broadcasts.
"""
import logging
import os
import time
import threading

import requests

logger = logging.getLogger(__name__)

# 每位 UID 的停用狀態快取 24 小時，降低 Apps Script／Google 試算表請求量。
_BLOCK_STATUS_CACHE_TTL = 24 * 60 * 60
_block_status_cache = {}
_block_status_cache_lock = threading.Lock()

# 已驗證存在於試算表的 UID 快取 12 小時，避免同一使用者連傳訊息時每則都打 Apps Script。
_REGISTERED_CACHE_TTL = 12 * 60 * 60
_registered_cache = {}
_registered_cache_lock = threading.Lock()


def invalidate_customer_block_cache(user_id):
    """管理員停用／恢復客戶成功後，立即清除該 UID 的本程序快取。"""
    if not isinstance(user_id, str):
        return
    uid = user_id.strip()
    with _block_status_cache_lock:
        _block_status_cache.pop(uid, None)
    with _registered_cache_lock:
        _registered_cache.pop(uid, None)


def _endpoint():
    endpoint = os.getenv("GOOGLE_SHEET_WEB_APP_URL", "").strip()
    if not endpoint:
        raise RuntimeError("GOOGLE_SHEET_WEB_APP_URL 未設定")
    return endpoint


def _api_payload(data):
    """Attach the shared Apps Script API secret; fail closed if it is missing."""
    secret = os.getenv("GOOGLE_SHEET_API_SECRET", "").strip()
    if not secret:
        raise RuntimeError("GOOGLE_SHEET_API_SECRET 未設定，已阻止試算表請求")
    return {**data, "apiSecret": secret}



def _log_apps_script_http_error(action, response):
    """Log sanitized HTTP metadata to diagnose Apps Script failures."""
    status = getattr(response, "status_code", None)
    headers = getattr(response, "headers", {}) or {}
    content_type = str(headers.get("Content-Type", ""))[:80]
    retry_after = str(headers.get("Retry-After", ""))[:40]
    response_url = str(getattr(response, "url", "") or "")
    try:
        from urllib.parse import urlsplit
        response_host = urlsplit(response_url).hostname or "unknown"
    except Exception:
        response_host = "unknown"

    body = " ".join(str(getattr(response, "text", "") or "").split())[:400]
    import re
    body = re.sub(r'(?i)(apiSecret["\\']?\\s*[:=]\\s*["\\']?)[^,"\\'\\s}]+', r'\\1[REDACTED]', body)
    body = re.sub(r'(?i)(access_token|channel_secret|authorization)(["\\']?\\s*[:=]\\s*["\\']?)[^,"\\'\\s}]+', r'\\1\\2[REDACTED]', body)
    body = re.sub(r'\\bU[A-Za-z0-9]{9,}\\b', '[LINE_UID]', body)
    logger.error(
        "Google Apps Script HTTP 失敗 action=%s status=%s host=%s content_type=%s retry_after=%s body=%s",
        action, status, response_host, content_type or "unknown",
        retry_after or "none", body or "[empty]",
    )

def register_customer(user_id, session=None):
    """Register/update a LINE user with bounded retries; failures stay non-fatal."""
    if not isinstance(user_id, str) or not user_id.strip():
        return False

    uid = user_id.strip()
    if session is None:
        now = time.monotonic()
        with _registered_cache_lock:
            cached_at = _registered_cache.get(uid)
            if cached_at is not None and now - cached_at < _REGISTERED_CACHE_TTL:
                return True
            if cached_at is not None:
                _registered_cache.pop(uid, None)

    # Prepare configuration once. Missing settings are not transient and should not be retried.
    try:
        endpoint = _endpoint()
        payload_data = _api_payload({"action": "add", "userId": uid})
    except RuntimeError as exc:
        logger.warning("Google 試算表客戶名單設定錯誤：%s", type(exc).__name__)
        return False

    client = session or requests
    max_attempts = 3  # initial attempt + at most 2 retries
    timeout_seconds = 15

    for attempt in range(1, max_attempts + 1):
        try:
            response = client.post(
                endpoint,
                json=payload_data,
                timeout=timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()

            if (
                not isinstance(payload, dict)
                or payload.get("status") != "success"
                or payload.get("verified") is not True
            ):
                logger.warning("Google 試算表客戶名單寫入未通過驗證")
                return False

            if payload.get("blocked") is True:
                logger.info("停用客戶再次傳訊，未重新加入客戶名單")
                return False
            if payload.get("added") is True:
                logger.info("Google 試算表客戶名單新增並驗證成功")
            else:
                logger.info("Google 試算表客戶 UID 已存在，讀取驗證成功")
            if session is None:
                now = time.monotonic()
                with _registered_cache_lock:
                    if len(_registered_cache) > 5000:
                        cutoff = now - _REGISTERED_CACHE_TTL
                        for key, created_at in list(_registered_cache.items()):
                            if created_at < cutoff:
                                _registered_cache.pop(key, None)
                        if len(_registered_cache) > 5000:
                            _registered_cache.clear()
                    _registered_cache[uid] = now
            return True

        except requests.HTTPError as exc:
            # Retry server-side errors only. Client errors (4xx) will not improve by retrying.
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            retryable = status_code is not None and status_code >= 500
            error_type = type(exc).__name__
        except (requests.Timeout, requests.ConnectionError, ValueError) as exc:
            retryable = True
            error_type = type(exc).__name__
        except requests.RequestException as exc:
            retryable = False
            error_type = type(exc).__name__

        if not retryable or attempt >= max_attempts:
            logger.warning(
                "Google 試算表客戶名單寫入失敗（嘗試 %d/%d）：%s",
                attempt, max_attempts, error_type,
            )
            return False

        delay_seconds = attempt  # 1 second before retry 2; 2 seconds before retry 3
        logger.warning(
            "Google 試算表客戶名單請求失敗，%d 秒後重試（下一次 %d/%d）：%s",
            delay_seconds, attempt + 1, max_attempts, error_type,
        )
        time.sleep(delay_seconds)

    return False


def get_customer_list_details(session=None):
    """Return valid unique UIDs and safe list statistics for broadcast auditing."""
    client = session or requests
    try:
        response = client.post(_endpoint(), json=_api_payload({"action": "get"}), timeout=8)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"Google 試算表名單讀取失敗：{type(exc).__name__}") from None

    if not isinstance(payload, dict) or not isinstance(payload.get("userIds"), list):
        raise RuntimeError("Google 試算表名單回傳格式不符，已停止推播")

    raw_ids = payload["userIds"]
    ids, seen = [], set()
    invalid_count = 0
    duplicate_count = 0
    for value in raw_ids:
        if not isinstance(value, str):
            invalid_count += 1
            continue
        uid = value.strip()
        if not uid.startswith("U") or len(uid) < 10:
            invalid_count += 1
            continue
        if uid in seen:
            duplicate_count += 1
            continue
        seen.add(uid)
        ids.append(uid)

    return {
        "user_ids": ids,
        "total_rows": len(raw_ids),
        "invalid_count": invalid_count,
        "duplicate_count": duplicate_count,
    }



def _valid_customer_ids(values):
    result, seen = [], set()
    for value in values:
        if isinstance(value, str):
            uid = value.strip()
            if uid.startswith("U") and len(uid) >= 10 and uid not in seen:
                result.append(uid)
                seen.add(uid)
    return result


def list_customers(session=None):
    """Return active and blocked LINE customer IDs; retry transient failures only."""
    client = session or requests
    try:
        endpoint = _endpoint()
        payload_data = _api_payload({"action": "list_customers"})
    except RuntimeError as exc:
        logger.error("客戶名單讀取設定錯誤：%s", type(exc).__name__)
        raise RuntimeError(f"客戶名單讀取失敗：{type(exc).__name__}") from None

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            response = client.post(endpoint, json=payload_data, timeout=8)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("status") != "success":
                message = str(payload.get("message", "unknown"))[:240] if isinstance(payload, dict) else "invalid JSON shape"
                logger.error("Google Apps Script 客戶名單 API 回傳錯誤 action=list_customers message=%s", message)
                raise RuntimeError("客戶管理服務回傳錯誤")
            if (not isinstance(payload.get("customers"), list)
                    or not isinstance(payload.get("blockedCustomers"), list)):
                logger.error("Google Apps Script 客戶名單 API 欄位格式錯誤")
                raise RuntimeError("客戶管理服務回傳格式錯誤")
            return {
                "customers": _valid_customer_ids(payload["customers"]),
                "blocked_customers": _valid_customer_ids(payload["blockedCustomers"]),
            }
        except requests.HTTPError as exc:
            response = getattr(exc, "response", None)
            _log_apps_script_http_error("list_customers", response)
            status = getattr(response, "status_code", None)
            retryable = status == 429 or (status is not None and status >= 500)
            error_type = type(exc).__name__
        except (requests.Timeout, requests.ConnectionError) as exc:
            retryable = True
            error_type = type(exc).__name__
            logger.warning("Google Apps Script 客戶名單連線失敗 action=list_customers attempt=%d/%d error=%s",
                           attempt, max_attempts, error_type)
        except requests.RequestException as exc:
            retryable = False
            error_type = type(exc).__name__
            logger.error("Google Apps Script 客戶名單請求失敗 action=list_customers error=%s", error_type)
        except (RuntimeError, ValueError) as exc:
            raise RuntimeError(f"客戶名單讀取失敗：{str(exc)[:120]}") from None

        if not retryable or attempt >= max_attempts:
            raise RuntimeError(f"客戶名單讀取失敗：{error_type}") from None
        delay = attempt
        logger.warning("Google Apps Script 客戶名單暫時性錯誤，%d 秒後重試（%d/%d）",
                       delay, attempt + 1, max_attempts)
        time.sleep(delay)

    raise RuntimeError("客戶名單讀取失敗：重試次數已用盡")


def is_customer_blocked(user_id, session=None):
    """Check block status with a 24-hour per-UID cache; lookup failures are not cached."""
    if not isinstance(user_id, str) or not user_id.startswith("U") or len(user_id) < 10:
        raise ValueError("LINE UID 格式不正確")

    uid = user_id.strip()
    now = time.monotonic()

    # 自訂 session（例如測試）不共用正式環境快取。
    if session is None:
        with _block_status_cache_lock:
            cached = _block_status_cache.get(uid)
            if cached and now - cached[0] < _BLOCK_STATUS_CACHE_TTL:
                return cached[1]
            if cached:
                _block_status_cache.pop(uid, None)

    # 沿用既有 Apps Script API，一次讀取名單後判斷並批次寫入快取，降低後續查詢量。
    data = list_customers(session=session)
    blocked_set = set(data["blocked_customers"])
    blocked = uid in blocked_set

    if session is None:
        with _block_status_cache_lock:
            # 控制快取大小，並順便清除過期項目。
            if len(_block_status_cache) > 5000:
                cutoff = time.monotonic() - _BLOCK_STATUS_CACHE_TTL
                for key, (created_at, _) in list(_block_status_cache.items()):
                    if created_at < cutoff:
                        _block_status_cache.pop(key, None)
                if len(_block_status_cache) > 5000:
                    _block_status_cache.clear()
            for active_uid in data["customers"]:
                _block_status_cache[active_uid] = (now, False)
            for blocked_uid in blocked_set:
                _block_status_cache[blocked_uid] = (now, True)
            _block_status_cache[uid] = (now, blocked)

    return blocked


def _customer_admin_action(action, user_id, session=None):
    if not isinstance(user_id, str) or not user_id.startswith("U") or len(user_id) < 10:
        raise ValueError("LINE UID 格式不正確")
    client = session or requests
    try:
        response = client.post(
            _endpoint(),
            json=_api_payload({"action": action, "userId": user_id.strip()}),
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"客戶狀態更新失敗：{type(exc).__name__}") from None
    result_key = "deleted" if action == "delete_customer" else "restored"
    if not isinstance(payload, dict) or payload.get("status") != "success" or payload.get(result_key) is not True:
        raise RuntimeError("客戶狀態更新未通過驗證")

    # 狀態變更成功後，立即讓本 Render 程序中的該 UID 快取失效。
    invalidate_customer_block_cache(user_id)
    return payload


def delete_customer(user_id, session=None):
    """Remove a customer from the active list and add them to the block list."""
    return _customer_admin_action("delete_customer", user_id, session=session)


def restore_customer(user_id, session=None):
    """Remove a customer from the block list and restore them to the active list."""
    return _customer_admin_action("restore_customer", user_id, session=session)


def get_customer_ids(session=None):
    """Backward-compatible helper returning only valid unique LINE IDs."""
    return get_customer_list_details(session=session)["user_ids"]


def claim_announcement(event_id, user_id, announcement_text, session=None):
    """Atomically claim an announcement in Google Sheets; fail closed on errors."""
    if not isinstance(user_id, str) or not user_id.startswith("U"):
        raise ValueError("管理員 UID 格式不正確")
    if not isinstance(announcement_text, str) or not announcement_text.strip():
        raise ValueError("公告內容不可為空")

    import hashlib
    event_id = str(event_id or "").strip()
    if not event_id:
        raise ValueError("缺少 LINE webhook event ID")

    announcement_key = hashlib.sha256(
        (user_id + "\\0" + announcement_text.strip()).encode("utf-8")
    ).hexdigest()

    client = session or requests
    try:
        response = client.post(
            _endpoint(),
            json=_api_payload({
                "action": "claim_announcement",
                "eventId": event_id,
                "announcementKey": announcement_key,
                "userId": user_id,
            }),
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(
            f"公告防重複紀錄服務無法確認：{type(exc).__name__}"
        ) from None

    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise RuntimeError("公告防重複紀錄服務回傳格式錯誤")
    return payload.get("claimed") is True


def add_feedback(user_id, content, category="一般建議", session=None):
    """Store a customer feedback item in the bound Google spreadsheet."""
    if not isinstance(user_id, str) or not user_id.startswith("U"):
        raise ValueError("LINE UID 格式不正確")
    content = str(content or "").strip()
    if not content or len(content) > 2000:
        raise ValueError("回饋內容需介於 1 至 2000 字")
    client = session or requests
    try:
        response = client.post(
            _endpoint(),
            json=_api_payload({
                "action": "add_feedback",
                "userId": user_id,
                "content": content,
                "category": str(category or "一般建議")[:40],
            }),
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"回饋儲存失敗：{type(exc).__name__}") from None
    if not isinstance(payload, dict) or payload.get("status") != "success" or not payload.get("feedbackId"):
        raise RuntimeError("回饋儲存服務回傳格式錯誤")
    return payload


def list_feedback(limit=20, session=None):
    """List recent feedback records. Caller must enforce administrator authorization."""
    client = session or requests
    try:
        response = client.post(
            _endpoint(),
            json=_api_payload({"action": "list_feedback", "limit": max(1, min(int(limit), 100))}),
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"回饋清單讀取失敗：{type(exc).__name__}") from None
    if not isinstance(payload, dict) or payload.get("status") != "success" or not isinstance(payload.get("feedbacks"), list):
        raise RuntimeError("回饋清單服務回傳格式錯誤")
    return payload["feedbacks"]


def update_feedback(feedback_id, status, note="", session=None):
    """Update a feedback status and optional administrator note."""
    allowed = {"待處理", "評估中", "已完成", "不採用"}
    feedback_id = str(feedback_id or "").strip()
    status = str(status or "").strip()
    if not feedback_id.startswith("FB-") or status not in allowed:
        raise ValueError("回饋編號或狀態不正確")
    client = session or requests
    try:
        response = client.post(
            _endpoint(),
            json=_api_payload({
                "action": "update_feedback",
                "feedbackId": feedback_id,
                "status": status,
                "adminNote": str(note or "")[:500],
            }),
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"回饋狀態更新失敗：{type(exc).__name__}") from None
    if not isinstance(payload, dict) or payload.get("status") != "success" or payload.get("updated") is not True:
        raise RuntimeError("找不到回饋編號，或更新服務回傳格式錯誤")
    return payload


def list_swing_picks(limit=300, session=None):
    """Read historical swing-scanner pick records from the bound Google spreadsheet."""
    client = session or requests
    try:
        response = client.post(
            _endpoint(),
            json=_api_payload({"action": "list_swing_picks", "limit": max(1, min(int(limit), 1000))}),
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"選股績效讀取失敗：{type(exc).__name__}") from None
    if not isinstance(payload, dict) or payload.get("status") != "success" or not isinstance(payload.get("records"), list):
        raise RuntimeError("選股績效服務回傳格式錯誤（請確認 Apps Script 已更新部署）")
    return payload["records"]


def upsert_swing_picks(records, session=None):
    """Insert or update swing-scanner pick records by pick_id in the bound spreadsheet."""
    if not isinstance(records, list) or not records:
        return {"status": "success", "inserted": 0, "updated": 0}
    client = session or requests
    try:
        response = client.post(
            _endpoint(),
            json=_api_payload({"action": "upsert_swing_picks", "records": records}),
            timeout=12,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"選股績效寫入失敗：{type(exc).__name__}") from None
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise RuntimeError("選股績效寫入服務回傳格式錯誤（請確認 Apps Script 已更新部署）")
    return payload
