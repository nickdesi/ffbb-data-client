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
ORB_ID = "11053"
ORB_CODE = "ARA0042161"
ORB_LOGO_UUID = LOCAL_ORGANISME_LOGO_FALLBACKS[ORB_ID]
CTC_ORB_ID = "11023"
CTC_ORB_CODE = "ARA0042119"
CTC_ORB_LOGO_UUID = LOCAL_ORGANISME_LOGO_FALLBACKS[CTC_ORB_ID]
SJBAGB_ID = "10937"
SJBAGB_CODE = "ARA0042003"
SJBAGB_LOGO_UUID = LOCAL_ORGANISME_LOGO_FALLBACKS[SJBAGB_ID]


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
    assert (
        resolve_organisme_logo_id({"id": ORB_ID, "code": ORB_CODE, "logo": None})
        == ORB_LOGO_UUID
    )
    assert (
        resolve_organisme_logo_id(
            {"id": CTC_ORB_ID, "code": CTC_ORB_CODE, "logo": None}
        )
        == CTC_ORB_LOGO_UUID
    )
    assert (
        resolve_organisme_logo_id({"id": SJBAGB_ID, "code": SJBAGB_CODE, "logo": None})
        == SJBAGB_LOGO_UUID
    )
    assert ORB_LOGO_UUID != CTC_ORB_LOGO_UUID
    assert resolve_organisme_logo_id({"id": "999999", "logo": None}) is None


@pytest.mark.asyncio
async def test_get_asset_serves_local_orb_webp_without_directus():
    from ffbb_data_client.server.routers import assets as assets_router

    assets_router._asset_bytes_cache.clear()
    transport = ASGITransport(app=app)
    with patch(
        "ffbb_data_client.helpers.http_requests_utils.http_get_async",
        new=AsyncMock(side_effect=AssertionError("Directus should not be called")),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get(f"/api/v1/assets/{ORB_LOGO_UUID}")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/webp")
    assert resp.content[:4] == b"RIFF"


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


@pytest.mark.asyncio
async def test_national_logos_sync_extracts_safe_files_and_uses_etag(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    import io
    import tarfile

    import httpx

    from ffbb_data_client.server.routers import assets as assets_router

    valid_uuid = "11111111-2222-3333-4444-555555555555"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (
            (f"{valid_uuid}.webp", b"RIFF0000WEBPdata"),
            ("../escape.webp", b"malicious"),
            ("not-a-uuid.png", b"ignored"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    archive_bytes = buf.getvalue()

    seen_headers: list[dict[str, str]] = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str, headers: dict[str, str] | None = None):
            seen_headers.append(dict(headers or {}))
            if (headers or {}).get("If-None-Match") == '"etag-v1"':
                return httpx.Response(304)
            return httpx.Response(
                200, content=archive_bytes, headers={"ETag": '"etag-v1"'}
            )

    monkeypatch.setattr(assets_router.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setenv("FFBB_NATIONAL_LOGOS_DIR", str(tmp_path))

    res1 = await assets_router.sync_national_logos_once(
        url="https://example.test/logos-national.tar.gz", dest_dir=tmp_path, force=True
    )
    assert res1 == {"status": "updated", "count": 1}
    assert (tmp_path / f"{valid_uuid}.webp").read_bytes() == b"RIFF0000WEBPdata"
    assert not (tmp_path / "not-a-uuid.png").exists()
    assert not (tmp_path.parent / "escape.webp").exists()

    # _load_local_logo sert désormais le logo depuis le pack national
    loaded = assets_router._load_local_logo(valid_uuid)
    assert loaded == (b"RIFF0000WEBPdata", "image/webp")

    # Deuxième sync (après expiration du cooldown) : envoie If-None-Match et reçoit 304
    (tmp_path / ".last_sync").unlink()
    res2 = await assets_router.sync_national_logos_once(
        url="https://example.test/logos-national.tar.gz", dest_dir=tmp_path
    )
    assert res2 == {"status": "not_modified"}
    assert seen_headers[-1].get("If-None-Match") == '"etag-v1"'


def test_resolve_organisme_logo_id_supports_dataclass_model():
    from ffbb_data_client.models.get_organisme_response import GetOrganismeResponse

    org_no_logo = GetOrganismeResponse(
        id=ORB_ID,
        nom="VILLEMONTAIS AS",
        code=ORB_CODE,
        telephone="",
        adresse="",
        mail="",
        logo=None,
    )
    assert resolve_organisme_logo_id(org_no_logo) == ORB_LOGO_UUID

    org_with_logo = GetOrganismeResponse(
        id=ORB_ID,
        nom="VILLEMONTAIS AS",
        code=ORB_CODE,
        telephone="",
        adresse="",
        mail="",
        logo=GetOrganismeResponse.LogoModel(
            id="official-uuid", gradient_color="#ffffff"
        ),
    )
    assert resolve_organisme_logo_id(org_with_logo) == "official-uuid"


@pytest.mark.asyncio
async def test_get_club_details_applies_logo_fallback_on_directus_dataclass():
    from ffbb_data_client.models.get_organisme_response import GetOrganismeResponse

    org_no_logo = GetOrganismeResponse(
        id=ORB_ID,
        nom="VILLEMONTAIS AS",
        code=ORB_CODE,
        telephone="",
        adresse="",
        mail="",
        logo=None,
    )
    fake_client = AsyncMock()
    fake_client.get_organisme_async = AsyncMock(return_value=org_no_logo)

    transport = ASGITransport(app=app)
    with patch(
        "ffbb_data_client.server.routers.clubs.get_client",
        return_value=fake_client,
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get(f"/api/v1/club/{ORB_ID}")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == ORB_ID
    assert payload["logo"] == {"id": ORB_LOGO_UUID, "gradient_color": ""}
    # Ensure original dataclass instance was not mutated in place
    assert org_no_logo.logo is None
