"""Unit tests for Wave 1 API hardening (R06-api, R07, R08, R09-api)."""

from __future__ import annotations

import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from ffbb_data_client import api
from ffbb_data_client.clients.ffbb_data_client import FFBBDataClient
from ffbb_data_client.utils.secure_logging import REQUEST_ID_CTX, get_secure_logger


@pytest.mark.asyncio
async def test_r07_missing_static_routes_return_404(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_WEBSITE_DIR", tmp_path)
    transport = ASGITransport(app=api.app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        for path in ("/sitemap.xml", "/llms.txt", "/llms-full.txt"):
            resp = await ac.get(path)
            assert resp.status_code == 404, (
                f"Expected 404 for {path}, got {resp.status_code}"
            )


def test_r07_ffbb_data_client_close_closes_all_subclients():
    mock_api_client = MagicMock()
    mock_meili_client = MagicMock()
    client = FFBBDataClient(
        api_ffbb_client=mock_api_client,
        meilisearch_ffbb_client=mock_meili_client,
    )
    mock_session = MagicMock()
    mock_session.is_closed = False
    client.cached_session = mock_session

    client.close()

    mock_session.close.assert_called_once()
    mock_api_client.close.assert_called_once()
    mock_meili_client.close.assert_called_once()


@pytest.mark.asyncio
async def test_r08_prometheus_metrics_uses_route_path_and_unmatched():
    transport = ASGITransport(app=api.app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp_404 = await ac.get("/nonexistent-path-12345")
        assert resp_404.status_code == 404
        assert "x-request-id" in resp_404.headers

        resp_echo = await ac.get("/health", headers={"X-Request-ID": "trace-abc-123"})
        assert resp_echo.status_code == 200
        assert resp_echo.headers.get("x-request-id") == "trace-abc-123"

        metrics_resp = await ac.get("/metrics")
        assert metrics_resp.status_code == 200
        text = metrics_resp.text
        assert 'path="__unmatched__"' in text
        assert "/nonexistent-path-12345" not in text


def test_r08_secure_logger_json_mode(monkeypatch, caplog):
    monkeypatch.setenv("FFBB_LOG_JSON", "1")
    s_logger = get_secure_logger("test.r08.json")
    token = REQUEST_ID_CTX.set("req-xyz-999")
    try:
        with caplog.at_level(logging.INFO, logger="test.r08.json"):
            s_logger.info("Test message with Bearer secret1234567890")
    finally:
        REQUEST_ID_CTX.reset(token)

    assert len(caplog.records) == 1
    parsed = json.loads(caplog.records[0].message)
    assert parsed["level"] == "INFO"
    assert parsed["request_id"] == "req-xyz-999"
    assert "***MASKED***" in parsed["message"]
    assert "secret1234567890" not in parsed["message"]


@pytest.mark.asyncio
async def test_r09_sanitized_500_and_security_headers():
    transport = ASGITransport(app=api.app)
    mock_client = MagicMock()
    mock_client.multi_search_async = AsyncMock(
        side_effect=RuntimeError("sensitive_internal_dsn_password")
    )

    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch("ffbb_data_client.api.resolve_club_acronym", AsyncMock(return_value=[])),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get(
                "/api/v1/search?query=lyon",
                headers={"X-Request-ID": "err-req-42"},
            )
    assert resp.status_code == 500
    body = resp.json()
    assert "sensitive_internal_dsn_password" not in str(body)
    assert "ref: err-req-42" in body["detail"]
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"


@pytest.mark.asyncio
async def test_r09_get_asset_svg_sets_sandbox_csp():
    svg_uuid = "11111111-2222-3333-4444-555555555555"
    api._asset_bytes_cache.pop(svg_uuid, None)
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
    mock_resp.headers = {"content-type": "image/svg+xml"}

    mock_client = MagicMock()
    mock_client.api_ffbb_client.headers = {}
    mock_client.api_ffbb_client.async_cached_session = None

    transport = ASGITransport(app=api.app)
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.helpers.http_requests_utils.http_get_async",
            AsyncMock(return_value=mock_resp),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get(f"/api/v1/assets/{svg_uuid}")
    assert resp.status_code == 200
    assert resp.headers.get("content-security-policy") == "sandbox"
    assert resp.headers.get("x-content-type-options") == "nosniff"
    api._asset_bytes_cache.pop(svg_uuid, None)


def test_r06_load_local_logo_and_lru_cache(tmp_path, monkeypatch):
    logo_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    svg_file = tmp_path / f"{logo_id}.svg"
    svg_file.write_bytes(b"<svg></svg>")
    monkeypatch.setattr(api, "_LOGOS_DIR", tmp_path)

    loaded = api._load_local_logo(logo_id)
    assert loaded == (b"<svg></svg>", "image/svg+xml")
    assert api._load_local_logo("not-a-uuid") is None

    cache = api.LRUCache(maxsize=2, default_ttl=0.05)
    cache.set("k1", "v1")
    cache.set("k2", "v2")
    assert cache.get("k1") == "v1"
    cache.set("k3", "v3")
    assert cache.get("k2") is None  # evicted by LRU

    time.sleep(0.06)
    assert cache.get("k1") is None  # expired by TTL


@pytest.mark.asyncio
async def test_pipeline_directus_403_returns_cacheable_404_and_bunnycdn_returns_503(
    monkeypatch,
):
    from fastapi import HTTPException, Response

    from ffbb_data_client.exceptions import FFBBAuthenticationError
    from ffbb_data_client.server.cache import (
        DEGRADED_CACHE_CONTROL,
        NOT_FOUND_CACHE_CONTROL,
    )
    from ffbb_data_client.server.pipeline import DataSourcePipeline

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")

    class FFBBDataClient:
        pass

    fake_client = FFBBDataClient()

    # 1. Directus 403 (archived item) with empty Meilisearch -> cacheable 404
    async def _directus_403():
        raise FFBBAuthenticationError(
            "FFBB access denied by Directus (HTTP 403). Probable cause: archived-season item.",
            403,
        )

    async def _meili_none():
        return None

    with pytest.raises(HTTPException) as exc_info:
        await DataSourcePipeline.resolve(
            fake_client,
            meilisearch_fn=_meili_none,
            directus_fn=_directus_403,
            not_found_detail="Rencontre 200000015076386 introuvable.",
            error_context="Erreur rencontre",
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.headers == {"Cache-Control": NOT_FOUND_CACHE_CONTROL}

    # 2. Directus 403 with Meilisearch hit -> 200 degraded fallback
    async def _meili_hit():
        return {"id": "350761", "libelle": "Gymnase Test"}

    resp = Response()
    data = await DataSourcePipeline.resolve(
        fake_client,
        meilisearch_fn=_meili_hit,
        directus_fn=_directus_403,
        not_found_detail="Salle 350761 introuvable.",
        error_context="Erreur salle",
        response=resp,
    )
    assert data == {"id": "350761", "libelle": "Gymnase Test"}
    assert resp.headers["Cache-Control"] == DEGRADED_CACHE_CONTROL

    # 3. BunnyCDN WAF 403 with empty Meilisearch -> 503 Retry-After (not 500)
    async def _bunny_403():
        raise FFBBAuthenticationError(
            "FFBB access blocked by CDN (403 BunnyCDN WAF).", 403
        )

    with pytest.raises(HTTPException) as bunny_exc:
        await DataSourcePipeline.resolve(
            fake_client,
            meilisearch_fn=_meili_none,
            directus_fn=_bunny_403,
            not_found_detail="Compétition 200000002904114 introuvable.",
            error_context="Erreur compétition",
        )
    assert bunny_exc.value.status_code == 503
    assert bunny_exc.value.headers == {
        "Cache-Control": "no-store",
        "Retry-After": "30",
    }


def test_lru_purge_expired_and_trim_runtime_caches():
    from ffbb_data_client.server.cache import (
        LRUCache,
        _poule_detail_cache,
        trim_runtime_caches,
    )

    c = LRUCache(maxsize=10, default_ttl=0.02)
    c.set("a", 1)
    c.set("b", 2, ttl=60.0)
    time.sleep(0.03)
    assert c.purge_expired() == 1
    assert len(c) == 1
    assert c.get("b") == 2

    _poule_detail_cache.clear()
    for i in range(6):
        _poule_detail_cache._lru.set(f"k{i}", {"id": i}, ttl=60.0)
    evicted = trim_runtime_caches(aggressive=True)
    assert evicted >= 3
    assert len(_poule_detail_cache) == 3
    _poule_detail_cache.clear()


def test_directus_enabled_by_default_and_opt_out(monkeypatch):
    from ffbb_data_client.config import (
        is_directus_enabled,
        is_directus_explicitly_disabled,
    )

    monkeypatch.delenv("FFBB_ENABLE_DIRECTUS", raising=False)
    assert is_directus_enabled() is True
    assert is_directus_explicitly_disabled() is False

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    assert is_directus_enabled() is False
    assert is_directus_explicitly_disabled() is True


@pytest.mark.asyncio
async def test_optional_api_key_middleware(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("FFBB_API_KEY", "secret-key-1,secret-key-2")
    monkeypatch.setenv("FFBB_API_KEY_TRUSTED_ORIGINS", "https://allowed.example.com")
    transport = ASGITransport(app=api.app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # /health reste accessible sans clé
        r_health = await ac.get("/health")
        assert r_health.status_code == 200

        # /api/v1/* bloqué sans clé ni origine autorisée
        r_no_key = await ac.get("/api/v1/saisons")
        assert r_no_key.status_code == 401
        assert r_no_key.headers.get("cache-control") == "no-store"

        # Clé invalide -> 401
        r_bad_key = await ac.get("/api/v1/saisons", headers={"X-API-Key": "wrong-key"})
        assert r_bad_key.status_code == 401

        # Clé valide via X-API-Key ou Bearer -> passe le middleware
        with patch.object(
            api,
            "get_client",
            return_value=SimpleNamespace(
                get_saisons_async=AsyncMock(return_value=[{"code": "2026-2027"}])
            ),
        ):
            r_ok_hdr = await ac.get(
                "/api/v1/saisons", headers={"X-API-Key": "secret-key-1"}
            )
            assert r_ok_hdr.status_code == 200

            r_ok_bearer = await ac.get(
                "/api/v1/saisons",
                headers={"Authorization": "Bearer secret-key-2"},
            )
            assert r_ok_bearer.status_code == 200

            r_ok_origin = await ac.get(
                "/api/v1/saisons",
                headers={"Origin": "https://allowed.example.com"},
            )
            assert r_ok_origin.status_code == 200

            r_ok_referer = await ac.get(
                "/api/v1/saisons",
                headers={"Referer": "https://allowed.example.com/page"},
            )
            assert r_ok_referer.status_code == 200

            r_bad_referer = await ac.get(
                "/api/v1/saisons",
                headers={"Referer": "https://evil.example.com/page"},
            )
            assert r_bad_referer.status_code == 401

        # Assets autorisés par défaut même sans clé, bloqués si FFBB_API_KEY_ALLOW_ASSETS=0
        monkeypatch.setenv("FFBB_API_KEY_ALLOW_ASSETS", "0")
        r_asset_blocked = await ac.get(
            "/api/v1/assets/2784a7b8-1c06-4334-aa6e-16a371475971"
        )
        assert r_asset_blocked.status_code == 401


@pytest.mark.asyncio
async def test_trim_asset_cache_custom_openapi_and_aclose_client():
    import importlib

    server_app = importlib.import_module("ffbb_data_client.server.app")
    from ffbb_data_client.server import compat
    from ffbb_data_client.server.routers import assets as assets_router

    # custom_openapi exposes ApiKeyAuth & BearerAuth security schemes
    server_app.app.openapi_schema = None
    spec = server_app.custom_openapi()
    schemes = spec["components"]["securitySchemes"]
    assert "ApiKeyAuth" in schemes
    assert "BearerAuth" in schemes

    # trim_asset_cache purges expired entries then halves remaining entries when aggressive
    with assets_router._asset_cache_lock:
        assets_router._asset_bytes_cache.clear()
        assets_router._asset_cache_meta.clear()
        now = time.monotonic()
        assets_router._asset_bytes_cache["expired"] = (b"x", "image/png")
        assets_router._asset_cache_meta["expired"] = (now - 10.0, None)
        for i in range(4):
            k = f"fresh-{i}"
            assets_router._asset_bytes_cache[k] = (b"y", "image/png")
            assets_router._asset_cache_meta[k] = (now + 60.0, None)

    assert assets_router.trim_asset_cache(aggressive=False) == 1
    assert len(assets_router._asset_bytes_cache) == 4
    assert assets_router.trim_asset_cache(aggressive=True) == 2
    assert len(assets_router._asset_bytes_cache) == 2
    with assets_router._asset_cache_lock:
        assets_router._asset_bytes_cache.clear()
        assets_router._asset_cache_meta.clear()

    # compat.aclose_client closes and resets singleton cleanly
    fake_client = MagicMock()
    fake_client.aclose = AsyncMock()
    compat._client = fake_client
    await compat.aclose_client()
    fake_client.aclose.assert_awaited_once()
    assert compat._client is None

    # _memory_watchdog_task triggers purge + shrink + trim + SIGTERM when RSS stays above limit
    with (
        patch.object(server_app.asyncio, "sleep", AsyncMock(return_value=None)),
        patch.object(
            server_app, "_resolve_watchdog_thresholds_mb", return_value=(100.0, 200.0)
        ),
        patch.object(
            server_app, "_get_process_rss_mb", side_effect=[250.0, 240.0, 230.0]
        ),
        patch.object(server_app.os, "kill") as mock_kill,
    ):
        await server_app._memory_watchdog_task()
        mock_kill.assert_called_once()
