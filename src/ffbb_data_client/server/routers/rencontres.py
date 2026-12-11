"""Rencontres and salles detail router."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response
from fastapi import Path as PathParam

from ..cache import match_aware_cache_control
from ..compat import api_attr
from ..pipeline import DataSourcePipeline

router = APIRouter()


def get_client() -> Any:
    from ..app import get_client as _default_get_client

    return api_attr("get_client", _default_get_client)()


@router.get(
    "/api/v1/rencontre/{rencontre_id}",
    operation_id="getRencontreDetail",
    tags=["Matchs & Calendriers"],
    summary="Détails complets d'une rencontre FFBB",
    response_description="Fiche officielle détaillée de la rencontre, scores, salle et officiels",
)
@router.get(
    "/api/v1/match/{rencontre_id}",
    tags=["Matchs & Calendriers"],
    summary="Détails complets d'une rencontre FFBB (alias /match)",
    include_in_schema=False,
)
async def get_rencontre_detail(
    response: Response,
    rencontre_id: str = PathParam(
        ...,
        description="ID FFBB de la rencontre (ex: '200000014753740')",
        examples=["200000014753740"],
    ),
):
    """Retourne la fiche détaillée d'un match officiel FFBB."""
    from ...helpers.meilisearch_fallback import rencontre_from_meilisearch

    client = get_client()
    return await DataSourcePipeline.resolve(
        client,
        meilisearch_fn=lambda: rencontre_from_meilisearch(rencontre_id),
        directus_fn=lambda: client.get_rencontre_async(rencontre_id),
        not_found_detail=f"Rencontre {rencontre_id} introuvable.",
        error_context="Erreur interne lors de la récupération de la rencontre",
        cache_control=match_aware_cache_control(180, 600),
        data_source_header="meilisearch-rencontre",
        response=response,
    )


@router.get(
    "/api/v1/salle/{salle_id}",
    operation_id="getSalleDetail",
    tags=["Clubs"],
    summary="Détails d'une salle / gymnase",
    response_description="Fiche gymnase avec adresse complète et géolocalisation",
)
async def get_salle_detail(
    response: Response,
    salle_id: str = PathParam(
        ...,
        description="ID FFBB de la salle (ex: '6543')",
        examples=["6543"],
    ),
):
    """Retourne les informations complètes d'un gymnase."""
    from ...helpers.meilisearch_fallback import salle_from_meilisearch

    client = get_client()
    return await DataSourcePipeline.resolve(
        client,
        meilisearch_fn=lambda: salle_from_meilisearch(salle_id),
        directus_fn=lambda: client.get_salle_async(salle_id),
        not_found_detail=f"Salle {salle_id} introuvable.",
        error_context="Erreur interne lors de la récupération de la salle",
        cache_control="public, max-age=86400, stale-while-revalidate=3600",
        response=response,
    )
