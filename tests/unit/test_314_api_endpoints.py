"""Tests for the REST endpoints, Best Practices, error envelopes, and caching in api.py."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient

from ffbb_data_client.api import app
from ffbb_data_client.server.cache import match_aware_cache_control

_PARIS = ZoneInfo("Europe/Paris")


@pytest.mark.asyncio
async def test_search_merges_club_acronym_hits():
    from ffbb_data_client.server.routers import search as search_router

    search_router._search_cache._cache.clear()
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.multi_search_async = AsyncMock(
        return_value=[
            {
                "index_uid": "ffbbserver_organismes",
                "hits": [
                    {"id": "1", "nom": "JAVA CLUB"},
                    {"id": "2", "nom": "JAV SPORT"},
                ],
            }
        ]
    )
    vichy = {"id": "9220", "nom": "JEANNE D'ARC DE VICHY"}
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.api.resolve_club_acronym",
            AsyncMock(return_value=[vichy, {"id": "2", "nom": "JAV SPORT"}]),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/search?query=jav")
    assert r.status_code == 200
    assert "s-maxage=3600" in r.headers.get("cache-control", "")
    mock_client.multi_search_async.assert_called_with(name="jav", limit=200)
    assert [h["id"] for h in r.json()[0]["hits"]] == ["2", "9220", "1"]


@pytest.mark.asyncio
async def test_search_q_alias_limit_and_singleflight_cache():
    import asyncio

    from ffbb_data_client.server.routers import search as search_router

    search_router._search_cache._cache.clear()
    transport = ASGITransport(app=app)
    call_count = 0

    async def _slow_search(*, name: str, limit: int = 200):
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.02)
        return [
            {"index_uid": "ffbbserver_organismes", "hits": [{"id": "1", "nom": name}]}
        ]

    mock_client = MagicMock()
    mock_client.multi_search_async = AsyncMock(side_effect=_slow_search)

    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch("ffbb_data_client.api.resolve_club_acronym", AsyncMock(return_value=[])),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r1, r2 = await asyncio.gather(
                ac.get("/api/v1/search?q=Gerzat&limit=50"),
                ac.get("/api/v1/search?q=gerzat&limit=50"),
            )
            r3 = await ac.get("/api/v1/search?query=Gerzat&limit=50")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 200
    assert call_count == 1
    mock_client.multi_search_async.assert_called_with(name="Gerzat", limit=50)
    assert "s-maxage=3600" in r3.headers.get("cache-control", "")


@pytest.mark.asyncio
async def test_multi_search_async_bounded_excludes_rss_and_caps_content():
    from ffbb_data_client.clients._search_facade import _SearchFacade
    from ffbb_data_client.models.content_multi_search_query import (
        GaleriesMultiSearchQuery,
        NewsMultiSearchQuery,
        RssMultiSearchQuery,
        YoutubeVideosMultiSearchQuery,
    )

    meili = MagicMock()
    meili.smart_multi_search_async = AsyncMock(return_value=SimpleNamespace(results=[]))
    facade = _SearchFacade(MagicMock(), meili)

    await facade.multi_search_async(name="Paris", limit=200)

    queries = meili.smart_multi_search_async.call_args.args[0]
    assert not any(isinstance(q, RssMultiSearchQuery) for q in queries)
    for q in queries:
        if isinstance(
            q,
            (
                NewsMultiSearchQuery,
                YoutubeVideosMultiSearchQuery,
                GaleriesMultiSearchQuery,
            ),
        ):
            assert q.limit == 10
        else:
            assert q.limit == 200


def test_club_acronym_index():
    from ffbb_data_client.helpers.club_acronyms import (
        build_acronym_index,
        normalize_query,
    )

    docs = [
        {"id": "9220", "nom": "JEANNE D'ARC DE VICHY"},
        {"id": "9326", "nom": "STADE CLERMONTOIS BASKET AUVERGNE"},
        {"id": "7", "nom": "JL BOURG", "nomClubPro": "J.L. BOURG BASKET "},
        {"id": "8", "nom": "SAS CCRB PRO", "nomClubPro": "SAS CCRB PRO"},
    ] + [{"id": str(100 + i), "nom": f"BASKET CLUB {i}"} for i in range(30)]
    index = build_acronym_index(docs)
    assert index["JAV"] == ["9220"]
    assert index["SCBA"] == ["9326"]
    assert index["JLB"] == ["7"]
    assert index["CCRB"] == ["8"]
    assert "BASKET" not in index
    assert normalize_query("j.a.v") == "JAV"
    assert normalize_query("Stade Clermontois") is None


@pytest.mark.asyncio
async def test_health_ready_endpoint():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_saisons_async = AsyncMock(return_value=[{"id": "1037"}])
    mock_client.multi_search_async = AsyncMock(return_value=[{"hits": []}])

    with patch("ffbb_data_client.api.get_client", return_value=mock_client):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/health/ready")
            assert r.status_code == 200
            data = r.json()
            assert data.get("status") == "ready"
            assert data.get("checks", {}).get("directus") == "ok"
            assert data.get("checks", {}).get("meilisearch") == "ok"
            assert "rss_mb" in data.get("runtime", {})
            assert "sportsregions_cache" in data.get("runtime", {})


@pytest.mark.asyncio
async def test_standard_error_envelope_404():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_organisme_async = AsyncMock(return_value=None)

    with patch("ffbb_data_client.api.get_client", return_value=mock_client):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/999999")
            assert r.status_code == 404
            data = r.json()
            assert "detail" in data
            assert "error" in data
            assert data["error"]["code"] == "NOT_FOUND"
            assert data["error"]["status"] == 404


@pytest.mark.asyncio
async def test_standard_validation_error_422():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # Invalid query param length
        r = await ac.get("/api/v1/club/not_a_number")
        assert r.status_code == 422
        data = r.json()
        assert "error" in data
        assert data["error"]["code"] == "VALIDATION_ERROR"
        assert len(data["error"]["errors"]) > 0


@pytest.mark.asyncio
async def test_match_card_enrichment_and_pagination():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_org = MagicMock()
    mock_org.nom = "STADE CLERMONTOIS BASKET AUVERGNE"
    mock_org.logo = None
    mock_org.engagements = []
    mock_client.get_organisme_async = AsyncMock(return_value=mock_org)

    with patch("ffbb_data_client.api.get_client", return_value=mock_client):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/9326/matches?limit=10&offset=0")
            assert r.status_code == 200
            assert "Cache-Control" in r.headers
            data = r.json()
            assert "matches" in data
            assert "pagination" in data
            assert data["pagination"]["limit"] == 10
            assert data["pagination"]["offset"] == 0


@pytest.mark.asyncio
async def test_rencontre_endpoint():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_match = {"id": "12345", "nomEquipe1": "Eq A", "nomEquipe2": "Eq B"}
    mock_client.get_rencontre_async = AsyncMock(return_value=mock_match)

    with patch("ffbb_data_client.api.get_client", return_value=mock_client):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/rencontre/12345")
            assert r.status_code == 200
            assert r.json().get("id") == "12345"

            # Test alias /match
            r_alias = await ac.get("/api/v1/match/12345")
            assert r_alias.status_code == 200


@pytest.mark.asyncio
async def test_salle_and_competition_endpoints_caching():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_salle_async = AsyncMock(
        return_value={"id": "6543", "libelle": "Gymnase Fleury"}
    )
    mock_client.get_competition_async = AsyncMock(
        return_value={"id": "999", "nom": "DMU13"}
    )
    mock_client.get_saisons_async = AsyncMock(
        return_value=[{"id": "1037", "nom": "2026-2027"}]
    )

    with patch("ffbb_data_client.api.get_client", return_value=mock_client):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_salle = await ac.get("/api/v1/salle/6543")
            assert r_salle.status_code == 200
            assert "Cache-Control" in r_salle.headers
            assert "max-age=86400" in r_salle.headers["Cache-Control"]

            r_comp = await ac.get("/api/v1/competition/999")
            assert r_comp.status_code == 200
            assert r_comp.json().get("nom") == "DMU13"

            r_saisons = await ac.get("/api/v1/saisons")
            assert r_saisons.status_code == 200
            assert "Cache-Control" in r_saisons.headers
            assert len(r_saisons.json()) == 1


@pytest.mark.asyncio
async def test_club_matches_date_range_filter():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_organisme_async = AsyncMock(
        return_value=SimpleNamespace(
            nom="CLUB TEST",
            logo=None,
            engagements=[
                SimpleNamespace(
                    idPoule=SimpleNamespace(id="111"),
                    idCompetition=SimpleNamespace(nom="DM2", id="5"),
                )
            ],
        )
    )
    # Dates connues par la poule ; 1970 = date absente côté poule
    poule_dates = {
        "1": datetime(2026, 10, 10, 18, 0),
        "2": datetime(2026, 10, 17, 18, 0),
        "3": datetime(2026, 10, 25, 18, 0),
        "4": datetime(1970, 1, 1),
    }
    mock_client.get_poule_async = AsyncMock(
        return_value=SimpleNamespace(
            nom="Poule A",
            rencontres=[
                SimpleNamespace(
                    id=m_id,
                    nomEquipe1="CLUB TEST",
                    nomEquipe2="ADVERSAIRE",
                    idOrganismeEquipe1="42",
                    idOrganismeEquipe2="99",
                    date_rencontre=d,
                )
                for m_id, d in poule_dates.items()
            ],
        )
    )
    detail_dates = {"2": "2026-10-17T18:00:00", "4": "2026-10-14T20:30:00"}
    mock_client.get_rencontre_async = AsyncMock(
        side_effect=lambda m_id: SimpleNamespace(
            id=m_id,
            nomEquipe1="CLUB TEST",
            nomEquipe2="ADVERSAIRE",
            idOrganismeEquipe1=None,
            idOrganismeEquipe2=None,
            date_rencontre=detail_dates.get(m_id, "2026-11-30T18:00:00"),
            salle=None,
        )
    )

    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.api.resolve_exact_salle_address_async",
            AsyncMock(return_value="Gymnase Test"),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get(
                "/api/v1/club/42/matches?date_from=2026-10-12&date_to=2026-10-18"
            )
            assert r.status_code == 200
            data = r.json()
            assert [m["ffbbMatchId"] for m in data["matches"]] == ["4", "2"]
            assert data["total"] == 2

    # Les rencontres hors période selon la poule ne sont pas chargées en détail
    fetched = {c.args[0] for c in mock_client.get_rencontre_async.await_args_list}
    assert fetched == {"2", "4"}


@pytest.mark.asyncio
async def test_club_matches_date_range_validation():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        r = await ac.get(
            "/api/v1/club/42/matches?date_from=2026-10-18&date_to=2026-10-12"
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "BAD_REQUEST"

        r = await ac.get("/api/v1/club/42/matches?date_from=2026-13-01")
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_club_matches_meilisearch_fallback_is_exact():
    """Directus blocked: matches come from Meilisearch filtered on the club code."""
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_organisme_async = AsyncMock(
        return_value=SimpleNamespace(
            nom="STADE CLERMONTOIS BASKET AUVERGNE",
            code="ARA0063074",
            logo=None,
            engagements=[],
        )
    )
    hit = {
        "id": "200000014721289",
        "nomEquipe1": "ALFA SAINT JACQUES - 1",
        "nomEquipe2": "STADE CLERMONTOIS BASKET AUVERGNE - 1",
        "idOrganismeEquipe1": {"id": "9311", "code": "ARA0063070"},
        "idOrganismeEquipe2": {"id": "9326", "code": "ARA0063074"},
        "date_rencontre": "2026-10-17T13:00:00",
        "resultatEquipe1": 52,
        "resultatEquipe2": 111,
        "joue": True,
        "idPoule": {"id": "200000003058530", "nom": "Poule A"},
        "competitionId": {"nom": "Départementale masculine U15 - Division 10"},
        "salle": {
            "libelle": "GYMNASE LOUIS THEVENET - SALLE 1",
            "adresse": "45 RUE DE CHATEAUDUN",
            "adresseComplement": "",
            "cartographie": {"ville": "Clermont-Ferrand", "codePostal": "63000"},
        },
    }
    search = AsyncMock(return_value=[hit])
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch("ffbb_data_client.api.club_rencontres_from_meilisearch", search),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/9326/matches")

    assert r.status_code == 200
    assert r.headers["x-ffbb-data-source"] == "meilisearch-window"
    search.assert_awaited_once_with("ARA0063074")
    match = r.json()["matches"][0]
    assert match["isHome"] is False
    assert match["opponentOrganismeId"] == "9311"
    assert (match["scoreLocal"], match["scoreOpponent"]) == (111, 52)
    assert match["competition"] == "Départementale masculine U15 - Division 10"
    assert match["location"] == (
        "GYMNASE LOUIS THEVENET - SALLE 1, 45 RUE DE CHATEAUDUN, 63000 Clermont-Ferrand"
    )


@pytest.mark.asyncio
async def test_salle_from_meilisearch_indexes_partitions_and_caches():
    from ffbb_data_client.helpers.meilisearch_fallback import (
        clear_salles_cache,
        salle_from_meilisearch,
    )

    clear_salles_cache()
    docs_by_filter = {
        "_geo.lat >= 48": [{"id": "6543", "libelle": "Gymnase Nord"}],
        "_geo.lat >= 46 AND _geo.lat < 48": [],
        "_geo.lat < 46": [
            {
                "id": "2001000011",
                "libelle": "PETITE SALLE MAISON DES SPORTS",
                "adresse": "Place des Bughes",
            }
        ],
        "_geo.lat NOT EXISTS": [],
    }
    calls: list[str] = []

    async def fake_search(index: str, body: dict):
        assert index == "ffbbserver_salles"
        flt = body["filter"]
        calls.append(flt)
        return docs_by_filter[flt]

    try:
        with patch(
            "ffbb_data_client.helpers.meilisearch_fallback.meili_search_async",
            side_effect=fake_search,
        ):
            salle = await salle_from_meilisearch("2001000011")
            assert salle is not None
            assert salle["libelle"] == "PETITE SALLE MAISON DES SPORTS"
            assert len(calls) == 4

            # Second appel servi depuis le cache mémoire sans requêter Meilisearch
            salle2 = await salle_from_meilisearch(6543)
            assert salle2 is not None
            assert salle2["libelle"] == "Gymnase Nord"
            assert len(calls) == 4

            assert await salle_from_meilisearch("999999999") is None
            assert await salle_from_meilisearch("  ") is None
    finally:
        clear_salles_cache()


@pytest.mark.asyncio
async def test_salle_and_lives_endpoints_meilisearch_first_no_directus(monkeypatch):
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    transport = ASGITransport(app=app)

    class FFBBDataClient:
        get_salle_async = AsyncMock(side_effect=AssertionError("Directus interdit"))
        get_lives_async = AsyncMock(side_effect=AssertionError("Directus interdit"))
        get_rencontre_async = AsyncMock(side_effect=AssertionError("Directus interdit"))

    fake_client = FFBBDataClient()
    salle_doc = {
        "id": "2001000011",
        "libelle": "PETITE SALLE MAISON DES SPORTS",
        "adresse": "Place des Bughes",
        "commune": {"codePostal": "63000", "libelle": "CLERMONT-FERRAND"},
    }
    live_item = {
        "matchId": "2875181",
        "currentStatus": "in_progress",
        "matchStatus": "En cours",
        "score_home": 42,
        "score_out": 39,
    }
    rencontre_doc = {
        "id": "200000014897438",
        "nomEquipe1": "AL AUBIERE",
        "nomEquipe2": "GERZAT BASKET",
        "joue": 0,
    }

    async def fake_salle_lookup(sid: str):
        return salle_doc if sid == "2001000011" else None

    async def fake_rencontre_lookup(rid: str):
        return rencontre_doc if rid == "200000014897438" else None

    with (
        patch("ffbb_data_client.api.get_client", return_value=fake_client),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.salle_from_meilisearch",
            side_effect=fake_salle_lookup,
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.lives_from_meilisearch",
            AsyncMock(return_value=[live_item]),
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.rencontre_from_meilisearch",
            side_effect=fake_rencontre_lookup,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_ok = await ac.get("/api/v1/salle/2001000011")
            assert r_ok.status_code == 200
            assert "max-age=86400" in r_ok.headers["Cache-Control"]
            assert r_ok.json()["libelle"] == "PETITE SALLE MAISON DES SPORTS"

            r_404 = await ac.get("/api/v1/salle/unknown-id")
            assert r_404.status_code == 404

            r_lives = await ac.get("/api/v1/lives")
            assert r_lives.status_code == 200
            assert r_lives.json() == [live_item]
            assert r_lives.headers["X-FFBB-Data-Source"] == "meilisearch-lives"

            r_match = await ac.get("/api/v1/rencontre/200000014897438")
            assert r_match.status_code == 200
            assert r_match.json()["nomEquipe2"] == "GERZAT BASKET"
            assert r_match.headers["X-FFBB-Data-Source"] == "meilisearch-rencontre"

            r_alias = await ac.get("/api/v1/match/200000014897438")
            assert r_alias.status_code == 200

            r_match_404 = await ac.get("/api/v1/rencontre/999999999")
            assert r_match_404.status_code == 404

    fake_client.get_salle_async.assert_not_awaited()
    fake_client.get_lives_async.assert_not_awaited()
    fake_client.get_rencontre_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_lives_and_rencontre_from_meilisearch_helpers(monkeypatch):
    from ffbb_data_client.helpers.meilisearch_fallback import (
        clear_rencontres_cache,
        lives_from_meilisearch,
        rencontre_from_meilisearch,
    )

    clear_rencontres_cache()
    calls: list[dict] = []
    match_doc = {
        "id": "200000014897438",
        "competitionId": {"id": "200000002901288"},
        "date_rencontre": "2026-12-06T13:30:00",
        "date_rencontre_timestamp": 1796560200000,
        "joue": False,
        "nomEquipe1": "AL AUBIERE",
        "nomEquipe2": "GERZAT BASKET",
        "gsId": {"matchId": "1", "stats_full": [{"huge": 1}]},
    }
    live_hits = [
        {
            "id": "1",
            "date_rencontre": "2026-11-25T20:00:00",
            "gsId": {
                "matchId": "10",
                "currentStatus": "complete",
                "matchStatus": "Complet et terminé",
                "socket_opened": False,
                "matchTime": "2026-11-25T20:00:00",
            },
        },
        {
            "id": "2",
            "date_rencontre": "2026-12-03T20:00:00",
            "gsId": {
                "matchId": "20",
                "currentStatus": "in_progress",
                "matchStatus": "En cours",
                "socket_opened": True,
                "matchTime": "2026-12-03T20:00:00",
                "score_home": 51,
                "score_out": 48,
                "stats_full": [{"huge": 1}],
            },
        },
    ]

    async def fake_search(index: str, body: dict):
        assert index == "ffbbserver_rencontres"
        calls.append(body)
        flt = body.get("filter", "")
        if flt == "gsId.matchStatus EXISTS":
            return live_hits
        if 'competitionId.id = "200000002901288"' in flt:
            return [match_doc]
        if "U18" in flt and "joue = false" in flt and "Masculin" in flt:
            return [
                {
                    "id": "200000014897438",
                    "competitionId": {"id": "200000002901288"},
                    "date_rencontre_timestamp": 1796560200000,
                }
            ]
        return []

    try:
        with (
            patch(
                "ffbb_data_client.helpers.meilisearch_fallback.meili_search_async",
                side_effect=fake_search,
            ),
            patch(
                "ffbb_data_client.helpers.meilisearch_fallback.load_archived_rencontre_by_id",
                return_value=None,
            ),
        ):
            lives = await lives_from_meilisearch()
            assert len(lives) == 1
            assert lives[0]["matchId"] == "20"
            assert "stats_full" not in lives[0]

            found = await rencontre_from_meilisearch("200000014897438")
            assert found is not None
            assert found["joue"] == 0
            assert found["horaire"] == "13:30"
            assert "stats_full" not in found["gsId"]

            assert await rencontre_from_meilisearch("999999999") is None
    finally:
        clear_rencontres_cache()


@pytest.mark.asyncio
async def test_club_matches_meilisearch_team_filter():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_organisme_async = AsyncMock(
        return_value=SimpleNamespace(
            nom="STADE CLERMONTOIS BASKET AUVERGNE",
            code="ARA0063074",
            logo=None,
            engagements=[],
        )
    )
    hits = [
        {
            "id": "101",
            "nomEquipe1": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
            "nomEquipe2": "ROYAT ORCINES",
            "idOrganismeEquipe1": {"code": "ARA0063074"},
            "idOrganismeEquipe2": {"code": "ARA0063099"},
            "date_rencontre": "2026-12-05T16:00:00",
            "joue": False,
            "idPoule": {"id": "200000003062694", "nom": "Poule HAUTE 1"},
            "competitionId": {"nom": "Départementale masculine U13 - Phase 2"},
        },
        {
            "id": "102",
            "nomEquipe1": "STADE CLERMONTOIS BASKET AUVERGNE - 1",
            "nomEquipe2": "CHALON",
            "idOrganismeEquipe1": {"code": "ARA0063074"},
            "idOrganismeEquipe2": {"code": "BFC0071001"},
            "date_rencontre": "2026-12-05T20:00:00",
            "joue": False,
            "idPoule": {"id": "200000003055513", "nom": "Poule A"},
            "competitionId": {"nom": "Pré nationale masculine"},
        },
    ]
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.api.club_rencontres_from_meilisearch",
            AsyncMock(return_value=hits),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/9326/matches?team=U13%20M2")
    assert r.status_code == 200
    assert r.json()["total"] == 1
    assert r.json()["matches"][0]["ffbbMatchId"] == "101"


@pytest.mark.asyncio
async def test_poule_cold_lookup_resolves_hours_and_salle():
    from ffbb_data_client.helpers.meilisearch_fallback import (
        clear_poule_competition_cache,
        clear_rencontres_cache,
        poule_from_meilisearch,
    )
    from ffbb_data_client.helpers.poule_archive import _merge_payload

    clear_poule_competition_cache()
    clear_rencontres_cache()

    async def fake_search(index: str, body: dict):
        if index == "ffbbserver_competitions":
            return []
        if index == "ffbbserver_rencontres":
            if "attributesToRetrieve" in body:
                return [
                    {
                        "id": "200000014897438",
                        "competitionId": {"id": "200000002901288"},
                        "date_rencontre_timestamp": 1796560200000,
                        "idPoule": {"id": "200000003062744", "nom": "Poule INTER 2"},
                    }
                ]
            return [
                {
                    "id": "200000014897438",
                    "numeroJournee": "5",
                    "idPoule": {"id": "200000003062744", "nom": "Poule INTER 2"},
                    "date_rencontre": "2026-12-06T13:30:00",
                    "joue": False,
                    "nomEquipe1": "AL AUBIERE",
                    "nomEquipe2": "GERZAT BASKET",
                    "salle": {
                        "id": "727001010506",
                        "libelle": "COMPLEXE SPORTIF GIDON",
                        "adresse": "12 RUE DU MONT MOUCHET",
                        "adresseComplement": "",
                        "cartographie": {"codePostal": "63170", "ville": "Aubière"},
                    },
                }
            ]
        return []

    try:
        with (
            patch(
                "ffbb_data_client.helpers.meilisearch_fallback.meili_search_async",
                side_effect=fake_search,
            ),
            patch(
                "ffbb_data_client.helpers.meilisearch_fallback.fetch_scorenco_poule_rencontres",
                AsyncMock(return_value=[]),
            ),
            patch(
                "ffbb_data_client.helpers.meilisearch_fallback.fetch_sportsregions_poule_rencontres",
                AsyncMock(return_value=[]),
            ),
            patch(
                "ffbb_data_client.helpers.meilisearch_fallback.load_archived_rencontres",
                return_value=[],
            ),
            patch(
                "ffbb_data_client.helpers.meilisearch_fallback.archive_rencontres",
                return_value=0,
            ),
        ):
            poule = await poule_from_meilisearch("200000003062744")
            assert poule is not None
            assert poule["nom"] == "Poule INTER 2"
            m = poule["rencontres"][0]
            assert m["date_rencontre"] == "2026-12-06T13:30:00"
            assert m["horaire"] == "13:30"
            assert (
                m["location"]
                == "COMPLEXE SPORTIF GIDON, 12 RUE DU MONT MOUCHET, 63170 Aubière"
            )
            assert m["salle"]["libelle"] == "COMPLEXE SPORTIF GIDON"

        merged = _merge_payload(
            {
                "date_rencontre": "2026-12-06T13:30:00",
                "horaire": "13:30",
                "location": "COMPLEXE SPORTIF GIDON, 12 RUE DU MONT MOUCHET, 63170 Aubière",
            },
            {
                "date_rencontre": "2026-12-06T00:00:00",
                "joue": 1,
                "resultatEquipe1": "60",
                "resultatEquipe2": "75",
            },
        )
        assert merged["date_rencontre"] == "2026-12-06T13:30:00"
        assert merged["horaire"] == "13:30"
        assert merged["joue"] == 1
        assert merged["resultatEquipe2"] == "75"
    finally:
        clear_poule_competition_cache()
        clear_rencontres_cache()


@pytest.mark.asyncio
async def test_poule_unavailable_is_flagged_and_short_cached():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_poule_async = AsyncMock(side_effect=RuntimeError("blocked"))

    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.poule_from_meilisearch",
            AsyncMock(return_value=None),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            for path in ("/api/v1/poule/42", "/api/v1/poule/42/classement"):
                r = await ac.get(path)
                assert r.status_code == 200
                assert r.json()["degraded"] is True
                assert r.headers["cache-control"] == "public, max-age=60, s-maxage=300"


@pytest.mark.asyncio
async def test_public_endpoints_cache_control_s_maxage():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_org = MagicMock()
    mock_org.nom = "CLUB TEST"
    mock_org.logo = None
    mock_org.engagements = []
    mock_client.get_organisme_async = AsyncMock(return_value=mock_org)

    fake_poule = {
        "id": "42",
        "nom": "Poule A",
        "rencontres": [],
        "classements": [{"position": 1, "nom": "CLUB TEST"}],
    }
    fake_org_hit = {
        "id": "9326",
        "nom": "CLUB TEST",
        "engagements": [
            {
                "id": "1",
                "numeroEquipe": "1",
                "idCompetition": {"id": "10", "nom": "NM2"},
                "idPoule": {"id": "42"},
            }
        ],
    }

    saturday_afternoon = datetime(2026, 12, 12, 15, 0, tzinfo=_PARIS)
    mock_client.get_competition_async = AsyncMock(
        return_value={"id": "10", "nom": "NM2"}
    )
    mock_client.get_poule_async = AsyncMock(return_value=fake_poule)
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.poule_from_meilisearch",
            AsyncMock(return_value=fake_poule),
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.organisme_from_meilisearch",
            AsyncMock(return_value=fake_org_hit),
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.competition_from_meilisearch",
            AsyncMock(return_value={"id": "10", "nom": "NM2"}),
        ),
        patch("ffbb_data_client.server.cache.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = saturday_afternoon
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_poule = await ac.get("/api/v1/poule/42")
            assert r_poule.status_code == 200
            assert "s-maxage=600" in r_poule.headers["cache-control"]

            r_cls = await ac.get("/api/v1/poule/42/classement")
            assert r_cls.status_code == 200
            assert "s-maxage=600" in r_cls.headers["cache-control"]

            r_teams = await ac.get("/api/v1/club/9326/teams")
            assert r_teams.status_code == 200
            assert "s-maxage=21600" in r_teams.headers["cache-control"]

            r_club = await ac.get("/api/v1/club/9326")
            assert r_club.status_code == 200
            assert "s-maxage=21600" in r_club.headers["cache-control"]

            r_comp = await ac.get("/api/v1/competition/10")
            assert r_comp.status_code == 200
            assert "s-maxage=21600" in r_comp.headers["cache-control"]

            r_matches = await ac.get("/api/v1/club/9326/matches?limit=5")
            assert r_matches.status_code == 200
            assert "s-maxage=600" in r_matches.headers["cache-control"]


@pytest.mark.asyncio
async def test_not_found_pipeline_sets_negative_cache_control():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.get_competition_async = AsyncMock(return_value=None)

    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.competition_from_meilisearch",
            AsyncMock(return_value=None),
        ),
        patch(
            "ffbb_data_client.server.pipeline.DataSourcePipeline.is_directus_disabled",
            return_value=True,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_meili = await ac.get("/api/v1/competition/999999")
            assert r_meili.status_code == 404
            assert (
                r_meili.headers.get("cache-control")
                == "public, max-age=300, s-maxage=3600"
            )

    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.server.pipeline.DataSourcePipeline.is_directus_disabled",
            return_value=False,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_directus = await ac.get("/api/v1/competition/999999")
            assert r_directus.status_code == 404
            assert (
                r_directus.headers.get("cache-control")
                == "public, max-age=300, s-maxage=3600"
            )

    mock_client.get_competition_async = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.server.pipeline.DataSourcePipeline.is_directus_disabled",
            return_value=False,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_err = await ac.get("/api/v1/competition/999999")
            assert r_err.status_code == 500
            assert "cache-control" not in r_err.headers


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # Samedi 15h : créneau de match → cache court.
        (
            datetime(2026, 12, 12, 15, 0),
            "public, max-age=180, s-maxage=600, stale-while-revalidate=60, stale-if-error=86400",
        ),
        # Dimanche 23h45 : saisie des scores après 23h30 → encore court.
        (
            datetime(2026, 12, 13, 23, 45),
            "public, max-age=180, s-maxage=600, stale-while-revalidate=60, stale-if-error=86400",
        ),
        # Mardi 10h : plafond 6h + swr 600.
        (
            datetime(2026, 12, 8, 10, 0),
            "public, max-age=900, s-maxage=21600, stale-while-revalidate=600, stale-if-error=86400",
        ),
        # Vendredi 10h : hors créneau (ouverture à 19h) → plafond 6h + swr 600.
        (
            datetime(2026, 12, 11, 10, 0),
            "public, max-age=900, s-maxage=21600, stale-while-revalidate=600, stale-if-error=86400",
        ),
        # Vendredi 12h55 : plafond 6h (18h55), swr borné à 300 s pour ne pas dépasser 19h.
        (
            datetime(2026, 12, 11, 12, 55),
            "public, max-age=900, s-maxage=21600, stale-while-revalidate=300, stale-if-error=86400",
        ),
        # Vendredi 16h : expire pile à l'ouverture de 19h, sans swr.
        (
            datetime(2026, 12, 11, 16, 0),
            "public, max-age=900, s-maxage=10800, stale-if-error=86400",
        ),
        # Vendredi 19h : ouverture du créneau.
        (
            datetime(2026, 12, 11, 19, 0),
            "public, max-age=180, s-maxage=600, stale-while-revalidate=60, stale-if-error=86400",
        ),
        # Samedi 07h59:30 : plancher 60 s, sans swr.
        (
            datetime(2026, 12, 12, 7, 59, 30),
            "public, max-age=60, s-maxage=60, stale-if-error=86400",
        ),
        # Changement d'heure été (29/03/2026 01:30 CET → 08:00 CEST = 5h30 = 19800 s réelles).
        (
            datetime(2026, 3, 29, 1, 30),
            "public, max-age=900, s-maxage=19800, stale-if-error=86400",
        ),
    ],
)
def test_match_aware_cache_control_follows_match_window(now, expected):
    header = match_aware_cache_control(180, 600, now.replace(tzinfo=_PARIS))
    assert header == expected


@pytest.mark.asyncio
async def test_asset_proxy_endpoint():
    transport = ASGITransport(app=app)
    mock_client = MagicMock()
    mock_client.api_ffbb_client.headers = {"user-agent": "test"}
    mock_client.api_ffbb_client.async_cached_session = None

    fake_resp = SimpleNamespace(
        status_code=200,
        content=b"\xff\xd8\xff\xe0JFIF",
        headers={"content-type": "image/jpeg"},
    )
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.helpers.http_requests_utils.http_get_async",
            AsyncMock(return_value=fake_resp),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_bad = await ac.get("/api/v1/assets/not-a-uuid")
            assert r_bad.status_code == 400

            r_ok = await ac.get("/api/v1/assets/00000000-0000-4000-8000-000000000001")
            assert r_ok.status_code == 200
            assert r_ok.headers["content-type"] == "image/jpeg"
            assert "max-age=86400" in r_ok.headers["cache-control"]
            assert r_ok.content == b"\xff\xd8\xff\xe0JFIF"


@pytest.mark.asyncio
async def test_assets_and_saisons_never_call_directus_when_disabled(monkeypatch):
    from ffbb_data_client import api

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    api._asset_bytes_cache.clear()
    transport = ASGITransport(app=api.app)

    class FFBBDataClient:
        api_ffbb_client = SimpleNamespace(headers={}, async_cached_session=None)
        get_saisons_async = AsyncMock(side_effect=AssertionError("Directus interdit"))

    mock_http = AsyncMock(side_effect=AssertionError("Directus interdit"))
    with (
        patch("ffbb_data_client.api.get_client", return_value=FFBBDataClient()),
        patch(
            "ffbb_data_client.helpers.http_requests_utils.http_get_async",
            mock_http,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_local = await ac.get(
                "/api/v1/assets/2784a7b8-1c06-4334-aa6e-16a371475971"
            )
            assert r_local.status_code == 200
            assert r_local.headers["content-type"] == "image/webp"

            r_missing = await ac.get(
                "/api/v1/assets/00000000-0000-4000-8000-000000000099"
            )
            assert r_missing.status_code == 404
            mock_http.assert_not_called()

            r_saisons = await ac.get("/api/v1/saisons")
            assert r_saisons.status_code == 200
            payload = r_saisons.json()
            assert len(payload) == 1
            assert payload[0]["actif"] is True


@pytest.mark.asyncio
async def test_get_asset_local_logo_fallback_on_403():
    """Sert le logo officiel local si Directus/BunnyCDN répond 403."""
    from ffbb_data_client import api

    api._asset_bytes_cache.clear()
    fake_403 = MagicMock(
        status_code=403, content=b"Forbidden", headers={"content-type": "text/html"}
    )
    transport = ASGITransport(app=api.app)
    with (
        patch("ffbb_data_client.api.get_client", return_value=MagicMock()),
        patch(
            "ffbb_data_client.helpers.http_requests_utils.http_get_async",
            AsyncMock(return_value=fake_403),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/assets/5f0cecca-7477-4151-9e81-167ac3a42484")
            assert r.status_code == 200
            assert r.headers["content-type"] == "image/webp"
            assert r.content[:4] == b"RIFF"


@pytest.mark.asyncio
async def test_get_club_teams_directus_disabled_returns_404_and_empty_200(
    monkeypatch: pytest.MonkeyPatch,
):
    """Avec FFBB_ENABLE_DIRECTUS=0, /teams ne doit jamais retomber sur Directus."""
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    transport = ASGITransport(app=app)

    class FFBBDataClient:
        get_organisme_async = AsyncMock(side_effect=AssertionError("Directus interdit"))

    with (
        patch("ffbb_data_client.api.get_client", return_value=FFBBDataClient()),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.organisme_from_meilisearch",
            AsyncMock(return_value=None),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_missing = await ac.get("/api/v1/club/6008/teams")
            assert r_missing.status_code == 404
            assert "s-maxage=3600" in r_missing.headers.get("cache-control", "")

    with (
        patch("ffbb_data_client.api.get_client", return_value=FFBBDataClient()),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.organisme_from_meilisearch",
            AsyncMock(
                return_value={"id": "6009", "nom": "CLUB VIDE", "engagements": []}
            ),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_empty = await ac.get("/api/v1/club/6009/teams")
            assert r_empty.status_code == 200
            assert r_empty.json() == {
                "organisme_id": 6009,
                "nom": "CLUB VIDE",
                "teams": [],
                "count": 0,
            }


@pytest.mark.asyncio
async def test_rencontre_429_and_cooldown_fast_fail(monkeypatch: pytest.MonkeyPatch):
    """Un 429 amont ou un cooldown actif ne doit jamais être masqué en HTTP 500."""
    from ffbb_data_client.exceptions import FFBBRateLimitError
    from ffbb_data_client.server.cache import DEGRADED_CACHE_CONTROL

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    transport = ASGITransport(app=app)

    class FFBBDataClient:
        get_rencontre_async = AsyncMock(
            side_effect=FFBBRateLimitError("HTTP 429", 429, retry_after=7.2)
        )
        get_organisme_async = AsyncMock(
            side_effect=FFBBRateLimitError("HTTP 429", 429, retry_after=6.0)
        )

    fake_limiter = MagicMock()
    fake_limiter.cooldown_remaining.return_value = 0.0
    client = FFBBDataClient()

    # 1. Upstream 429 sans fallback Meilisearch -> HTTP 429 + Retry-After + no-store
    with (
        patch("ffbb_data_client.api.get_client", return_value=client),
        patch(
            "ffbb_data_client.server.pipeline.get_directus_rate_limiter",
            return_value=fake_limiter,
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.rencontre_from_meilisearch",
            AsyncMock(return_value=None),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/rencontre/200000015029559")
            assert r.status_code == 429
            assert r.headers["retry-after"] == "8"
            assert r.headers["cache-control"] == "no-store"
            assert r.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"

    # 2. Cooldown actif + fallback Meilisearch dispo -> 200 DEGRADED sans appel Directus
    fake_limiter.cooldown_remaining.return_value = 5.3
    client.get_rencontre_async.reset_mock()
    fallback_doc = {"id": "200000015029559", "nomEquipe1": "SCBA"}
    with (
        patch("ffbb_data_client.api.get_client", return_value=client),
        patch(
            "ffbb_data_client.server.pipeline.get_directus_rate_limiter",
            return_value=fake_limiter,
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.rencontre_from_meilisearch",
            AsyncMock(return_value=fallback_doc),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/rencontre/200000015029559")
            assert r.status_code == 200
            assert r.json() == fallback_doc
            assert r.headers["x-ffbb-data-source"] == "meilisearch-rencontre"
            assert r.headers["cache-control"] == DEGRADED_CACHE_CONTROL
    client.get_rencontre_async.assert_not_awaited()

    # 3. Cooldown actif sans fallback Meilisearch -> fast-fail 429 sans appel Directus
    with (
        patch("ffbb_data_client.api.get_client", return_value=client),
        patch(
            "ffbb_data_client.server.pipeline.get_directus_rate_limiter",
            return_value=fake_limiter,
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.rencontre_from_meilisearch",
            AsyncMock(return_value=None),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/rencontre/200000015029559")
            assert r.status_code == 429
            assert r.headers["retry-after"] == "6"
            assert r.headers["cache-control"] == "no-store"
    client.get_rencontre_async.assert_not_awaited()

    # 4. /club/{id}/teams en cooldown sans Meilisearch -> fast-fail 429 (pas 500)
    with (
        patch("ffbb_data_client.api.get_client", return_value=client),
        patch(
            "ffbb_data_client.server.routers.clubs.get_directus_rate_limiter",
            return_value=fake_limiter,
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.organisme_from_meilisearch",
            AsyncMock(return_value=None),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/6008/teams")
            assert r.status_code == 429
            assert r.headers["retry-after"] == "6"
    client.get_organisme_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_club_teams_prioritizes_directus_over_stale_meilisearch(
    monkeypatch: pytest.MonkeyPatch,
):
    """Régression #79 : avec FFBB_ENABLE_DIRECTUS=1, /club/{id}/teams doit lire Directus
    en priorité pour renvoyer les nouveaux engagements (ex: Phase 3 jeunes) pas encore
    réindexés dans Meilisearch, et ne retomber sur Meilisearch qu'en cas d'erreur."""
    from types import SimpleNamespace

    from ffbb_data_client.server.cache import DEGRADED_CACHE_CONTROL

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    transport = ASGITransport(app=app)

    fresh_directus_org = SimpleNamespace(
        nom="BC DES COTEAUX DU LYONNAIS",
        engagements=[
            SimpleNamespace(
                id="200000005351233",
                numeroEquipe="1",
                idCompetition=SimpleNamespace(
                    id="200000001", nom="Départementale U11 - Phase 1"
                ),
                idPoule=SimpleNamespace(id="200000003056840"),
            ),
            SimpleNamespace(
                id="200000005443861",
                numeroEquipe="1",
                idCompetition=SimpleNamespace(
                    id="200000002", nom="Départementale U9 - Phase 3"
                ),
                idPoule=SimpleNamespace(id="200000003071093"),
            ),
        ],
    )
    stale_meili_org = {
        "nom": "BC DES COTEAUX DU LYONNAIS",
        "engagements": [
            {
                "id": "200000005351233",
                "numeroEquipe": "1",
                "idCompetition": {
                    "id": "200000001",
                    "nom": "Départementale U11 - Phase 1",
                },
                "idPoule": {"id": "200000003056840"},
            }
        ],
    }

    class FFBBDataClient:
        get_organisme_async = AsyncMock(return_value=fresh_directus_org)

    client = FFBBDataClient()
    fake_limiter = MagicMock()
    fake_limiter.cooldown_remaining.return_value = 0.0
    meili_mock = AsyncMock(return_value=stale_meili_org)

    with (
        patch("ffbb_data_client.api.get_client", return_value=client),
        patch(
            "ffbb_data_client.server.routers.clubs.get_directus_rate_limiter",
            return_value=fake_limiter,
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.organisme_from_meilisearch",
            meili_mock,
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/11138/teams")
            assert r.status_code == 200
            body = r.json()
            assert body["count"] == 2
            assert any("Phase 3" in t["competition"] for t in body["teams"])
    client.get_organisme_async.assert_awaited_once_with(11138)
    meili_mock.assert_not_awaited()

    # En cas d'échec Directus, bascule propre sur Meilisearch (DEGRADED)
    class _FailingClient:
        get_organisme_async = AsyncMock(side_effect=RuntimeError("Directus down"))

    _FailingClient.__name__ = "FFBBDataClient"
    failing_client = _FailingClient()
    with (
        patch("ffbb_data_client.api.get_client", return_value=failing_client),
        patch(
            "ffbb_data_client.server.routers.clubs.get_directus_rate_limiter",
            return_value=fake_limiter,
        ),
        patch(
            "ffbb_data_client.helpers.meilisearch_fallback.organisme_from_meilisearch",
            meili_mock,
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.discover_sportsregions_club_phase_teams",
            AsyncMock(return_value=[]),
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r_fb = await ac.get("/api/v1/club/11138/teams")
            assert r_fb.status_code == 200
            assert r_fb.json()["count"] == 1
            assert r_fb.headers["cache-control"] == DEGRADED_CACHE_CONTROL
            assert r_fb.headers["x-ffbb-data-source"] == "meilisearch-fallback"
