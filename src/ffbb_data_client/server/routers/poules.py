"""Poules, competitions, saisons, and lives router."""

from __future__ import annotations

import asyncio
import os
from typing import Any

from fastapi import APIRouter, Query, Response
from fastapi import Path as PathParam

from ...models.query_fields_manager import QueryFieldsManager
from ...utils.secure_logging import get_secure_logger
from ..cache import (
    DEGRADED_CACHE_CONTROL,
    STATIC_ENTITY_CACHE_CONTROL,
    match_aware_cache_control,
)
from ..compat import api_attr
from ..pipeline import DataSourcePipeline

logger = get_secure_logger("ffbb_data_client.api")
router = APIRouter()


def get_client() -> Any:
    from ..app import get_client as _default_get_client

    return api_attr("get_client", _default_get_client)()


@router.get(
    "/api/v1/poule/{poule_id}",
    operation_id="getPoule",
    tags=["Compétitions & Poules"],
    summary="Détails complets d'une poule",
    response_description="Composition, classements et rencontres",
)
async def get_poule(
    response: Response,
    poule_id: int = PathParam(
        ..., ge=1, description="ID de la poule FFBB", examples=[129759]
    ),
    competition_id: str | None = Query(
        None,
        description="ID optionnel de la compétition pour résolution Meilisearch instantanée",
    ),
):
    """Retourne les détails complets, classements et rencontres d'une poule."""
    poule: Any = None
    directus_enabled = os.getenv("FFBB_ENABLE_DIRECTUS", "0").lower() in (
        "1",
        "true",
        "yes",
    )
    if directus_enabled:
        client = get_client()
        try:
            poule = await asyncio.wait_for(
                client.get_poule_async(poule_id), timeout=6.0
            )
        except Exception as e:
            safe_err = str(e).replace("\r", " ").replace("\n", " ")
            logger.warning("Fallback get_poule %d: %s", int(poule_id), safe_err)
            poule = None

    if not poule:
        try:
            from ...helpers.meilisearch_fallback import poule_from_meilisearch

            poule = await poule_from_meilisearch(poule_id, competition_id)
        except Exception:
            poule = None

    if poule:
        if isinstance(poule, dict) and poule.get("degraded"):
            response.headers["Cache-Control"] = DEGRADED_CACHE_CONTROL
        else:
            response.headers["Cache-Control"] = match_aware_cache_control(300, 600)
        return poule

    response.headers["Cache-Control"] = DEGRADED_CACHE_CONTROL
    return {
        "id": str(poule_id),
        "nom": f"Poule {poule_id}",
        "rencontres": [],
        "classements": [],
        "degraded": True,
    }


@router.get(
    "/api/v1/poule/{poule_id}/classement",
    operation_id="getPouleClassement",
    tags=["Compétitions & Poules"],
    summary="Classement officiel d'une poule",
    response_description="Classement détaillé avec points, victoires et goal-average",
)
async def get_poule_classement(
    response: Response,
    poule_id: int = PathParam(
        ..., ge=1, description="ID de la poule FFBB", examples=[129759]
    ),
):
    """Retourne le classement officiel d'une poule avec victoires, défaites, points et goal-average."""
    poule = None
    if os.getenv("FFBB_ENABLE_DIRECTUS", "0").lower() in ("1", "true", "yes"):
        client = get_client()
        try:
            poule = await asyncio.wait_for(
                client.get_poule_async(
                    poule_id,
                    fields=QueryFieldsManager.get_classement_fields(),
                ),
                timeout=6.0,
            )
        except Exception as e:
            safe_err = str(e).replace("\r", " ").replace("\n", " ")
            logger.warning(
                "Fallback get_poule_classement %d: %s", int(poule_id), safe_err
            )
            poule = None

    if not poule:
        try:
            from ...helpers.meilisearch_fallback import poule_from_meilisearch

            poule_hit = await poule_from_meilisearch(poule_id)
            if poule_hit and poule_hit.get("classements"):
                cls_list = poule_hit.get("classements") or []
                response.headers["Cache-Control"] = match_aware_cache_control(300, 600)
                return {
                    "poule_id": poule_id,
                    "nom": poule_hit.get("nom", f"Poule {poule_id}"),
                    "classement": cls_list,
                    "count": len(cls_list),
                    "degraded": False,
                }
        except Exception as e:
            logger.debug(
                "Fallback Meilisearch classement indisponible: %s", type(e).__name__
            )

    if not poule:
        response.headers["Cache-Control"] = DEGRADED_CACHE_CONTROL
        return {
            "poule_id": poule_id,
            "nom": f"Poule {poule_id}",
            "classement": [],
            "count": 0,
            "degraded": True,
        }
    classement = (
        getattr(poule, "classement", None) or getattr(poule, "classements", []) or []
    )
    response.headers["Cache-Control"] = match_aware_cache_control(300, 600)
    return {
        "poule_id": poule_id,
        "nom": getattr(poule, "nom", "") or getattr(poule, "libelle", ""),
        "classement": classement,
        "count": len(classement),
    }


@router.get(
    "/api/v1/competition/{competition_id}",
    operation_id="getCompetitionDetail",
    tags=["Compétitions & Poules"],
    summary="Détails d'une compétition",
    response_description="Informations sur la compétition et composition des poules",
)
async def get_competition_detail(
    response: Response,
    competition_id: int = PathParam(
        ...,
        ge=1,
        description="ID FFBB de la compétition (ex: 200000002898785)",
        examples=[200000002898785],
    ),
):
    """Retourne les métadonnées et la liste des poules associées à une compétition FFBB."""
    from ...helpers.meilisearch_fallback import competition_from_meilisearch

    client = get_client()
    return await DataSourcePipeline.resolve(
        client,
        meilisearch_fn=lambda: competition_from_meilisearch(competition_id),
        directus_fn=lambda: client.get_competition_async(competition_id),
        not_found_detail=f"Compétition {competition_id} introuvable.",
        error_context="Erreur interne lors de la récupération de la compétition",
        cache_control=STATIC_ENTITY_CACHE_CONTROL,
        response=response,
    )


@router.get(
    "/api/v1/saisons",
    operation_id="getSaisons",
    tags=["Compétitions & Poules"],
    summary="Liste des saisons officielles FFBB",
    response_description="Historique et saison active",
)
async def get_saisons(response: Response):
    """Retourne la liste des saisons officielles FFBB avec indication de la saison en cours."""
    from datetime import date

    async def _local_active_saison() -> list[dict[str, Any]]:
        today = date.today()
        start_year = today.year if today.month >= 9 else today.year - 1
        end_year = start_year + 1
        code = f"{start_year}-{end_year}"
        return [
            {
                "code": code,
                "libelle": f"Saison {code}",
                "actif": True,
                "debut": f"{start_year}-09-01",
                "fin": f"{end_year}-06-30",
            }
        ]

    client = get_client()
    return await DataSourcePipeline.resolve(
        client,
        meilisearch_fn=_local_active_saison,
        directus_fn=client.get_saisons_async,
        not_found_detail=None,
        error_context="Erreur interne lors de la récupération des saisons",
        cache_control="public, max-age=86400, stale-while-revalidate=3600",
        data_source_header="local-fallback",
        response=response,
        raise_on_empty_meilisearch=False,
    )


@router.get(
    "/api/v1/lives",
    operation_id="getLives",
    tags=["Scores en Direct"],
    summary="Scores en direct du week-end (Lives)",
    response_description="Matchs en direct avec scores temps réel",
)
async def get_lives(response: Response):
    """Retourne les matchs en direct avec score en temps réel."""
    from ...helpers.meilisearch_fallback import lives_from_meilisearch

    client = get_client()
    return await DataSourcePipeline.resolve(
        client,
        meilisearch_fn=lives_from_meilisearch,
        directus_fn=client.get_lives_async,
        not_found_detail=None,
        error_context="Erreur interne lors de la récupération des lives",
        cache_control="public, max-age=30, stale-while-revalidate=15",
        data_source_header="meilisearch-lives",
        response=response,
        raise_on_empty_meilisearch=False,
    )
