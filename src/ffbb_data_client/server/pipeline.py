"""Unified Meilisearch-first / Directus-fallback data source router."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from fastapi import HTTPException, Response

from ..exceptions import FFBBAuthenticationError, FFBBRateLimitError
from ..utils.rate_limiter import get_directus_rate_limiter
from .cache import (
    DEGRADED_CACHE_CONTROL,
    NOT_FOUND_CACHE_CONTROL,
    _internal_error,
    _rate_limit_error,
)

T = TypeVar("T")


class DataSourcePipeline:
    """Routes endpoint reads between Meilisearch-first mode and Directus with fallback."""

    @staticmethod
    def is_directus_disabled(client: Any) -> bool:
        return type(client).__name__ == "FFBBDataClient" and os.getenv(
            "FFBB_ENABLE_DIRECTUS", "0"
        ).lower() not in ("1", "true", "yes")

    @staticmethod
    async def resolve(
        client: Any,
        *,
        meilisearch_fn: Callable[[], Awaitable[T | None]],
        directus_fn: Callable[[], Awaitable[T | None]],
        not_found_detail: str | None = None,
        error_context: str = "Erreur interne FFBB",
        cache_control: str | None = None,
        data_source_header: str | None = None,
        response: Response | None = None,
        raise_on_empty_meilisearch: bool = True,
    ) -> T | None:
        is_real_client = type(client).__name__ == "FFBBDataClient"

        def _apply_headers(cache_override: str | None = None) -> None:
            if response is not None:
                effective_cache = cache_override or cache_control
                if effective_cache:
                    response.headers["Cache-Control"] = effective_cache
                if data_source_header:
                    response.headers["X-FFBB-Data-Source"] = data_source_header

        if DataSourcePipeline.is_directus_disabled(client):
            result = await meilisearch_fn()
            if result is None and raise_on_empty_meilisearch and not_found_detail:
                raise HTTPException(
                    status_code=404,
                    detail=not_found_detail,
                    headers={"Cache-Control": NOT_FOUND_CACHE_CONTROL},
                )
            _apply_headers()
            return result

        # Fast-fail intelligent : si Directus est déjà en cooldown 429, servir
        # immédiatement Meilisearch ou renvoyer HTTP 429 Retry-After sans marteler
        # l'origine ni bloquer un slot de concurrence.
        if is_real_client:
            cooldown = get_directus_rate_limiter().cooldown_remaining()
            if cooldown > 0:
                try:
                    fallback = await meilisearch_fn()
                except Exception:
                    fallback = None
                if fallback is not None:
                    _apply_headers(cache_override=DEGRADED_CACHE_CONTROL)
                    return fallback
                raise _rate_limit_error(error_context, retry_after=cooldown)

        try:
            result = await directus_fn()
            if result is None and not_found_detail:
                raise HTTPException(
                    status_code=404,
                    detail=not_found_detail,
                    headers={"Cache-Control": NOT_FOUND_CACHE_CONTROL},
                )
            if response is not None and cache_control:
                response.headers["Cache-Control"] = cache_control
            return result
        except HTTPException:
            raise
        except FFBBRateLimitError as exc:
            if is_real_client:
                try:
                    fallback = await meilisearch_fn()
                except Exception:
                    fallback = None
                if fallback is not None:
                    _apply_headers(cache_override=DEGRADED_CACHE_CONTROL)
                    return fallback
            remaining = (
                get_directus_rate_limiter().cooldown_remaining()
                if is_real_client
                else 0.0
            )
            retry_after = max(exc.retry_after or 0.0, remaining, 4.0)
            raise _rate_limit_error(
                error_context, exc=exc, retry_after=retry_after
            ) from exc
        except FFBBAuthenticationError as exc:
            if is_real_client:
                try:
                    fallback = await meilisearch_fn()
                except Exception:
                    fallback = None
                if fallback is not None:
                    _apply_headers(cache_override=DEGRADED_CACHE_CONTROL)
                    return fallback
            is_bunnycdn = "bunnycdn" in str(exc).lower()
            if exc.status_code == 403 and not is_bunnycdn and not_found_detail:
                raise HTTPException(
                    status_code=404,
                    detail=not_found_detail,
                    headers={"Cache-Control": NOT_FOUND_CACHE_CONTROL},
                ) from exc
            if is_bunnycdn:
                raise HTTPException(
                    status_code=503,
                    detail="Source FFBB temporairement indisponible (protection CDN).",
                    headers={
                        "Cache-Control": "no-store",
                        "Retry-After": "30",
                    },
                ) from exc
            raise _internal_error(error_context, exc) from exc
        except Exception as exc:
            if is_real_client:
                try:
                    fallback = await meilisearch_fn()
                except Exception:
                    fallback = None
                if fallback is not None:
                    _apply_headers(cache_override=DEGRADED_CACHE_CONTROL)
                    return fallback
            raise _internal_error(error_context, exc) from exc
