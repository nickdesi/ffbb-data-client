"""Thread-safe bounded LRU caches, singleflight organisme lookup, and sanitized errors."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar, cast
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from ..utils.secure_logging import get_request_id, get_secure_logger

logger = get_secure_logger("ffbb_data_client.api")

_T = TypeVar("_T")
_MISSING = object()

_PARIS_TZ = ZoneInfo("Europe/Paris")
# Heure d'ouverture du créneau de match par jour (vendredi=4 → dimanche=6) ;
# fin à minuit : 23:30 au plus tard + 30 min de saisie des scores.
_MATCH_START_HOURS = {4: 19, 5: 8, 6: 8}
_QUIET_MAX_S_MAXAGE = 6 * 3600
_QUIET_MIN_S_MAXAGE = 60
STATIC_ENTITY_CACHE_CONTROL = (
    "public, max-age=3600, s-maxage=21600, stale-while-revalidate=3600, "
    "stale-if-error=86400"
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
            "stale-while-revalidate=60, stale-if-error=86400"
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
    header += ", stale-if-error=86400"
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

    def __len__(self) -> int:
        with self._lock:
            return len(self._cache)

    def purge_expired(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [
                k
                for k, (_, expiry) in self._cache.items()
                if expiry is not None and now > expiry
            ]
            for k in expired:
                del self._cache[k]
            return len(expired)

    def trim_to_fraction(self, keep_fraction: float = 0.5) -> int:
        with self._lock:
            target = max(0, int(len(self._cache) * keep_fraction))
            evicted = 0
            while len(self._cache) > target:
                self._cache.popitem(last=False)
                evicted += 1
            return evicted


class AsyncSingleflightCache:
    """Bounded TTL LRU cache with per-loop singleflight coalescing and shield isolation."""

    def __init__(self, maxsize: int = 256, default_ttl: float = 300.0) -> None:
        self._lru = LRUCache(maxsize=maxsize, default_ttl=default_ttl)
        self._inflight: dict[tuple[int, Any], asyncio.Task[Any]] = {}

    def __len__(self) -> int:
        return len(self._lru)

    def clear(self) -> None:
        with self._lru._lock:
            self._lru._cache.clear()

    def purge_expired(self) -> int:
        return self._lru.purge_expired()

    def trim_to_fraction(self, keep_fraction: float = 0.5) -> int:
        return self._lru.trim_to_fraction(keep_fraction)

    async def get_or_load(
        self,
        key: Any,
        loader: Callable[[], Awaitable[_T]],
        *,
        ttl: float | None = None,
        should_cache: Callable[[_T], bool] | None = None,
    ) -> _T:
        cached = self._lru.get(key, _MISSING)
        if cached is not _MISSING:
            return cached  # type: ignore[no-any-return]

        inflight_key = (id(asyncio.get_running_loop()), key)
        existing = self._inflight.get(inflight_key)
        if existing is not None and not existing.done():
            return cast(_T, await asyncio.shield(existing))

        async def _run() -> _T:
            value = await loader()
            ok = (
                should_cache(value) if should_cache is not None else (value is not None)
            )
            if ok:
                self._lru.set(key, value, ttl=ttl)
            return value

        task: asyncio.Task[_T] = asyncio.create_task(_run())
        self._inflight[inflight_key] = task

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            if self._inflight.get(inflight_key) is done_task:
                self._inflight.pop(inflight_key, None)
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)


_org_cache = LRUCache(maxsize=256, default_ttl=1800.0)
_logo_cache = LRUCache(maxsize=512, default_ttl=3600.0)
_salle_cache = LRUCache(maxsize=512, default_ttl=3600.0)
_org_inflight: dict[tuple[int, int], asyncio.Task[Any]] = {}

_salle_detail_cache = AsyncSingleflightCache(maxsize=512, default_ttl=3600.0)
_rencontre_detail_cache = AsyncSingleflightCache(maxsize=512, default_ttl=60.0)
_poule_detail_cache = AsyncSingleflightCache(maxsize=256, default_ttl=120.0)
_poule_classement_cache = AsyncSingleflightCache(maxsize=256, default_ttl=120.0)
_competition_detail_cache = AsyncSingleflightCache(maxsize=256, default_ttl=1800.0)
_club_teams_cache = AsyncSingleflightCache(maxsize=256, default_ttl=600.0)
_saisons_cache = AsyncSingleflightCache(maxsize=8, default_ttl=3600.0)
_lives_cache = AsyncSingleflightCache(maxsize=4, default_ttl=15.0)


def trim_runtime_caches(aggressive: bool = False) -> int:
    """Purge expired entries from server caches; optionally halve heavy caches."""
    evicted = 0
    for cache in (
        _org_cache,
        _logo_cache,
        _salle_cache,
        _salle_detail_cache,
        _rencontre_detail_cache,
        _poule_detail_cache,
        _poule_classement_cache,
        _competition_detail_cache,
        _club_teams_cache,
        _saisons_cache,
        _lives_cache,
    ):
        evicted += cache.purge_expired()

    if aggressive:
        for heavy in (
            _poule_detail_cache,
            _poule_classement_cache,
            _competition_detail_cache,
            _rencontre_detail_cache,
            _club_teams_cache,
        ):
            evicted += heavy.trim_to_fraction(0.5)

    try:
        from .routers import assets as _assets_router

        now = time.monotonic()
        with _assets_router._asset_cache_lock:
            expired_assets = [
                k
                for k, (exp, _) in _assets_router._asset_cache_meta.items()
                if now > exp
            ]
            for k in expired_assets:
                _assets_router._asset_bytes_cache.pop(k, None)
                _assets_router._asset_cache_meta.pop(k, None)
            evicted += len(expired_assets)
            if aggressive:
                target = len(_assets_router._asset_bytes_cache) // 2
                while len(_assets_router._asset_bytes_cache) > target:
                    evicted_key, _ = _assets_router._asset_bytes_cache.popitem(
                        last=False
                    )
                    _assets_router._asset_cache_meta.pop(evicted_key, None)
                    evicted += 1
    except Exception:
        pass

    return evicted


def get_singleflight_cache_sizes() -> dict[str, int]:
    """Retourne le nombre d'entrées de chaque cache singleflight pour /metrics."""
    return {
        "salle_detail": len(_salle_detail_cache),
        "rencontre_detail": len(_rencontre_detail_cache),
        "poule_detail": len(_poule_detail_cache),
        "poule_classement": len(_poule_classement_cache),
        "competition_detail": len(_competition_detail_cache),
        "club_teams": len(_club_teams_cache),
        "saisons": len(_saisons_cache),
        "lives": len(_lives_cache),
    }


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
            return await asyncio.shield(inflight)
        except Exception:
            return None

    async def _fetch() -> Any:
        org = await client.get_organisme_async(oid)
        if org:
            _org_cache.set(oid, org)
        return org

    task = asyncio.create_task(_fetch())
    _org_inflight[key] = task

    def _cleanup(done_task: asyncio.Task[Any]) -> None:
        if _org_inflight.get(key) is done_task:
            _org_inflight.pop(key, None)
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_cleanup)
    try:
        return await asyncio.shield(task)
    except Exception:
        return None
