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
async def test_head_asset_returns_headers_without_body():
    from ffbb_data_client.server.routers import assets as assets_router

    assets_router._asset_bytes_cache.clear()
    transport = ASGITransport(app=app)
    with patch(
        "ffbb_data_client.helpers.http_requests_utils.http_get_async",
        new=AsyncMock(side_effect=AssertionError("Directus should not be called")),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            head_resp = await ac.head(f"/api/v1/assets/{ORB_LOGO_UUID}")
            etag = head_resp.headers.get("etag", "")
            not_modified = await ac.head(
                f"/api/v1/assets/{ORB_LOGO_UUID}",
                headers={"If-None-Match": etag},
            )

    assert head_resp.status_code == 200
    assert head_resp.content == b""
    assert head_resp.headers["content-type"].startswith("image/webp")
    assert int(head_resp.headers["content-length"]) > 0
    assert etag
    assert not_modified.status_code == 304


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


@pytest.mark.asyncio
async def test_get_asset_invalidates_memory_cache_when_local_logo_file_changes(
    tmp_path, monkeypatch
):
    """Un remplacement réel de fichier local invalide le cache RAM et renouvelle l'ETag."""
    from ffbb_data_client import api
    from ffbb_data_client.server.routers import assets as assets_router

    logo_uuid = "33333333-4444-4555-8666-777777777777"
    logo_file = tmp_path / f"{logo_uuid}.webp"
    logo_file.write_bytes(b"RIFF0001WEBPV1")

    assets_router._asset_bytes_cache.clear()
    assets_router._asset_cache_meta.clear()
    monkeypatch.setattr(api, "_LOGOS_DIR", tmp_path)
    monkeypatch.setenv("FFBB_NATIONAL_LOGOS_DIR", str(tmp_path / "national"))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r1 = await ac.get(f"/api/v1/assets/{logo_uuid}")
        assert r1.status_code == 200
        assert r1.content == b"RIFF0001WEBPV1"
        etag_v1 = r1.headers["etag"]

        r1_304 = await ac.get(
            f"/api/v1/assets/{logo_uuid}", headers={"If-None-Match": etag_v1}
        )
        assert r1_304.status_code == 304

        # Remplacement effectif du logo sur disque (contenu et taille différents)
        logo_file.write_bytes(b"RIFF0002WEBPV2_UPDATED")

        r2 = await ac.get(
            f"/api/v1/assets/{logo_uuid}", headers={"If-None-Match": etag_v1}
        )
        assert r2.status_code == 200
        assert r2.content == b"RIFF0002WEBPV2_UPDATED"
        etag_v2 = r2.headers["etag"]
        assert etag_v2 != etag_v1

        r2_304 = await ac.get(
            f"/api/v1/assets/{logo_uuid}", headers={"If-None-Match": etag_v2}
        )
        assert r2_304.status_code == 304


@pytest.mark.asyncio
async def test_club_logo_resolves_from_national_index_and_supports_head_and_304(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """GET/HEAD /api/v1/club/{org_id|code}/logo résout en O(1) via index.json extrait du tar."""
    import io
    import json
    import tarfile

    import httpx

    from ffbb_data_client.server.routers import assets as assets_router

    gerzat_uuid = "6039dd36-fd7e-4371-b303-c1ac464b504d"
    index_payload = json.dumps(
        {
            "version": 1,
            "by_org_id": {"9282": gerzat_uuid},
            "by_code": {"ARA0063029": gerzat_uuid},
        }
    ).encode("utf-8")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (
            (f"{gerzat_uuid}.webp", b"RIFF0000WEBPGERZAT"),
            ("index.json", index_payload),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    archive_bytes = buf.getvalue()

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str, headers: dict[str, str] | None = None):
            return httpx.Response(200, content=archive_bytes, headers={"ETag": '"v2"'})

    assets_router._asset_bytes_cache.clear()
    assets_router._asset_cache_meta.clear()
    assets_router._club_logo_ref_cache.clear()
    monkeypatch.setattr(
        assets_router, "_club_logo_index_sig", assets_router._INDEX_UNSET
    )
    monkeypatch.setattr(assets_router.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setenv("FFBB_NATIONAL_LOGOS_DIR", str(tmp_path))

    sync_res = await assets_router.sync_national_logos_once(
        url="https://example.test/logos-national.tar.gz", dest_dir=tmp_path, force=True
    )
    assert sync_res == {"status": "updated", "count": 1}
    assert (tmp_path / "index.json").is_file()

    transport = ASGITransport(app=app)
    with patch(
        "ffbb_data_client.server.routers.assets.meili_search_async",
        new=AsyncMock(side_effect=AssertionError("Meilisearch should not be called")),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_id = await ac.get("/api/v1/club/9282/logo")
            r_code = await ac.get("/api/v1/club/ara0063029/logo")
            r_head = await ac.head("/api/v1/club/ARA0063029/logo")
            r_304 = await ac.get(
                "/api/v1/club/9282/logo",
                headers={"If-None-Match": r_id.headers["etag"]},
            )

    assert r_id.status_code == 200
    assert r_id.content == b"RIFF0000WEBPGERZAT"
    assert r_id.headers["x-ffbb-logo-uuid"] == gerzat_uuid
    assert r_code.status_code == 200
    assert r_code.content == b"RIFF0000WEBPGERZAT"
    assert r_head.status_code == 200
    assert r_head.content == b""
    assert int(r_head.headers["content-length"]) == len(b"RIFF0000WEBPGERZAT")
    assert r_304.status_code == 304


@pytest.mark.asyncio
async def test_club_logo_meilisearch_fallback_caches_hits_misses_and_rejects_bad_ref(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Repli Meilisearch sur code club + cache négatif 404 + rejet 400 + 503 non caché."""
    from ffbb_data_client import api
    from ffbb_data_client.server.routers import assets as assets_router

    club_uuid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    (tmp_path / f"{club_uuid}.webp").write_bytes(b"RIFF0000WEBPMEILI")

    assets_router._asset_bytes_cache.clear()
    assets_router._asset_cache_meta.clear()
    assets_router._club_logo_ref_cache.clear()
    monkeypatch.setattr(
        assets_router, "_club_logo_index_sig", assets_router._INDEX_UNSET
    )
    monkeypatch.setattr(api, "_LOGOS_DIR", tmp_path)
    monkeypatch.setenv("FFBB_NATIONAL_LOGOS_DIR", str(tmp_path / "empty-national"))

    calls: list[dict] = []

    async def _fake_meili(index_uid: str, body: dict):
        calls.append(body)
        if body.get("q") == "ARA0063029":
            return [{"id": "9282", "code": "ARA0063029", "logo": {"id": club_uuid}}]
        if body.get("q") == "ARA0099999":
            return []
        raise RuntimeError("meili down")

    transport = ASGITransport(app=app)
    with patch(
        "ffbb_data_client.server.routers.assets.meili_search_async",
        new=AsyncMock(side_effect=_fake_meili),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_bad = await ac.get("/api/v1/club/not-a-valid-club!/logo")
            r_ok1 = await ac.get("/api/v1/club/ARA0063029/logo")
            r_ok2 = await ac.get("/api/v1/club/ARA0063029/logo")
            r_miss1 = await ac.get("/api/v1/club/ARA0099999/logo")
            r_miss2 = await ac.get("/api/v1/club/ARA0099999/logo")
            r_err = await ac.get("/api/v1/club/ARA0088888/logo")

    assert r_bad.status_code == 400
    assert r_ok1.status_code == 200
    assert r_ok2.status_code == 200
    assert r_miss1.status_code == 404
    assert r_miss2.status_code == 404
    assert r_err.status_code == 503
    # 1 seul appel pour le hit, 1 seul pour le miss (caché), 1 pour l'erreur
    assert [c.get("q") for c in calls] == ["ARA0063029", "ARA0099999", "ARA0088888"]
    assert "ARA0088888" not in assets_router._club_logo_ref_cache


@pytest.mark.asyncio
async def test_club_logo_respects_api_key_allow_assets_middleware(
    monkeypatch: pytest.MonkeyPatch,
):
    """/api/v1/club/{ref}/logo est exempté si FFBB_API_KEY_ALLOW_ASSETS=1, bloqué en 401 sinon."""
    from ffbb_data_client.server.routers import assets as assets_router

    assets_router._asset_bytes_cache.clear()
    assets_router._club_logo_ref_cache.clear()
    monkeypatch.setenv("FFBB_API_KEY", "super-secret-key")
    monkeypatch.setenv("FFBB_API_KEY_ALLOW_ASSETS", "1")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r_public = await ac.get(f"/api/v1/club/{ORB_ID}/logo")
        assert r_public.status_code == 200
        assert r_public.headers["x-ffbb-logo-uuid"] == ORB_LOGO_UUID

        monkeypatch.setenv("FFBB_API_KEY_ALLOW_ASSETS", "0")
        r_blocked = await ac.get(f"/api/v1/club/{ORB_ID}/logo")
        assert r_blocked.status_code == 401


def test_parse_match_time_characterization():
    """Vérifie la fidélité de _parse_match_time sur les formats valides, nuls et mal formés."""
    from ffbb_data_client.server.routers.clubs import _parse_match_time

    assert _parse_match_time("20:30", "2026-10-12T18:00:00") == "20:30"
    assert _parse_match_time("20h30", "2026-10-12T18:00:00") == "20:30"
    assert _parse_match_time("20", "2026-10-12T18:00:00") == "20:00"
    # Valeurs vides / sentinelles -> repli sur date_raw (ISO ou SQL)
    assert _parse_match_time("", "2026-10-12T18:45:00") == "18:45"
    assert _parse_match_time("0", "2026-10-12T18:45:00") == "18:45"
    assert _parse_match_time("00:00", "2026-10-12 19:15:00") == "19:15"
    assert _parse_match_time("00h00", "2026-10-12T00:00:00") == ""
    # Horaire non vide mais non reconnu -> ne doit PAS retomber sur date_raw
    assert _parse_match_time("193", "2026-10-12T18:45:00") == ""
    assert _parse_match_time("TBD", "2026-10-12 19:15:00") == ""
