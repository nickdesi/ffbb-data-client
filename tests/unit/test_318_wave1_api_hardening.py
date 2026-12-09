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
