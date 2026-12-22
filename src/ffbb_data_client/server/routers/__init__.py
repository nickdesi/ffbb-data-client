"""FastAPI routers for the FFBB Data Client API server."""

from .assets import _national_logos_sync_loop, trim_asset_cache
from .assets import router as assets_router
from .clubs import router as clubs_router
from .ops import register_static_routes
from .ops import router as ops_router
from .poules import router as poules_router
from .rencontres import router as rencontres_router
from .search import router as search_router

__all__ = [
    "_national_logos_sync_loop",
    "assets_router",
    "clubs_router",
    "ops_router",
    "poules_router",
    "register_static_routes",
    "rencontres_router",
    "search_router",
    "trim_asset_cache",
]
