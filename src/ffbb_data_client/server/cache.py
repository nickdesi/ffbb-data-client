"""Thread-safe bounded LRU caches, singleflight organisme lookup, and sanitized errors."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from typing import Any

from fastapi import HTTPException

from ..utils.secure_logging import get_request_id, get_secure_logger

logger = get_secure_logger("ffbb_data_client.api")


def _internal_error(context: str, exc: Exception) -> HTTPException:
    """Log full exception internally and return a sanitized HTTP 500 with request_id."""
    req_id = get_request_id()
    logger.error("%s: %s", context, exc, exc_info=True)
    suffix = f" (ref: {req_id})" if req_id else ""
    return HTTPException(status_code=500, detail=f"{context}{suffix}")


class LRUCache:
    """Thread-safe bounded LRU cache with TTL eviction using collections.OrderedDict."""

    def __init__(self, maxsize: int = 1024, default_ttl: float | None = 3600.0):
        self.maxsize = maxsize
        self.default_ttl = default_ttl
        self._lock = threading.RLock()
        self._cache: OrderedDict[Any, tuple[Any, float | None]] = OrderedDict()

    def get(self, key: Any, default: Any = None) -> Any:
        with self._lock:
            if key not in self._cache:
                return default
            val, expiry = self._cache[key]
            if expiry is not None and time.monotonic() > expiry:
                del self._cache[key]
                return default
            self._cache.move_to_end(key)
            return val

    def set(self, key: Any, value: Any, ttl: float | None = None) -> None:
        effective_ttl = ttl if ttl is not None else self.default_ttl
        expiry = time.monotonic() + effective_ttl if effective_ttl is not None else None
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = (value, expiry)
            if len(self._cache) > self.maxsize:
                self._cache.popitem(last=False)

    def __contains__(self, key: Any) -> bool:
        with self._lock:
            if key not in self._cache:
                return False
            _, expiry = self._cache[key]
            if expiry is not None and time.monotonic() > expiry:
                del self._cache[key]
                return False
            return True

    def __getitem__(self, key: Any) -> Any:
        with self._lock:
            if key not in self._cache:
                raise KeyError(key)
            val, expiry = self._cache[key]
            if expiry is not None and time.monotonic() > expiry:
                del self._cache[key]
                raise KeyError(key)
            self._cache.move_to_end(key)
            return val

    def __setitem__(self, key: Any, value: Any) -> None:
        self.set(key, value)


_org_cache = LRUCache(maxsize=256, default_ttl=1800.0)
_logo_cache = LRUCache(maxsize=512, default_ttl=3600.0)
_salle_cache = LRUCache(maxsize=512, default_ttl=3600.0)
_org_inflight: dict[tuple[int, int], asyncio.Task[Any]] = {}


def get_cached_organisme(client: Any, org_id: Any) -> Any:
    if not org_id:
        return None
    try:
        oid = int(org_id)
    except Exception:
        return None
    cached = _org_cache.get(oid)
    if cached is not None:
        return cached
    try:
        org = client.get_organisme(oid)
        if org:
            _org_cache.set(oid, org)
        return org
    except Exception:
        return None


async def get_cached_organisme_async(client: Any, org_id: Any) -> Any:
    if not org_id:
        return None
    try:
        oid = int(org_id)
    except Exception:
        return None
    cached = _org_cache.get(oid)
    if cached is not None:
        return cached

    key = (id(asyncio.get_running_loop()), oid)
    inflight = _org_inflight.get(key)
    if inflight is not None and not inflight.done():
        try:
            return await inflight
        except Exception:
            return None

    async def _fetch() -> Any:
        org = await client.get_organisme_async(oid)
        if org:
            _org_cache.set(oid, org)
        return org

    task = asyncio.create_task(_fetch())
    _org_inflight[key] = task
    try:
        return await task
    except Exception:
        return None
    finally:
        if _org_inflight.get(key) is task:
            _org_inflight.pop(key, None)
