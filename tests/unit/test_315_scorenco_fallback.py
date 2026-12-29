"""Unit tests for generic Score'n'co GraphQL fallback and SportsRegions salle enrichment."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from ffbb_data_client.api import _ffbb_competition_path, app
from ffbb_data_client.clients.ffbb_data_client import FFBBDataClient
from ffbb_data_client.helpers import meilisearch_fallback as mf
from ffbb_data_client.helpers import scorenco_fallback as sc


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (
            "https://competitions.ffbb.com/ligues/0063/competitions/dmu13?poule=123",
            "/ligues/0063/competitions/dmu13?poule=123",
        ),
        ("https://competitions.ffbb.com", "/"),
        ("https://competitions.ffbb.com:443/competition", "/competition"),
        ("https://competitions.ffbb.com.evil.test/x", ""),
        ("http://competitions.ffbb.com/x", ""),
        ("https://user@competitions.ffbb.com/x", ""),
        ("https://competitions.ffbb.com:444/x", ""),
        ("https://competitions.ffbb.com//evil.test", ""),
        ("https://competitions.ffbb.com/\\evil.test", ""),
        ("https://evil.test/?next=https://competitions.ffbb.com/x", ""),
        (None, ""),
    ],
)
def test_ffbb_competition_path_accepts_only_official_https_urls(
    raw_url: str | None, expected: str
) -> None:
    assert _ffbb_competition_path(raw_url) == expected


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch: pytest.MonkeyPatch):
    sc.clear_scorenco_cache()
    mf.clear_salles_cache()
    mf.clear_poule_competition_cache()
    monkeypatch.setenv("FFBB_ENABLE_SCORENCO", "1")
    monkeypatch.setenv("FFBB_ENABLE_SPORTSREGIONS", "1")
    yield
    sc.clear_scorenco_cache()


def test_scorenco_time_to_paris_converts_utc_and_preserves_midnight():
    dt_winter, hh_winter = sc.scorenco_time_to_paris(
        "2026-12-12", "2026-12-12T17:00:00+00:00"
    )
    assert dt_winter == "2026-12-12T18:00:00"
    assert hh_winter == "18:00"

    dt_summer, hh_summer = sc.scorenco_time_to_paris(
        "2026-06-15", "2026-06-15T17:00:00Z"
    )
    assert dt_summer == "2026-06-15T19:00:00"
    assert hh_summer == "19:00"

    dt_tbd, hh_tbd = sc.scorenco_time_to_paris("2026-12-19", None)
    assert dt_tbd == "2026-12-19T00:00:00"
    assert hh_tbd == ""


@pytest.mark.asyncio
async def test_fetch_scorenco_poule_rencontres_parses_events_and_caches():
    gql_payload = {
        "competitions_competition": [
            {
                "id": 1242890,
                "name": "Nationale Masculine 1 - Poule A",
                "fede_url": "https://competitions.ffbb.com/ligues/fede/competitions/nm1?phase=200000002897178&poule=200000003054368",
                "rounds": [
                    {
                        "id": 1,
                        "rank": 12,
                        "name": "12ème journée",
                        "events": [
                            {
                                "id": 99001,
                                "date": "2026-12-19",
                                "time": "2026-12-19T19:00:00+00:00",
                                "status": "to_come",
                                "place": {
                                    "id": 1094808,
                                    "name": "HALLE DES SPORTS SAINT COME",
                                    "address": "HALLE DES SPORTS SAINT COME Boulevard de l'Europe 13300 Salon-de-Provence",
                                    "postal_code": "13300",
                                    "city": {"name": "Salon-de-Provence"},
                                },
                                "playing_teams": [
                                    {
                                        "role": "home",
                                        "score": None,
                                        "team_in_season": {
                                            "short_name": "SENIOR M1",
                                            "team": {"name": "Pays Salonais Basket 13"},
                                        },
                                    },
                                    {
                                        "role": "away",
                                        "score": None,
                                        "team_in_season": {
                                            "short_name": "SENIOR M1",
                                            "team": {"name": "SCABB 2"},
                                        },
                                    },
                                ],
                            },
                            {
                                "id": 99002,
                                "date": "2026-12-26",
                                "time": None,
                                "status": "to_come",
                                "place": None,
                                "playing_teams": [
                                    {
                                        "role": "home",
                                        "score": None,
                                        "team_in_season": {"team": {"name": "SCABB 2"}},
                                    },
                                    {
                                        "role": "away",
                                        "score": None,
                                        "team_in_season": {
                                            "team": {"name": "Pays Salonais Basket 13"}
                                        },
                                    },
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
    }
    mock_post = AsyncMock(return_value=gql_payload)
    with patch.object(sc, "_post_graphql", mock_post):
        first = await sc.fetch_scorenco_poule_rencontres("200000003054368", "999")
        second = await sc.fetch_scorenco_poule_rencontres("200000003054368", "999")

    assert mock_post.await_count == 1
    assert len(first) == 2
    assert second == first
    assert first[0]["date_rencontre"] == "2026-12-19T20:00:00"
    assert first[0]["horaire"] == "20:00"
    assert first[0]["nomEquipe1"] == "Pays Salonais Basket 13"
    assert first[0]["salle"]["commune"]["codePostal"] == "13300"
    assert "Salon-de-Provence" in first[0]["location"]
    assert first[1]["date_rencontre"] == "2026-12-26T00:00:00"
    assert first[1]["horaire"] == ""


@pytest.mark.asyncio
async def test_resolve_scorenco_club_id_dept_and_poule_fallback():
    async def fake_gql(query: str, variables: dict):
        if "clubs_club" in query:
            if "ACBB" in str(variables.get("name")):
                return {
                    "clubs_club": [
                        {
                            "id": 111,
                            "name": "ACBB Basket",
                            "department": {"code": "92"},
                        },
                        {
                            "id": 222,
                            "name": "ACBB Basket",
                            "department": {"code": "75"},
                        },
                    ]
                }
            return {"clubs_club": []}
        return {
            "competitions_competition": [
                {
                    "id": 55,
                    "fede_url": "https://competitions.ffbb.com/ligues/ara/competitions/pnm?phase=1&poule=200000003055513",
                    "rounds": [
                        {
                            "events": [
                                {
                                    "playing_teams": [
                                        {
                                            "team_in_season": {
                                                "team": {
                                                    "name": "CS Pont du Château",
                                                    "club": {
                                                        "id": 130875,
                                                        "name": "CS Pont du Château",
                                                    },
                                                }
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    ],
                }
            ]
        }

    with patch.object(sc, "_post_graphql", side_effect=fake_gql):
        cid_92 = await sc.resolve_scorenco_club_id("ACBB Basket", postal_code="92100")
        cid_poule = await sc.resolve_scorenco_club_id(
            "CLUB ACRONYME INTROUVABLE",
            postal_code="63430",
            sample_poule_id="200000003055513",
            sample_team_name="CS PONT DU CHATEAU - 1",
        )

    assert cid_92 == 111
    assert cid_poule == 130875


@pytest.mark.asyncio
async def test_scorenco_circuit_breaker_opens_on_503():
    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.post = AsyncMock(return_value=MagicMock(status_code=503))

    with patch.object(sc, "_get_client", return_value=fake_client):
        assert await sc._post_graphql("query { x }", {}) is None
        assert await sc._post_graphql("query { x }", {}) is None

    assert fake_client.post.await_count == 1
    assert sc._CIRCUIT_STATE["unavailable_until"] > 0.0


@pytest.mark.asyncio
async def test_poule_from_meilisearch_merges_scorenco_hours_and_sr_salles():
    meili_poule_hit = {
        "id": "200000002897178",
        "nom": "Nationale Masculine 1",
        "poules": [
            {
                "id": "200000003062744",
                "nom": "Poule INTER 2",
                "engagements": [{"id": "e1", "nom": "BELLERIVE BASKET CLUB - 1"}],
            }
        ],
        "engagements": [],
    }
    meili_rencontre_j5 = {
        "id": "5001",
        "numeroJournee": "5",
        "idPoule": {"id": "200000003062744", "nom": "Poule INTER 2"},
        "competitionId": {"id": "200000002897178"},
        "nomEquipe1": "AL AUBIERE - 1",
        "nomEquipe2": "GERZAT BASKET - 1",
        "date_rencontre": "2026-12-06T00:00:00",
        "joue": False,
        "salle": None,
    }
    sc_rencontres = [
        {
            "id": "sc_200000003062744_10",
            "numero": "",
            "numeroJournee": "5",
            "idPoule": "200000003062744",
            "competitionId": "200000002897178",
            "resultatEquipe1": "",
            "resultatEquipe2": "",
            "joue": 0,
            "nomEquipe1": "AL Aubière 1",
            "nomEquipe2": "Gerzat Basket 1",
            "logoEquipe1": "",
            "logoEquipe2": "",
            "date_rencontre": "2026-12-06T13:30:00",
            "horaire": "13:30",
            "salle": {"libelle": "COMPLEXE SPORTIF GIDON", "adresse": "Aubière"},
            "location": "COMPLEXE SPORTIF GIDON, Aubière",
        },
        {
            "id": "sc_200000003062744_11",
            "numero": "",
            "numeroJournee": "6",
            "idPoule": "200000003062744",
            "competitionId": "200000002897178",
            "resultatEquipe1": "",
            "resultatEquipe2": "",
            "joue": 0,
            "nomEquipe1": "Bellerive Basket Club 1",
            "nomEquipe2": "Gerzat Basket 1",
            "logoEquipe1": "",
            "logoEquipe2": "",
            "date_rencontre": "2026-12-12T18:00:00",
            "horaire": "18:00",
            "salle": {"libelle": "COSEC SALLE FRANCOIS BOULEZ", "adresse": "Bellerive"},
            "location": "COSEC SALLE FRANCOIS BOULEZ, Bellerive",
        },
    ]
    sr_html = """
    <table>
      <tr><td colspan="6">19/12/2026</td></tr>
      <tr>
        <td><a href="/ffbb/salle/salle-6543">Salle</a></td>
        <td>7</td>
        <td>GERZAT BASKET - 1</td>
        <td>-</td>
        <td>-</td>
        <td>AL AUBIERE - 1</td>
      </tr>
    </table>
    """
    sr_parsed = mf._parse_sportsregions_html("200000003062744", sr_html)
    assert sr_parsed[0]["_salle_id"] == "6543"

    mf.register_poule_competition("200000003062744", "200000002897178", "Poule INTER 2")
    salles_index = {
        "6543": {
            "id": "6543",
            "libelle": "GYMNASE GEORGES FUSTIER",
            "adresse": "Place Marcel Collange",
            "commune": {"codePostal": "63360", "libelle": "Gerzat"},
        }
    }

    async def fake_meili(index: str, body: dict):
        if index == mf.MEILISEARCH_INDEX_COMPETITIONS:
            return [meili_poule_hit]
        if index == mf.MEILISEARCH_INDEX_RENCONTRES:
            return [meili_rencontre_j5]
        return []

    with (
        patch.object(mf, "meili_search_async", side_effect=fake_meili),
        patch.object(
            mf, "fetch_scorenco_poule_rencontres", AsyncMock(return_value=sc_rencontres)
        ),
        patch.object(
            mf,
            "fetch_sportsregions_poule_rencontres",
            AsyncMock(return_value=sr_parsed),
        ),
        patch.object(mf, "_get_salles_index", AsyncMock(return_value=salles_index)),
        patch.object(mf, "load_archived_rencontres", return_value=[]),
        patch.object(mf, "archive_rencontres", return_value=0),
    ):
        poule = await mf.poule_from_meilisearch("200000003062744")

    assert poule is not None
    by_j = {str(r["numeroJournee"]): r for r in poule["rencontres"]}
    assert by_j["5"]["date_rencontre"] == "2026-12-06T13:30:00"
    assert by_j["5"]["horaire"] == "13:30"
    assert by_j["5"]["location"] == "COMPLEXE SPORTIF GIDON, Aubière"
    assert by_j["6"]["date_rencontre"] == "2026-12-12T18:00:00"
    assert by_j["6"]["horaire"] == "18:00"
    assert by_j["6"]["nomEquipe1"] == "BELLERIVE BASKET CLUB - 1"
    assert by_j["6"]["nomEquipe2"] == "GERZAT BASKET - 1"
    assert by_j["7"]["salle"]["libelle"] == "GYMNASE GEORGES FUSTIER"
    assert "_salle_id" not in by_j["7"]


@pytest.mark.asyncio
async def test_get_club_matches_enriches_beyond_meilisearch_window(monkeypatch):
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    mock_client = FFBBDataClient.__new__(FFBBDataClient)
    org_hit = {
        "id": "9326",
        "code": "ARA0063074",
        "nom": "STADE CLERMONTOIS BASKET AUVERGNE",
        "commune": {"codePostal": "63000"},
    }
    meili_hits = [
        {
            "id": "200000014580001",
            "date_rencontre": "2026-12-05T16:00:00",
            "nomEquipe1": "ROYAT ORCINES - 1",
            "nomEquipe2": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
            "idOrganismeEquipe1": {"code": "ARA0063099", "logo": {"id": "logo-royat"}},
            "idOrganismeEquipe2": {"code": "ARA0063074"},
            "idPoule": {"id": "200000003062694", "nom": "Poule HAUTE 1"},
            "competitionId": {"nom": "Départementale masculine U13"},
            "numeroJournee": "5",
            "joue": False,
            "salle": {
                "libelle": "SALLE OMNISPORTS",
                "adresse": "Route de Limoges",
                "cartographie": {"codePostal": "63870", "ville": "Orcines"},
            },
        }
    ]
    sc_events = [
        {
            "id": 15936057,
            "date": "2026-12-12",
            "time": "2026-12-12T14:30:00+00:00",
            "status": "to_come",
            "level_name": "Départementale Masculine U13",
            "round": {"rank": 6, "name": "6ème journée"},
            "competition": {
                "id": 1287734,
                "name": "DMU13",
                "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/dmu13?phase=1&poule=200000003062694",
                "pool": "Poule HAUTE 1",
            },
            "place": {
                "id": 1238097,
                "name": "PETITE SALLE MAISON DES SPORTS Place des Bughes 63000 Clermont-Ferrand",
                "address": "PETITE SALLE MAISON DES SPORTS Place des Bughes 63000 Clermont-Ferrand",
                "postal_code": "63000",
                "city": {"name": "Clermont-Ferrand"},
            },
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 1,
                    "name_in_club": "U13 M2",
                    "name_in_competition": "Stade Clermontois Basket Auvergn",
                    "score": None,
                },
                {
                    "role": "away",
                    "is_team_of_club": 0,
                    "name_in_club": "U13 M2",
                    "name_in_competition": "US Chauriat Vertaizon 2",
                    "logo": "https://media.scorenco.com/chauriat.png",
                    "score": None,
                },
            ],
        },
        {
            "id": 15936099,
            "date": "2026-12-19",
            "time": None,
            "status": "to_come",
            "level_name": "Départementale Masculine U13",
            "round": {"rank": 7, "name": "7ème journée"},
            "competition": {
                "id": 1287734,
                "name": "DMU13",
                "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/dmu13?phase=1&poule=200000003062694",
                "pool": "Poule HAUTE 1",
            },
            "place": None,
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 0,
                    "name_in_club": "U13 M1",
                    "name_in_competition": "ROYAT ORCINES - 1",
                    "score": None,
                },
                {
                    "role": "away",
                    "is_team_of_club": 1,
                    "name_in_club": "U13 M2",
                    "name_in_competition": "Stade Clermontois Basket Auvergn",
                    "score": None,
                },
            ],
        },
    ]

    transport = ASGITransport(app=app)
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.api.organisme_from_meilisearch",
            AsyncMock(return_value=org_hit),
        ),
        patch(
            "ffbb_data_client.api.club_rencontres_from_meilisearch",
            AsyncMock(return_value=meili_hits),
        ),
        patch(
            "ffbb_data_client.api.fetch_scorenco_club_events",
            AsyncMock(return_value=sc_events),
        ),
        patch(
            "ffbb_data_client.api.fetch_sportsregions_poule_rencontres",
            AsyncMock(return_value=[]),
        ),
        patch(
            "ffbb_data_client.api.load_archived_rencontres",
            return_value=[],
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/9326/matches?team=U13%20M2")

    assert r.status_code == 200
    assert r.headers.get("X-FFBB-Data-Source") == "meilisearch+scorenco"
    body = r.json()
    assert body["total"] == 3
    m5, m6, m7 = body["matches"]
    assert m5["dateISO"] == "2026-12-05"
    assert m5["time"] == "16:00"
    assert m6["dateISO"] == "2026-12-12"
    assert m6["time"] == "15:30"
    assert "PETITE SALLE MAISON DES SPORTS" in m6["location"]
    assert (
        m6["competitionUrl"]
        == "/ligues/0063/competitions/dmu13?phase=1&poule=200000003062694"
    )
    assert m7["dateISO"] == "2026-12-19"
    assert m7["time"] == "00:00"
    assert m7["opponentLogo"] == "/api/v1/assets/logo-royat"


@pytest.mark.asyncio
async def test_scorenco_post_graphql_and_club_events_end_to_end(monkeypatch):
    monkeypatch.setenv("FFBB_ENABLE_SCORENCO", "0")
    assert await sc.fetch_scorenco_poule_rencontres("200000003062694") == []
    assert await sc.fetch_scorenco_club_events("SCBA") == []
    assert await sc.resolve_scorenco_club_id("SCBA") is None

    monkeypatch.setenv("FFBB_ENABLE_SCORENCO", "1")
    mock_resp_ok = MagicMock(status_code=200)
    mock_resp_ok.json.return_value = {
        "data": {
            "clubs_club": [
                {
                    "id": 126335,
                    "name": "Stade Clermontois Basket Auvergne",
                    "department": {"code": "63"},
                }
            ]
        }
    }
    mock_resp_events = MagicMock(status_code=200)
    mock_resp_events.json.return_value = {
        "data": {
            "competitions_event_detail_by_club_id_between_dates": [
                {
                    "id": 888,
                    "date": "2026-12-12",
                    "time": "2026-12-12T17:00:00+00:00",
                    "status": "finish",
                }
            ]
        }
    }
    fake_client = MagicMock()
    fake_client.is_closed = False
    fake_client.post = AsyncMock(side_effect=[mock_resp_ok, mock_resp_events])

    with patch.object(sc, "_get_client", return_value=fake_client):
        events = await sc.fetch_scorenco_club_events(
            "STADE CLERMONTOIS BASKET AUVERGNE - CTC",
            postal_code="63000",
        )
        events_cached = await sc.fetch_scorenco_club_events(
            "STADE CLERMONTOIS BASKET AUVERGNE - CTC",
            postal_code="63000",
        )
    assert len(events) == 1
    assert events_cached == events
    assert fake_client.post.await_count == 2

    # GraphQL errors + exception paths
    sc.clear_scorenco_cache()
    err_resp = MagicMock(status_code=200)
    err_resp.json.return_value = {"errors": [{"message": "boom"}]}
    fake_client.post = AsyncMock(return_value=err_resp)
    with patch.object(sc, "_get_client", return_value=fake_client):
        assert await sc._post_graphql("query { x }", {}) is None

    fake_client.post = AsyncMock(side_effect=RuntimeError("network down"))
    with patch.object(sc, "_get_client", return_value=fake_client):
        assert await sc._post_graphql("query { x }", {}) is None
        assert sc._CIRCUIT_STATE["unavailable_until"] > 0.0


def test_scorenco_place_edge_cases_and_club_match_upgrade():
    from ffbb_data_client.api import _merge_scorenco_club_events

    salle, loc = sc.scorenco_place_to_salle(
        {
            "id": "12",
            "name": "GYMNASE CENTRE",
            "address": "10 Rue Haute",
            "postal_code": "63000",
            "city": {"name": "Clermont"},
        }
    )
    assert salle is not None
    assert loc == "10 Rue Haute, 63000 Clermont"

    salle_cp_only, loc_cp_only = sc.scorenco_place_to_salle(
        {"id": "13", "postal_code": "63000", "city": {"name": "Clermont"}}
    )
    assert salle_cp_only is None
    assert loc_cp_only == "63000 Clermont"

    cards = [
        {
            "ffbbMatchId": "10",
            "team": "SCBA - 2",
            "opponent": "ROYAT ORCINES - 1",
            "date": "Samedi 5 décembre 2026",
            "dateISO": "2026-12-05",
            "time": "00:00",
            "location": "",
            "isHome": False,
            "pouleId": "200000003062694",
            "isPlayed": False,
            "scoreLocal": None,
            "scoreOpponent": None,
            "scoreEquipe1": None,
            "scoreEquipe2": None,
        }
    ]
    sc_ev = [
        {
            "id": 500,
            "date": "2026-12-05",
            "time": "2026-12-05T15:00:00+00:00",
            "status": "finish",
            "competition": {
                "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/dmu13?poule=200000003062694"
            },
            "place": {"id": 9, "name": "SALLE OMNISPORTS 63870 Orcines"},
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 0,
                    "name_in_competition": "ROYAT ORCINES 1",
                    "score": 40,
                },
                {
                    "role": "away",
                    "is_team_of_club": 1,
                    "name_in_club": "U13 M2",
                    "name_in_competition": "STADE CLERMONTOIS BASKET AUVERGNE 2",
                    "score": 55,
                },
            ],
        }
    ]
    assert _merge_scorenco_club_events(cards, sc_ev, "SCBA", None) is True
    assert cards[0]["time"] == "16:00"
    assert cards[0]["location"] == "SALLE OMNISPORTS 63870 Orcines"
    assert cards[0]["isPlayed"] is True
    assert cards[0]["scoreLocal"] == 55
    assert cards[0]["scoreOpponent"] == 40


@pytest.mark.asyncio
async def test_cold_poule_without_meilisearch_uses_scorenco():
    sc_only = [
        {
            "id": "sc_99_1",
            "numero": "",
            "numeroJournee": "1",
            "idPoule": "999999999",
            "competitionId": "",
            "resultatEquipe1": "",
            "resultatEquipe2": "",
            "joue": 0,
            "nomEquipe1": "CLUB A",
            "nomEquipe2": "CLUB B",
            "logoEquipe1": "",
            "logoEquipe2": "",
            "date_rencontre": "2026-12-19T18:00:00",
            "horaire": "18:00",
            "salle": {"libelle": "SALLE A"},
            "location": "SALLE A",
        }
    ]
    with (
        patch.object(mf, "meili_search_async", AsyncMock(return_value=[])),
        patch.object(
            mf, "_ensure_poule_competition_cached", AsyncMock(return_value=None)
        ),
        patch.object(
            mf, "fetch_scorenco_poule_rencontres", AsyncMock(return_value=sc_only)
        ),
        patch.object(
            mf, "fetch_sportsregions_poule_rencontres", AsyncMock(return_value=[])
        ),
        patch.object(mf, "load_archived_rencontres", return_value=[]),
        patch.object(mf, "archive_rencontres", return_value=1),
    ):
        poule = await mf.poule_from_meilisearch("999999999")
    assert poule is not None
    assert len(poule["rencontres"]) == 1
    assert poule["rencontres"][0]["horaire"] == "18:00"


@pytest.mark.asyncio
async def test_scorenco_edge_branches_and_singleflight():
    import asyncio

    assert sc.teams_match("", "CLUB A") is False
    assert sc.teams_match("CTC NORD MOZAC", "CTC NORD MOZA") is True
    assert sc.teams_match("ALPHA", "BETA") is False
    assert sc.extract_poule_id_from_fede_url(None) == ""
    assert sc.scorenco_place_to_salle(None) == (None, "")
    assert sc.scorenco_time_to_paris("", "2026-12-12T15:00:00") == (
        "2026-12-12T15:00:00",
        "15:00",
    )
    assert sc.scorenco_time_to_paris("", "invalid-ts") == ("1970-01-01T00:00:00", "")

    assert sc._pick_club_candidate([], "ANY", "63") is None
    assert (
        sc._pick_club_candidate(
            [
                {"id": 10, "name": "Other Club", "department": {"code": "63"}},
                {"id": 11, "name": "Gerzat Basket", "department": {"code": "63"}},
            ],
            "Gerzat",
            "63",
        )
        == 11
    )
    assert (
        sc._pick_club_candidate(
            [
                {"id": 12, "name": "Unrelated 1", "department": {"code": "63"}},
                {"id": 13, "name": "Unrelated 2", "department": {"code": "63"}},
            ],
            "Gerzat",
            "63",
        )
        == 12
    )
    assert (
        sc._pick_club_candidate(
            [
                {
                    "id": 14,
                    "name": "Gerzat Basket Association",
                    "department": {"code": "03"},
                }
            ],
            "Gerzat Basket",
            "",
        )
        == 14
    )
    assert (
        sc._pick_club_candidate(
            [{"id": 15, "name": "Gerzat Basket", "department": {"code": "03"}}],
            "Gerzat Basket",
            "63",
        )
        == 15
    )

    sc._CLIENT = None
    client = sc._get_client()
    assert client is sc._get_client()
    await client.aclose()

    # Half-open circuit probe & recovery
    sc._CIRCUIT_STATE["unavailable_until"] = 1.0  # past timestamp -> half-open
    sc._CIRCUIT_STATE["half_open_probe"] = True
    assert await sc._post_graphql("query { x }", {}) is None
    sc._CIRCUIT_STATE["half_open_probe"] = False

    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"data": {"ok": True}}
    fake_client = MagicMock(is_closed=False, post=AsyncMock(return_value=ok_resp))
    with patch.object(sc, "_get_client", return_value=fake_client):
        res = await sc._post_graphql("query { x }", {})
    assert res == {"ok": True}
    assert sc._CIRCUIT_STATE["unavailable_until"] == 0.0

    # Concurrent singleflight poule & club_events + stale fallback
    sc.clear_scorenco_cache()
    assert await sc.resolve_scorenco_club_id("") is None
    assert await sc.fetch_scorenco_poule_rencontres("") == []

    async def slow_gql(query: str, variables: dict):
        await asyncio.sleep(0.01)
        if "competitions_competition" in query:
            return {
                "competitions_competition": [
                    {
                        "id": 77,
                        "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/x?poule=12345",
                        "rounds": [
                            {
                                "rank": 1,
                                "events": [
                                    {
                                        "id": 1,
                                        "date": "2026-12-12",
                                        "time": "2026-12-12T14:00:00Z",
                                        "status": "finish",
                                        "place": None,
                                        "playing_teams": [
                                            {
                                                "role": "home",
                                                "score": 60,
                                                "team_in_season": {
                                                    "team": {"name": "E1"}
                                                },
                                            },
                                            {
                                                "role": "away",
                                                "score": 55,
                                                "team_in_season": {
                                                    "team": {"name": "E2"}
                                                },
                                            },
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        return {"competitions_event_detail_by_club_id_between_dates": [{"id": 9}]}

    with (
        patch.object(sc, "_post_graphql", side_effect=slow_gql) as m_gql,
        patch.object(sc, "resolve_scorenco_club_id", AsyncMock(return_value=126335)),
    ):
        p1, p2 = await asyncio.gather(
            sc.fetch_scorenco_poule_rencontres("12345"),
            sc.fetch_scorenco_poule_rencontres("12345"),
        )
        c1, c2 = await asyncio.gather(
            sc.fetch_scorenco_club_events(
                "SCBA", date_start="2026-12-01", date_end="2026-12-31"
            ),
            sc.fetch_scorenco_club_events(
                "SCBA", date_start="2026-12-01", date_end="2026-12-31"
            ),
        )
    assert len(p1) == 1 and p1 == p2
    assert len(c1) == 1 and c1 == c2
    assert m_gql.await_count == 2


def test_teams_match_loose_reconciles_ffbb_engagement_labels():
    # La FFBB nomme par engagement, Score'n'co par nom court : même rencontre.
    assert sc.teams_match_loose(
        "IE - CTC NORD PUY DE DOME - MOZAC VOLVIC BASKET", "Mozac Volvic Basket U18"
    )
    assert sc.teams_match_loose("JEANNE D'ARC DE VICHY - 2", "JAV Vichy 3")
    assert sc.teams_match_loose("AL AUBIERE", "AL Aubière Basket U18")
    # Deux équipes distinctes du même club ne doivent jamais fusionner.
    assert not sc.teams_match_loose("CLUB X - 2", "CLUB X - 3")
    # Aucun token discriminant commun.
    assert not sc.teams_match_loose("GERZAT BASKET", "MOZAC VOLVIC BASKET U18")


def test_scorenco_season_bounds_cover_full_season():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    paris = ZoneInfo("Europe/Paris")
    hiver = datetime(2026, 12, 3, tzinfo=paris)
    assert sc.scorenco_season_bounds(hiver).date().isoformat() == "2026-09-01"
    assert sc.scorenco_season_end(hiver).date().isoformat() == "2027-06-30"

    printemps = datetime(2026, 3, 15, tzinfo=paris)
    assert sc.scorenco_season_bounds(printemps).date().isoformat() == "2025-09-01"
    assert sc.scorenco_season_end(printemps).date().isoformat() == "2026-06-30"


def test_club_search_patterns_fall_back_to_longest_token():
    patterns = sc._club_search_patterns("ORCHESIEN B C")
    assert "ORCHESIEN B C" in patterns
    assert "ORCHESIEN" in patterns
    assert sc._club_search_patterns("JAV VICHY") == ["JAV VICHY", "VICHY"]


def test_merge_poule_rencontres_dedupes_scorenco_and_ffbb_labels():
    rencontres = [
        {
            "id": "200000014897437",
            "numeroJournee": "6",
            "nomEquipe1": "AL AUBIERE",
            "nomEquipe2": "IE - CTC NORD PUY DE DOME - MOZAC VOLVIC BASKET",
            "date_rencontre": "2026-12-13T00:00:00",
            "horaire": "",
            "salle": None,
            "location": "COMPLEXE SPORTIF GIDON, 12 RUE DU MONT MOUCHET, 63170 Aubière",
            "joue": 0,
        }
    ]
    scorenco = [
        {
            "id": "sc_200000003062744_15936689",
            "numeroJournee": "6",
            "nomEquipe1": "AL Aubière Basket U18",
            "nomEquipe2": "Mozac Volvic Basket U18",
            "date_rencontre": "2026-12-13T11:30:00",
            "horaire": "11:30",
            "salle": {"libelle": "COMPLEXE SPORTIF GIDON"},
            "location": "COMPLEXE SPORTIF GIDON Avenue du Mont-Mouchet 63170 Aubière",
            "joue": 0,
        }
    ]

    mf._merge_poule_rencontres(rencontres, scorenco)

    assert len(rencontres) == 1
    merged = rencontres[0]
    assert merged["id"] == "200000014897437"  # l'identifiant officiel FFBB est conservé
    assert merged["date_rencontre"] == "2026-12-13T11:30:00"
    assert merged["horaire"] == "11:30"
    assert merged["salle"] == {"libelle": "COMPLEXE SPORTIF GIDON"}


def test_merge_scorenco_club_events_fills_hour_on_engagement_label():
    from ffbb_data_client.api import _merge_scorenco_club_events

    matches = [
        {
            "ffbbMatchId": "200000014898404",
            "team": "JEANNE D'ARC DE VICHY - 2",
            "opponent": "ROYAT ORCINES CLUB BASKET BALL",
            "dateISO": "2026-12-12",
            "time": "00:00",
            "location": "",
            "isHome": True,
            "pouleId": "200000003062694",
            "poule": "Poule HAUTE 1",
            "competition": "Départementale masculine U13",
        }
    ]
    event = {
        "id": 15936057,
        "date": "2026-12-12",
        "time": "2026-12-12T15:00:00+00:00",
        "status": "to_come",
        "round": {"rank": 6, "name": "6ème journée"},
        "competition": {
            "id": 1287734,
            "name": "DMU13",
            "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/dmu13?phase=1&poule=200000003062694",
            "pool": "Poule HAUTE 1",
        },
        "place": {
            "name": "GYMNASE PIERRE COULON B",
            "address": "Pont de l'Europe",
            "postal_code": "03700",
            "city": {"name": "Bellerive-sur-Allier"},
        },
        "teams": [
            {
                "role": "home",
                "is_team_of_club": 1,
                "name_in_club": "U13 M2",
                "name_in_competition": "JAV Vichy 3",
                "score": None,
            },
            {
                "role": "away",
                "is_team_of_club": 0,
                "name_in_club": "",
                "name_in_competition": "Royat Orcines Club Basket Ball U13",
                "score": None,
            },
        ],
    }

    changed = _merge_scorenco_club_events(
        matches, [event], "JEANNE D'ARC DE VICHY", None
    )

    assert changed is True
    assert len(matches) == 1
    assert matches[0]["time"] == "16:00"
    assert "Bellerive" in matches[0]["location"]


def test_poule_scorenco_only_rows_take_official_team_names():
    official = [
        {
            "id": "200000014898404",
            "numeroJournee": "4",
            "nomEquipe1": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
            "nomEquipe2": "JEANNE D'ARC DE VICHY - 2",
            "date_rencontre": "2026-11-28T15:30:00",
            "joue": 1,
            "resultatEquipe1": "63",
            "resultatEquipe2": "44",
        }
    ]
    sc_rows = [
        {
            "id": "sc_200000003062694_1",
            "numeroJournee": "1",
            "nomEquipe1": "JAV Vichy 3",
            "nomEquipe2": "Stade Clermontois Basket Auvergne 2",
            "date_rencontre": "2026-11-07T14:00:00",
            "joue": 1,
            "resultatEquipe1": "45",
            "resultatEquipe2": "56",
        },
        {
            "id": "sc_200000003062694_4",
            "numeroJournee": "4",
            "nomEquipe1": "Stade Clermontois Basket Auvergne 2",
            "nomEquipe2": "JAV Vichy 3",
            "date_rencontre": "2026-11-28T15:30:00",
            "joue": 1,
            "resultatEquipe1": "63",
            "resultatEquipe2": "44",
        },
    ]
    sc_rows.append(
        {
            "id": "sc_200000003062694_9",
            "numeroJournee": "2",
            "nomEquipe1": "Equipe Inconnue",
            "nomEquipe2": "JAV Vichy 3",
            "date_rencontre": "2026-11-14T14:00:00",
            "joue": 0,
        }
    )
    aliases: dict[str, str] = {}
    mf._merge_poule_rencontres(official, sc_rows, aliases)
    mf._apply_team_aliases(official, aliases)

    # La ligne dont une équipe n'a pas de nom FFBB est écartée, jamais archivée
    assert len(official) == 2
    assert [m["id"] for m in mf._official_only(official)] == ["200000014898404"]
    teams = {m[k] for m in official for k in ("nomEquipe1", "nomEquipe2")}
    assert teams == {
        "STADE CLERMONTOIS BASKET AUVERGNE - 2",
        "JEANNE D'ARC DE VICHY - 2",
    }


def test_club_scorenco_only_card_takes_official_opponent_name():
    from ffbb_data_client.api import _merge_scorenco_club_events

    pid = "200000003062694"
    cards = [
        {
            "ffbbMatchId": "200000014898404",
            "team": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
            "opponent": "JEANNE D'ARC DE VICHY - 2",
            "dateISO": "2026-11-28",
            "time": "15:30",
            "location": "PETITE SALLE",
            "isHome": True,
            "pouleId": pid,
            "isPlayed": True,
        }
    ]

    def ev(eid: int, day: str, opp_role: str) -> dict:
        ours = {
            "role": "away" if opp_role == "home" else "home",
            "is_team_of_club": 1,
            "name_in_competition": "Stade Clermontois Basket Auvergne 2",
        }
        opp = {
            "role": opp_role,
            "is_team_of_club": 0,
            "name_in_competition": "JAV Vichy 3",
        }
        return {
            "id": eid,
            "date": day,
            "time": f"{day}T13:00:00+00:00",
            "status": "scheduled",
            "competition": {"fede_url": f"https://competitions.ffbb.com/x?poule={pid}"},
            "teams": [ours, opp],
        }

    sc_ev = [ev(1, "2027-01-16", "home"), ev(4, "2026-11-28", "away")]
    assert _merge_scorenco_club_events(cards, sc_ev, "SCBA", None) is True
    assert len(cards) == 2
    assert cards[1]["opponent"] == "JEANNE D'ARC DE VICHY - 2"


def test_club_sportsregions_official_names_enriched_by_scorenco():
    from ffbb_data_client.api import (
        _merge_official_poule_rencontres_to_club,
        _merge_scorenco_club_events,
    )

    pid = "200000003062694"
    cards = [
        {
            "ffbbMatchId": "200000014898404",
            "team": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
            "opponent": "JEANNE D'ARC DE VICHY - 2",
            "dateISO": "2026-11-28",
            "time": "15:30",
            "location": "PETITE SALLE",
            "isHome": True,
            "pouleId": pid,
            "competition": "Départementale masculine U13",
            "poule": "Poule HAUTE 1",
            "isPlayed": True,
        }
    ]
    sr_rows = {
        pid: [
            {
                "id": f"sr_{pid}_j6",
                "numeroJournee": "6",
                "nomEquipe1": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
                "nomEquipe2": "US CHAURIAT VERTAIZON - 2",
                "date_rencontre": "2026-12-12T00:00:00",
                "joue": 0,
            }
        ]
    }
    assert (
        _merge_official_poule_rencontres_to_club(
            cards,
            sr_rows,
            "STADE CLERMONTOIS BASKET AUVERGNE",
            "/api/v1/assets/scba",
            "2026-11-19",
            "2027-06-30",
        )
        is True
    )
    assert len(cards) == 2
    assert cards[1]["ffbbMatchId"] == f"sr_{pid}_j6"
    assert cards[1]["opponent"] == "US CHAURIAT VERTAIZON - 2"
    assert cards[1]["time"] == "00:00"

    sc_ev = [
        {
            "id": 15936057,
            "date": "2026-12-12",
            "time": "2026-12-12T14:30:00+00:00",
            "status": "to_come",
            "competition": {"fede_url": f"https://competitions.ffbb.com/x?poule={pid}"},
            "place": {"name": "PETITE SALLE MAISON DES SPORTS"},
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 1,
                    "name_in_competition": "Stade Clermontois Basket Auvergne 2",
                },
                {
                    "role": "away",
                    "is_team_of_club": 0,
                    "name_in_competition": "US Chauriat Vertaizon 2",
                },
            ],
        }
    ]
    assert (
        _merge_scorenco_club_events(
            cards, sc_ev, "STADE CLERMONTOIS BASKET AUVERGNE", "/api/v1/assets/scba"
        )
        is True
    )
    assert len(cards) == 2
    assert cards[1]["ffbbMatchId"] == f"sr_{pid}_j6"
    assert cards[1]["opponent"] == "US CHAURIAT VERTAIZON - 2"
    assert cards[1]["time"] == "15:30"
    assert "PETITE SALLE" in cards[1]["location"]


def test_club_merge_dedupes_aberrant_scorenco_opponent_on_same_slot():
    from ffbb_data_client.api import _merge_scorenco_club_events

    pid = "200000003062668"
    cards = [
        {
            "ffbbMatchId": "200000014897646",
            "team": "STADE CLERMONTOIS BASKET AUVERGNE - 2",
            "opponent": "US ISSOIRE - 1",
            "dateISO": "2026-12-05",
            "time": "13:30",
            "location": "PETITE SALLE",
            "isHome": True,
            "pouleId": pid,
            "isPlayed": False,
        }
    ]
    sc_ev = [
        {
            "id": 15936204,
            "date": "2026-12-05",
            "time": "2026-12-05T12:30:00+00:00",
            "status": "to_come",
            "competition": {"fede_url": f"https://competitions.ffbb.com/x?poule={pid}"},
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 1,
                    "name_in_competition": "Stade Clermontois Basket Auvergne 2",
                },
                {
                    "role": "away",
                    "is_team_of_club": 0,
                    "name_in_competition": "U11 M1",
                },
            ],
        }
    ]
    _merge_scorenco_club_events(cards, sc_ev, "STADE CLERMONTOIS BASKET AUVERGNE", None)
    assert len(cards) == 1
    assert cards[0]["ffbbMatchId"] == "200000014897646"
    assert cards[0]["opponent"] == "US ISSOIRE - 1"


def test_club_merge_does_not_confuse_similar_city_clubs():
    from ffbb_data_client.api import _merge_scorenco_club_events

    pid = "200000003063890"
    cards = [
        {
            "ffbbMatchId": "200000014942700",
            "team": "STADE CLERMONTOIS BASKET AUVERGNE",
            "opponent": "IE - CTC CLERMONT SUD GERGOVIE BASKET - BB COURNON D'AUVERGNE",
            "dateISO": "2026-11-29",
            "time": "15:30",
            "location": "GYMNASE",
            "isHome": True,
            "pouleId": pid,
            "isPlayed": True,
        }
    ]
    sc_ev = [
        {
            "id": 15928885,
            "date": "2026-12-13",
            "time": "2026-12-13T14:30:00+00:00",
            "status": "to_come",
            "competition": {"fede_url": f"https://competitions.ffbb.com/x?poule={pid}"},
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 1,
                    "name_in_competition": "STADE CLERMONTOIS BASKET AUVERGNE",
                },
                {
                    "role": "away",
                    "is_team_of_club": 0,
                    "name_in_competition": "CLERMONT BASKET",
                },
            ],
        }
    ]
    _merge_scorenco_club_events(cards, sc_ev, "STADE CLERMONTOIS BASKET AUVERGNE", None)
    assert len(cards) == 2
    assert cards[1]["opponent"] == "CLERMONT BASKET"


def test_official_poule_merge_excludes_other_city_clubs():
    from ffbb_data_client.api import _merge_official_poule_rencontres_to_club

    pid = "200000003063634"
    cards = [
        {
            "ffbbMatchId": "200000014942397",
            "team": "STADE CLERMONTOIS BASKET AUVERGNE",
            "opponent": "IE - NEULISE AL",
            "dateISO": "2026-12-05",
            "time": "17:00",
            "location": "LE NEULIZIUM",
            "isHome": False,
            "pouleId": pid,
            "competition": "RMU13 D2",
            "poule": "Poule A",
            "isPlayed": False,
        }
    ]
    sr_rows = {
        pid: [
            {
                "id": "200000014942398",
                "numeroJournee": "7",
                "nomEquipe1": "BASKET CLUB ARBRESLOIS - 1",
                "nomEquipe2": "IE - CTC CLERMONT SUD GERGOVIE BASKET - BB COURNON D'AUVERGNE",
                "date_rencontre": "2026-12-05T18:30:00",
                "joue": 0,
            }
        ]
    }
    changed = _merge_official_poule_rencontres_to_club(
        cards,
        sr_rows,
        "STADE CLERMONTOIS BASKET AUVERGNE",
        None,
        "2026-11-19",
        "2027-06-30",
        organisme_id=9326,
    )
    assert changed is False
    assert len(cards) == 1


def test_official_poule_merge_uses_organisme_id_over_team_name():
    from ffbb_data_client.api import _merge_official_poule_rencontres_to_club

    pid = "200000003063634"
    cards: list[dict] = []
    rows = {
        pid: [
            {
                "id": "200000014942398",
                "numeroJournee": "7",
                # Même si le nom contenait le nom du club, l'ID organisme tranche
                "nomEquipe1": "STADE CLERMONTOIS BASKET AUVERGNE",
                "nomEquipe2": "BASKET CLUB ARBRESLOIS - 1",
                "idOrganismeEquipe1": "9999",
                "idOrganismeEquipe2": "8888",
                "date_rencontre": "2026-12-05T18:30:00",
                "joue": 0,
            },
            {
                "id": "200000014942399",
                "numeroJournee": "7",
                # Même sous un nom d'entente différent, l'ID 9326 identifie le club
                "nomEquipe1": "IE - ENTENTE AUTRE NOM",
                "nomEquipe2": "IE - NEULISE AL",
                "idOrganismeEquipe1": "9326",
                "idOrganismeEquipe2": "7777",
                "date_rencontre": "2026-12-05T17:00:00",
                "joue": 0,
            },
        ]
    }
    changed = _merge_official_poule_rencontres_to_club(
        cards,
        rows,
        "STADE CLERMONTOIS BASKET AUVERGNE",
        None,
        "2026-11-19",
        "2027-06-30",
        organisme_id=9326,
    )
    assert changed is True
    assert [c["ffbbMatchId"] for c in cards] == ["200000014942399"]
    assert cards[0]["isHome"] is True


@pytest.mark.asyncio
async def test_get_club_matches_directus_waf_blocked_uses_full_fallback(monkeypatch):
    """FFBB_ENABLE_DIRECTUS=1 + circuit WAF ouvert doit basculer sur le pipeline complet."""
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    mock_client = FFBBDataClient.__new__(FFBBDataClient)
    mock_client.get_organisme_async = AsyncMock(
        side_effect=AssertionError(
            "Directus ne doit pas être interrogé quand WAF est ouvert"
        )
    )
    org_hit = {
        "id": "9422",
        "code": "BFC0071024",
        "nom": "SPORTS REUNIS CLAYETTOIS",
        "commune": {"codePostal": "71800"},
        "engagements": [],
    }
    sc_events = [
        {
            "id": 99001,
            "date": "2027-01-10",
            "time": "14:00:00",
            "status": "to_come",
            "level_name": "Départementale masculine U18 - Division 3",
            "round": {"rank": 1, "name": "1ère journée"},
            "competition": {
                "id": 1287734,
                "name": "DMU18 D3",
                "fede_url": "https://competitions.ffbb.com/ligues/0071/competitions/dmu18?phase=3&poule=200000003069324",
                "pool": "Poule E",
            },
            "place": {"name": "GYMNASE", "city": "LA CLAYETTE", "postalCode": "71800"},
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 1,
                    "name_in_club": "U18 M1",
                    "name_in_competition": "SPORTS REUNIS CLAYETTOIS - 1",
                    "score": None,
                },
                {
                    "role": "away",
                    "is_team_of_club": 0,
                    "name_in_club": "U18 M1",
                    "name_in_competition": "AS THIZY BOURG - 1",
                    "score": None,
                },
            ],
        }
    ]

    transport = ASGITransport(app=app)
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.server.routers.clubs.waf_blocked_hosts",
            return_value={"api.ffbb.com": 25},
        ),
        patch(
            "ffbb_data_client.api.organisme_from_meilisearch",
            AsyncMock(return_value=org_hit),
        ),
        patch(
            "ffbb_data_client.api.club_rencontres_from_meilisearch",
            AsyncMock(return_value=[]),
        ),
        patch(
            "ffbb_data_client.api.fetch_scorenco_club_events",
            AsyncMock(return_value=sc_events),
        ),
        patch(
            "ffbb_data_client.api.fetch_sportsregions_poule_rencontres",
            AsyncMock(return_value=[]),
        ),
        patch(
            "ffbb_data_client.api.load_archived_rencontres",
            return_value=[],
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/9422/matches")

    assert r.status_code == 200
    assert r.headers.get("X-FFBB-Data-Source") == "meilisearch+scorenco"
    body = r.json()
    assert body["total"] == 1
    assert body["matches"][0]["opponent"] == "AS THIZY BOURG - 1"


@pytest.mark.asyncio
async def test_get_club_matches_directus_empty_falls_back_to_full_pipeline(monkeypatch):
    """FFBB_ENABLE_DIRECTUS=1 + 0 match Directus (ex: 1er 403 WAF) -> pipeline complet."""
    from types import SimpleNamespace

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    mock_client = FFBBDataClient.__new__(FFBBDataClient)
    mock_client.get_organisme_async = AsyncMock(
        return_value=SimpleNamespace(
            nom="SPORTS REUNIS CLAYETTOIS",
            code="BFC0071024",
            logo=None,
            engagements=[],
        )
    )
    org_hit = {
        "id": "9422",
        "code": "BFC0071024",
        "nom": "SPORTS REUNIS CLAYETTOIS",
        "commune": {"codePostal": "71800"},
        "engagements": [],
    }
    sc_events = [
        {
            "id": 99002,
            "date": "2027-01-17",
            "time": "14:00:00",
            "status": "to_come",
            "level_name": "Départementale masculine U18 - Division 3",
            "round": {"rank": 2, "name": "2ème journée"},
            "competition": {
                "id": 1287734,
                "name": "DMU18 D3",
                "fede_url": "https://competitions.ffbb.com/ligues/0071/competitions/dmu18?phase=3&poule=200000003069324",
                "pool": "Poule E",
            },
            "place": {"name": "GYMNASE", "city": "LA CLAYETTE", "postalCode": "71800"},
            "teams": [
                {
                    "role": "home",
                    "is_team_of_club": 1,
                    "name_in_club": "U18 M1",
                    "name_in_competition": "SPORTS REUNIS CLAYETTOIS - 1",
                    "score": None,
                },
                {
                    "role": "away",
                    "is_team_of_club": 0,
                    "name_in_club": "U18 M1",
                    "name_in_competition": "AS THIZY BOURG - 1",
                    "score": None,
                },
            ],
        }
    ]

    transport = ASGITransport(app=app)
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.server.routers.clubs.waf_blocked_hosts",
            return_value={},
        ),
        patch(
            "ffbb_data_client.api.organisme_from_meilisearch",
            AsyncMock(return_value=org_hit),
        ),
        patch(
            "ffbb_data_client.api.club_rencontres_from_meilisearch",
            AsyncMock(return_value=[]),
        ),
        patch(
            "ffbb_data_client.api.fetch_scorenco_club_events",
            AsyncMock(return_value=sc_events),
        ),
        patch(
            "ffbb_data_client.api.fetch_sportsregions_poule_rencontres",
            AsyncMock(return_value=[]),
        ),
        patch(
            "ffbb_data_client.api.load_archived_rencontres",
            return_value=[],
        ),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/9422/matches")

    assert r.status_code == 200
    assert r.headers.get("X-FFBB-Data-Source") == "meilisearch+scorenco"
    body = r.json()
    assert body["total"] == 1
    assert body["matches"][0]["opponent"] == "AS THIZY BOURG - 1"
