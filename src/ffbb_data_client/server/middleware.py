"""HTTP middlewares, exception handlers, and Prometheus metrics state."""

from __future__ import annotations

import bisect
import hmac
import os
import re
import threading
import time
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from ..utils.secure_logging import reset_request_id, set_request_id

_API_START_TIME = time.time()
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
_http_requests: dict[tuple[str, str, int], int] = {}
_http_latency_bucket_counts: list[int] = [0] * (len(_LATENCY_BUCKETS) + 1)
_http_latency_sum: float = 0.0
_http_latency_count: int = 0
_http_inflight: int = 0
_metrics_lock = threading.Lock()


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


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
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


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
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


def _is_trusted_origin(request: Request, trusted_origins: list[str]) -> bool:
    if not trusted_origins:
        return False
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin and origin in trusted_origins:
        return True
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        for allowed in trusted_origins:
            if referer == allowed or referer.startswith(allowed + "/"):
                return True
    return False


_PUBLIC_CLUB_LOGO_RE = re.compile(r"^/api/v1/club/[^/]+/logo$")


async def api_key_auth_middleware(request: Request, call_next):
    """Optional API key guard enabled only when FFBB_API_KEY is configured."""
    raw_keys = os.getenv("FFBB_API_KEY", "").strip()
    if (
        not raw_keys
        or request.method == "OPTIONS"
        or not request.url.path.startswith("/api/")
    ):
        return await call_next(request)

    allow_assets = os.getenv("FFBB_API_KEY_ALLOW_ASSETS", "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if allow_assets and (
        request.url.path.startswith("/api/v1/assets/")
        or _PUBLIC_CLUB_LOGO_RE.match(request.url.path)
    ):
        return await call_next(request)

    trusted_raw = os.getenv("FFBB_API_KEY_TRUSTED_ORIGINS", "")
    trusted_origins = [
        o.strip().rstrip("/") for o in trusted_raw.split(",") if o.strip()
    ]
    if _is_trusted_origin(request, trusted_origins):
        return await call_next(request)

    provided = (request.headers.get("x-api-key") or "").strip()
    if not provided:
        auth = (request.headers.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()

    expected_keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
    if provided and any(hmac.compare_digest(provided, k) for k in expected_keys):
        return await call_next(request)

    return JSONResponse(
        status_code=401,
        content={
            "detail": "Clé API requise.",
            "error": {
                "code": "UNAUTHORIZED",
                "message": "Clé API requise.",
                "status": 401,
            },
        },
        headers={"Cache-Control": "no-store"},
    )


async def request_id_and_security_headers_middleware(request: Request, call_next):
    req_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    token = set_request_id(req_id)
    try:
        response = await call_next(request)
    finally:
        reset_request_id(token)
    response.headers["X-Request-ID"] = req_id
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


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
        route = request.scope.get("route")
        norm_path = (
            route.path
            if route is not None and getattr(route, "path", None)
            else "__unmatched__"
        )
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


def register_middlewares_and_handlers(app: FastAPI) -> None:
    """Attach exception handlers, CORS, security headers, and Prometheus middleware."""
    app.add_exception_handler(HTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]

    cors_env = os.getenv("FFBB_CORS_ORIGINS", "*")
    cors_origins = [origin.strip() for origin in cors_env.split(",") if origin.strip()]
    if "*" in cors_origins:
        cors_origins = ["*"]

    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.middleware("http")(api_key_auth_middleware)
    app.middleware("http")(request_id_and_security_headers_middleware)
    app.middleware("http")(prometheus_metrics_middleware)
