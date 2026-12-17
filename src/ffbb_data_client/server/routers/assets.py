"""Asset & logo proxy router (/api/v1/assets/{asset_id})."""

from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from fastapi import Path as PathParam

from ...config import API_FFBB_BASE_URL
from ...helpers.meilisearch_fallback import LOCAL_ORGANISME_LOGO_FALLBACKS
from ...utils.secure_logging import get_secure_logger
from ..compat import api_attr

logger = get_secure_logger("ffbb_data_client.api")
router = APIRouter()

_BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent
_DEFAULT_LOGOS_DIR = _BASE_DIR / "data" / "logos"
if not _DEFAULT_LOGOS_DIR.exists():
    _DEFAULT_LOGOS_DIR = Path("/app/data/logos")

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


def get_client() -> Any:
    from ..app import get_client as _default_get_client

    return api_attr("get_client", _default_get_client)()


def _load_local_logo(clean_id: str) -> tuple[bytes, str] | None:
    """Charge un logo officiel embarqué localement si l'asset Directus est bloqué (403)."""
    logos_dir: Path = api_attr("_LOGOS_DIR", _DEFAULT_LOGOS_DIR)
    if not logos_dir.exists() or not _ASSET_UUID_RE.match(clean_id):
        return None
    for ext, media_type in _LOCAL_LOGO_EXTS:
        candidate = logos_dir / f"{clean_id}{ext}"
        if candidate.is_file():
            return candidate.read_bytes(), media_type
    return None


@router.get(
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
    """Sert un logo/asset FFBB en contournant le blocage navigateur BunnyCDN."""
    clean_id = asset_id.strip().lower()
    if not _ASSET_UUID_RE.match(clean_id):
        raise HTTPException(status_code=400, detail="Identifiant d'asset invalide.")

    if clean_id in _asset_bytes_cache:
        _asset_bytes_cache.move_to_end(clean_id)
        cached_bytes, cached_media = _asset_bytes_cache[clean_id]
        asset_headers = {
            "Cache-Control": "public, max-age=31536000, immutable",
            "Access-Control-Allow-Origin": "*",
        }
        if cached_media == "image/svg+xml":
            asset_headers["Content-Security-Policy"] = "sandbox"
        return Response(
            content=cached_bytes,
            media_type=cached_media,
            headers=asset_headers,
        )

    from ...helpers.http_requests_utils import http_get_async

    content_bytes: bytes | None = None
    media_type = "image/jpeg"
    last_error: Exception | None = None

    if clean_id in set(LOCAL_ORGANISME_LOGO_FALLBACKS.values()):
        local = _load_local_logo(clean_id)
        if local is not None:
            content_bytes, media_type = local

    if content_bytes is None:
        client = get_client()
        url = f"{API_FFBB_BASE_URL}assets/{clean_id}"
        try:
            resp = await http_get_async(
                url,
                client.api_ffbb_client.headers,
                cached_session=client.api_ffbb_client.async_cached_session,
            )
            if resp.status_code == 200 and resp.content:
                mt = (
                    resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                )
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
            logger.warning("Asset %s indisponible: %s", clean_id, last_error)
            raise HTTPException(
                status_code=404, detail="Asset indisponible."
            ) from last_error
        raise HTTPException(status_code=404, detail="Asset introuvable.")

    _asset_bytes_cache[clean_id] = (content_bytes, media_type)
    while len(_asset_bytes_cache) > _ASSET_CACHE_MAX:
        _asset_bytes_cache.popitem(last=False)

    resp_headers = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "Access-Control-Allow-Origin": "*",
    }
    if media_type == "image/svg+xml":
        resp_headers["Content-Security-Policy"] = "sandbox"

    return Response(
        content=content_bytes,
        media_type=media_type,
        headers=resp_headers,
    )
