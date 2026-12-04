"""
FastAPI REST API for FFBB Data Client.
Provides public HTTP endpoints, Scalar modern documentation at /docs,
Swagger UI at /swagger, ReDoc at /redoc, and hosts the official website at /.
"""

from __future__ import annotations

import asyncio
import bisect
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from fastapi import Path as PathParam
from fastapi import Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .clients.ffbb_data_client import FFBBDataClient
from .config import API_FFBB_BASE_URL
from .helpers.club_acronyms import resolve_club_acronym
from .helpers.meilisearch_fallback import (
    _POULE_TO_COMP_CACHE,
    _SPORTSREGIONS_CACHE,
    club_rencontres_from_meilisearch,
    fetch_sportsregions_poule_rencontres,
    organisme_from_meilisearch,
)
from .helpers.normalization import parse_categorie
from .helpers.poule_archive import load_archived_rencontres
from .helpers.scorenco_fallback import (
    extract_poule_id_from_fede_url,
    fetch_scorenco_club_events,
    scorenco_club_window,
    scorenco_place_to_salle,
    scorenco_time_to_paris,
    teams_match,
    teams_match_loose,
)
from .models.organismes_hit import OrganismesHit
from .models.query_fields_manager import QueryFieldsManager
from .utils.retry_utils import aclose_default_clients, waf_blocked_hosts

logger = logging.getLogger(__name__)

# Directories
_BASE_DIR = Path(__file__).resolve().parent.parent.parent
_WEBSITE_DIR = _BASE_DIR / "website"
if not _WEBSITE_DIR.exists():
    _WEBSITE_DIR = Path("/app/website")
_LOGOS_DIR = _BASE_DIR / "data" / "logos"
if not _LOGOS_DIR.exists():
    _LOGOS_DIR = Path("/app/data/logos")


def _get_process_rss_mb() -> float:
    """Mesure le RSS mémoire du processus en Mo de manière native et ultra-légère."""
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
            return (pages * os.sysconf("SC_PAGE_SIZE")) / (1024 * 1024)
    except Exception:
        try:
            import resource

            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        except Exception:
            return 0.0


def _resolve_watchdog_thresholds_mb() -> tuple[float, float]:
    """Retourne les seuils (gc_mb, max_rss_mb) selon le mode mono/multi-worker."""
    is_worker_child = os.getppid() > 1
    default_max = 300.0 if is_worker_child else 500.0
    try:
        max_rss = float(os.getenv("FFBB_WATCHDOG_MAX_RSS_MB", str(default_max)))
    except ValueError:
        max_rss = default_max
    gc_rss = max(120.0, round(max_rss * 0.72, 1))
    return gc_rss, max_rss


async def _memory_watchdog_task() -> None:
    """Watchdog périodique pour prévenir toute fuite mémoire et recycler le worker si nécessaire."""
    import gc
    import signal

    gc_mb, max_rss_mb = _resolve_watchdog_thresholds_mb()
    while True:
        await asyncio.sleep(60)
        try:
            rss_mb = _get_process_rss_mb()
            if rss_mb > gc_mb:
                gc.collect()
                new_rss_mb = _get_process_rss_mb()
                logger.info(
                    "Watchdog mémoire : RSS était de %.1f Mo, après gc.collect(): %.1f Mo",
                    rss_mb,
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
    """Lifespan context manager for startup and graceful shutdown (FastAPI/Context7 standard)."""
    watchdog = asyncio.create_task(_memory_watchdog_task())
    try:
        yield
    finally:
        watchdog.cancel()
        # Attente sans propagation : la tâche annulée lève CancelledError.
        await asyncio.gather(watchdog, return_exceptions=True)
        from .helpers.meilisearch_fallback import aclose_sportsregions_client
        from .helpers.poule_archive import close_archive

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


# ---------------------------------------------------------------------------
# OpenAPI 3.1 Components & Models (https://www.openapis.org/)
# ---------------------------------------------------------------------------
class ErrorDetail(BaseModel):
    code: str = Field(
        description="Code d'erreur machine RFC 7807 (ex: NOT_FOUND, BAD_REQUEST)"
    )
    message: str = Field(
        description="Message d'erreur descriptif lisible pour l'humain"
    )
    status: int = Field(description="Code statut HTTP (ex: 404, 400, 500)")
    errors: list[dict[str, Any]] | None = Field(
        default=None, description="Détails complémentaires de validation si applicable"
    )


class ErrorResponse(BaseModel):
    detail: Any = Field(description="Détail brut rétro-compatible FastAPI")
    error: ErrorDetail = Field(description="Enveloppe d'erreur standardisée")


class HealthResponse(BaseModel):
    status: str = Field(description="Statut du service ('healthy')")
    service: str = Field(description="Nom du service")
    timestamp: str = Field(description="Horodatage ISO-8601 UTC")


class ReadinessResponse(BaseModel):
    status: str = Field(description="Statut de préparation ('ready' ou 'not_ready')")
    service: str = Field(description="Nom du service")
    timestamp: str = Field(description="Horodatage ISO-8601 UTC")
    checks: dict[str, str] = Field(
        description="État individuel des dépendances amont (Directus, Meilisearch)"
    )
    runtime: dict[str, Any] = Field(
        default_factory=dict,
        description="Télémétrie worker (rss_mb, tailles des caches mémoire)",
    )


COMMON_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {
        "model": ErrorResponse,
        "description": "Requête invalide ou paramètre manquant",
    },
    404: {"model": ErrorResponse, "description": "Ressource demandée introuvable"},
    422: {
        "model": ErrorResponse,
        "description": "Erreur de validation sémantique des paramètres",
    },
    500: {
        "model": ErrorResponse,
        "description": "Erreur interne du serveur ou indisponibilité amont FFBB",
    },
    503: {
        "model": ErrorResponse,
        "description": "Dépendance amont FFBB temporairement indisponible",
    },
}
app = FastAPI(
    title="FFBB REST API — Données Officielles du Basket Français",
    summary="API REST officielle & Open Data Basketball pour la Fédération Française de BasketBall",
    description="""
# 🏀 API REST FFBB & Open Data Basketball

Bienvenue sur la documentation interactive officielle de l'API **FFBB Data Client**.

Cette API REST moderne et asynchrone (FastAPI + Pydantic v2, spécification OpenAPI 3.1) permet d'interroger directement
l'ensemble des données publiques de la **Fédération Française de BasketBall** :
- **Clubs & Équipes** : fiches, contacts, adresses et engagements (du niveau départemental à la Betclic Élite).
- **Compétitions & Poules** : calendriers, résultats, feuilles de match et classements officiels.
- **Scores Live** : suivi en temps réel des matchs le week-end.
- **Moteur de recherche** : recherche universelle multi-index optimisée par Meilisearch.

---

### 📚 Écosystème & Liens Utiles
- 📦 **SDK Python (PyPI)** : [`pip install ffbb-data-client`](https://pypi.org/project/ffbb-data-client/)
- ⭐ **Code Source GitHub** : [`https://github.com/nickdesi/ffbb-data-client`](https://github.com/nickdesi/ffbb-data-client)
- 📖 **Documentation Sphinx complète** : [`https://nickdesi.github.io/ffbb-data-client/`](https://nickdesi.github.io/ffbb-data-client/)
""",
    version="2.4.53",
    contact={
        "name": "FFBB Data Client — Support & Open Data",
        "url": "https://github.com/nickdesi/ffbb-data-client/issues",
        "email": "nicolas.desimone@gmail.com",
    },
    license_info={
        "name": "Apache-2.0",
        "identifier": "Apache-2.0",
        "url": "https://www.apache.org/licenses/LICENSE-2.0.html",
    },
    terms_of_service="https://github.com/nickdesi/ffbb-data-client/blob/master/LICENSE.txt",
    openapi_tags=TAGS_METADATA,
    docs_url=None,
    redoc_url=None,
    openapi_url="/openapi.json",
    servers=[
        {
            "url": "https://ffbb-api.desimone.fr",
            "description": "Serveur de Production (Live API)",
        },
        {
            "url": "http://localhost:8000",
            "description": "Serveur Local de Développement",
        },
    ],
    responses=COMMON_RESPONSES,
    lifespan=lifespan,
)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        summary=app.summary,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
        servers=app.servers,
        terms_of_service=app.terms_of_service,
        contact=app.contact,
        license_info=app.license_info,
    )
    openapi_schema["externalDocs"] = {
        "description": "Documentation Sphinx & Spécifications Officielles",
        "url": "https://nickdesi.github.io/ffbb-data-client/",
    }
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Standard Error Formatting Handlers (REST Best Practices RFC 7807)
# ---------------------------------------------------------------------------
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    code_map = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        422: "UNPROCESSABLE_ENTITY",
        429: "RATE_LIMIT_EXCEEDED",
        500: "INTERNAL_SERVER_ERROR",
        502: "BAD_GATEWAY",
        503: "SERVICE_UNAVAILABLE",
    }
    error_code = code_map.get(exc.status_code, f"HTTP_{exc.status_code}")
    message = str(exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "error": {
                "code": error_code,
                "message": message,
                "status": exc.status_code,
            },
        },
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        field = ".".join(str(loc) for loc in err.get("loc", []))
        errors.append(
            {
                "field": field,
                "message": err.get("msg", ""),
                "type": err.get("type", ""),
            }
        )
    return JSONResponse(
        status_code=422,
        content={
            "detail": exc.errors(),
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Erreur de validation des paramètres de la requête.",
                "status": 422,
                "errors": errors,
            },
        },
    )


_cors_env = os.getenv("FFBB_CORS_ORIGINS", "*")
_cors_origins = [origin.strip() for origin in _cors_env.split(",") if origin.strip()]
if "*" in _cors_origins:
    _cors_origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Prometheus Metrics State & Middleware
# ---------------------------------------------------------------------------
_API_START_TIME = time.time()
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
_http_requests: dict[tuple[str, str, int], int] = {}
_http_latency_bucket_counts: list[int] = [0] * (len(_LATENCY_BUCKETS) + 1)
_http_latency_sum: float = 0.0
_http_latency_count: int = 0
_http_inflight: int = 0
_metrics_lock = threading.Lock()


@app.middleware("http")
async def prometheus_metrics_middleware(request: Request, call_next):
    global _http_inflight, _http_latency_sum, _http_latency_count
    with _metrics_lock:
        _http_inflight += 1
    t0 = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        latency = time.perf_counter() - t0
        path = request.url.path
        # Normalize dynamic numeric IDs to prevent metric cardinality explosion
        norm_path = re.sub(r"/\d+", "/{id}", path)
        method = request.method
        with _metrics_lock:
            _http_inflight -= 1
            key = (method, norm_path, status_code)
            _http_requests[key] = _http_requests.get(key, 0) + 1
            _http_latency_sum += latency
            _http_latency_count += 1
            idx = bisect.bisect_left(_LATENCY_BUCKETS, latency)
            if idx < len(_LATENCY_BUCKETS):
                _http_latency_bucket_counts[idx] += 1
            _http_latency_bucket_counts[len(_LATENCY_BUCKETS)] += 1


# Global Client Singleton
_client: FFBBDataClient | None = None


def get_client() -> FFBBDataClient:
    global _client
    if _client is None:
        _client = FFBBDataClient.create()
    return _client


WEEKDAYS_FR = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
MONTHS_FR = [
    "Janvier",
    "Février",
    "Mars",
    "Avril",
    "Mai",
    "Juin",
    "Juillet",
    "Août",
    "Septembre",
    "Octobre",
    "Novembre",
    "Décembre",
]


def format_french_date(iso_str: str) -> str:
    """Formats 'YYYY-MM-DD' into French readable string 'Samedi 12 Décembre 2026'."""
    if not iso_str:
        return ""
    try:
        parts = iso_str.split("-")
        if len(parts) != 3:
            return iso_str
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        dt = datetime(y, m, d)
        weekday = WEEKDAYS_FR[dt.weekday()]
        return f"{weekday} {d} {MONTHS_FR[m - 1]} {y}"
    except Exception:
        return iso_str


def normalize_team_name(
    team_raw: str, comp_name: str = "", eng_numero_equipe: str | int | None = None
) -> str:
    """Normalise le nom d'une équipe en réutilisant le parser centralisé parse_categorie."""
    raw = (team_raw or "").strip()
    comp = (comp_name or "").strip()
    combined = f"{raw} {comp}".strip()

    parsed = parse_categorie(combined)
    cat = parsed.categorie or "SENIOR"
    gender = parsed.sexe or "M"

    if "MIXTE" in combined.upper() or "MIXED" in combined.upper():
        gender = "MIXTE"

    # Priorité au numéro d'équipe explicitement présent dans le nom brut (ex: "STADE CLERMONTOIS - 2")
    # ou dans l'engagement FFBB (eng.numeroEquipe). Pour les jeunes, ne jamais prendre "Division 2" / "Phase 2"
    # du libellé de compétition comme numéro d'équipe.
    m_num = re.search(r"[- ](\d+)$", raw)
    eng_num_str = (
        str(eng_numero_equipe).strip()
        if eng_numero_equipe is not None and str(eng_numero_equipe).strip().isdigit()
        else ""
    )
    if m_num:
        num = m_num.group(1)
    elif eng_num_str:
        num = eng_num_str
    elif cat.startswith("U"):
        parsed_raw = parse_categorie(raw)
        num = str(parsed_raw.numero_equipe) if parsed_raw.numero_equipe else "1"
    else:
        num = str(parsed.numero_equipe) if parsed.numero_equipe else "1"

    if cat.startswith("U"):
        if gender == "MIXTE":
            return f"{cat} MIXTE" if num == "1" else f"{cat} MIXTE {num}"
        return f"{cat} {gender}{num}"

    return f"{cat} {gender}{num}"


def clean_opponent_name(opp_raw: str) -> str:
    if not opp_raw:
        return "Adversaire Inconnu"
    cleaned = opp_raw.strip()
    cleaned = re.sub(r"^(IE\s*[-]?\s*|CTC\s*[-]?\s*)", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


class LRUCache:
    """Bounded LRU cache with TTL eviction using collections.OrderedDict."""

    def __init__(self, maxsize: int = 1024, default_ttl: float | None = 3600.0):
        self.maxsize = maxsize
        self.default_ttl = default_ttl
        self._cache: OrderedDict[Any, tuple[Any, float | None]] = OrderedDict()

    def get(self, key: Any, default: Any = None) -> Any:
        if key not in self._cache:
            return default
        val, expiry = self._cache[key]
        if expiry is not None and time.monotonic() > expiry:
            del self._cache[key]
            return default
        self._cache.move_to_end(key)
        return val

    def set(self, key: Any, value: Any, ttl: float | None = None) -> None:
        effective_ttl = ttl if ttl is not None else self.default_ttl
        expiry = time.monotonic() + effective_ttl if effective_ttl is not None else None
        if key in self._cache:
            self._cache.move_to_end(key)
        self._cache[key] = (value, expiry)
        if len(self._cache) > self.maxsize:
            self._cache.popitem(last=False)

    def __contains__(self, key: Any) -> bool:
        if key not in self._cache:
            return False
        val, expiry = self._cache[key]
        if expiry is not None and time.monotonic() > expiry:
            del self._cache[key]
            return False
        return True

    def __getitem__(self, key: Any) -> Any:
        val = self.get(key)
        if val is None and key not in self:
            raise KeyError(key)
        return val

    def __setitem__(self, key: Any, value: Any) -> None:
        self.set(key, value)


# Cache dictionaries with bounded capacity
_org_cache = LRUCache(maxsize=256, default_ttl=1800.0)
_logo_cache = LRUCache(maxsize=512, default_ttl=3600.0)
_salle_cache = LRUCache(maxsize=512, default_ttl=3600.0)


def get_cached_organisme(client, org_id: Any):
    if not org_id:
        return None
    try:
        oid = int(org_id)
    except Exception:
        return None
    if oid in _org_cache:
        return _org_cache[oid]
    try:
        org = client.get_organisme(oid)
        if org:
            _org_cache[oid] = org
        return org
    except Exception:
        return None


async def get_cached_organisme_async(client, org_id: Any):
    if not org_id:
        return None
    try:
        oid = int(org_id)
    except Exception:
        return None
    if oid in _org_cache:
        return _org_cache[oid]
    try:
        org = await client.get_organisme_async(oid)
        if org:
            _org_cache[oid] = org
        return org
    except Exception:
        return None


def resolve_exact_salle_address(
    client, salle_id: Any = None, org_id: Any = None, default_name: str = ""
) -> str:
    """Résout l'adresse complète et exacte du gymnase via l'API FFBB (Nom, Rue, CP Ville) de façon synchrone."""
    s_id_clean = (
        str(getattr(salle_id, "id", None) or salle_id or "").strip() if salle_id else ""
    )
    org_id_clean = str(org_id or "").strip() if org_id else ""

    # Mutualisation de cache : recherche par salle directe, par organisme, ou par clé composite
    if s_id_clean and f"salle_{s_id_clean}" in _salle_cache:
        return str(_salle_cache[f"salle_{s_id_clean}"])
    if not s_id_clean and org_id_clean and f"org_{org_id_clean}" in _salle_cache:
        return str(_salle_cache[f"org_{org_id_clean}"])
    cache_key = f"{s_id_clean}_{org_id_clean}"
    if cache_key in _salle_cache:
        return str(_salle_cache[cache_key])

    nom = ""
    adresse = ""
    cp = ""
    ville = ""

    if salle_id:
        try:
            s_id = getattr(salle_id, "id", None) or salle_id
            salle = client.get_salle(str(s_id))
            if salle:
                nom = getattr(salle, "libelle", "") or getattr(salle, "nom", "") or ""
                adresse = getattr(salle, "adresse", "") or ""
                cp = getattr(salle, "codePostal", "") or getattr(salle, "cp", "") or ""
                ville = getattr(salle, "ville", "") or ""
        except Exception:
            logger.debug("Erreur lors de la récupération des détails de la salle")

    if salle_id and (not cp or not ville):
        try:
            s_id_str = str(getattr(salle_id, "id", None) or salle_id)
            queries = [adresse] if adresse else []
            if nom:
                queries.append(nom)
            for q in queries:
                res = client.search_salles(q)
                if res and getattr(res, "hits", None):
                    for h in res.hits:
                        carto_id = getattr(
                            getattr(h, "cartographie", None), "cartographie_id", ""
                        )
                        if (
                            carto_id == f"S-{s_id_str}"
                            or str(getattr(h, "id", "")) == s_id_str
                        ):
                            c = getattr(h, "commune", None)
                            if c:
                                cp = (
                                    getattr(c, "code_postal", "")
                                    or getattr(c, "codePostal", "")
                                    or ""
                                )
                                ville = getattr(c, "libelle", "") or ""
                            break
                if cp and ville:
                    break
        except Exception:
            logger.debug("Erreur lors de la recherche complémentaire de la salle")

    if org_id and (not cp or not ville or not nom or not adresse):
        try:
            org = get_cached_organisme(client, org_id)
            if org:
                o_salle = getattr(org, "salle", None)
                if o_salle:
                    if not nom:
                        nom = (
                            getattr(o_salle, "libelle", "")
                            or getattr(o_salle, "nom", "")
                            or ""
                        )
                    if not adresse:
                        adresse = getattr(o_salle, "adresse", "") or ""
                    c = getattr(o_salle, "commune", None)
                    if c:
                        if not cp:
                            cp = (
                                getattr(c, "codePostal", "")
                                or getattr(c, "code_postal", "")
                                or ""
                            )
                        if not ville:
                            ville = getattr(c, "libelle", "") or ""

                if not cp or not ville:
                    c = getattr(org, "commune", None)
                    if c:
                        if not cp:
                            cp = (
                                getattr(c, "codePostal", "")
                                or getattr(c, "code_postal", "")
                                or ""
                            )
                        if not ville:
                            ville = getattr(c, "libelle", "") or ""
        except Exception:
            logger.debug("Erreur lors de la récupération de la salle organisme")

    cp_ville = f"{cp} {ville}".strip()
    parts = [p for p in [nom, adresse, cp_ville] if p]
    if parts:
        res = ", ".join(parts)
        _salle_cache[cache_key] = res
        if s_id_clean:
            _salle_cache[f"salle_{s_id_clean}"] = res
        if org_id_clean and not s_id_clean:
            _salle_cache[f"org_{org_id_clean}"] = res
        return res

    return default_name or "Lieu à confirmer"


async def resolve_exact_salle_address_async(
    client, salle_id: Any = None, org_id: Any = None, default_name: str = ""
) -> str:
    """Résout l'adresse complète et exacte du gymnase de façon asynchrone non-bloquante."""
    s_id_clean = (
        str(getattr(salle_id, "id", None) or salle_id or "").strip() if salle_id else ""
    )
    org_id_clean = str(org_id or "").strip() if org_id else ""

    # Mutualisation de cache : recherche par salle directe, par organisme, ou par clé composite
    if s_id_clean and f"salle_{s_id_clean}" in _salle_cache:
        return str(_salle_cache[f"salle_{s_id_clean}"])
    if not s_id_clean and org_id_clean and f"org_{org_id_clean}" in _salle_cache:
        return str(_salle_cache[f"org_{org_id_clean}"])
    cache_key = f"{s_id_clean}_{org_id_clean}"
    if cache_key in _salle_cache:
        return str(_salle_cache[cache_key])

    nom = ""
    adresse = ""
    cp = ""
    ville = ""

    if salle_id:
        try:
            s_id = getattr(salle_id, "id", None) or salle_id
            if type(client).__name__ == "FFBBDataClient" and os.getenv(
                "FFBB_ENABLE_DIRECTUS", "0"
            ).lower() not in ("1", "true", "yes"):
                from .helpers.meilisearch_fallback import salle_from_meilisearch

                salle_hit = await salle_from_meilisearch(str(s_id))
                if salle_hit:
                    nom = str(
                        salle_hit.get("libelle") or salle_hit.get("nom") or ""
                    ).strip()
                    adresse = str(salle_hit.get("adresse") or "").strip()
                    commune = salle_hit.get("commune") or {}
                    carto = salle_hit.get("cartographie") or {}
                    if isinstance(commune, dict):
                        cp = str(
                            commune.get("codePostal")
                            or commune.get("code_postal")
                            or ""
                        ).strip()
                        ville = str(commune.get("libelle") or "").strip()
                    if (not cp or not ville) and isinstance(carto, dict):
                        cp = cp or str(carto.get("codePostal") or "").strip()
                        ville = ville or str(carto.get("ville") or "").strip()
            else:
                salle = await client.get_salle_async(str(s_id))
                if salle:
                    nom = (
                        getattr(salle, "libelle", "") or getattr(salle, "nom", "") or ""
                    )
                    adresse = getattr(salle, "adresse", "") or ""
                    cp = (
                        getattr(salle, "codePostal", "")
                        or getattr(salle, "cp", "")
                        or ""
                    )
                    ville = getattr(salle, "ville", "") or ""
        except Exception:
            logger.debug("Erreur lors de la récupération async des détails de la salle")

    if salle_id and (not cp or not ville):
        try:
            s_id_str = str(getattr(salle_id, "id", None) or salle_id)
            queries = [adresse] if adresse else []
            if nom:
                queries.append(nom)
            for q in queries:
                res = await client.search_salles_async(q)
                if res and getattr(res, "hits", None):
                    for h in res.hits:
                        carto_id = getattr(
                            getattr(h, "cartographie", None), "cartographie_id", ""
                        )
                        if (
                            carto_id == f"S-{s_id_str}"
                            or str(getattr(h, "id", "")) == s_id_str
                        ):
                            c = getattr(h, "commune", None)
                            if c:
                                cp = (
                                    getattr(c, "code_postal", "")
                                    or getattr(c, "codePostal", "")
                                    or ""
                                )
                                ville = getattr(c, "libelle", "") or ""
                            break
                if cp and ville:
                    break
        except Exception:
            logger.debug("Erreur lors de la recherche complémentaire async de la salle")

    if org_id and (not cp or not ville or not nom or not adresse):
        try:
            org = await get_cached_organisme_async(client, org_id)
            if org:
                o_salle = getattr(org, "salle", None)
                if o_salle:
                    if not nom:
                        nom = (
                            getattr(o_salle, "libelle", "")
                            or getattr(o_salle, "nom", "")
                            or ""
                        )
                    if not adresse:
                        adresse = getattr(o_salle, "adresse", "") or ""
                    c = getattr(o_salle, "commune", None)
                    if c:
                        if not cp:
                            cp = (
                                getattr(c, "codePostal", "")
                                or getattr(c, "code_postal", "")
                                or ""
                            )
                        if not ville:
                            ville = getattr(c, "libelle", "") or ""

                if not cp or not ville:
                    c = getattr(org, "commune", None)
                    if c:
                        if not cp:
                            cp = (
                                getattr(c, "codePostal", "")
                                or getattr(c, "code_postal", "")
                                or ""
                            )
                        if not ville:
                            ville = getattr(c, "libelle", "") or ""
        except Exception:
            logger.debug("Erreur lors de la récupération async de la salle organisme")

    cp_ville = f"{cp} {ville}".strip()
    parts = [p for p in [nom, adresse, cp_ville] if p]
    if parts:
        res = ", ".join(parts)
        _salle_cache[cache_key] = res
        if s_id_clean:
            _salle_cache[f"salle_{s_id_clean}"] = res
        if org_id_clean and not s_id_clean:
            _salle_cache[f"org_{org_id_clean}"] = res
        return res

    return default_name or "Lieu à confirmer"


@app.get(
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


@app.get(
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

    directus_disabled = type(client).__name__ == "FFBBDataClient" and os.getenv(
        "FFBB_ENABLE_DIRECTUS", "0"
    ).lower() in ("0", "false", "no")
    if directus_disabled:
        checks["directus"] = "disabled"
    else:
        try:
            saisons = await client.get_saisons_async()
            checks["directus"] = "ok" if saisons else "empty"
        except Exception as e:
            logger.warning("Erreur check readiness directus: %s", e)
            checks["directus"] = "error"
            is_ready = False
        # Bloqué mais servi via Meilisearch : dégradé, pas indisponible.
        if waf_blocked_hosts():
            checks["directus"] = "waf_blocked"

    try:
        res = await asyncio.to_thread(client.multi_search, name="Clermont")
        checks["meilisearch"] = "ok" if res else "empty"
    except Exception as e:
        logger.warning("Erreur check readiness meilisearch: %s", e)
        checks["meilisearch"] = "error"
        is_ready = False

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


@app.head("/health", include_in_schema=False)
async def health_head():
    return Response(status_code=200)


@app.get(
    "/metrics",
    tags=["Monitoring & Diagnostic"],
    summary="Métriques Prometheus de l'API (/metrics)",
    operation_id="getPrometheusMetrics",
    response_class=Response,
)
async def metrics():
    """Expose les métriques temps réel du serveur au format officiel Prometheus."""
    with _metrics_lock:
        uptime = time.time() - _API_START_TIME
        requests = dict(_http_requests)
        lat_buckets = list(_http_latency_bucket_counts)
        lat_sum = _http_latency_sum
        lat_count = _http_latency_count
        inflight = _http_inflight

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
    for i, bound in enumerate(_LATENCY_BUCKETS):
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
        f'ffbb_api_cache_entries{{cache="organisme"}} {len(_org_cache._cache)}',
        f'ffbb_api_cache_entries{{cache="logo"}} {len(_logo_cache._cache)}',
        f'ffbb_api_cache_entries{{cache="salle"}} {len(_salle_cache._cache)}',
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


@app.get(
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
    """
    Recherche universelle rapide multi-index optimisée par Meilisearch.

    Permet d'interroger simultanément :
    - 🏀 **Clubs & Organismes** (nom officiel, sigle, commune, code postal)
    - 🏆 **Compétitions & Championnats** (départemental, régional, national)
    - 📍 **Salles & Gymnases** (nom, adresse, ville)
    - ⚡ **Tournois & Terrains 3x3**
    """
    search_term = (query or q or "").strip()
    if len(search_term) < 2:
        raise HTTPException(
            status_code=400,
            detail="Le terme de recherche doit comporter au moins 2 caractères.",
        )
    client = get_client()
    try:
        results, acronym_hits = await asyncio.gather(
            asyncio.to_thread(client.multi_search, name=search_term),
            resolve_club_acronym(search_term),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur de recherche: {e}")
    return _merge_acronym_hits(results, acronym_hits, search_term)


def _merge_acronym_hits(results: Any, acronym_hits: list[dict], term: str) -> Any:
    """Ajoute aux organismes les clubs trouvés par sigle (ex: JAV -> Jeanne d'Arc de Vichy).

    Ordre : noms contenant le terme tel quel, puis clubs résolus par sigle, puis le reste.
    """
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


def _meili_salle_location(salle: Any) -> str:
    """Formate la salle d'un hit Meilisearch en « Nom, Rue, CP Ville »."""
    if not isinstance(salle, dict):
        return ""
    carto = salle.get("cartographie") or {}
    if not isinstance(carto, dict):
        carto = {}
    cp_ville = f"{carto.get('codePostal') or ''} {carto.get('ville') or ''}".strip()
    parts = [
        str(salle.get("libelle") or salle.get("nom") or "").strip(),
        str(salle.get("adresse") or "").strip(),
        str(salle.get("adresseComplement") or "").strip(),
        cp_ville,
    ]
    return ", ".join(p for p in parts if p)


def _meili_hit_to_match_card(
    hm: dict[str, Any], club_code: str, club_logo_url: str | None
) -> dict[str, Any]:
    """Convertit un hit Meilisearch ffbbserver_rencontres en carte de match normalisée avec logos."""
    org1 = hm.get("idOrganismeEquipe1") or {}
    org2 = hm.get("idOrganismeEquipe2") or {}
    is_h = (org1.get("code") if isinstance(org1, dict) else None) == club_code
    neq1 = hm.get("nomEquipe1", "") or ""
    neq2 = hm.get("nomEquipe2", "") or ""
    p_obj = hm.get("idPoule") or {}
    dt_r = hm.get("date_rencontre") or hm.get("date") or ""
    d_iso = dt_r[:10]
    r1 = hm.get("resultatEquipe1")
    r2 = hm.get("resultatEquipe2")
    r1_int = int(r1) if r1 is not None and str(r1).isdigit() else None
    r2_int = int(r2) if r2 is not None and str(r2).isdigit() else None

    opp_org = org2 if is_h else org1
    opp_logo_raw = opp_org.get("logo") if isinstance(opp_org, dict) else None
    opp_logo_id = (
        opp_logo_raw.get("id")
        if isinstance(opp_logo_raw, dict)
        else (opp_logo_raw if isinstance(opp_logo_raw, str) else None)
    )
    card: dict[str, Any] = {
        "ffbbMatchId": str(hm.get("id")),
        "team": neq1 if is_h else neq2,
        "opponent": neq2 if is_h else neq1,
        "date": format_french_date(d_iso) if d_iso else "",
        "dateISO": d_iso,
        "time": dt_r[11:16],
        "location": _meili_salle_location(hm.get("salle")),
        "isHome": is_h,
        "competition": (hm.get("competitionId") or {}).get("nom", "") or "",
        "poule": p_obj.get("nom", "") or "",
        "pouleId": str(p_obj.get("id", "") or ""),
        "round": hm.get("numeroJournee"),
        "isPlayed": bool(hm.get("joue") or r1_int is not None),
        "scoreLocal": r1_int if is_h else r2_int,
        "scoreOpponent": r2_int if is_h else r1_int,
        "scoreEquipe1": r1_int,
        "scoreEquipe2": r2_int,
        "competitionUrl": hm.get("url_competition", "") or "",
        "teamLogo": club_logo_url,
    }
    if opp_logo_id:
        card["opponentLogo"] = f"/api/v1/assets/{opp_logo_id}"
    return card


def _merge_official_poule_rencontres_to_club(
    matches_list: list[dict[str, Any]],
    poule_rencontres_by_pid: dict[str, list[dict[str, Any]]],
    club_name: str,
    club_logo_url: str | None,
    date_min_iso: str,
    date_max_iso: str,
    organisme_id: int | str | None = None,
) -> bool:
    """Complète ``matches_list`` avec les rencontres officielles FFBB (SportsRegions / archive).

    Appelée avant Score'n'co pour que les journées hors fenêtre Meilisearch portent
    les noms d'équipes officiels FFBB ; Score'n'co ne fait ensuite qu'enrichir horaires/salles.
    """
    if not poule_rencontres_by_pid:
        return False

    poule_meta: dict[str, dict[str, str]] = {}
    poule_teams: dict[str, set[str]] = {}
    opp_logos: dict[str, str] = {}
    for m in matches_list:
        pid = str(m.get("pouleId") or "")
        if pid and pid not in poule_meta:
            poule_meta[pid] = {
                "competition": str(m.get("competition") or ""),
                "poule": str(m.get("poule") or ""),
                "competitionUrl": str(m.get("competitionUrl") or ""),
            }
        if pid and m.get("team"):
            poule_teams.setdefault(pid, set()).add(str(m["team"]))
        opp = _norm_team_label(str(m.get("opponent") or ""))
        logo = str(m.get("opponentLogo") or "")
        if opp and logo and opp not in opp_logos:
            opp_logos[opp] = logo

    changed = False
    for pid, rows in poule_rencontres_by_pid.items():
        if not pid or not rows:
            continue
        meta = poule_meta.get(pid) or {}
        known_club_teams = poule_teams.get(pid) or set()
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id") or "")
            if not rid or rid.startswith("sc_"):
                continue
            dt_r = str(r.get("date_rencontre") or r.get("date") or "")
            d_iso = dt_r[:10]
            if not d_iso or d_iso == "1970-01-01":
                continue
            if (date_min_iso and d_iso < date_min_iso) or (
                date_max_iso and d_iso > date_max_iso
            ):
                continue

            neq1 = str(r.get("nomEquipe1") or "").strip()
            neq2 = str(r.get("nomEquipe2") or "").strip()
            if not neq1 or not neq2:
                continue
            target_oid = str(organisme_id or "").strip()
            raw_org1 = r.get("idOrganismeEquipe1")
            raw_org2 = r.get("idOrganismeEquipe2")
            oid1 = str(
                raw_org1.get("id") if isinstance(raw_org1, dict) else (raw_org1 or "")
            ).strip()
            oid2 = str(
                raw_org2.get("id") if isinstance(raw_org2, dict) else (raw_org2 or "")
            ).strip()
            if target_oid and (oid1 or oid2):
                # Priorité absolue à l'ID organisme FFBB officiel : zéro ambiguïté.
                m1 = oid1 == target_oid
                m2 = oid2 == target_oid
            else:
                # Repli strict uniquement pour les sources sans ID organisme (ex: HTML SportsRegions).
                m1 = teams_match(neq1, club_name) or any(
                    teams_match(neq1, t) for t in known_club_teams
                )
                m2 = teams_match(neq2, club_name) or any(
                    teams_match(neq2, t) for t in known_club_teams
                )
            if not m1 and not m2:
                continue
            is_home = bool(m1 and not m2) or bool(m1 and m2)
            team_label = neq1 if is_home else neq2
            opp_name = neq2 if is_home else neq1

            r1_raw = r.get("resultatEquipe1")
            r2_raw = r.get("resultatEquipe2")
            r1_int = (
                int(r1_raw)
                if r1_raw is not None and str(r1_raw).lstrip("-").isdigit()
                else None
            )
            r2_int = (
                int(r2_raw)
                if r2_raw is not None and str(r2_raw).lstrip("-").isdigit()
                else None
            )
            is_played = (
                bool(r.get("joue")) and r1_int is not None and r2_int is not None
            )
            horaire = str(r.get("horaire") or "").strip()
            if not horaire and len(dt_r) >= 16 and dt_r[11:16] not in ("", "00:00"):
                horaire = dt_r[11:16]
            location = str(r.get("location") or "").strip() or _meili_salle_location(
                r.get("salle")
            )

            existing = next(
                (
                    card
                    for card in matches_list
                    if card.get("ffbbMatchId") == rid
                    or (
                        card.get("dateISO") == d_iso
                        and card.get("pouleId") == pid
                        and bool(card.get("isHome")) == is_home
                        and (
                            teams_match(str(card.get("opponent") or ""), opp_name)
                            or teams_match_loose(
                                str(card.get("opponent") or ""), opp_name
                            )
                        )
                    )
                ),
                None,
            )
            if existing is not None:
                if not existing.get("round") and r.get("numeroJournee"):
                    existing["round"] = str(r.get("numeroJournee"))
                    changed = True
                if not existing.get("isPlayed") and is_played:
                    existing["isPlayed"] = True
                    existing["scoreEquipe1"] = r1_int
                    existing["scoreEquipe2"] = r2_int
                    existing["scoreLocal"] = r1_int if is_home else r2_int
                    existing["scoreOpponent"] = r2_int if is_home else r1_int
                    changed = True
                continue

            card: dict[str, Any] = {
                "ffbbMatchId": rid,
                "team": team_label,
                "opponent": opp_name,
                "date": format_french_date(d_iso),
                "dateISO": d_iso,
                "time": horaire or "00:00",
                "location": location,
                "isHome": is_home,
                "competition": meta.get("competition", ""),
                "poule": meta.get("poule", ""),
                "pouleId": pid,
                "round": str(r.get("numeroJournee") or "") or None,
                "isPlayed": is_played,
                "scoreLocal": (r1_int if is_home else r2_int) if is_played else None,
                "scoreOpponent": (r2_int if is_home else r1_int) if is_played else None,
                "scoreEquipe1": r1_int if is_played else None,
                "scoreEquipe2": r2_int if is_played else None,
                "competitionUrl": meta.get("competitionUrl", ""),
                "teamLogo": club_logo_url,
            }
            opp_logo = opp_logos.get(_norm_team_label(opp_name))
            if not opp_logo:
                for known_opp, known_logo in opp_logos.items():
                    if teams_match(known_opp, opp_name):
                        opp_logo = known_logo
                        break
            if opp_logo:
                card["opponentLogo"] = opp_logo
            matches_list.append(card)
            changed = True
    return changed


def _ffbb_competition_path(raw_url: Any) -> str:
    """Retourne un chemin relatif pour une URL officielle FFBB uniquement."""
    value = str(raw_url or "").strip()
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    path = parsed.path or "/"
    if (
        parsed.scheme.lower() != "https"
        or (hostname or "").lower() != "competitions.ffbb.com"
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
    ):
        return ""
    return f"{path}?{parsed.query}" if parsed.query else path


def _merge_scorenco_club_events(
    matches_list: list[dict[str, Any]],
    sc_events: list[dict[str, Any]],
    club_name: str,
    club_logo_url: str | None,
) -> bool:
    """Enrichit et complète ``matches_list`` avec les événements Score'n'co (hors fenêtre J+7)."""
    if not sc_events:
        return False

    poule_meta: dict[str, dict[str, str]] = {}
    opp_logos: dict[str, str] = {}
    official_opps_by_poule: dict[str, set[str]] = {}
    for m in matches_list:
        pid = str(m.get("pouleId") or "")
        if pid and pid not in poule_meta:
            poule_meta[pid] = {
                "competition": str(m.get("competition") or ""),
                "poule": str(m.get("poule") or ""),
                "team": str(m.get("team") or ""),
            }
        opp_raw = str(m.get("opponent") or "").strip()
        if pid and opp_raw and not str(m.get("ffbbMatchId") or "").startswith("sc_"):
            official_opps_by_poule.setdefault(pid, set()).add(opp_raw)
        opp = " ".join(opp_raw.upper().split())
        logo = str(m.get("opponentLogo") or "")
        if opp and logo and opp not in opp_logos:
            opp_logos[opp] = logo

    changed = False
    opp_aliases: dict[tuple[str, str], str] = {}
    sc_cards: list[dict[str, Any]] = []
    for ev in sc_events:
        if not isinstance(ev, dict):
            continue
        teams_raw = [t for t in (ev.get("teams") or []) if isinstance(t, dict)]
        home_t = next((t for t in teams_raw if t.get("role") == "home"), None)
        away_t = next((t for t in teams_raw if t.get("role") == "away"), None)
        if not home_t or not away_t:
            continue

        is_home = int(home_t.get("is_team_of_club") or 0) == 1
        is_away = int(away_t.get("is_team_of_club") or 0) == 1
        if not is_home and not is_away:
            if teams_match(str(home_t.get("name_in_competition") or ""), club_name):
                is_home = True
            elif teams_match(str(away_t.get("name_in_competition") or ""), club_name):
                is_away = True
            else:
                continue

        our_t = home_t if is_home else away_t
        opp_t = away_t if is_home else home_t
        raw_comp = ev.get("competition")
        comp: dict[str, Any] = raw_comp if isinstance(raw_comp, dict) else {}
        pid = extract_poule_id_from_fede_url(comp.get("fede_url"))
        dt_iso_full, sc_hhmm = scorenco_time_to_paris(
            str(ev.get("date") or ""), ev.get("time")
        )
        d_iso = dt_iso_full[:10]
        if not d_iso or d_iso == "1970-01-01":
            continue

        meta = poule_meta.get(pid) or {}
        name_in_club = str(our_t.get("name_in_club") or "").strip()
        team_label = str(
            meta.get("team")
            or (f"{club_name} - {name_in_club}" if name_in_club else club_name)
        )
        # Libellé Score'n'co de NOTRE équipe : sert à ne pas enrichir la mauvaise carte
        # quand un club aligne plusieurs équipes le même jour dans la même poule.
        our_label = str(
            our_t.get("name_in_competition") or name_in_club or club_name
        ).strip()
        opp_name = str(
            opp_t.get("name_in_competition") or opp_t.get("name_in_club") or ""
        ).strip()
        _, sc_location = scorenco_place_to_salle(ev.get("place"))

        s1_raw, s2_raw = home_t.get("score"), away_t.get("score")
        s1_int = (
            int(s1_raw)
            if s1_raw is not None and str(s1_raw).lstrip("-").isdigit()
            else None
        )
        s2_int = (
            int(s2_raw)
            if s2_raw is not None and str(s2_raw).lstrip("-").isdigit()
            else None
        )
        is_played = (
            ev.get("status") == "finish" and s1_int is not None and s2_int is not None
        )

        def _card_score(card: dict[str, Any]) -> int:
            card_team = str(card.get("team") or "")
            card_opp = str(card.get("opponent") or "")
            ours = (
                2
                if teams_match(card_team, our_label)
                else (1 if teams_match_loose(card_team, our_label) else 0)
            )
            opp = (
                2
                if teams_match(card_opp, opp_name)
                else (1 if teams_match_loose(card_opp, opp_name) else 0)
            )
            return ours + opp if ours and opp else 0

        same_day = [
            card
            for card in matches_list
            if card.get("dateISO") == d_iso
            and (not pid or not card.get("pouleId") or card.get("pouleId") == pid)
        ]
        scored_cards = sorted(
            ((_card_score(card), card) for card in same_day),
            key=lambda pair: pair[0],
            reverse=True,
        )
        existing: dict[str, Any] | None = None
        if scored_cards and scored_cards[0][0] > 0:
            if len(scored_cards) == 1 or scored_cards[0][0] > scored_cards[1][0]:
                existing = scored_cards[0][1]
        if existing is None:
            # Repli : une seule carte ce jour-là dans la poule avec le même adversaire.
            # On n'exige pas notre équipe : Score'n'co numérote parfois différemment la
            # même équipe (mesuré NM3 : « - 3 » côté SC, « - 2 » côté FFBB), et refuser
            # la fusion fait réapparaître la rencontre en double. En revanche, si la
            # carte a déjà une heure connue et différente, c'est un autre match (deux
            # équipes du club contre le même adversaire) : on ne fusionne pas.
            same_opponent = [
                card
                for card in same_day
                if teams_match_loose(str(card.get("opponent") or ""), opp_name)
            ]
            if len(same_opponent) == 1:
                only = same_opponent[0]
                card_time = str(only.get("time") or "")
                known_time = card_time not in ("", "00:00")
                # Heure connue des deux côtés et identique = même rencontre. Heure inconnue
                # sur la carte = on peut la compléter. Sinon (heures différentes, ou heure
                # Score'n'co absente face à une heure FFBB connue), on ne peut pas confirmer
                # que c'est le même match : ne pas transférer salle, score ni statut.
                if not known_time or (sc_hhmm and card_time == sc_hhmm):
                    existing = only
        if existing is None and pid:
            # Repli créneau équipe : dans une même poule, une équipe du club ne joue
            # pas deux matchs différents le même jour au même statut domicile/extérieur
            # et à la même heure (couvre les libellés Score'n'co aberrants ex: « U11 M1 »).
            same_team_slot = [
                card
                for card in same_day
                if card.get("pouleId") == pid
                and bool(card.get("isHome")) == is_home
                and teams_match(str(card.get("team") or ""), team_label)
                and (
                    str(card.get("time") or "") in ("", "00:00")
                    or (sc_hhmm and str(card.get("time") or "") == sc_hhmm)
                )
            ]
            if len(same_team_slot) == 1:
                existing = same_team_slot[0]
        if existing is not None:
            existing_opp = str(existing.get("opponent") or "")
            if pid and opp_name and existing_opp:
                opp_aliases.setdefault((pid, _norm_team_label(opp_name)), existing_opp)
            if str(existing.get("time") or "") in ("", "00:00") and sc_hhmm:
                existing["time"] = sc_hhmm
                changed = True
            if not existing.get("location") and sc_location:
                existing["location"] = sc_location
                changed = True
            if not existing.get("isPlayed") and is_played:
                existing["isPlayed"] = True
                existing["scoreEquipe1"] = s1_int
                existing["scoreEquipe2"] = s2_int
                existing["scoreLocal"] = s1_int if existing.get("isHome") else s2_int
                existing["scoreOpponent"] = s2_int if existing.get("isHome") else s1_int
                changed = True
            continue

        rnd_obj = ev.get("round")
        rnd_rank = str(rnd_obj.get("rank") or "") if isinstance(rnd_obj, dict) else ""
        fede_url = str(comp.get("fede_url") or "")
        comp_path = _ffbb_competition_path(fede_url)
        card: dict[str, Any] = {
            "ffbbMatchId": f"sc_{ev.get('id')}",
            "team": team_label,
            "opponent": opp_name,
            "date": format_french_date(d_iso),
            "dateISO": d_iso,
            "time": sc_hhmm or "00:00",
            "location": sc_location,
            "isHome": is_home,
            "competition": str(
                meta.get("competition")
                or ev.get("level_name")
                or comp.get("phase")
                or comp.get("name")
                or ""
            ),
            "poule": str(meta.get("poule") or comp.get("pool") or ""),
            "pouleId": pid,
            "round": rnd_rank or None,
            "isPlayed": is_played,
            "scoreLocal": (s1_int if is_home else s2_int) if is_played else None,
            "scoreOpponent": (s2_int if is_home else s1_int) if is_played else None,
            "scoreEquipe1": s1_int if is_played else None,
            "scoreEquipe2": s2_int if is_played else None,
            "competitionUrl": comp_path,
            "teamLogo": club_logo_url,
        }
        opp_norm = " ".join(opp_name.upper().split())
        opp_logo = opp_logos.get(opp_norm) or str(opp_t.get("logo") or "")
        if not opp_logo:
            for known_opp, known_logo in opp_logos.items():
                if teams_match(known_opp, opp_name):
                    opp_logo = known_logo
                    break
        if opp_logo:
            card["opponentLogo"] = opp_logo
        matches_list.append(card)
        sc_cards.append(card)
        changed = True

    # Harmonise les adversaires Score'n'co avec le nom officiel FFBB appris dans la même poule
    for card in sc_cards:
        cpid = str(card.get("pouleId") or "")
        official = opp_aliases.get((cpid, _norm_team_label(card["opponent"])))
        if not official and cpid:
            known = official_opps_by_poule.get(cpid) or set()
            # Uniquement teams_match (strict) : teams_match_loose confondrait deux
            # clubs partageant des mots-clés communs (ex: CLERMONT BASKET vs
            # IE - CTC CLERMONT SUD GERGOVIE BASKET).
            cands = [o for o in known if teams_match(o, card["opponent"])]
            if len(cands) == 1:
                official = cands[0]
        if official:
            card["opponent"] = official
    return changed


def _norm_team_label(name: str) -> str:
    return " ".join(str(name or "").upper().split())


def _filter_club_matches(
    matches_list: list[dict[str, Any]],
    team: str | None,
    date_from: date | None,
    date_to: date | None,
) -> list[dict[str, Any]]:
    """Filtre par période et équipe, puis trie les matchs par date et heure."""
    if date_from is not None or date_to is not None:
        matches_list = [
            m
            for m in matches_list
            if m.get("dateISO")
            and (date_from is None or date.fromisoformat(m["dateISO"]) >= date_from)
            and (date_to is None or date.fromisoformat(m["dateISO"]) <= date_to)
        ]
    if team and team != "ALL":
        target_team = team.strip().upper()
        matches_list = [
            m
            for m in matches_list
            if target_team in str(m.get("team") or "").upper()
            or target_team
            in normalize_team_name(
                str(m.get("team") or ""), str(m.get("competition") or "")
            ).upper()
        ]
    matches_list.sort(key=lambda x: (x.get("dateISO", ""), x.get("time", "")))
    return matches_list


@app.get(
    "/api/v1/club/{organisme_id}/matches",
    operation_id="getClubMatches",
    tags=["Matchs & Calendriers"],
    summary="Calendrier & Matchs d'un club",
    response_description="Liste ordonnée des rencontres avec adresses et logos",
)
async def get_club_matches(
    response: Response,
    organisme_id: int = PathParam(
        ...,
        ge=1,
        description="ID Organisme FFBB (ex: 9326 pour SCBA)",
        examples=[9326],
    ),
    team: str | None = Query(
        None,
        description="Filtrer par équipe (ex: 'SENIOR M1', 'U18 M1', 'ALL')",
        examples=["SENIOR M1"],
    ),
    limit: int | None = Query(
        None,
        ge=1,
        le=500,
        description="Nombre maximal de rencontres à renvoyer (pagination)",
        examples=[50],
    ),
    offset: int = Query(
        0,
        ge=0,
        description="Décalage de pagination",
        examples=[0],
    ),
    date_from: date | None = Query(
        None,
        description="Ne garder que les rencontres à partir de cette date incluse (AAAA-MM-JJ)",
        examples=["2026-10-12"],
    ),
    date_to: date | None = Query(
        None,
        description="Ne garder que les rencontres jusqu'à cette date incluse (AAAA-MM-JJ)",
        examples=["2026-10-18"],
    ),
):
    """
    Récupère l'ensemble des rencontres officielles FFBB d'un club,
    avec détection domicile/extérieur, calcul des équipes, salles résolues avec adresse exacte et logos officiels.

    `date_from` / `date_to` restreignent la période (bornes incluses) avant la pagination.
    Sans filtre, la fenêtre par défaut va de J-14 à la fin de la saison (30 juin) et inclut
    les horaires confirmés Score'n'co, publiés avant la fenêtre glissante Meilisearch.
    """
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=400,
            detail="date_from doit être antérieure ou égale à date_to.",
        )

    def in_date_range(d: date) -> bool:
        return (date_from is None or d >= date_from) and (
            date_to is None or d <= date_to
        )

    has_date_filter = date_from is not None or date_to is not None

    client = get_client()
    directus_disabled = type(client).__name__ == "FFBBDataClient" and os.getenv(
        "FFBB_ENABLE_DIRECTUS", "0"
    ).lower() not in ("1", "true", "yes")

    if directus_disabled:
        org_hit = await organisme_from_meilisearch(organisme_id)
        if not org_hit:
            raise HTTPException(
                status_code=404, detail=f"Club {organisme_id} introuvable."
            )
        club_name = str(org_hit.get("nom", "") or "Club")
        raw_logo = org_hit.get("logo")
        logo_id = raw_logo.get("id") if isinstance(raw_logo, dict) else raw_logo
        club_logo_url = f"/api/v1/assets/{logo_id}" if logo_id else None
        club_code = str(org_hit.get("code", "") or "")
        commune_obj = org_hit.get("commune")
        postal_code = (
            str(commune_obj.get("codePostal") or "")
            if isinstance(commune_obj, dict)
            else ""
        )
        # Sans filtre de dates, on garde la fenêtre passée du contrat (J-14) mais on étend
        # l'horizon à la fin de la saison : Score'n'co publie les horaires validés bien avant
        # l'entrée des rencontres dans la fenêtre glissante Meilisearch (~J+7).
        default_ds, default_de = scorenco_club_window()
        sc_ds = f"{date_from.isoformat()}T00:00:00Z" if date_from else default_ds
        sc_de = f"{date_to.isoformat()}T23:59:59Z" if date_to else default_de
        sc_poule_ids = [
            str((e.get("idPoule") or {}).get("id") or "")
            for e in (org_hit.get("engagements") or [])
            if isinstance(e, dict)
        ]
        sc_poule_ids = [p for p in dict.fromkeys(sc_poule_ids) if p]

        matches_list: list[dict[str, Any]] = []
        sc_events: list[dict[str, Any]] = []
        if club_code:
            meili_task = club_rencontres_from_meilisearch(club_code)
            sc_task = fetch_scorenco_club_events(
                club_name,
                postal_code=postal_code,
                date_start=sc_ds,
                date_end=sc_de,
                poule_ids=sc_poule_ids,
            )
            gather_res = await asyncio.gather(
                meili_task, sc_task, return_exceptions=True
            )
            meili_res: Any = gather_res[0]
            sc_res: Any = gather_res[1]
            if isinstance(meili_res, Exception):
                logger.warning("Meilisearch rencontres échoué: %s", meili_res)
            elif isinstance(meili_res, list):
                matches_list.extend(
                    _meili_hit_to_match_card(hm, club_code, club_logo_url)
                    for hm in meili_res
                )
            if isinstance(sc_res, list):
                sc_events = sc_res
        else:
            sc_events = await fetch_scorenco_club_events(
                club_name,
                postal_code=postal_code,
                date_start=sc_ds,
                date_end=sc_de,
                poule_ids=sc_poule_ids,
            )

        if not sc_events and matches_list:
            first_m = next((m for m in matches_list if m.get("pouleId")), None)
            if first_m:
                sc_events = await fetch_scorenco_club_events(
                    club_name,
                    postal_code=postal_code,
                    sample_poule_id=str(first_m.get("pouleId") or ""),
                    sample_team_name=str(first_m.get("team") or ""),
                    date_start=sc_ds,
                    date_end=sc_de,
                    poule_ids=sc_poule_ids,
                )

        # Compléter hors fenêtre Meilisearch avec les sources officielles FFBB
        # (SportsRegions + archive SQLite officielle) AVANT Score'n'co pour que
        # les noms d'équipes FFBB fassent toujours foi.
        active_pids = list(
            dict.fromkeys(
                [str(m.get("pouleId") or "") for m in matches_list if m.get("pouleId")]
                + [
                    extract_poule_id_from_fede_url(
                        (ev.get("competition") or {}).get("fede_url")
                        if isinstance(ev.get("competition"), dict)
                        else None
                    )
                    for ev in sc_events
                    if isinstance(ev, dict)
                ]
            )
        )
        active_pids = [p for p in active_pids if p]
        if active_pids:
            sr_results = await asyncio.gather(
                *(fetch_sportsregions_poule_rencontres(p) for p in active_pids),
                return_exceptions=True,
            )
            poule_rows_by_pid: dict[str, list[dict[str, Any]]] = {}
            for active_pid, sr_res in zip(active_pids, sr_results, strict=False):
                rows: list[dict[str, Any]] = []
                if isinstance(sr_res, list):
                    rows.extend(sr_res)
                rows.extend(load_archived_rencontres(active_pid))
                if rows:
                    poule_rows_by_pid[active_pid] = rows
            _merge_official_poule_rencontres_to_club(
                matches_list,
                poule_rows_by_pid,
                club_name,
                club_logo_url,
                sc_ds[:10],
                sc_de[:10],
                organisme_id=organisme_id,
            )

        sc_enriched = _merge_scorenco_club_events(
            matches_list, sc_events, club_name, club_logo_url
        )
        if sc_enriched and matches_list:
            response.headers["X-FFBB-Data-Source"] = "meilisearch+scorenco"
        elif matches_list:
            response.headers["X-FFBB-Data-Source"] = "meilisearch-window"
        matches_list = _filter_club_matches(matches_list, team, date_from, date_to)
        response.headers["Cache-Control"] = (
            "public, max-age=180, stale-while-revalidate=60"
        )
        total_count = len(matches_list)
        paged_matches = (
            matches_list[offset : offset + limit]
            if limit is not None
            else matches_list[offset:]
        )
        return {
            "organisme_id": organisme_id,
            "club": club_name,
            "matches": paged_matches,
            "count": len(paged_matches),
            "total": total_count,
            "pagination": {
                "total": total_count,
                "limit": limit if limit is not None else total_count,
                "offset": offset,
                "has_more": (offset + len(paged_matches)) < total_count,
            },
        }

    try:
        org = await client.get_organisme_async(organisme_id)
        if not org:
            raise HTTPException(
                status_code=404, detail=f"Club {organisme_id} introuvable."
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur FFBB: {e}")

    club_name = getattr(org, "nom", "") or "Club"
    club_logo_url = None
    if getattr(org, "logo", None):
        logo_id = getattr(org.logo, "id", None) or org.logo
        if logo_id:
            club_logo_url = f"/api/v1/assets/{logo_id}"

    engagements = getattr(org, "engagements", []) or []
    _poule_name_cache: dict[str, str] = {}

    # 0. Fast-path Directus en 1 seule requête : si le client expose api_ffbb_client._list_directus_items_async
    # (et n'est pas un MagicMock de test unitaire), on récupère l'ensemble des rencontres de la saison 1037
    # avec toutes les jointures (salle, commune, logos, poule, compétition) en ~700 ms au lieu de N+1 appels.
    raw_api_client: Any = getattr(client, "api_ffbb_client", None)
    if type(raw_api_client).__name__ == "ApiFFBBAppClient":
        try:
            import json as _json

            filter_str = _json.dumps(
                {
                    "_and": [
                        {"saison": {"_eq": "1037"}},
                        {
                            "_or": [
                                {"idOrganismeEquipe1": {"_eq": str(organisme_id)}},
                                {"idOrganismeEquipe2": {"_eq": str(organisme_id)}},
                            ]
                        },
                    ]
                }
            )
            fast_fields = [
                "id",
                "date_rencontre",
                "horaire",
                "nomEquipe1",
                "nomEquipe2",
                "numeroJournee",
                "resultatEquipe1",
                "resultatEquipe2",
                "joue",
                "url_competition",
                "competitionId.id",
                "competitionId.nom",
                "idPoule.id",
                "idPoule.nom",
                "idOrganismeEquipe1.id",
                "idOrganismeEquipe1.logo.id",
                "idOrganismeEquipe2.id",
                "idOrganismeEquipe2.logo.id",
                "salle.id",
                "salle.libelle",
                "salle.adresse",
                "salle.commune.codePostal",
                "salle.commune.libelle",
            ]
            fast_rows = await asyncio.wait_for(
                client.api_ffbb_client._list_directus_items_async(
                    "items/ffbbserver_rencontres",
                    limit=500,
                    fields=fast_fields,
                    filter_criteria=filter_str,
                ),
                timeout=6.0,
            )
            if isinstance(fast_rows, list) and fast_rows:
                fast_matches: list[dict[str, Any]] = []
                for row in fast_rows:
                    if not isinstance(row, dict):
                        continue
                    m_id = str(row.get("id") or "")
                    if not m_id:
                        continue
                    org1 = row.get("idOrganismeEquipe1") or {}
                    org2 = row.get("idOrganismeEquipe2") or {}
                    id_org1 = str(
                        org1.get("id") if isinstance(org1, dict) else org1 or ""
                    )
                    nom_eq1 = str(row.get("nomEquipe1") or "")
                    nom_eq2 = str(row.get("nomEquipe2") or "")
                    is_home = (
                        id_org1 == str(organisme_id)
                        or club_name.upper() in nom_eq1.upper()
                    )
                    comp_obj = row.get("competitionId") or {}
                    comp_nom = (
                        str(comp_obj.get("nom") or "")
                        if isinstance(comp_obj, dict)
                        else ""
                    )
                    poule_obj = row.get("idPoule") or {}
                    poule_id_str = (
                        str(poule_obj.get("id") or "")
                        if isinstance(poule_obj, dict)
                        else str(poule_obj or "")
                    )
                    poule_nom_str = (
                        str(poule_obj.get("nom") or "")
                        if isinstance(poule_obj, dict)
                        else ""
                    )

                    local_team_raw = nom_eq1 if is_home else nom_eq2
                    opp_team_raw = nom_eq2 if is_home else nom_eq1
                    scba_team = normalize_team_name(local_team_raw, comp_nom)
                    opponent = clean_opponent_name(opp_team_raw)
                    if team and team != "ALL" and team.upper() not in scba_team.upper():
                        continue

                    date_raw = str(row.get("date_rencontre") or "")
                    date_iso = (
                        date_raw[:10]
                        if re.match(r"^\d{4}-\d{2}-\d{2}", date_raw)
                        else ""
                    )
                    if (
                        has_date_filter
                        and date_iso
                        and not in_date_range(date.fromisoformat(date_iso))
                    ):
                        continue

                    time_str = ""
                    horaire = str(row.get("horaire") or "").strip()
                    if horaire and horaire not in ("0", "00:00", "00h00"):
                        h_clean = re.sub(r"[hH:]", "", horaire).strip()
                        if len(h_clean) == 4:
                            time_str = f"{h_clean[:2]}:{h_clean[2:]}"
                        elif len(h_clean) == 2:
                            time_str = f"{h_clean}:00"
                    elif "T" in date_raw and len(date_raw) >= 16:
                        time_part = date_raw[11:16]
                        if time_part != "00:00":
                            time_str = time_part

                    salle_obj = row.get("salle") or {}
                    location = ""
                    if isinstance(salle_obj, dict) and salle_obj:
                        s_nom = str(salle_obj.get("libelle") or "")
                        s_adr = str(salle_obj.get("adresse") or "")
                        comm = salle_obj.get("commune") or {}
                        s_cp = (
                            str(comm.get("codePostal") or "")
                            if isinstance(comm, dict)
                            else ""
                        )
                        s_ville = (
                            str(comm.get("libelle") or "")
                            if isinstance(comm, dict)
                            else ""
                        )
                        cp_v = f"{s_cp} {s_ville}".strip()
                        parts = [p for p in [s_nom, s_adr, cp_v] if p]
                        location = ", ".join(parts)
                    if not location:
                        location = (
                            "Maison des Sports, Place des Bughes, 63000 Clermont-Ferrand"
                            if (is_home and organisme_id == 9326)
                            else ("Domicile" if is_home else f"Extérieur ({opponent})")
                        )

                    opp_org = org2 if is_home else org1
                    opp_logo_id = (
                        (opp_org.get("logo") or {}).get("id")
                        if isinstance(opp_org, dict)
                        and isinstance(opp_org.get("logo"), dict)
                        else None
                    )
                    opponent_logo = (
                        f"/api/v1/assets/{opp_logo_id}" if opp_logo_id else None
                    )

                    parsed_cat = parse_categorie(f"{local_team_raw} {comp_nom}".strip())
                    team_category = parsed_cat.categorie or "SENIOR"
                    team_gender = parsed_cat.sexe or "M"
                    if "MIXTE" in f"{local_team_raw} {comp_nom}".upper():
                        team_gender = "MIXTE"
                    m_num = re.search(r"[- ](\d+)$", (local_team_raw or "").strip())
                    team_num = (
                        int(m_num.group(1))
                        if m_num
                        else (
                            parsed_cat.numero_equipe if parsed_cat.numero_equipe else 1
                        )
                    )

                    res1 = row.get("resultatEquipe1")
                    res2 = row.get("resultatEquipe2")
                    is_played = bool(
                        row.get("joue", False) or res1 is not None or res2 is not None
                    )
                    score_local = res1 if is_home else res2
                    score_opp = res2 if is_home else res1

                    card: dict[str, Any] = {
                        "ffbbMatchId": m_id,
                        "team": scba_team,
                        "sexe": team_gender,
                        "categorie": team_category,
                        "numeroEquipe": team_num,
                        "opponent": opponent,
                        "date": format_french_date(date_iso),
                        "dateISO": date_iso,
                        "time": time_str,
                        "location": location,
                        "isHome": is_home,
                        "competition": comp_nom,
                        "poule": poule_nom_str,
                        "pouleId": poule_id_str,
                        "round": row.get("numeroJournee"),
                        "isPlayed": is_played,
                        "scoreLocal": score_local,
                        "scoreOpponent": score_opp,
                        "scoreEquipe1": res1,
                        "scoreEquipe2": res2,
                        "competitionUrl": str(row.get("url_competition") or ""),
                        "teamLogo": club_logo_url,
                    }
                    if opponent_logo:
                        card["opponentLogo"] = opponent_logo
                    fast_matches.append(card)

                fast_matches.sort(
                    key=lambda x: (x.get("dateISO", ""), x.get("time", ""))
                )
                response.headers["Cache-Control"] = (
                    "public, max-age=180, stale-while-revalidate=60"
                )
                total_count = len(fast_matches)
                paged_matches = (
                    fast_matches[offset : offset + limit]
                    if limit is not None
                    else fast_matches[offset:]
                )
                return {
                    "organisme_id": organisme_id,
                    "club": club_name,
                    "matches": paged_matches,
                    "count": len(paged_matches),
                    "total": total_count,
                    "pagination": {
                        "total": total_count,
                        "limit": limit if limit is not None else total_count,
                        "offset": offset,
                        "has_more": (offset + len(paged_matches)) < total_count,
                    },
                }
        except Exception as e:
            logger.debug(
                "Fast-path Directus rencontres échoué pour %d: %s", int(organisme_id), e
            )

    # 1. Déduplication et préparation des requêtes de poules
    poule_meta: dict[int, dict[str, Any]] = {}
    for eng in engagements:
        poule_obj = getattr(eng, "idPoule", None)
        comp_obj = getattr(eng, "idCompetition", None)
        poule_id_raw = getattr(poule_obj, "id", None) or (
            str(poule_obj) if poule_obj else None
        )
        if not poule_id_raw:
            continue
        try:
            pid = int(poule_id_raw)
        except Exception:
            continue

        comp_nom = getattr(comp_obj, "nom", "") or ""
        comp_id = getattr(comp_obj, "id", None) or getattr(
            comp_obj, "competition_origine", None
        )
        if pid not in poule_meta:
            poule_meta[pid] = {
                "comp_nom": comp_nom,
                "comp_id": int(comp_id) if comp_id else None,
            }

    # 2. Récupération asynchrone concurrente de l'ensemble des poules (concurrence max 2 anti-429)
    sem_poule = asyncio.Semaphore(2)

    async def fetch_poule(pid: int):
        async with sem_poule:
            try:
                p = await client.get_poule_async(pid)
                return pid, p
            except Exception:
                return pid, None

    poule_results = await asyncio.gather(*(fetch_poule(pid) for pid in poule_meta))
    poules_by_id = dict(poule_results)

    # 3. Résolution des noms de poules manquants via get_competition_async
    missing_comp_tasks = []
    for pid, p in poules_by_id.items():
        if p:
            p_nom = getattr(p, "nom", None)
            cid = poule_meta[pid]["comp_id"]
            if not p_nom and cid:
                missing_comp_tasks.append((pid, cid))

    if missing_comp_tasks:

        async def fetch_comp_poule_name(pid: int, cid: int):
            try:
                comp_data = await client.get_competition_async(cid)
                if comp_data and getattr(comp_data, "poules", None):
                    for cp in comp_data.poules:
                        if str(getattr(cp, "id", "")) == str(pid):
                            return pid, getattr(cp, "nom", "") or ""
            except Exception:
                logger.debug(
                    "Erreur lors de la résolution du nom de poule via la compétition"
                )
            return pid, ""

        comp_results = await asyncio.gather(
            *(fetch_comp_poule_name(p, c) for p, c in missing_comp_tasks)
        )
        for pid, resolved_nom in comp_results:
            if resolved_nom:
                _poule_name_cache[str(pid)] = resolved_nom

    # 4. Identification des rencontres candidates pour le club
    candidate_matches = []
    seen_match_ids: set[str] = set()

    for pid, poule in poules_by_id.items():
        if not poule:
            continue
        rencontres = getattr(poule, "rencontres", []) or []
        comp_nom = poule_meta[pid]["comp_nom"]
        poule_nom = getattr(poule, "nom", None) or _poule_name_cache.get(str(pid), "")

        for m in rencontres:
            m_id = str(getattr(m, "id", "") or "")
            if not m_id or m_id in seen_match_ids:
                continue

            nom_eq1 = getattr(m, "nomEquipe1", "") or ""
            nom_eq2 = getattr(m, "nomEquipe2", "") or ""
            id_org1 = str(getattr(m, "idOrganismeEquipe1", "") or "")
            id_org2 = str(getattr(m, "idOrganismeEquipe2", "") or "")

            is_club1 = (
                id_org1 == str(organisme_id) or club_name.upper() in nom_eq1.upper()
            )
            is_club2 = (
                id_org2 == str(organisme_id) or club_name.upper() in nom_eq2.upper()
            )

            if not is_club1 and not is_club2:
                continue

            # Pré-filtre sur la date connue de la poule pour éviter de charger le
            # détail des rencontres hors période (1970 = date absente, revérifiée
            # sur la fiche détaillée en fin de traitement).
            poule_date = getattr(m, "date_rencontre", None)
            if (
                has_date_filter
                and isinstance(poule_date, datetime)
                and poule_date.year > 1970
                and not in_date_range(poule_date.date())
            ):
                continue

            seen_match_ids.add(m_id)
            candidate_matches.append(
                (m_id, comp_nom, str(pid), poule_nom or "", is_club1, is_club2)
            )

    # 5. Récupération asynchrone non-bloquante des fiches rencontres détaillées (concurrence max 2 anti-429)
    sem_rencontre = asyncio.Semaphore(2)

    async def fetch_full_rencontre_async(item):
        m_id, comp_nom, poule_id, poule_nom, is_club1, is_club2 = item
        async with sem_rencontre:
            try:
                full_r = await client.get_rencontre_async(m_id)
                return {
                    "raw_match": full_r,
                    "comp_nom": comp_nom,
                    "poule_id": poule_id,
                    "poule_nom": poule_nom,
                    "is_club1": is_club1,
                    "is_club2": is_club2,
                }
            except Exception:
                return None

    detailed_items = await asyncio.gather(
        *(fetch_full_rencontre_async(c) for c in candidate_matches)
    )

    # 6. Construction et enrichissement des cartes de matchs
    async def build_match_card(item):
        if not item:
            return None
        m = item["raw_match"]
        if not m:
            return None
        comp_nom = item["comp_nom"]
        poule_id = item.get("poule_id", "")
        poule_nom = item.get("poule_nom", "")
        is_home = item["is_club1"]

        nom_eq1 = getattr(m, "nomEquipe1", "") or ""
        nom_eq2 = getattr(m, "nomEquipe2", "") or ""
        id_org1_raw = getattr(m, "idOrganismeEquipe1", None)
        id_org2_raw = getattr(m, "idOrganismeEquipe2", None)
        m_id = str(getattr(m, "id", ""))

        local_team_raw = nom_eq1 if is_home else nom_eq2
        opp_team_raw = nom_eq2 if is_home else nom_eq1
        opp_org_id = id_org2_raw if is_home else id_org1_raw

        scba_team = normalize_team_name(local_team_raw, comp_nom)
        opponent = clean_opponent_name(opp_team_raw)

        if team and team != "ALL" and team.upper() not in scba_team.upper():
            return None

        # Date & time
        date_raw = str(getattr(m, "date_rencontre", "") or getattr(m, "date", "") or "")
        date_iso = ""
        if re.match(r"^\d{4}-\d{2}-\d{2}", date_raw):
            date_iso = date_raw[:10]

        time_str = ""
        horaire = str(getattr(m, "horaire", "") or "").strip()
        if horaire and horaire not in ("0", "00:00", "00h00"):
            h_clean = re.sub(r"[hH:]", "", horaire).strip()
            if len(h_clean) == 4:
                time_str = f"{h_clean[:2]}:{h_clean[2:]}"
            elif len(h_clean) == 2:
                time_str = f"{h_clean}:00"
        elif " " in date_raw:
            time_part = date_raw.split(" ")[1][:5]
            if ":" in time_part and time_part not in ("00:00", "00:00:00"):
                time_str = time_part

        # Résolution de la salle exacte de façon asynchrone
        salle_id = getattr(m, "salle", None)
        if is_home:
            fallback_name = (
                "Maison des Sports, Place des Bughes, 63000 Clermont-Ferrand"
                if organisme_id == 9326
                else "Domicile"
            )
            location = await resolve_exact_salle_address_async(
                client,
                salle_id=salle_id,
                org_id=organisme_id,
                default_name=fallback_name,
            )
        else:
            location = await resolve_exact_salle_address_async(
                client,
                salle_id=salle_id,
                org_id=opp_org_id,
                default_name=f"Extérieur ({opponent})",
            )

        # Opponent Logo
        opponent_logo: str | None = None
        if opp_org_id:
            s_opp_org = str(opp_org_id)
            if s_opp_org in _logo_cache:
                opponent_logo = _logo_cache[s_opp_org]
            else:
                try:
                    opp_org = await get_cached_organisme_async(client, opp_org_id)
                    if opp_org and getattr(opp_org, "logo", None):
                        opp_logo_id = getattr(opp_org.logo, "id", None) or opp_org.logo
                        if opp_logo_id:
                            opponent_logo = f"/api/v1/assets/{opp_logo_id}"
                    _logo_cache[s_opp_org] = opponent_logo
                except Exception:
                    _logo_cache[s_opp_org] = None

        parsed_cat = parse_categorie(f"{local_team_raw} {comp_nom}".strip())
        team_category = parsed_cat.categorie or "SENIOR"
        team_gender = parsed_cat.sexe or "M"
        if "MIXTE" in f"{local_team_raw} {comp_nom}".upper():
            team_gender = "MIXTE"

        m_num = re.search(r"[- ](\d+)$", (local_team_raw or "").strip())
        team_num = (
            int(m_num.group(1))
            if m_num
            else (parsed_cat.numero_equipe if parsed_cat.numero_equipe else 1)
        )

        res1 = getattr(m, "resultatEquipe1", None)
        res2 = getattr(m, "resultatEquipe2", None)
        is_played = bool(
            getattr(m, "joue", False) or res1 is not None or res2 is not None
        )
        score_local = res1 if is_home else res2
        score_opp = res2 if is_home else res1

        match_data: dict[str, Any] = {
            "ffbbMatchId": m_id,
            "team": scba_team,
            "sexe": team_gender,
            "categorie": team_category,
            "numeroEquipe": team_num,
            "opponent": opponent,
            "date": format_french_date(date_iso),
            "dateISO": date_iso,
            "time": time_str,
            "location": location,
            "isHome": is_home,
            "competition": comp_nom,
            "poule": poule_nom,
            "pouleId": poule_id,
            "round": getattr(m, "numeroJournee", None)
            or getattr(m, "numero_journee", None),
            "isPlayed": is_played,
            "scoreLocal": score_local,
            "scoreOpponent": score_opp,
            "scoreEquipe1": res1,
            "scoreEquipe2": res2,
            "competitionUrl": getattr(m, "url_competition", "") or "",
            "teamLogo": club_logo_url,
        }
        if opponent_logo:
            match_data["opponentLogo"] = opponent_logo

        return match_data

    built_matches = await asyncio.gather(
        *(build_match_card(item) for item in detailed_items if item)
    )
    matches_list = [m for m in built_matches if m is not None]

    club_code = getattr(org, "code", "") or ""
    if not matches_list and club_code:
        try:
            matches_list.extend(
                _meili_hit_to_match_card(hm, club_code, club_logo_url)
                for hm in await club_rencontres_from_meilisearch(club_code)
            )
        except Exception as exc:
            logger.warning("Fallback Meilisearch rencontres échoué: %s", exc)
        if matches_list:
            # Index Meilisearch = fenêtre glissante, pas la saison complète.
            response.headers["X-FFBB-Data-Source"] = "meilisearch-window"

    matches_list = _filter_club_matches(matches_list, team, date_from, date_to)
    response.headers["Cache-Control"] = "public, max-age=180, stale-while-revalidate=60"

    total_count = len(matches_list)
    paged_matches = (
        matches_list[offset : offset + limit]
        if limit is not None
        else matches_list[offset:]
    )

    return {
        "organisme_id": organisme_id,
        "club": club_name,
        "matches": paged_matches,
        "count": len(paged_matches),
        "total": total_count,
        "pagination": {
            "total": total_count,
            "limit": limit if limit is not None else total_count,
            "offset": offset,
            "has_more": (offset + len(paged_matches)) < total_count,
        },
    }


@app.get(
    "/api/v1/club/{organisme_id}/teams",
    operation_id="getClubTeams",
    tags=["Clubs"],
    summary="Équipes engagées d'un club",
    response_description="Liste des équipes engagées par championnat",
)
async def get_club_teams(
    organisme_id: int = PathParam(
        ...,
        ge=1,
        description="ID Organisme FFBB (ex: 9326)",
        examples=[9326],
    ),
):
    """Retourne la liste des équipes engagées pour un organisme/club."""
    # Fast-path Meilisearch : résolution instantanée (< 40ms, zéro WAF, zéro proxy)
    try:
        from .helpers.meilisearch_fallback import organisme_from_meilisearch

        org_hit = await organisme_from_meilisearch(organisme_id)
        if org_hit and org_hit.get("engagements"):
            teams = []
            for eng in org_hit.get("engagements") or []:
                comp = eng.get("idCompetition") or {}
                poule = eng.get("idPoule") or {}
                teams.append(
                    {
                        "engagement_id": str(eng.get("id") or ""),
                        "team_number": str(eng.get("numeroEquipe") or "1"),
                        "competition": (
                            str(comp.get("nom") or "") if isinstance(comp, dict) else ""
                        ),
                        "competition_id": (
                            str(comp.get("id") or "") if isinstance(comp, dict) else ""
                        ),
                        "poule_id": (
                            str(poule.get("id") or "")
                            if isinstance(poule, dict)
                            else str(poule or "")
                        ),
                    }
                )
            return {
                "organisme_id": organisme_id,
                "nom": org_hit.get("nom", ""),
                "teams": teams,
                "count": len(teams),
            }
    except Exception as e:
        logger.debug(
            "Fast-path Meilisearch get_club_teams %d: %s", int(organisme_id), e
        )

    client = get_client()
    try:
        org = await asyncio.wait_for(
            client.get_organisme_async(organisme_id), timeout=5.0
        )
        if not org:
            raise HTTPException(status_code=404, detail="Club introuvable.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    engagements = getattr(org, "engagements", []) or []
    teams = []
    for eng in engagements:
        comp = getattr(eng, "idCompetition", None)
        poule = getattr(eng, "idPoule", None)
        teams.append(
            {
                "engagement_id": str(getattr(eng, "id", "")),
                "team_number": getattr(eng, "numeroEquipe", "") or "1",
                "competition": getattr(comp, "nom", "") if comp else "",
                "competition_id": str(getattr(comp, "id", "")) if comp else "",
                "poule_id": (
                    str(getattr(poule, "id", "")) if poule else str(poule or "")
                ),
            }
        )

    return {
        "organisme_id": organisme_id,
        "nom": getattr(org, "nom", ""),
        "teams": teams,
        "count": len(teams),
    }


@app.get(
    "/api/v1/club/{organisme_id}",
    operation_id="getClubDetails",
    tags=["Clubs"],
    summary="Fiche détaillée d'un club",
    response_description="Informations administratives, contacts et salle",
)
async def get_club_details(
    organisme_id: int = PathParam(
        ...,
        ge=1,
        description="ID Organisme FFBB (ex: 9326)",
        examples=[9326],
    ),
):
    """Retourne les informations détaillées d'un club (nom, contacts, adresse, engagements)."""
    client = get_client()
    if type(client).__name__ == "FFBBDataClient" and os.getenv(
        "FFBB_ENABLE_DIRECTUS", "0"
    ).lower() not in ("1", "true", "yes"):
        from .helpers.meilisearch_fallback import organisme_from_meilisearch

        org_hit = await organisme_from_meilisearch(organisme_id)
        if not org_hit:
            raise HTTPException(status_code=404, detail="Club introuvable.")
        return org_hit
    try:
        org = await client.get_organisme_async(organisme_id)
        if not org:
            raise HTTPException(status_code=404, detail="Club introuvable.")
        return org
    except HTTPException:
        raise
    except Exception as e:
        if type(client).__name__ == "FFBBDataClient":
            from .helpers.meilisearch_fallback import organisme_from_meilisearch

            org_hit = await organisme_from_meilisearch(organisme_id)
            if org_hit:
                return org_hit
        raise HTTPException(status_code=500, detail=str(e))


@app.get(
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
    # Fast-path Meilisearch-First (< 40ms, zéro WAF BunnyCDN)
    poule: Any = None
    try:
        from .helpers.meilisearch_fallback import poule_from_meilisearch

        poule = await poule_from_meilisearch(poule_id, competition_id)
    except Exception:
        poule = None

    if not poule and os.getenv("FFBB_ENABLE_DIRECTUS", "0").lower() in (
        "1",
        "true",
        "yes",
    ):
        client = get_client()
        try:
            poule = await asyncio.wait_for(
                client.get_poule_async(poule_id), timeout=6.0
            )
        except Exception as e:
            safe_err = str(e).replace("\r", " ").replace("\n", " ")
            logger.warning("Fallback get_poule %d: %s", int(poule_id), safe_err)
            poule = None

    if poule:
        return poule

    # Ne jamais laisser un cache (navigateur, HA, transients WP) figer un résultat vide.
    response.headers["Cache-Control"] = "no-store"
    return {
        "id": str(poule_id),
        "nom": f"Poule {poule_id}",
        "rencontres": [],
        "classements": [],
        "degraded": True,
    }


@app.get(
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
    # Fast-path Meilisearch-First (< 40ms, zéro WAF BunnyCDN)
    try:
        from .helpers.meilisearch_fallback import poule_from_meilisearch

        poule_hit = await poule_from_meilisearch(poule_id)
        if poule_hit and poule_hit.get("classements"):
            cls_list = poule_hit.get("classements") or []
            response.headers["Cache-Control"] = (
                "public, max-age=300, stale-while-revalidate=60"
            )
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
        response.headers["Cache-Control"] = "no-store"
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
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=60"
    return {
        "poule_id": poule_id,
        "nom": getattr(poule, "nom", "") or getattr(poule, "libelle", ""),
        "classement": classement,
        "count": len(classement),
    }


@app.get(
    "/api/v1/lives",
    operation_id="getLives",
    tags=["Scores en Direct"],
    summary="Scores en direct du week-end (Lives)",
    response_description="Matchs en direct avec scores temps réel",
)
async def get_lives(response: Response):
    """Retourne les matchs en direct avec score en temps réel sur l'ensemble des championnats."""
    client = get_client()
    if type(client).__name__ == "FFBBDataClient" and os.getenv(
        "FFBB_ENABLE_DIRECTUS", "0"
    ).lower() not in ("1", "true", "yes"):
        from .helpers.meilisearch_fallback import lives_from_meilisearch

        lives = await lives_from_meilisearch()
        response.headers["Cache-Control"] = (
            "public, max-age=30, stale-while-revalidate=15"
        )
        response.headers["X-FFBB-Data-Source"] = "meilisearch-lives"
        return lives
    try:
        return await client.get_lives_async()
    except Exception as e:
        if type(client).__name__ == "FFBBDataClient":
            from .helpers.meilisearch_fallback import lives_from_meilisearch

            lives = await lives_from_meilisearch()
            response.headers["Cache-Control"] = (
                "public, max-age=30, stale-while-revalidate=15"
            )
            response.headers["X-FFBB-Data-Source"] = "meilisearch-lives"
            return lives
        raise HTTPException(status_code=500, detail=str(e))


@app.get(
    "/api/v1/rencontre/{rencontre_id}",
    operation_id="getRencontreDetail",
    tags=["Matchs & Calendriers"],
    summary="Détails complets d'une rencontre FFBB",
    response_description="Fiche officielle détaillée de la rencontre, scores, salle et officiels",
)
@app.get(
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
    """Retourne la fiche détaillée d'un match officiel FFBB avec scores, salle résolue et détails des équipes."""
    client = get_client()
    if type(client).__name__ == "FFBBDataClient" and os.getenv(
        "FFBB_ENABLE_DIRECTUS", "0"
    ).lower() not in ("1", "true", "yes"):
        from .helpers.meilisearch_fallback import rencontre_from_meilisearch

        match_hit = await rencontre_from_meilisearch(rencontre_id)
        if not match_hit:
            raise HTTPException(
                status_code=404, detail=f"Rencontre {rencontre_id} introuvable."
            )
        response.headers["Cache-Control"] = (
            "public, max-age=180, stale-while-revalidate=60"
        )
        response.headers["X-FFBB-Data-Source"] = "meilisearch-rencontre"
        return match_hit
    try:
        match_data = await client.get_rencontre_async(rencontre_id)
        if not match_data:
            raise HTTPException(
                status_code=404, detail=f"Rencontre {rencontre_id} introuvable."
            )
        return match_data
    except HTTPException:
        raise
    except Exception as e:
        if type(client).__name__ == "FFBBDataClient":
            from .helpers.meilisearch_fallback import rencontre_from_meilisearch

            match_hit = await rencontre_from_meilisearch(rencontre_id)
            if match_hit:
                response.headers["Cache-Control"] = (
                    "public, max-age=180, stale-while-revalidate=60"
                )
                response.headers["X-FFBB-Data-Source"] = "meilisearch-rencontre"
                return match_hit
        raise HTTPException(status_code=500, detail=str(e))


@app.get(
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
    """Retourne les informations complètes d'un gymnase (nom, rue, code postal, ville, cartographie)."""
    client = get_client()
    if type(client).__name__ == "FFBBDataClient" and os.getenv(
        "FFBB_ENABLE_DIRECTUS", "0"
    ).lower() not in ("1", "true", "yes"):
        from .helpers.meilisearch_fallback import salle_from_meilisearch

        salle_hit = await salle_from_meilisearch(salle_id)
        if not salle_hit:
            raise HTTPException(
                status_code=404, detail=f"Salle {salle_id} introuvable."
            )
        response.headers["Cache-Control"] = (
            "public, max-age=86400, stale-while-revalidate=3600"
        )
        return salle_hit
    try:
        salle = await client.get_salle_async(salle_id)
        if not salle:
            raise HTTPException(
                status_code=404, detail=f"Salle {salle_id} introuvable."
            )
        response.headers["Cache-Control"] = (
            "public, max-age=86400, stale-while-revalidate=3600"
        )
        return salle
    except HTTPException:
        raise
    except Exception as e:
        if type(client).__name__ == "FFBBDataClient":
            from .helpers.meilisearch_fallback import salle_from_meilisearch

            salle_hit = await salle_from_meilisearch(salle_id)
            if salle_hit:
                response.headers["Cache-Control"] = (
                    "public, max-age=86400, stale-while-revalidate=3600"
                )
                return salle_hit
        raise HTTPException(status_code=500, detail=str(e))


@app.get(
    "/api/v1/competition/{competition_id}",
    operation_id="getCompetitionDetail",
    tags=["Compétitions & Poules"],
    summary="Détails d'une compétition",
    response_description="Informations sur la compétition et composition des poules",
)
async def get_competition_detail(
    competition_id: int = PathParam(
        ...,
        ge=1,
        description="ID FFBB de la compétition (ex: 200000002898785)",
        examples=[200000002898785],
    ),
):
    """Retourne les métadonnées et la liste des poules associées à une compétition officielle FFBB."""
    client = get_client()
    if type(client).__name__ == "FFBBDataClient" and os.getenv(
        "FFBB_ENABLE_DIRECTUS", "0"
    ).lower() not in ("1", "true", "yes"):
        from .helpers.meilisearch_fallback import competition_from_meilisearch

        comp_hit = await competition_from_meilisearch(competition_id)
        if not comp_hit:
            raise HTTPException(
                status_code=404,
                detail=f"Compétition {competition_id} introuvable.",
            )
        return comp_hit
    try:
        comp = await client.get_competition_async(competition_id)
        if not comp:
            raise HTTPException(
                status_code=404,
                detail=f"Compétition {competition_id} introuvable.",
            )
        return comp
    except HTTPException:
        raise
    except Exception as e:
        if type(client).__name__ == "FFBBDataClient":
            from .helpers.meilisearch_fallback import competition_from_meilisearch

            comp_hit = await competition_from_meilisearch(competition_id)
            if comp_hit:
                return comp_hit
        raise HTTPException(status_code=500, detail=str(e))


@app.get(
    "/api/v1/saisons",
    operation_id="getSaisons",
    tags=["Compétitions & Poules"],
    summary="Liste des saisons officielles FFBB",
    response_description="Historique et saison active",
)
async def get_saisons(response: Response):
    """Retourne la liste des saisons officielles FFBB avec indication de la saison en cours."""
    client = get_client()
    try:
        response.headers["Cache-Control"] = (
            "public, max-age=86400, stale-while-revalidate=3600"
        )
        return await client.get_saisons_async()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


_ASSET_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
_asset_bytes_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_ASSET_CACHE_MAX = 256
_LOCAL_LOGO_EXTS = (
    (".webp", "image/webp"),
    (".png", "image/png"),
    (".jpg", "image/jpeg"),
    (".jpeg", "image/jpeg"),
    (".svg", "image/svg+xml"),
)


def _load_local_logo(clean_id: str) -> tuple[bytes, str] | None:
    """Charge un logo officiel embarqué localement si l'asset Directus est bloqué (403)."""
    if not _LOGOS_DIR.exists() or not _ASSET_UUID_RE.match(clean_id):
        return None
    targets = {f"{clean_id}{ext}": mt for ext, mt in _LOCAL_LOGO_EXTS}
    for entry in _LOGOS_DIR.iterdir():
        media_type = targets.get(entry.name)
        if media_type is not None and entry.is_file():
            return entry.read_bytes(), media_type
    return None


@app.get(
    "/api/v1/assets/{asset_id}",
    operation_id="getAsset",
    tags=["Clubs"],
    summary="Proxy d'assets et logos FFBB (anti-blocage BunnyCDN)",
    response_description="Image binaire du logo de club ou de compétition",
)
async def get_asset(
    asset_id: str = PathParam(
        ...,
        description="UUID de l'asset FFBB Directus",
        examples=["2784a7b8-1c06-4334-aa6e-16a371475971"],
    ),
):
    """Sert un logo/asset FFBB en contournant le blocage navigateur BunnyCDN (ERR_BLOCKED_BY_ORB / 403 FR)."""
    clean_id = asset_id.strip().lower()
    if not _ASSET_UUID_RE.match(clean_id):
        raise HTTPException(status_code=400, detail="Identifiant d'asset invalide.")

    if clean_id in _asset_bytes_cache:
        _asset_bytes_cache.move_to_end(clean_id)
        cached_bytes, cached_media = _asset_bytes_cache[clean_id]
        return Response(
            content=cached_bytes,
            media_type=cached_media,
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                "Access-Control-Allow-Origin": "*",
            },
        )

    from .helpers.http_requests_utils import http_get_async

    client = get_client()
    url = f"{API_FFBB_BASE_URL}assets/{clean_id}"
    content_bytes: bytes | None = None
    media_type = "image/jpeg"
    last_error: Exception | None = None

    try:
        resp = await http_get_async(
            url,
            client.api_ffbb_client.headers,
            cached_session=client.api_ffbb_client.async_cached_session,
        )
        if resp.status_code == 200 and resp.content:
            mt = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            if mt.startswith("image/"):
                content_bytes = resp.content
                media_type = mt
    except Exception as e:
        last_error = e

    if content_bytes is None:
        local = _load_local_logo(clean_id)
        if local is not None:
            content_bytes, media_type = local

    if content_bytes is None:
        if last_error is not None:
            raise HTTPException(
                status_code=404, detail=f"Asset indisponible: {last_error}"
            ) from last_error
        raise HTTPException(status_code=404, detail="Asset introuvable.")

    _asset_bytes_cache[clean_id] = (content_bytes, media_type)
    while len(_asset_bytes_cache) > _ASSET_CACHE_MAX:
        _asset_bytes_cache.popitem(last=False)

    return Response(
        content=content_bytes,
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "Access-Control-Allow-Origin": "*",
        },
    )


# --------------------------------------------------------------------------
# Modern API Documentation Interfaces (Scalar, Swagger UI, ReDoc)
# --------------------------------------------------------------------------


@app.api_route("/docs", methods=["GET", "HEAD"], include_in_schema=False)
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


@app.api_route("/swagger", methods=["GET", "HEAD"], include_in_schema=False)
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


@app.api_route("/redoc", methods=["GET", "HEAD"], include_in_schema=False)
async def redoc_ui(request: Request):
    """ReDoc Documentation."""
    if request.method == "HEAD":
        return Response(status_code=200, media_type="text/html")
    return get_redoc_html(
        openapi_url="/openapi.json",
        title="API FFBB — ReDoc",
        redoc_favicon_url="/assets/favicon-48x48.png",
    )


# --------------------------------------------------------------------------
# Serve static documentation website if website/ directory exists
# --------------------------------------------------------------------------

if _WEBSITE_DIR.exists():
    assets_dir = _WEBSITE_DIR / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    css_dir = _WEBSITE_DIR / "css"
    if css_dir.exists():
        app.mount("/css", StaticFiles(directory=str(css_dir)), name="css")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_index(request: Request):
        index_file = _WEBSITE_DIR / "index.html"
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
        robots_file = _WEBSITE_DIR / "robots.txt"
        if robots_file.exists():
            return FileResponse(robots_file, media_type="text/plain")
        return HTMLResponse("User-agent: *\nAllow: /\n", media_type="text/plain")

    @app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_sitemap(request: Request):
        if request.method == "HEAD":
            return Response(status_code=200, media_type="application/xml")
        sitemap_file = _WEBSITE_DIR / "sitemap.xml"
        if sitemap_file.exists():
            return FileResponse(sitemap_file, media_type="application/xml")
        return HTTPException(status_code=404, detail="Sitemap not found")

    @app.api_route("/llms.txt", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_llms(request: Request):
        if request.method == "HEAD":
            return Response(status_code=200, media_type="text/plain")
        llms_file = _WEBSITE_DIR / "llms.txt"
        if llms_file.exists():
            return FileResponse(llms_file, media_type="text/plain")
        return HTTPException(status_code=404, detail="llms.txt not found")

    @app.api_route("/llms-full.txt", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_llms_full(request: Request):
        if request.method == "HEAD":
            return Response(status_code=200, media_type="text/plain")
        llms_full_file = _WEBSITE_DIR / "llms-full.txt"
        if llms_full_file.exists():
            return FileResponse(llms_full_file, media_type="text/plain")
        return HTTPException(status_code=404, detail="llms-full.txt not found")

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
