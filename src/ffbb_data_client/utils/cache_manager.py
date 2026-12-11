"""
Advanced cache management for FFBB Data Client.

This module provides sophisticated caching strategies including:
- Dual backend support (memory via in-memory sqlite, persistent sqlite)
- Configurable cache policies
- Cache performance metrics
- Intelligent cache invalidation
- Cache warming capabilities
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, cast

import hishel
import hishel.httpx
import httpx
from hishel import Entry, EntryMeta

logger = logging.getLogger(__name__)
_STORAGE_CHUNK_SIZE = 131_072


class _ResilientAsyncSqliteStorage(hishel.AsyncSqliteStorage):
    """AsyncSqliteStorage qui dégrade proprement en cache-miss si SQLite est verrouillé.

    En mode multi-worker (ex. uvicorn --workers 2), deux processus partagent le même
    fichier SQLite. Un verrou transitoire ne doit jamais faire échouer une requête HTTP
    en 500 : on augmente busy_timeout à 15s et on bascule en pass-through sur
    ``sqlite3.OperationalError``.
    """

    async def _initialize_database(self) -> None:
        await super()._initialize_database()
        if self.connection is not None:
            cursor = await self.connection.cursor()
            await cursor.execute("PRAGMA busy_timeout=15000")
            await self.connection.commit()

    async def get_entries(self, key: str) -> list[Entry]:
        try:
            return await super().get_entries(key)
        except sqlite3.OperationalError as exc:
            logger.warning("Cache SQLite async verrouillé (get_entries): %s", exc)
            return []

    async def create_entry(
        self,
        request: Any,
        response: Any,
        key: str,
        id_: uuid.UUID | None = None,
    ) -> Entry:
        try:
            return await super().create_entry(request, response, key, id_=id_)
        except sqlite3.OperationalError as exc:
            logger.warning("Cache SQLite async verrouillé (create_entry): %s", exc)
            return Entry(
                id=id_ if id_ is not None else uuid.uuid4(),
                request=request,
                response=response,
                meta=EntryMeta(created_at=time.time()),
                cache_key=key.encode("utf-8"),
            )

    async def update_entry(
        self,
        id: uuid.UUID,
        new_pair: Entry | Callable[[Entry], Entry],
    ) -> Entry | None:
        try:
            return await super().update_entry(id, new_pair)
        except sqlite3.OperationalError as exc:
            logger.warning("Cache SQLite async verrouillé (update_entry): %s", exc)
            return None

    async def remove_entry(self, id: uuid.UUID) -> None:
        try:
            await super().remove_entry(id)
        except sqlite3.OperationalError as exc:
            logger.warning("Cache SQLite async verrouillé (remove_entry): %s", exc)

    async def _save_stream(
        self,
        stream: AsyncIterator[bytes],
        entry_id: bytes,
    ) -> AsyncIterator[bytes]:
        chunk_number = 0
        buffer = bytearray()
        persist = True

        async def write_chunk(data: bytes) -> None:
            nonlocal chunk_number, persist
            if not persist:
                return
            try:
                connection = await self._ensure_connection()
                cursor = await connection.cursor()
                await cursor.execute(
                    "INSERT INTO streams (entry_id, chunk_number, chunk_data) VALUES (?, ?, ?)",
                    (entry_id, chunk_number, data),
                )
                await connection.commit()
                chunk_number += 1
            except sqlite3.OperationalError as exc:
                logger.warning("Cache SQLite async verrouillé (_save_stream): %s", exc)
                persist = False

        async for chunk in stream:
            if persist:
                buffer += chunk
                while len(buffer) >= _STORAGE_CHUNK_SIZE and persist:
                    await write_chunk(bytes(buffer[:_STORAGE_CHUNK_SIZE]))
                    del buffer[:_STORAGE_CHUNK_SIZE]
            yield chunk

        if persist and buffer:
            await write_chunk(bytes(buffer))

        if persist:
            try:
                connection = await self._ensure_connection()
                cursor = await connection.cursor()
                await cursor.execute(
                    "INSERT INTO streams (entry_id, chunk_number, chunk_data) VALUES (?, ?, ?)",
                    (entry_id, self._COMPLETE_CHUNK_NUMBER, b""),
                )
                await connection.commit()
            except sqlite3.OperationalError as exc:
                logger.warning(
                    "Cache SQLite async verrouillé (_save_stream end): %s", exc
                )


@dataclass
class CacheMetrics:
    """Cache performance metrics."""

    hits: int = 0
    misses: int = 0
    evictions: int = 0
    sets: int = 0
    errors: int = 0

    @property
    def hit_rate(self) -> float:
        """Calculate cache hit rate."""
        total = self.hits + self.misses
        return self.hits / total if total > 0 else 0.0

    def reset(self) -> None:
        """Reset all metrics."""
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.sets = 0
        self.errors = 0


class CacheConfig:
    """
    Configuration for cache behavior.

    Attributes:
        enabled: Whether caching is enabled.
        backend: Cache backend ('memory', 'sqlite'). Redis is planned but not yet implemented.
        expire_after: Default expiration time in seconds.
        max_size: Maximum cache size (for memory backend).
        redis_url: Redis URL for Redis backend.
        key_prefix: Prefix for cache keys.
        compression: Whether to compress cached data.
        transport_retries: Low-level HTTP transport retries.
    """

    def __init__(
        self,
        enabled: bool = True,
        backend: str = "sqlite",
        expire_after: int = 1800,  # 30 minutes
        max_size: int = 1000,
        redis_url: str | None = None,
        key_prefix: str = "ffbb_api",
        compression: bool = False,
        transport_retries: int = 0,
    ) -> None:
        """
        Initialize cache configuration.

        Args:
            enabled: Whether caching is enabled.
            backend: Cache backend type.
            expire_after: Default expiration time.
            max_size: Maximum cache size for memory backend.
            redis_url: Redis connection URL.
            key_prefix: Prefix for cache keys.
            compression: Whether to compress cached data.
            transport_retries: Low-level HTTP transport retries.
        """
        self.enabled = enabled
        self.backend = backend
        self.expire_after = expire_after
        self.max_size = max_size
        self.redis_url = redis_url
        self.key_prefix = key_prefix
        self.compression = compression
        self.transport_retries = transport_retries

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CacheConfig):
            return NotImplemented
        return (
            self.enabled == other.enabled
            and self.backend == other.backend
            and self.expire_after == other.expire_after
            and self.max_size == other.max_size
            and self.redis_url == other.redis_url
            and self.key_prefix == other.key_prefix
            and self.compression == other.compression
            and self.transport_retries == other.transport_retries
        )


class CacheManager:
    """
    Thread-safe singleton cache manager for API requests.

    This class implements the singleton pattern with double-check locking
    to ensure thread safety during instance creation.

    Attributes:
        config: Cache configuration settings.
        metrics: Cache performance metrics.
    """

    _instance: CacheManager | None = None
    _lock: threading.Lock = threading.Lock()
    _initialized: bool = False
    config: CacheConfig
    metrics: CacheMetrics
    _client: httpx.Client | None
    _async_client: httpx.AsyncClient | None
    _sync_storage: Any

    def __new__(cls, config: CacheConfig | None = None) -> CacheManager:
        """
        Create or return the singleton instance.

        Uses double-check locking for thread safety.

        Args:
            config: Optional configuration for first instantiation.

        Returns:
            The singleton CacheManager instance.
        """
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    instance = super().__new__(cls)
                    cls._instance = instance
        return cls._instance

    def __init__(self, config: CacheConfig | None = None) -> None:
        """
        Initialize the cache manager instance.

        Only initializes on first call to avoid re-initialization.

        Args:
            config: Cache configuration settings.
        """
        if CacheManager._initialized:
            return

        with CacheManager._lock:
            if CacheManager._initialized:
                if config is None or config == self.config:
                    return
                if self._client is not None:
                    self._client.close()
                self._client = None
                self._async_client = None
                self._sync_storage = None
                self.config = config
                if self.config.enabled:
                    self._initialize_cache()
                return

            self.config = config or CacheConfig()
            self.metrics = CacheMetrics()
            self._client = None
            self._async_client = None
            self._sync_storage = None

            if self.config.enabled:
                self._initialize_cache()

            CacheManager._initialized = True

    def _initialize_cache(self) -> None:
        """Initialize the cache backend."""
        policy = hishel.FilterPolicy()
        policy.use_body_key = True
        # ── AJOUT : force le cache indépendamment des headers HTTP ──────────
        # hishel respecte RFC 7234 par défaut → ne cache pas si le serveur
        # ne renvoie pas de Cache-Control/ETag. FFBB n'en envoie pas.
        cast(Any, policy).cacheable_methods = ["GET", "POST"]
        cast(Any, policy).cacheable_status_codes = [200, 203, 204, 206, 300, 301, 308]
        # ────────────────────────────────────────────────────────────────────

        # ⚡ Optimisation de l'empreinte mémoire : connection pooling frugal pour HTTPX
        # Évite l'accumulation de descripteurs de sockets et buffers TLS en RAM
        limits = httpx.Limits(max_keepalive_connections=10, max_connections=30)
        from ffbb_data_client.utils.retry_utils import get_configured_egress_proxy

        proxy: str | None = get_configured_egress_proxy()

        if self.config.backend == "memory":
            import sqlite3

            import anysqlite

            # Use separate in-memory SQLite connections for sync and async:
            # sharing one connection across threads (sync vs asyncio) is not safe.
            sync_conn = sqlite3.connect(":memory:", check_same_thread=False)
            async_conn = anysqlite.Connection(
                sqlite3.connect(":memory:", check_same_thread=False)
            )
            storage: Any = hishel.SyncSqliteStorage(
                connection=sync_conn, default_ttl=self.config.expire_after
            )
            self._sync_storage = storage
            self._client = hishel.httpx.SyncCacheClient(
                storage=storage,
                policy=policy,
                limits=limits,
                proxy=proxy,
                event_hooks={"response": [self._record_response_metrics]},
            )
            # Async version uses its own connection
            async_storage: Any = hishel.AsyncSqliteStorage(
                connection=async_conn, default_ttl=self.config.expire_after
            )
            self._async_client = hishel.httpx.AsyncCacheClient(
                storage=async_storage,
                policy=policy,
                limits=limits,
                proxy=proxy,
                event_hooks={"response": [self._record_response_metrics_async]},
            )
        elif self.config.backend == "sqlite":
            import os

            cache_dir = os.getenv("FFBB_CACHE_DIR") or os.getenv("FFBB_DATA_DIR")
            if cache_dir and os.path.isdir(cache_dir):
                sync_db_path = os.path.join(cache_dir, "http_cache.db")
                async_db_path = os.path.join(cache_dir, "http_cache_async.db")
            else:
                sync_db_path = "http_cache.db"
                async_db_path = "http_cache_async.db"

            # Use separate database files to avoid "database is locked" errors
            # when sync and async clients write concurrently.
            storage = hishel.SyncSqliteStorage(
                database_path=sync_db_path, default_ttl=self.config.expire_after
            )
            self._sync_storage = storage
            self._client = hishel.httpx.SyncCacheClient(
                storage=storage,
                policy=policy,
                limits=limits,
                proxy=proxy,
                event_hooks={"response": [self._record_response_metrics]},
            )
            # Async version uses its own database file with lock-safe degradation
            async_storage = _ResilientAsyncSqliteStorage(
                database_path=async_db_path,
                default_ttl=self.config.expire_after,
            )
            self._async_client = hishel.httpx.AsyncCacheClient(
                storage=async_storage,
                policy=policy,
                limits=limits,
                proxy=proxy,
                event_hooks={"response": [self._record_response_metrics_async]},
            )
        else:
            raise ValueError(f"Unsupported cache backend: {self.config.backend}")

    def _record_response_metrics(self, response: httpx.Response) -> None:
        """Record cache hit/miss metrics and enforce max_size eviction."""
        from_cache = bool(response.extensions.get("hishel_from_cache"))
        if from_cache:
            self.metrics.hits += 1
            return
        self.metrics.misses += 1
        if response.status_code in (200, 203, 204, 206, 300, 301, 308):
            self.metrics.sets += 1
            if self.config.max_size > 0 and self.metrics.sets % 50 == 0:
                self._enforce_max_size()

    async def _record_response_metrics_async(self, response: httpx.Response) -> None:
        """Async httpx response hook delegating to metric recording."""
        self._record_response_metrics(response)

    def _enforce_max_size(self) -> None:
        """Prune oldest entries from sync SQLite storage when exceeding max_size."""
        storage = getattr(self, "_sync_storage", None)
        if storage is None or self.config.max_size <= 0:
            return
        try:
            conn = getattr(storage, "_connection", None)
            lock = getattr(storage, "_lock", None)
            if conn is None:
                return
            if lock is not None:
                with lock:
                    self._prune_entries(conn)
            else:
                self._prune_entries(conn)
        except Exception:
            self.metrics.errors += 1

    def _prune_entries(self, conn: Any) -> None:
        row = conn.execute("SELECT COUNT(*) FROM entries").fetchone()
        total = int(row[0]) if row else 0
        excess = total - self.config.max_size
        if excess > 0:
            conn.execute(
                "DELETE FROM entries WHERE id IN (SELECT id FROM entries ORDER BY created_at ASC LIMIT ?)",
                (excess,),
            )
            conn.commit()
            self.metrics.evictions += excess

    def create_cache_key(self, request: httpx.Request, **_kwargs: Any) -> str:
        """
        Create a cache key from the request.

        Args:
            request: httpx Request.
            **_kwargs: Additional arguments (ignored).

        Returns:
            Cache key string.
        """
        key_parts = [
            request.method or "GET",
            str(request.url) or "",
        ]

        if request.headers:
            auth_header = request.headers.get("Authorization", "")
            if auth_header:
                key_parts.append("auth_masked")

        if request.method == "POST" and request.content:
            content_bytes = (
                request.content
                if isinstance(request.content, bytes)
                else str(request.content).encode("utf-8")
            )
            body_hash = hashlib.md5(content_bytes, usedforsecurity=False).hexdigest()
            key_parts.append(body_hash)

        key_string = "|".join(key_parts)
        return f"{self.config.key_prefix}:{hashlib.md5(key_string.encode(), usedforsecurity=False).hexdigest()}"

    @property
    def session(self) -> httpx.Client | None:
        """Get the cached session."""
        return self._client if self.config.enabled else None

    @property
    def async_session(self) -> httpx.AsyncClient | None:
        """Get the cached async session."""
        return self._async_client if self.config.enabled else None

    def get_session(
        self, async_mode: bool = False
    ) -> httpx.Client | httpx.AsyncClient | None:
        """
        Get the cached session.

        Args:
            async_mode: Whether to return the async session.

        Returns:
            The cached session or None if caching is disabled.
        """
        if async_mode:
            return self.async_session
        return self.session

    def is_enabled(self) -> bool:
        """
        Check if caching is enabled.

        Returns:
            True if caching is enabled.
        """
        return self.config.enabled and self._client is not None

    def clear_cache(self) -> bool:
        """
        Clear all cached data.

        Returns:
            True if cache was cleared successfully, False otherwise.
        """
        if self._client is None:
            return False
        try:
            storage = getattr(self._client, "_storage", None)
            clear_fn = getattr(storage, "clear", None)
            if callable(clear_fn):
                clear_fn()
                self.metrics.evictions = 0
                return True
            return False
        except (OSError, RuntimeError, AttributeError):
            self.metrics.errors += 1
            return False

    def get_cache_size(self) -> int:
        """
        Get the current cache size.

        Returns:
            Number of cached items.
        """
        if self._client is None:
            return 0
        try:
            storage = getattr(self._client, "_storage", None)
            count_method = getattr(storage, "count", None)
            if count_method is not None:
                return cast(int, count_method())
        except (OSError, RuntimeError, AttributeError):
            self.metrics.errors += 1
        return 0

    def get_metrics(self) -> CacheMetrics:
        """
        Get cache performance metrics.

        Returns:
            Current cache metrics.
        """
        return self.metrics

    def warm_cache(self, urls: list[str], headers: dict[str, str] | None = None) -> int:
        """
        Warm the cache by pre-fetching specified URLs concurrently.

        Args:
            urls: List of URLs to cache.
            headers: Headers to use for requests.

        Returns:
            Number of URLs successfully cached.
        """
        client = self._client
        if not self.is_enabled() or client is None:
            return 0

        headers = headers or {}
        from concurrent.futures import ThreadPoolExecutor

        def _fetch(url: str) -> bool:
            try:
                client.get(url, headers=headers, timeout=10)
                return True
            except (OSError, ConnectionError, TimeoutError, ValueError):
                self.metrics.errors += 1
                return False

        # Concurrency limit of 10 to keep it gentle on the server while warming fast
        with ThreadPoolExecutor(max_workers=10) as executor:
            results = list(executor.map(_fetch, urls))
            count = sum(1 for r in results if r)

        return count

    async def warm_cache_async(
        self, urls: list[str], headers: dict[str, str] | None = None
    ) -> int:
        """
        Warm the cache asynchronously and concurrently.

        Args:
            urls: List of URLs to cache.
            headers: Headers to use for requests.

        Returns:
            Number of URLs successfully cached.
        """
        async_client = self._async_client
        if not self.is_enabled() or async_client is None:
            return 0

        headers = headers or {}
        import asyncio

        # ⚡ Concurrency frugale (2) pour ne jamais déclencher de 429 ou pic de burst sur le WAF CDN
        semaphore = asyncio.Semaphore(2)

        async def _fetch(url: str) -> bool:
            async with semaphore:
                try:
                    await async_client.get(url, headers=headers, timeout=10)
                    return True
                except (OSError, ConnectionError, TimeoutError, ValueError):
                    self.metrics.errors += 1
                    return False

        tasks = [asyncio.create_task(_fetch(url)) for url in urls]
        results = await asyncio.gather(*tasks)
        return sum(1 for r in results if r)

    @classmethod
    def reset_instance(cls) -> None:
        """Reset the singleton instance (for testing purposes)."""
        with cls._lock:
            if cls._instance is not None:
                client = getattr(cls._instance, "_client", None)
                if client is not None:
                    client.close()
            cls._instance = None
            cls._initialized = False
