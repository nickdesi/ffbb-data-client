"""Monitoring, health, Prometheus metrics, API docs, and static website router."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ...helpers.meilisearch_fallback import _POULE_TO_COMP_CACHE, _SPORTSREGIONS_CACHE
from ...utils.retry_utils import waf_blocked_hosts
from ...utils.secure_logging import get_secure_logger
from .. import middleware
from ..cache import (
    _logo_cache,
    _org_cache,
    _salle_cache,
    get_singleflight_cache_sizes,
)
from ..compat import api_attr
from ..middleware import _get_process_rss_mb

logger = get_secure_logger("ffbb_data_client.api")
router = APIRouter()

_BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent
_WEBSITE_DIR = _BASE_DIR / "website"
if not _WEBSITE_DIR.exists():
    _WEBSITE_DIR = Path("/app/website")


class HealthResponse(BaseModel):
    status: str = Field(..., examples=["healthy"])
    service: str = Field(..., examples=["ffbb-data-client-api"])
    timestamp: str = Field(..., examples=["2026-03-31T10:00:00+00:00"])


class ReadinessResponse(BaseModel):
    status: str = Field(..., examples=["ready"])
    service: str = Field(..., examples=["ffbb-data-client-api"])
    timestamp: str = Field(..., examples=["2026-03-31T10:00:00+00:00"])
    checks: dict[str, str] = Field(
        ..., examples=[{"directus": "disabled", "meilisearch": "ok"}]
    )
    runtime: dict[str, Any] = Field(default_factory=dict)


def get_client() -> Any:
    from ..compat import get_client as _default_get_client

    return api_attr("get_client", _default_get_client)()


@router.get(
    "/health",
    tags=["Monitoring & Diagnostic"],
    summary="Diagnostic de l'API (/health)",
    operation_id="getHealth",
    response_model=HealthResponse,
)
async def health():
    """Vérifie l'état de fonctionnement et la disponibilité de l'API REST."""
    return {
        "status": "healthy",
        "service": "ffbb-data-client-api",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get(
    "/health/ready",
    tags=["Monitoring & Diagnostic"],
    summary="Readiness probe avec dépendances (/health/ready)",
    operation_id="getReadiness",
    response_model=ReadinessResponse,
)
async def health_ready(response: Response):
    """Vérifie la disponibilité réelle du serveur, de Meilisearch et expose la télémétrie worker."""
    client = get_client()
    checks: dict[str, str] = {}
    is_ready = True

    from ...config import is_directus_enabled

    directus_disabled = (
        type(client).__name__ == "FFBBDataClient" and not is_directus_enabled()
    )

    async def _check_directus() -> tuple[str, bool]:
        if directus_disabled:
            return "disabled", True
        try:
            saisons = await client.get_saisons_async()
            status = "ok" if saisons else "empty"
            ok = True
        except Exception as e:
            logger.warning("Erreur check readiness directus: %s", e)
            status = "error"
            ok = False
        if waf_blocked_hosts():
            status = "waf_blocked"
        return status, ok

    async def _check_meilisearch() -> tuple[str, bool]:
        try:
            res = await client.multi_search_async(name="Clermont", limit=1)
            return ("ok" if res else "empty"), True
        except Exception as e:
            logger.warning("Erreur check readiness meilisearch: %s", e)
            return "error", False

    (directus_status, directus_ok), (meili_status, meili_ok) = await asyncio.gather(
        _check_directus(), _check_meilisearch()
    )
    checks["directus"] = directus_status
    checks["meilisearch"] = meili_status
    is_ready = directus_ok and meili_ok

    if not is_ready:
        response.status_code = 503

    return {
        "status": "ready" if is_ready else "not_ready",
        "service": "ffbb-data-client-api",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
        "runtime": {
            "pid": os.getpid(),
            "rss_mb": round(_get_process_rss_mb(), 1),
            "sportsregions_cache": len(_SPORTSREGIONS_CACHE),
            "poule_comp_cache": len(_POULE_TO_COMP_CACHE),
        },
    }


@router.head("/health", include_in_schema=False)
async def health_head():
    return Response(status_code=200)


@router.get(
    "/metrics",
    tags=["Monitoring & Diagnostic"],
    summary="Métriques Prometheus de l'API (/metrics)",
    operation_id="getPrometheusMetrics",
    response_class=Response,
)
async def metrics():
    """Expose les métriques temps réel du serveur au format officiel Prometheus."""
    with middleware._metrics_lock:
        uptime = time.time() - middleware._API_START_TIME
        requests = dict(middleware._http_requests)
        lat_buckets = list(middleware._http_latency_bucket_counts)
        lat_sum = middleware._http_latency_sum
        lat_count = middleware._http_latency_count
        inflight = middleware._http_inflight

    lines: list[str] = [
        "# HELP ffbb_api_uptime_seconds Uptime du serveur API en secondes",
        "# TYPE ffbb_api_uptime_seconds gauge",
        f"ffbb_api_uptime_seconds {uptime:.2f}",
        "",
        "# HELP ffbb_api_http_requests_total Total des requetes HTTP reçues par methode, route et statut",
        "# TYPE ffbb_api_http_requests_total counter",
    ]
    for (method, path, status), count in sorted(requests.items()):
        lines.append(
            f'ffbb_api_http_requests_total{{method="{method}",path="{path}",status="{status}"}} {count}'
        )

    lines += [
        "",
        "# HELP ffbb_api_http_latency_seconds Latence des requetes HTTP en secondes",
        "# TYPE ffbb_api_http_latency_seconds histogram",
    ]
    cumulative = 0
    for i, bound in enumerate(middleware._LATENCY_BUCKETS):
        cumulative += lat_buckets[i]
        lines.append(
            f'ffbb_api_http_latency_seconds_bucket{{le="{bound}"}} {cumulative}'
        )
    lines.append(f'ffbb_api_http_latency_seconds_bucket{{le="+Inf"}} {lat_count}')
    lines.append(f"ffbb_api_http_latency_seconds_sum {lat_sum:.4f}")
    lines.append(f"ffbb_api_http_latency_seconds_count {lat_count}")

    lines += [
        "",
        "# HELP ffbb_api_http_inflight_requests Requetes HTTP actuellement en cours d'execution",
        "# TYPE ffbb_api_http_inflight_requests gauge",
        f"ffbb_api_http_inflight_requests {inflight}",
        "",
        "# HELP ffbb_api_cache_entries Nombre d'elements dans les caches LRU en memoire",
        "# TYPE ffbb_api_cache_entries gauge",
        f'ffbb_api_cache_entries{{cache="organisme"}} {len(_org_cache)}',
        f'ffbb_api_cache_entries{{cache="logo"}} {len(_logo_cache)}',
        f'ffbb_api_cache_entries{{cache="salle"}} {len(_salle_cache)}',
        f'ffbb_api_cache_entries{{cache="sportsregions"}} {len(_SPORTSREGIONS_CACHE)}',
        f'ffbb_api_cache_entries{{cache="poule_comp"}} {len(_POULE_TO_COMP_CACHE)}',
        *(
            f'ffbb_api_cache_entries{{cache="{name}"}} {size}'
            for name, size in get_singleflight_cache_sizes().items()
        ),
        "",
        "# HELP ffbb_upstream_waf_blocked_seconds Secondes restantes du disjoncteur WAF par hote amont",
        "# TYPE ffbb_upstream_waf_blocked_seconds gauge",
        *(
            f'ffbb_upstream_waf_blocked_seconds{{host="{host}"}} {remaining}'
            for host, remaining in waf_blocked_hosts().items()
        ),
        "",
    ]

    return Response(
        content="\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.api_route("/docs", methods=["GET", "HEAD"], include_in_schema=False)
async def scalar_api_reference(request: Request):
    """Modern interactive API Reference powered by Scalar."""
    if request.method == "HEAD":
        return Response(status_code=200, media_type="text/html")
    html_content = """<!doctype html>
<html lang="fr">
  <head>
    <title>API FFBB — Documentation & Interactive API Reference</title>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <link rel="icon" type="image/png" sizes="48x48" href="/assets/favicon-48x48.png">
    <style>
      body { margin: 0; padding: 0; background: #07090e; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    </style>
  </head>
  <body>
    <script
      id="api-reference"
      data-url="/openapi.json"
      data-configuration='{
        "theme": "purple",
        "darkMode": true,
        "showSidebar": true,
        "searchHotKey": "k",
        "defaultHttpClient": {
          "targetKey": "python",
          "clientKey": "httpx"
        }
      }'></script>
    <script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference"></script>
  </body>
</html>
"""
    return HTMLResponse(content=html_content, status_code=200)


@router.api_route("/swagger", methods=["GET", "HEAD"], include_in_schema=False)
async def swagger_ui(request: Request):
    """Standard Clean Swagger UI without broken CSS overrides."""
    if request.method == "HEAD":
        return Response(status_code=200, media_type="text/html")
    return get_swagger_ui_html(
        openapi_url="/openapi.json",
        title="API FFBB — Swagger UI",
        swagger_favicon_url="/assets/favicon-48x48.png",
        swagger_ui_parameters={
            "defaultModelsExpandDepth": 1,
            "docExpansion": "list",
            "filter": True,
            "displayRequestDuration": True,
            "tryItOutEnabled": True,
        },
    )


@router.api_route("/redoc", methods=["GET", "HEAD"], include_in_schema=False)
async def redoc_ui(request: Request):
    """ReDoc Documentation."""
    if request.method == "HEAD":
        return Response(status_code=200, media_type="text/html")
    return get_redoc_html(
        openapi_url="/openapi.json",
        title="API FFBB — ReDoc",
        redoc_favicon_url="/assets/favicon-48x48.png",
    )


def register_static_routes(app: FastAPI) -> None:
    """Mount website static files and fallback index routes."""
    if _WEBSITE_DIR.exists():
        assets_dir = _WEBSITE_DIR / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        css_dir = _WEBSITE_DIR / "css"
        if css_dir.exists():
            app.mount("/css", StaticFiles(directory=str(css_dir)), name="css")

        @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
        async def serve_index(request: Request):
            website_dir: Path = api_attr("_WEBSITE_DIR", _WEBSITE_DIR)
            index_file = website_dir / "index.html"
            if index_file.exists():
                if request.method == "HEAD":
                    return Response(status_code=200, media_type="text/html")
                return HTMLResponse(
                    content=index_file.read_text(encoding="utf-8"), status_code=200
                )
            return {
                "service": "ffbb-data-client-api",
                "docs": "/docs",
                "swagger": "/swagger",
                "redoc": "/redoc",
            }

        @app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
        async def serve_robots(request: Request):
            if request.method == "HEAD":
                return Response(status_code=200, media_type="text/plain")
            website_dir: Path = api_attr("_WEBSITE_DIR", _WEBSITE_DIR)
            robots_file = website_dir / "robots.txt"
            if robots_file.exists():
                return FileResponse(robots_file, media_type="text/plain")
            return HTMLResponse("User-agent: *\nAllow: /\n", media_type="text/plain")

        @app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
        async def serve_sitemap(request: Request):
            if request.method == "HEAD":
                return Response(status_code=200, media_type="application/xml")
            website_dir: Path = api_attr("_WEBSITE_DIR", _WEBSITE_DIR)
            sitemap_file = website_dir / "sitemap.xml"
            if sitemap_file.exists():
                return FileResponse(sitemap_file, media_type="application/xml")
            raise HTTPException(status_code=404, detail="Sitemap not found")

        @app.api_route("/llms.txt", methods=["GET", "HEAD"], include_in_schema=False)
        async def serve_llms(request: Request):
            if request.method == "HEAD":
                return Response(status_code=200, media_type="text/plain")
            website_dir: Path = api_attr("_WEBSITE_DIR", _WEBSITE_DIR)
            llms_file = website_dir / "llms.txt"
            if llms_file.exists():
                return FileResponse(llms_file, media_type="text/plain")
            raise HTTPException(status_code=404, detail="llms.txt not found")

        @app.api_route(
            "/llms-full.txt", methods=["GET", "HEAD"], include_in_schema=False
        )
        async def serve_llms_full(request: Request):
            if request.method == "HEAD":
                return Response(status_code=200, media_type="text/plain")
            website_dir: Path = api_attr("_WEBSITE_DIR", _WEBSITE_DIR)
            llms_full_file = website_dir / "llms-full.txt"
            if llms_full_file.exists():
                return FileResponse(llms_full_file, media_type="text/plain")
            raise HTTPException(status_code=404, detail="llms-full.txt not found")

    else:

        @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
        async def fallback_index(request: Request):
            if request.method == "HEAD":
                return Response(status_code=200, media_type="application/json")
            return {
                "service": "ffbb-data-client-api",
                "docs": "/docs",
                "swagger": "/swagger",
                "redoc": "/redoc",
            }
