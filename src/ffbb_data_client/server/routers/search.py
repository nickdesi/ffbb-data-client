"""Search router (/api/v1/search)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response

from ...helpers.club_acronyms import resolve_club_acronym as _resolve_club_acronym
from ...models.organismes_hit import OrganismesHit
from ..cache import LRUCache, _internal_error
from ..compat import api_attr

router = APIRouter()

_SEARCH_CACHE_CONTROL = (
    "public, max-age=300, s-maxage=3600, stale-while-revalidate=300, "
    "stale-if-error=86400"
)
_SEARCH_DEFAULT_LIMIT = 200
_SEARCH_MAX_CONCURRENCY = 8
_search_cache = LRUCache(maxsize=256, default_ttl=600.0)
_search_inflight: dict[tuple[int, str, int], asyncio.Task[Any]] = {}
_search_semaphores: dict[int, asyncio.Semaphore] = {}


def _get_search_semaphore() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    sem = _search_semaphores.get(loop_id)
    if sem is None:
        if len(_search_semaphores) > 8:
            _search_semaphores.clear()
        sem = asyncio.Semaphore(_SEARCH_MAX_CONCURRENCY)
        _search_semaphores[loop_id] = sem
    return sem


def get_client() -> Any:
    from ..compat import get_client as _default_get_client

    return api_attr("get_client", _default_get_client)()


def _merge_acronym_hits(results: Any, acronym_hits: list[dict], term: str) -> Any:
    """Ajoute aux organismes les clubs trouvés par sigle (ex: JAV -> Jeanne d'Arc de Vichy)."""
    if not acronym_hits or not results:
        return results
    for result in results:
        is_dict = isinstance(result, dict)
        index_uid = result.get("index_uid") if is_dict else result.index_uid
        if not str(index_uid or "").endswith("organismes"):
            continue
        hits = list((result.get("hits") if is_dict else result.hits) or [])

        def field(h: Any, name: str, attr: str) -> str:
            value = h.get(name) if isinstance(h, dict) else getattr(h, attr, None)
            return str(value or "")

        word = re.compile(rf"\b{re.escape(term.strip())}\b", re.IGNORECASE)
        literal = [
            h
            for h in hits
            if word.search(
                field(h, "nom", "nom") + " " + field(h, "nomClubPro", "nom_club_pro")
            )
        ]
        seen = {field(h, "id", "id") for h in hits}
        extra = [
            raw if is_dict else OrganismesHit.from_dict(raw)
            for raw in acronym_hits
            if str(raw.get("id")) not in seen
        ]
        merged = literal + extra + [h for h in hits if h not in literal]
        if is_dict:
            result["hits"] = merged
        else:
            result.hits = merged
            result.estimated_total_hits = max(
                result.estimated_total_hits or 0, len(merged)
            )
    return results


@router.get(
    "/api/v1/search",
    operation_id="searchFFBB",
    tags=["Recherche & Meilisearch"],
    summary="Recherche universelle (Clubs, Compétitions, Salles)",
    response_description="Résultats multi-index Meilisearch groupés par typologie",
)
async def search_ffbb(
    response: Response,
    query: str | None = Query(
        None,
        title="Terme de recherche",
        description="Nom d'un club, d'une compétition, ville, salle ou tournoi",
        min_length=2,
        examples=["Stade Clermontois"],
    ),
    q: str | None = Query(
        None,
        include_in_schema=False,
        description="Alias court optionnel pour compatibilité ?q=",
    ),
    limit: int = Query(
        _SEARCH_DEFAULT_LIMIT,
        ge=1,
        le=_SEARCH_DEFAULT_LIMIT,
        description="Nombre maximal de résultats par index Meilisearch (défaut 200, max 200)",
    ),
):
    """Recherche universelle rapide multi-index optimisée par Meilisearch."""
    search_term = (query or q or "").strip()
    if len(search_term) < 2:
        raise HTTPException(
            status_code=400,
            detail="Le terme de recherche doit comporter au moins 2 caractères.",
        )

    cache_key = (search_term.casefold(), limit)
    cached = _search_cache.get(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = _SEARCH_CACHE_CONTROL
        return cached

    client = get_client()
    resolve_fn = api_attr("resolve_club_acronym", _resolve_club_acronym)
    inflight_key = (id(asyncio.get_running_loop()), search_term.casefold(), limit)
    existing = _search_inflight.get(inflight_key)
    if existing is not None and not existing.done():
        try:
            merged = await asyncio.shield(existing)
        except Exception as e:
            raise _internal_error("Erreur de recherche", e) from e
        response.headers["Cache-Control"] = _SEARCH_CACHE_CONTROL
        return merged

    sem = _get_search_semaphore()

    async def _run_search() -> Any:
        async with sem:
            results, acronym_hits = await asyncio.gather(
                client.multi_search_async(name=search_term, limit=limit),
                resolve_fn(search_term),
            )
            merged_res = _merge_acronym_hits(results, acronym_hits, search_term)
            if merged_res is not None:
                _search_cache.set(cache_key, merged_res)
            return merged_res

    task = asyncio.create_task(_run_search())
    _search_inflight[inflight_key] = task

    def _cleanup(done_task: asyncio.Task[Any]) -> None:
        if _search_inflight.get(inflight_key) is done_task:
            _search_inflight.pop(inflight_key, None)
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_cleanup)
    try:
        merged = await asyncio.shield(task)
    except Exception as e:
        raise _internal_error("Erreur de recherche", e) from e

    response.headers["Cache-Control"] = _SEARCH_CACHE_CONTROL
    return merged
