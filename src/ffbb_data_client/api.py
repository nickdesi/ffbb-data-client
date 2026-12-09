"""Backward-compatible facade for the modular FastAPI server (``ffbb_data_client.server``).

Preserves ``uvicorn ffbb_data_client.api:app`` and all public/internal symbols
imported or monkeypatched by existing test suites.
"""

from __future__ import annotations

import os  # noqa: F401

from .helpers.club_acronyms import resolve_club_acronym
from .helpers.meilisearch_fallback import (
    club_rencontres_from_meilisearch,
    fetch_sportsregions_poule_rencontres,
    organisme_from_meilisearch,
)
from .helpers.poule_archive import load_archived_rencontres
from .helpers.scorenco_fallback import fetch_scorenco_club_events
from .server.app import (
    TAGS_METADATA,
    _client,
    _memory_watchdog_task,
    _resolve_watchdog_thresholds_mb,
    app,
    custom_openapi,
    get_client,
    lifespan,
)
from .server.cache import (
    LRUCache,
    _internal_error,
    _logo_cache,
    _org_cache,
    _salle_cache,
    get_cached_organisme,
    get_cached_organisme_async,
)
from .server.middleware import (
    http_exception_handler,
    prometheus_metrics_middleware,
    request_id_and_security_headers_middleware,
    validation_exception_handler,
)
from .server.pipeline import DataSourcePipeline
from .server.routers.assets import (
    _DEFAULT_LOGOS_DIR as _LOGOS_DIR,
)
from .server.routers.assets import (
    _asset_bytes_cache,
    _load_local_logo,
    get_asset,
)
from .server.routers.clubs import (
    _ffbb_competition_path,
    _meili_hit_to_match_card,
    _meili_salle_location,
    _merge_official_poule_rencontres_to_club,
    _merge_scorenco_club_events,
    clean_opponent_name,
    format_french_date,
    get_club_details,
    get_club_matches,
    get_club_teams,
    normalize_team_name,
    resolve_exact_salle_address,
    resolve_exact_salle_address_async,
)
from .server.routers.ops import (
    _WEBSITE_DIR,
    HealthResponse,
    ReadinessResponse,
    _get_process_rss_mb,
    health,
    health_head,
    health_ready,
    metrics,
)
from .server.routers.poules import (
    get_competition_detail,
    get_lives,
    get_poule,
    get_poule_classement,
    get_saisons,
)
from .server.routers.rencontres import get_rencontre_detail, get_salle_detail
from .server.routers.search import _merge_acronym_hits, search_ffbb

__all__ = [
    "DataSourcePipeline",
    "HealthResponse",
    "LRUCache",
    "ReadinessResponse",
    "TAGS_METADATA",
    "_LOGOS_DIR",
    "_WEBSITE_DIR",
    "_asset_bytes_cache",
    "_client",
    "_ffbb_competition_path",
    "_get_process_rss_mb",
    "_internal_error",
    "_load_local_logo",
    "_logo_cache",
    "_meili_hit_to_match_card",
    "_meili_salle_location",
    "_memory_watchdog_task",
    "_merge_acronym_hits",
    "_merge_official_poule_rencontres_to_club",
    "_merge_scorenco_club_events",
    "_org_cache",
    "_resolve_watchdog_thresholds_mb",
    "_salle_cache",
    "app",
    "clean_opponent_name",
    "club_rencontres_from_meilisearch",
    "custom_openapi",
    "fetch_scorenco_club_events",
    "fetch_sportsregions_poule_rencontres",
    "format_french_date",
    "get_asset",
    "get_cached_organisme",
    "get_cached_organisme_async",
    "get_client",
    "get_club_details",
    "get_club_matches",
    "get_club_teams",
    "get_competition_detail",
    "get_lives",
    "get_poule",
    "get_poule_classement",
    "get_rencontre_detail",
    "get_saisons",
    "get_salle_detail",
    "health",
    "health_head",
    "health_ready",
    "http_exception_handler",
    "lifespan",
    "load_archived_rencontres",
    "metrics",
    "normalize_team_name",
    "organisme_from_meilisearch",
    "prometheus_metrics_middleware",
    "request_id_and_security_headers_middleware",
    "resolve_club_acronym",
    "resolve_exact_salle_address",
    "resolve_exact_salle_address_async",
    "search_ffbb",
    "validation_exception_handler",
]
