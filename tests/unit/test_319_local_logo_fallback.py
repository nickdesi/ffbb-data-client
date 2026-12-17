"""Tests for local organisme logo fallbacks when FFBB Meilisearch has logo=None."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from ffbb_data_client.api import app
from ffbb_data_client.helpers.meilisearch_fallback import (
    LOCAL_ORGANISME_LOGO_FALLBACKS,
    organisme_from_meilisearch,
    resolve_organisme_logo_id,
)

SCABB_ID = "200000002678778"
SCABB_CODE = "ARA0042091"
SCABB_LOGO_UUID = LOCAL_ORGANISME_LOGO_FALLBACKS[SCABB_ID]


def test_resolve_organisme_logo_id_prefers_official_then_fallback():
    assert (
        resolve_organisme_logo_id(
            {"id": SCABB_ID, "code": SCABB_CODE, "logo": {"id": "official-uuid"}}
        )
        == "official-uuid"
    )
    assert (
        resolve_organisme_logo_id({"id": SCABB_ID, "code": SCABB_CODE, "logo": None})
        == SCABB_LOGO_UUID
    )
    assert (
        resolve_organisme_logo_id({"code": SCABB_CODE, "logo": None}) == SCABB_LOGO_UUID
    )
    assert resolve_organisme_logo_id({"id": "999999", "logo": None}) is None


@pytest.mark.asyncio
async def test_organisme_from_meilisearch_applies_scabb_logo_fallback():
    async def _fake_meili(index_uid: str, payload: dict):
        if index_uid == "ffbbserver_organismes":
            return [
                {
                    "id": SCABB_ID,
                    "nom": "SCABB SAINT-ETIENNE METROPOLE",
                    "code": SCABB_CODE,
                    "logo": None,
                }
            ]
        return []

    with patch(
        "ffbb_data_client.helpers.meilisearch_fallback.meili_search_async",
        new=AsyncMock(side_effect=_fake_meili),
    ):
        org = await organisme_from_meilisearch(SCABB_ID)

    assert org is not None
    assert org["logo"] == {"id": SCABB_LOGO_UUID}


@pytest.mark.asyncio
async def test_get_asset_serves_local_scabb_svg_without_directus():
    from ffbb_data_client.server.routers import assets as assets_router

    assets_router._asset_bytes_cache.clear()
    transport = ASGITransport(app=app)
    with patch(
        "ffbb_data_client.helpers.http_requests_utils.http_get_async",
        new=AsyncMock(side_effect=AssertionError("Directus should not be called")),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get(f"/api/v1/assets/{SCABB_LOGO_UUID}")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in resp.content
