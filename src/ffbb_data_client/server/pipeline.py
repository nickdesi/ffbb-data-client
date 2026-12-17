"""Unified Meilisearch-first / Directus-fallback data source router."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from fastapi import HTTPException, Response

from .cache import NOT_FOUND_CACHE_CONTROL, _internal_error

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
        def _apply_headers() -> None:
            if response is not None:
                if cache_control:
                    response.headers["Cache-Control"] = cache_control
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
        except Exception as exc:
            if type(client).__name__ == "FFBBDataClient":
                fallback = await meilisearch_fn()
                if fallback is not None:
                    _apply_headers()
                    return fallback
            raise _internal_error(error_context, exc) from exc
