"""Thread-safe bounded LRU caches, singleflight organisme lookup, and sanitized errors."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from ..utils.secure_logging import get_request_id, get_secure_logger

logger = get_secure_logger("ffbb_data_client.api")

_PARIS_TZ = ZoneInfo("Europe/Paris")
# Heure d'ouverture du créneau de match par jour (vendredi=4 → dimanche=6) ;
# fin à minuit : 23:30 au plus tard + 30 min de saisie des scores.
_MATCH_START_HOURS = {4: 19, 5: 8, 6: 8}
_QUIET_MAX_S_MAXAGE = 6 * 3600
_QUIET_MIN_S_MAXAGE = 60
STATIC_ENTITY_CACHE_CONTROL = (
    "public, max-age=3600, s-maxage=21600, stale-while-revalidate=3600"
)
TEAMS_CACHE_CONTROL = STATIC_ENTITY_CACHE_CONTROL
DEGRADED_CACHE_CONTROL = "public, max-age=60, s-maxage=300"
NOT_FOUND_CACHE_CONTROL = "public, max-age=300, s-maxage=3600"


def _next_match_window_start(now: datetime) -> datetime:
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in range(8):
        day = midnight + timedelta(days=offset)
        hour = _MATCH_START_HOURS.get(day.weekday())
        if hour is not None and day.replace(hour=hour) > now:
            return day.replace(hour=hour)
    raise AssertionError("unreachable: weekly match window")


def match_aware_cache_control(
    live_max_age: int, live_s_maxage: int, now: datetime | None = None
) -> str:
    """Cache court pendant les créneaux de match, long hors créneau.

    Hors créneau, le cache CDN expire au plus tard à l'ouverture du prochain créneau.
    """
    now = (now or datetime.now(_PARIS_TZ)).astimezone(_PARIS_TZ)
    start_hour = _MATCH_START_HOURS.get(now.weekday())
    if start_hour is not None and now.hour >= start_hour:
        return (
            f"public, max-age={live_max_age}, s-maxage={live_s_maxage}, "
            "stale-while-revalidate=60"
        )
    next_start = _next_match_window_start(now)
    until_window = int(
        (
            next_start.astimezone(timezone.utc) - now.astimezone(timezone.utc)
        ).total_seconds()
    )
    s_maxage = max(_QUIET_MIN_S_MAXAGE, min(until_window, _QUIET_MAX_S_MAXAGE))
    max_age = min(900, s_maxage)
    swr = max(0, min(600, until_window - s_maxage))
    header = f"public, max-age={max_age}, s-maxage={s_maxage}"
    if swr > 0:
        header += f", stale-while-revalidate={swr}"
    return header


def _internal_error(context: str, exc: Exception) -> HTTPException:
    """Log full exception internally and return a sanitized HTTP 500 with request_id."""
    req_id = get_request_id()
    logger.error("%s: %s", context, exc, exc_info=True)
    suffix = f" (ref: {req_id})" if req_id else ""
    return HTTPException(status_code=500, detail=f"{context}{suffix}")


def _rate_limit_error(
    context: str,
    exc: Exception | None = None,
    retry_after: float | None = None,
) -> HTTPException:
    """Log concise warning and return HTTP 429 with Retry-After and no-store."""
    req_id = get_request_id()
    wait_seconds = max(1, math.ceil(retry_after or 4.0))
    suffix = f" (ref: {req_id})" if req_id else ""
    if exc is not None:
        logger.warning(
            "%s: rate limit amont HTTP 429 (%s), Retry-After=%ss",
            context,
            exc,
            wait_seconds,
        )
    else:
        logger.warning(
            "%s: cooldown Directus actif, fast-fail HTTP 429 Retry-After=%ss",
            context,
            wait_seconds,
        )
    return HTTPException(
        status_code=429,
        detail=(
            f"{context} (limite temporaire FFBB atteinte, "
            f"réessayer dans {wait_seconds}s){suffix}"
        ),
        headers={
            "Retry-After": str(wait_seconds),
            "Cache-Control": "no-store",
        },
    )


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
