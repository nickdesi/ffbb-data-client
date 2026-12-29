"""FastAPI application factory, lifespan management, and client singleton."""

from __future__ import annotations

import asyncio
import gc
import multiprocessing
import os
import signal
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from ..utils.retry_utils import aclose_default_clients
from ..utils.secure_logging import get_secure_logger
from .cache import trim_runtime_caches
from .compat import _client as _client
from .compat import aclose_client
from .compat import get_client as get_client
from .middleware import _get_process_rss_mb, register_middlewares_and_handlers
from .routers import (
    _national_logos_sync_loop,
    assets_router,
    clubs_router,
    ops_router,
    poules_router,
    register_static_routes,
    rencontres_router,
    search_router,
    trim_asset_cache,
)

logger = get_secure_logger("ffbb_data_client.api")


def _resolve_watchdog_thresholds_mb() -> tuple[float, float]:
    """Retourne les seuils (gc_mb, max_rss_mb) selon le mode mono/multi-worker."""
    is_worker_child = multiprocessing.parent_process() is not None or os.getppid() > 1
    default_max = 300.0 if is_worker_child else 500.0
    try:
        max_rss = float(os.getenv("FFBB_WATCHDOG_MAX_RSS_MB", str(default_max)))
    except ValueError:
        max_rss = default_max
    gc_rss = max(120.0, round(max_rss * 0.72, 1))
    return gc_rss, max_rss


def _malloc_trim() -> None:
    """Return freed heap pages to the OS on glibc/Linux (no-op on macOS/musl)."""
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        # Best-effort OS heap trim: unavailable on macOS/musl/non-glibc platforms.
        return


async def _memory_watchdog_task() -> None:
    """Watchdog périodique pour prévenir toute fuite mémoire et recycler le worker si nécessaire."""
    from ..helpers.poule_archive import shrink_archive_memory

    gc_mb, max_rss_mb = _resolve_watchdog_thresholds_mb()
    while True:
        await asyncio.sleep(60)
        try:
            rss_mb = _get_process_rss_mb()
            if rss_mb > gc_mb:
                evicted = trim_runtime_caches(aggressive=False) + trim_asset_cache(
                    aggressive=False
                )
                shrink_archive_memory()
                gc.collect()
                _malloc_trim()
                new_rss_mb = _get_process_rss_mb()
                if new_rss_mb > max_rss_mb:
                    evicted += trim_runtime_caches(aggressive=True) + trim_asset_cache(
                        aggressive=True
                    )
                    shrink_archive_memory()
                    gc.collect()
                    _malloc_trim()
                    new_rss_mb = _get_process_rss_mb()
                logger.info(
                    "Watchdog mémoire : RSS était de %.1f Mo, après purge(%d)+gc+trim: %.1f Mo",
                    rss_mb,
                    evicted,
                    new_rss_mb,
                )
                if new_rss_mb > max_rss_mb:
                    logger.critical(
                        "Watchdog mémoire : seuil critique dépassé (%.1f Mo > %.1f Mo). Déclenchement arrêt gracieux pour recyclage.",
                        new_rss_mb,
                        max_rss_mb,
                    )
                    os.kill(os.getpid(), signal.SIGTERM)
                    break
        except Exception as e:
            logger.debug("Watchdog mémoire exception: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and graceful shutdown."""
    watchdog = asyncio.create_task(_memory_watchdog_task())
    logos_sync = asyncio.create_task(_national_logos_sync_loop())
    try:
        yield
    finally:
        watchdog.cancel()
        logos_sync.cancel()
        await asyncio.gather(watchdog, logos_sync, return_exceptions=True)
        from ..helpers import scorenco_fallback
        from ..helpers.meilisearch_fallback import aclose_sportsregions_client
        from ..helpers.poule_archive import close_archive

        await aclose_client()
        if hasattr(scorenco_fallback, "aclose"):
            await scorenco_fallback.aclose()
        await aclose_sportsregions_client()
        close_archive()
        await aclose_default_clients()


TAGS_METADATA = [
    {
        "name": "Clubs",
        "description": "Fiches détaillées, contacts, gymnases et liste des équipes engagées des 4 500+ clubs affiliés FFBB.",
    },
    {
        "name": "Matchs & Calendriers",
        "description": "Calendriers officiels, programmation des rencontres, dates, horaires et résolution des gymnases.",
    },
    {
        "name": "Compétitions & Poules",
        "description": "Compositions de poules, classements officiels détaillés (points, victoires, défaites, goal-average) et résultats.",
    },
    {
        "name": "Scores en Direct",
        "description": "Scores live en temps réel, statut et évolution des matchs en direct le week-end sur toutes les divisions.",
    },
    {
        "name": "Recherche & Meilisearch",
        "description": "Moteur de recherche rapide multi-index : clubs, compétitions, tournois 3x3, gymnases et arbitres.",
    },
    {
        "name": "Monitoring & Diagnostic",
        "description": "Health check, diagnostic des connexions Directus/Meilisearch et état de fonctionnement du service.",
    },
]

try:
    _API_VERSION = _pkg_version("ffbb-data-client")
except PackageNotFoundError:
    _API_VERSION = "0.0.0-dev"

app = FastAPI(
    title="FFBB Data Client API",
    description="""
API REST FastAPI Open Source (auto-hébergeable) pour l'écosystème du Basketball Français (**FFBB**).

Propulsée par **ffbb-data-client**, cette interface unifie l'accès aux données officielles de la **Fédération Française de Basketball** (clubs, calendriers, résultats, classements, scores en direct et recherche avancée).

### 🔒 Authentification & Accès

- **Instance hébergée (`ffbb-api.desimone.fr`)** : l'accès aux routes `/api/*` est **privé** et protégé par clé API (`X-API-Key` ou `Authorization: Bearer <clé>`). Tout appel externe sans clé valide reçoit `HTTP 401/403`.
- **Auto-hébergement autonome** : installez le package (`pip install "ffbb-data-client[server]"`) et lancez votre propre instance (`uvicorn ffbb_data_client.api:app`). Elle démarre sans clé par défaut et peut être privatisée via la variable d'environnement `FFBB_API_KEY`.
    """,
    version=_API_VERSION,
    openapi_tags=TAGS_METADATA,
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
    contact={
        "name": "Équipe ffbb-data-client",
        "url": "https://github.com/nickdesi/ffbb-data-client",
    },
    license_info={
        "name": "Apache-2.0",
        "url": "https://www.apache.org/licenses/LICENSE-2.0",
    },
)


def custom_openapi() -> dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=TAGS_METADATA,
    )
    openapi_schema["servers"] = [
        {
            "url": "https://ffbb-api.desimone.fr",
            "description": "Instance Privée (clé X-API-Key requise)",
        },
        {"url": "/", "description": "Instance Locale / Auto-hébergée"},
    ]
    components = openapi_schema.setdefault("components", {})
    components["securitySchemes"] = {
        "ApiKeyAuth": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": "Clé API privée transmise dans l'en-tête X-API-Key.",
        },
        "BearerAuth": {
            "type": "http",
            "scheme": "bearer",
            "description": "Clé API privée transmise en Bearer token (Authorization: Bearer <clé>).",
        },
    }
    openapi_schema["security"] = [{"ApiKeyAuth": []}, {"BearerAuth": []}]
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi  # type: ignore[method-assign]

register_middlewares_and_handlers(app)
app.include_router(ops_router)
app.include_router(search_router)
app.include_router(clubs_router)
app.include_router(poules_router)
app.include_router(rencontres_router)
app.include_router(assets_router)
register_static_routes(app)

__all__ = [
    "_client",
    "_memory_watchdog_task",
    "_resolve_watchdog_thresholds_mb",
    "app",
    "custom_openapi",
    "get_client",
    "lifespan",
]
