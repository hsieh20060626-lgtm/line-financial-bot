"""Small process-local TTL cache shared by all market-data adapters.

The cache is intentionally in-memory: it reduces duplicate upstream requests
within each Render worker without introducing another service or dependency.
"""
from __future__ import annotations

import threading
import time
from typing import Any

_LOCK = threading.RLock()
_CACHE: dict[Any, tuple[float, Any, float | None]] = {}
_MAX_ITEMS = 1000


def get_cached(key: Any, ttl: float) -> tuple[bool, Any]:
    now = time.monotonic()
    with _LOCK:
        item = _CACHE.get(key)
        if item is None:
            return False, None
        created_at, value, item_ttl = item
        effective_ttl = min(ttl, item_ttl) if item_ttl is not None else ttl
        if now - created_at >= effective_ttl:
            _CACHE.pop(key, None)
            return False, None
        return True, value


def set_cached(key: Any, value: Any, ttl: float | None = None) -> None:
    with _LOCK:
        if len(_CACHE) >= _MAX_ITEMS:
            # Remove expired entries first; otherwise evict the oldest entries.
            now = time.monotonic()
            expired = [k for k, (created, _, _) in _CACHE.items()
                       if now - created >= 3600]
            for old_key in expired:
                _CACHE.pop(old_key, None)
            while len(_CACHE) >= _MAX_ITEMS:
                oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
                _CACHE.pop(oldest, None)
        _CACHE[key] = (time.monotonic(), value, ttl)


def yahoo_failure_ttl(
    exc: Exception,
    auth_ttl: float = 15 * 60,
    transient_ttl: float = 60,
) -> float:
    """Return a longer negative-cache window for Yahoo auth/rate-limit errors."""
    message = str(exc).lower()
    if any(
        marker in message
        for marker in (
            "invalid crumb",
            "unauthorized",
            "http 401",
            "http error 401",
            "401 client error",
            "http 429",
            "http error 429",
            "429 client error",
            "too many requests",
        )
    ):
        return auth_ttl
    return transient_ttl

