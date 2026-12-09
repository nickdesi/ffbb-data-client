"""Search router (/api/v1/search)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ...helpers.club_acronyms import resolve_club_acronym as _resolve_club_acronym
from ...models.organismes_hit import OrganismesHit
from ..cache import _internal_error
from ..compat import api_attr

router = APIRouter()


def get_client() -> Any:
    from ..app import get_client as _default_get_client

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
    query: str = Query(
        ...,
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
):
    """Recherche universelle rapide multi-index optimisée par Meilisearch."""
    search_term = (query or q or "").strip()
    if len(search_term) < 2:
        raise HTTPException(
            status_code=400,
            detail="Le terme de recherche doit comporter au moins 2 caractères.",
        )
    client = get_client()
    resolve_fn = api_attr("resolve_club_acronym", _resolve_club_acronym)
    try:
        results, acronym_hits = await asyncio.gather(
            client.multi_search_async(name=search_term),
            resolve_fn(search_term),
        )
    except Exception as e:
        raise _internal_error("Erreur de recherche", e) from e
    return _merge_acronym_hits(results, acronym_hits, search_term)
