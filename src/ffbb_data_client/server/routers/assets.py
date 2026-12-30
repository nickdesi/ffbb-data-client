"""Asset & logo proxy router (/api/v1/assets/{asset_id} & /api/v1/club/{club_ref}/logo)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import tarfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi import Path as PathParam

from ...config import API_FFBB_BASE_URL, MEILISEARCH_INDEX_ORGANISMES
from ...exceptions import FFBBRateLimitError
from ...helpers.meilisearch_fallback import (
    LOCAL_ORGANISME_LOGO_FALLBACKS,
    meili_search_async,
    organisme_from_meilisearch,
    resolve_organisme_logo_id,
)
from ...utils.rate_limiter import get_directus_rate_limiter
from ...utils.secure_logging import get_secure_logger
from ..compat import api_attr
from ..pipeline import DataSourcePipeline

logger = get_secure_logger("ffbb_data_client.api")
router = APIRouter()

_BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent
_DEFAULT_LOGOS_DIR = _BASE_DIR / "data" / "logos"
if not _DEFAULT_LOGOS_DIR.exists():
    _DEFAULT_LOGOS_DIR = Path("/app/data/logos")

_DEFAULT_NATIONAL_LOGOS_DIR = (
    Path("/app/data/logos-national")
    if Path("/app/data").exists()
    else _BASE_DIR / "data" / "logos-national"
)
_DEFAULT_NATIONAL_LOGOS_URL = (
    "https://github.com/nickdesi/ffbb-data-client/releases/download/"
    "logos-national/logos-national.tar.gz"
)
_NATIONAL_SYNC_INTERVAL_S = 24 * 3600
_NATIONAL_SYNC_COOLDOWN_S = 3600

_ASSET_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
_CLUB_ORG_ID_RE = re.compile(r"^\d{1,20}$")
_CLUB_CODE_RE = re.compile(r"^[A-Za-z]{2,4}\d{4,10}$")
_LOGO_INDEX_FILENAME = "index.json"
_LOGO_INDEX_MAX_BYTES = 5 * 1024 * 1024
_SAFE_LOGO_FILENAME_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(webp|png|jpg|jpeg|svg)$"
)
_asset_bytes_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_asset_cache_meta: dict[str, tuple[float, tuple[str, int, int] | None]] = {}
_asset_cache_lock = threading.RLock()
_asset_inflight: dict[tuple[int, str], asyncio.Task[tuple[bytes, str] | None]] = {}
_ASSET_CACHE_MAX = 512
_ASSET_CACHE_TTL_S = 3600.0
_CLUB_LOGO_REF_CACHE_MAX = 1024
_CLUB_LOGO_REF_HIT_TTL_S = 3600.0
_CLUB_LOGO_REF_MISS_TTL_S = 300.0
_INDEX_UNSET = object()
_club_logo_index_sig: tuple[str, int, int] | None | object = _INDEX_UNSET
_club_logo_index_by_id: dict[str, str] = {}
_club_logo_index_by_code: dict[str, str] = {}
_club_logo_ref_cache: OrderedDict[str, tuple[str | None, float]] = OrderedDict()
_club_logo_ref_inflight: dict[tuple[int, str], asyncio.Task[str | None]] = {}
_LOCAL_LOGO_EXTS = (
    (".webp", "image/webp"),
    (".png", "image/png"),
    (".jpg", "image/jpeg"),
    (".jpeg", "image/jpeg"),
    (".svg", "image/svg+xml"),
)


def get_client() -> Any:
    from ..compat import get_client as _default_get_client

    return api_attr("get_client", _default_get_client)()


def trim_asset_cache(aggressive: bool = False) -> int:
    """Purge expired in-memory asset entries; optionally halve remaining entries."""
    now = time.monotonic()
    evicted = 0
    with _asset_cache_lock:
        expired_assets = [k for k, (exp, _) in _asset_cache_meta.items() if now > exp]
        for k in expired_assets:
            _asset_bytes_cache.pop(k, None)
            _asset_cache_meta.pop(k, None)
        evicted += len(expired_assets)
        expired_refs = [k for k, (_, exp) in _club_logo_ref_cache.items() if now > exp]
        for k in expired_refs:
            _club_logo_ref_cache.pop(k, None)
        evicted += len(expired_refs)
        if aggressive:
            target = len(_asset_bytes_cache) // 2
            while len(_asset_bytes_cache) > target:
                evicted_key, _ = _asset_bytes_cache.popitem(last=False)
                _asset_cache_meta.pop(evicted_key, None)
                evicted += 1
            ref_target = len(_club_logo_ref_cache) // 2
            while len(_club_logo_ref_cache) > ref_target:
                _club_logo_ref_cache.popitem(last=False)
                evicted += 1
    return evicted


def _national_logos_dir() -> Path:
    env_dir = os.getenv("FFBB_NATIONAL_LOGOS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return _DEFAULT_NATIONAL_LOGOS_DIR


def _find_logo_in_dir(directory: Path, clean_id: str) -> tuple[str, str] | None:
    if not directory.exists():
        return None
    base_str = str(directory.resolve())
    for ext, media_type in _LOCAL_LOGO_EXTS:
        fullpath = os.path.normpath(os.path.join(base_str, f"{clean_id}{ext}"))
        if not fullpath.startswith(base_str + os.sep):
            continue
        if os.path.isfile(fullpath):
            return fullpath, media_type
    return None


def _stat_local_logo(clean_id: str) -> tuple[str, int, int] | None:
    """Retourne (chemin, mtime_ns, taille) du logo local actif, ou None."""
    if not _ASSET_UUID_RE.match(clean_id):
        return None
    logos_dir: Path = api_attr("_LOGOS_DIR", _DEFAULT_LOGOS_DIR)
    for directory in (logos_dir, _national_logos_dir()):
        found = _find_logo_in_dir(directory, clean_id)
        if found is not None:
            fullpath, _ = found
            try:
                st = os.stat(fullpath)
                return fullpath, st.st_mtime_ns, st.st_size
            except OSError:
                return None
    return None


def _load_logo_from_dir(directory: Path, clean_id: str) -> tuple[bytes, str] | None:
    found = _find_logo_in_dir(directory, clean_id)
    if found is None:
        return None
    fullpath, media_type = found
    with open(fullpath, "rb") as handle:
        return handle.read(), media_type


def _load_local_logo(clean_id: str) -> tuple[bytes, str] | None:
    """Charge un logo local (overrides Git prioritaires, puis pack national WebP)."""
    if not _ASSET_UUID_RE.match(clean_id):
        return None
    logos_dir: Path = api_attr("_LOGOS_DIR", _DEFAULT_LOGOS_DIR)
    hit = _load_logo_from_dir(logos_dir, clean_id)
    if hit is not None:
        return hit
    return _load_logo_from_dir(_national_logos_dir(), clean_id)


def _extract_national_tar(raw_tar_gz: bytes, dest_dir: Path) -> int:
    """Extrait uniquement les logos <uuid>.(webp|png|jpg|jpeg|svg) et index.json sans traversée."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    with tarfile.open(fileobj=io.BytesIO(raw_tar_gz), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = Path(member.name).name.lower()
            is_index = (
                name == _LOGO_INDEX_FILENAME and member.size <= _LOGO_INDEX_MAX_BYTES
            )
            if not is_index and not _SAFE_LOGO_FILENAME_RE.match(name):
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            raw = src.read()
            if is_index:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    if not isinstance(parsed, dict):
                        continue
                except Exception:
                    continue
            tmp_path = dest_dir / f".{name}.{os.getpid()}.tmp"
            final_path = dest_dir / name
            try:
                tmp_path.write_bytes(raw)
                tmp_path.replace(final_path)
                if not is_index:
                    extracted += 1
            finally:
                tmp_path.unlink(missing_ok=True)
    return extracted


async def sync_national_logos_once(
    *,
    url: str | None = None,
    dest_dir: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Télécharge et extrait le pack national de logos uniquement si l'ETag a changé."""
    target_url = (
        url
        if url is not None
        else os.getenv("FFBB_NATIONAL_LOGOS_URL", _DEFAULT_NATIONAL_LOGOS_URL)
    ).strip()
    if not target_url:
        return {"status": "disabled"}

    target_dir = dest_dir if dest_dir is not None else _national_logos_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    marker = target_dir / ".last_sync"
    etag_file = target_dir / ".etag"

    if not force and marker.is_file():
        age_s = time.time() - marker.stat().st_mtime
        if age_s < _NATIONAL_SYNC_COOLDOWN_S:
            return {"status": "cooldown", "age_s": round(age_s, 1)}

    headers = {"User-Agent": "ffbb-data-client-api/national-logos-sync"}
    if not force and etag_file.is_file():
        saved_etag = etag_file.read_text(encoding="utf-8").strip()
        if saved_etag:
            headers["If-None-Match"] = saved_etag

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=True
        ) as client:
            resp = await client.get(target_url, headers=headers)
        if resp.status_code == 304:
            marker.touch()
            return {"status": "not_modified"}
        if resp.status_code != 200 or not resp.content:
            logger.info("Sync pack national logos ignorée (HTTP %d)", resp.status_code)
            return {"status": "unavailable", "http_status": resp.status_code}

        count = await asyncio.to_thread(_extract_national_tar, resp.content, target_dir)
        if count > 0 or (target_dir / _LOGO_INDEX_FILENAME).is_file():
            global _club_logo_index_sig
            with _asset_cache_lock:
                if count > 0:
                    _asset_bytes_cache.clear()
                    _asset_cache_meta.clear()
                _club_logo_index_sig = _INDEX_UNSET
                _club_logo_ref_cache.clear()
        new_etag = resp.headers.get("etag", "").strip()
        if new_etag:
            etag_file.write_text(new_etag, encoding="utf-8")
        marker.touch()
        logger.info(
            "Pack national logos synchronisé: %d fichiers (%s)", count, target_dir
        )
        return {"status": "updated", "count": count}
    except Exception as exc:
        logger.warning("Erreur sync pack national logos: %s", exc)
        return {"status": "error", "error": type(exc).__name__}


async def _national_logos_sync_loop() -> None:
    """Tâche de fond non bloquante maintenant le pack national de logos à jour."""
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv(
        "FFBB_NATIONAL_LOGOS_SYNC", "1"
    ).lower() in ("0", "false", "no"):
        return
    while True:
        await sync_national_logos_once()
        await asyncio.sleep(_NATIONAL_SYNC_INTERVAL_S)


def _load_club_logo_index() -> tuple[dict[str, str], dict[str, str]]:
    """Charge l'index national club->UUID en mémoire, avec rechargement automatique si modifié."""
    global _club_logo_index_sig, _club_logo_index_by_id, _club_logo_index_by_code

    index_path = _national_logos_dir() / _LOGO_INDEX_FILENAME
    try:
        st = index_path.stat()
        sig: tuple[str, int, int] | None = (
            str(index_path.resolve()),
            st.st_mtime_ns,
            st.st_size,
        )
    except OSError:
        sig = None

    with _asset_cache_lock:
        if sig == _club_logo_index_sig:
            return _club_logo_index_by_id, _club_logo_index_by_code

    by_id: dict[str, str] = {}
    by_code: dict[str, str] = {}
    if sig is not None:
        try:
            raw = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw_ids = raw.get("by_org_id")
                if isinstance(raw_ids, dict):
                    by_id = {
                        str(k).strip(): str(v).strip().lower()
                        for k, v in raw_ids.items()
                        if str(k).strip()
                        and _ASSET_UUID_RE.match(str(v).strip().lower())
                    }
                raw_codes = raw.get("by_code")
                if isinstance(raw_codes, dict):
                    by_code = {
                        str(k).strip().upper(): str(v).strip().lower()
                        for k, v in raw_codes.items()
                        if str(k).strip()
                        and _ASSET_UUID_RE.match(str(v).strip().lower())
                    }
        except Exception as exc:
            logger.warning("Index national logos illisible (%s): %s", index_path, exc)

    with _asset_cache_lock:
        _club_logo_index_sig = sig
        _club_logo_index_by_id = by_id
        _club_logo_index_by_code = by_code
        return _club_logo_index_by_id, _club_logo_index_by_code


def _lookup_club_logo_uuid_local(clean_ref: str) -> str | None:
    """Résolution locale O(1) depuis UUID direct, index national ou overrides locaux."""
    lower_ref = clean_ref.lower()
    if _ASSET_UUID_RE.match(lower_ref):
        return lower_ref

    by_id, by_code = _load_club_logo_index()
    upper_ref = clean_ref.upper()
    if _CLUB_ORG_ID_RE.match(clean_ref):
        if clean_ref in by_id:
            return by_id[clean_ref]
    elif upper_ref in by_code:
        return by_code[upper_ref]

    for key in (clean_ref, upper_ref):
        fallback = LOCAL_ORGANISME_LOGO_FALLBACKS.get(key)
        if fallback and _ASSET_UUID_RE.match(fallback.lower()):
            return fallback.lower()
    return None


async def _resolve_club_logo_uuid(club_ref: str) -> str | None:
    """Résout un ID organisme (9282), code FFBB (ARA0063029) ou UUID vers son UUID d'asset."""
    clean_ref = club_ref.strip()
    is_uuid = bool(_ASSET_UUID_RE.match(clean_ref.lower()))
    is_org_id = bool(_CLUB_ORG_ID_RE.match(clean_ref))
    is_code = bool(_CLUB_CODE_RE.match(clean_ref))
    if not (is_uuid or is_org_id or is_code):
        raise HTTPException(
            status_code=400, detail="Identifiant ou code club invalide."
        )

    local_uuid = _lookup_club_logo_uuid_local(clean_ref)
    if local_uuid is not None:
        return local_uuid

    cache_key = clean_ref if is_org_id else clean_ref.upper()
    now = time.monotonic()
    with _asset_cache_lock:
        cached = _club_logo_ref_cache.get(cache_key)
        if cached is not None:
            cached_uuid, expires_at = cached
            if now <= expires_at:
                _club_logo_ref_cache.move_to_end(cache_key)
                return cached_uuid
            _club_logo_ref_cache.pop(cache_key, None)

    inflight_key = (id(asyncio.get_running_loop()), cache_key)
    existing = _club_logo_ref_inflight.get(inflight_key)

    async def _lookup_meili() -> str | None:
        if is_org_id:
            org = await organisme_from_meilisearch(clean_ref)
            resolved = resolve_organisme_logo_id(org)
        else:
            code = clean_ref.upper()
            hits = await meili_search_async(
                MEILISEARCH_INDEX_ORGANISMES,
                {
                    "q": code,
                    "attributesToSearchOn": ["code"],
                    "limit": 5,
                    "attributesToRetrieve": ["id", "code", "logo"],
                },
            )
            exact = next(
                (h for h in hits if str(h.get("code") or "").strip().upper() == code),
                None,
            )
            resolved = resolve_organisme_logo_id(exact)
        if resolved and _ASSET_UUID_RE.match(resolved.strip().lower()):
            return resolved.strip().lower()
        return None

    if existing is not None and not existing.done():
        task = existing
    else:
        task = asyncio.create_task(_lookup_meili())
        _club_logo_ref_inflight[inflight_key] = task

        def _cleanup(done_task: asyncio.Task[str | None]) -> None:
            if _club_logo_ref_inflight.get(inflight_key) is done_task:
                _club_logo_ref_inflight.pop(inflight_key, None)
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_cleanup)

    try:
        resolved_uuid = await asyncio.shield(task)
    except Exception as exc:
        logger.warning("Résolution logo club %s indisponible: %s", cache_key, exc)
        raise HTTPException(
            status_code=503,
            detail="Résolution du logo temporairement indisponible.",
            headers={"Cache-Control": "no-store"},
        ) from exc

    ttl = _CLUB_LOGO_REF_HIT_TTL_S if resolved_uuid else _CLUB_LOGO_REF_MISS_TTL_S
    with _asset_cache_lock:
        _club_logo_ref_cache[cache_key] = (resolved_uuid, time.monotonic() + ttl)
        _club_logo_ref_cache.move_to_end(cache_key)
        while len(_club_logo_ref_cache) > _CLUB_LOGO_REF_CACHE_MAX:
            _club_logo_ref_cache.popitem(last=False)

    return resolved_uuid


async def _serve_asset(request: Request, clean_id: str) -> Response:
    """Sert les octets d'un asset validé avec ETag, 304, HEAD et repli Directus."""
    is_head = request.method == "HEAD"
    if_none_match = request.headers.get("if-none-match", "")

    def _build_asset_headers(payload: bytes, mt: str) -> tuple[str, dict[str, str]]:
        etag_val = f'"{clean_id}-{hashlib.sha256(payload).hexdigest()[:12]}"'
        headers = {
            "Cache-Control": (
                "public, max-age=86400, stale-while-revalidate=604800, "
                "stale-if-error=604800"
            ),
            "Access-Control-Allow-Origin": "*",
            "ETag": etag_val,
            "X-FFBB-Logo-UUID": clean_id,
        }
        if mt == "image/svg+xml":
            headers["Content-Security-Policy"] = "sandbox"
        return etag_val, headers

    def _build_asset_response(
        payload: bytes, mt: str, headers: dict[str, str]
    ) -> Response:
        if is_head:
            return Response(
                content=b"",
                media_type=mt,
                headers={**headers, "Content-Length": str(len(payload))},
            )
        return Response(content=payload, media_type=mt, headers=headers)

    with _asset_cache_lock:
        cached_entry = _asset_bytes_cache.get(clean_id)
        cached_meta = _asset_cache_meta.get(clean_id)
        if cached_entry is not None:
            is_stale = False
            if cached_meta is not None:
                expires_at, cached_file_sig = cached_meta
                if time.monotonic() > expires_at:
                    is_stale = True
                elif (
                    cached_file_sig is not None
                    and _stat_local_logo(clean_id) != cached_file_sig
                ):
                    is_stale = True
            if is_stale:
                _asset_bytes_cache.pop(clean_id, None)
                _asset_cache_meta.pop(clean_id, None)
                cached_entry = None
            else:
                _asset_bytes_cache.move_to_end(clean_id)

    if cached_entry is not None:
        cached_bytes, cached_media = cached_entry
        etag, asset_headers = _build_asset_headers(cached_bytes, cached_media)
        if if_none_match and etag in if_none_match:
            return Response(status_code=304, headers=asset_headers)
        return _build_asset_response(cached_bytes, cached_media, asset_headers)

    from ...helpers.http_requests_utils import http_get_async

    content_bytes: bytes | None = None
    media_type = "image/jpeg"
    last_error: Exception | None = None
    rate_limited_retry: float = 0.0

    local_file_sig: tuple[str, int, int] | None = None
    local = _load_local_logo(clean_id)
    if local is not None:
        content_bytes, media_type = local
        local_file_sig = _stat_local_logo(clean_id)

    if content_bytes is None:
        client = get_client()
        is_real_client = type(client).__name__ == "FFBBDataClient"
        directus_disabled = DataSourcePipeline.is_directus_disabled(client)
        cooldown = (
            get_directus_rate_limiter().cooldown_remaining()
            if (is_real_client and not directus_disabled)
            else 0.0
        )
        if not directus_disabled and cooldown > 0:
            rate_limited_retry = cooldown
        elif not directus_disabled:
            inflight_key = (id(asyncio.get_running_loop()), clean_id)
            existing = _asset_inflight.get(inflight_key)

            async def _fetch_upstream() -> tuple[bytes, str] | None:
                base_url = (
                    os.getenv("API_FFBB_BASE_URL", API_FFBB_BASE_URL)
                    .strip()
                    .rstrip("/")
                    + "/"
                )
                url = f"{base_url}assets/{clean_id}"
                resp = await http_get_async(
                    url,
                    client.api_ffbb_client.headers,
                    cached_session=client.api_ffbb_client.async_cached_session,
                )
                if resp.status_code == 200 and resp.content:
                    mt = (
                        resp.headers.get("content-type", "image/jpeg")
                        .split(";")[0]
                        .strip()
                    )
                    if mt.startswith("image/"):
                        return resp.content, mt
                return None

            if existing is not None and not existing.done():
                task = existing
            else:
                task = asyncio.create_task(_fetch_upstream())
                _asset_inflight[inflight_key] = task

                def _cleanup(
                    done_task: asyncio.Task[tuple[bytes, str] | None],
                ) -> None:
                    if _asset_inflight.get(inflight_key) is done_task:
                        _asset_inflight.pop(inflight_key, None)
                    if not done_task.cancelled():
                        done_task.exception()

                task.add_done_callback(_cleanup)

            try:
                fetched = await asyncio.shield(task)
                if fetched is not None:
                    content_bytes, media_type = fetched
            except FFBBRateLimitError as e:
                last_error = e
                rate_limited_retry = max(e.retry_after or 0.0, 4.0)
            except Exception as e:
                last_error = e

    if content_bytes is None:
        if rate_limited_retry > 0:
            retry_after_header = str(max(1, int(rate_limited_retry + 0.999)))
            raise HTTPException(
                status_code=429,
                detail="Asset temporairement indisponible (quota Directus).",
                headers={
                    "Cache-Control": "no-store",
                    "Retry-After": retry_after_header,
                },
            ) from last_error
        if last_error is not None:
            logger.warning("Asset %s indisponible: %s", clean_id, last_error)
            raise HTTPException(
                status_code=503,
                detail="Asset temporairement indisponible.",
                headers={"Cache-Control": "no-store"},
            ) from last_error
        raise HTTPException(status_code=404, detail="Asset introuvable.")

    with _asset_cache_lock:
        _asset_bytes_cache[clean_id] = (content_bytes, media_type)
        _asset_cache_meta[clean_id] = (
            time.monotonic() + _ASSET_CACHE_TTL_S,
            local_file_sig,
        )
        while len(_asset_bytes_cache) > _ASSET_CACHE_MAX:
            evicted_key, _ = _asset_bytes_cache.popitem(last=False)
            _asset_cache_meta.pop(evicted_key, None)

    etag, resp_headers = _build_asset_headers(content_bytes, media_type)

    if if_none_match and etag in if_none_match:
        return Response(status_code=304, headers=resp_headers)

    return _build_asset_response(content_bytes, media_type, resp_headers)


@router.get(
    "/api/v1/assets/{asset_id}",
    operation_id="getAsset",
    tags=["Clubs"],
    summary="Proxy d'assets et logos FFBB (anti-blocage BunnyCDN)",
    response_description="Image binaire du logo de club ou de compétition",
)
@router.head(
    "/api/v1/assets/{asset_id}",
    include_in_schema=False,
)
async def get_asset(
    request: Request,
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
    return await _serve_asset(request, clean_id)


@router.get(
    "/api/v1/club/{club_ref}/logo",
    operation_id="getClubLogo",
    tags=["Clubs"],
    summary="Logo officiel d'un club par ID organisme ou code FFBB",
    response_description="Image binaire du logo officiel du club",
)
@router.head(
    "/api/v1/club/{club_ref}/logo",
    include_in_schema=False,
)
async def get_club_logo(
    request: Request,
    club_ref: str = PathParam(
        ...,
        description=(
            "ID organisme FFBB (ex: 9282), code club FFBB (ex: ARA0063029) "
            "ou UUID d'asset"
        ),
        examples=["9282", "ARA0063029"],
    ),
):
    """Résout le logo d'un club en O(1) via l'index national (repli Meilisearch) et sert l'image."""
    logo_uuid = await _resolve_club_logo_uuid(club_ref)
    if not logo_uuid:
        raise HTTPException(
            status_code=404,
            detail="Logo introuvable pour ce club.",
            headers={"Cache-Control": "public, max-age=300"},
        )
    return await _serve_asset(request, logo_uuid)
