"""Tests des horaires FFBB obtenus en avance via Score'n'co (saison complète).

Couvre :
- l'interrogation de la saison FFBB complète sans bornes explicites ;
- la pagination des événements club (> 400) ;
- la transmission des poules d'engagement et de la fenêtre saison par l'endpoint ;
- le dédoublonnage FFBB ↔ Score'n'co (noms d'engagement vs noms courts).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from ffbb_data_client.api import app
from ffbb_data_client.clients.ffbb_data_client import FFBBDataClient
from ffbb_data_client.helpers import meilisearch_fallback as mf
from ffbb_data_client.helpers import scorenco_fallback as sc


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch: pytest.MonkeyPatch):
    sc.clear_scorenco_cache()
    mf.clear_poule_competition_cache()
    monkeypatch.setenv("FFBB_ENABLE_SCORENCO", "1")
    monkeypatch.setenv("FFBB_ENABLE_SPORTSREGIONS", "1")
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    yield
    sc.clear_scorenco_cache()


@pytest.mark.asyncio
async def test_club_events_default_range_runs_to_season_end():
    gql = AsyncMock(
        return_value={"competitions_event_detail_by_club_id_between_dates": []}
    )

    with (
        patch.object(sc, "resolve_scorenco_club_id", AsyncMock(return_value=126335)),
        patch.object(sc, "_post_graphql", gql),
    ):
        events = await sc.fetch_scorenco_club_events(
            "STADE CLERMONTOIS BASKET AUVERGNE"
        )

    assert events == []
    assert gql.await_count == 1
    variables = gql.await_args_list[0].args[1]
    default_ds, default_de = sc.scorenco_club_window()
    assert variables["ds"] == default_ds
    assert variables["de"] == default_de
    assert variables["de"] == sc.scorenco_season_end().strftime("%Y-%m-%dT23:59:59Z")
    assert variables["clubId"] == 126335
    assert variables["offset"] == 0


@pytest.mark.asyncio
async def test_club_events_paginates_beyond_one_page():
    page_one = [{"id": i, "date": "2026-12-01"} for i in range(400)]
    page_two = [{"id": 9999, "date": "2027-03-01"}]
    gql = AsyncMock(
        side_effect=[
            {"competitions_event_detail_by_club_id_between_dates": page_one},
            {"competitions_event_detail_by_club_id_between_dates": page_two},
        ]
    )

    with (
        patch.object(sc, "resolve_scorenco_club_id", AsyncMock(return_value=126335)),
        patch.object(sc, "_post_graphql", gql),
    ):
        events = await sc.fetch_scorenco_club_events(
            "STADE CLERMONTOIS BASKET AUVERGNE",
            date_start="2026-09-01T00:00:00Z",
            date_end="2027-06-30T23:59:59Z",
        )

    assert len(events) == 401
    assert {e["id"] for e in events} == {*range(400), 9999}
    assert gql.await_count == 2
    assert [call.args[1]["offset"] for call in gql.await_args_list] == [0, 400]


@pytest.mark.asyncio
async def test_club_matches_endpoint_forwards_engagements_and_season_window():
    mock_client = FFBBDataClient.__new__(FFBBDataClient)
    org_hit = {
        "id": "9326",
        "code": "ARA0063074",
        "nom": "STADE CLERMONTOIS BASKET AUVERGNE",
        "commune": {"codePostal": "63000"},
        "engagements": [{"idPoule": {"id": "200000003062744"}}],
    }
    fetch_events = AsyncMock(return_value=[])

    transport = ASGITransport(app=app)
    with (
        patch("ffbb_data_client.api.get_client", return_value=mock_client),
        patch(
            "ffbb_data_client.api.organisme_from_meilisearch",
            AsyncMock(return_value=org_hit),
        ),
        patch(
            "ffbb_data_client.api.club_rencontres_from_meilisearch",
            AsyncMock(return_value=[]),
        ),
        patch("ffbb_data_client.api.fetch_scorenco_club_events", fetch_events),
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r = await ac.get("/api/v1/club/9326/matches")

    assert r.status_code == 200
    assert r.json()["total"] == 0
    assert fetch_events.await_count == 1
    kwargs = fetch_events.await_args.kwargs
    assert kwargs["poule_ids"] == ["200000003062744"]
    default_ds, default_de = sc.scorenco_club_window()
    assert kwargs["date_start"] == default_ds
    assert kwargs["date_end"] == default_de


def test_merge_poule_rencontres_dedupes_engagement_label():
    rencontres = [
        {
            "id": "200000014897437",
            "numeroJournee": "6",
            "nomEquipe1": "AL AUBIERE",
            "nomEquipe2": "IE - CTC NORD PUY DE DOME - MOZAC VOLVIC BASKET",
            "date_rencontre": "2026-12-13T00:00:00",
            "horaire": "",
            "salle": None,
            "location": "",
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
    assert merged["id"] == "200000014897437"
    assert merged["date_rencontre"] == "2026-12-13T11:30:00"
    assert merged["horaire"] == "11:30"
    assert merged["salle"] == {"libelle": "COMPLEXE SPORTIF GIDON"}


def test_merge_poule_rencontres_dedupes_short_club_label():
    """Cas réel : FFBB « JEANNE D'ARC DE VICHY - 2 » vs Score'n'co « JAV Vichy 3 »."""
    rencontres = [
        {
            "id": "200000014898404",
            "numeroJournee": "6",
            "nomEquipe1": "JEANNE D'ARC DE VICHY - 2",
            "nomEquipe2": "ROYAT ORCINES CLUB BASKET BALL",
            "date_rencontre": "2026-12-12T00:00:00",
            "horaire": "",
            "salle": None,
            "location": "GYMNASE PIERRE COULON B",
            "joue": 0,
        }
    ]
    scorenco = [
        {
            "id": "sc_200000003062694_15936055",
            "numeroJournee": "6",
            "nomEquipe1": "JAV Vichy 3",
            "nomEquipe2": "Royat Orcines Club Basket Ball U13",
            "date_rencontre": "2026-12-12T16:00:00",
            "horaire": "16:00",
            "salle": {"libelle": "GYMNASE PIERRE COULON B"},
            "location": "GYMNASE PIERRE COULON B Pont de l'Europe",
            "joue": 0,
        }
    ]

    mf._merge_poule_rencontres(rencontres, scorenco)

    assert len(rencontres) == 1
    assert rencontres[0]["horaire"] == "16:00"
    assert rencontres[0]["date_rencontre"] == "2026-12-12T16:00:00"


def test_teams_match_loose_rejects_different_team_numbers_and_clubs():
    assert sc.teams_match_loose("CLUB X - 2", "CLUB X - 3") is False
    assert sc.teams_match_loose("GERZAT BASKET", "MOZAC VOLVIC BASKET U18") is False


def test_norm_label_collapses_initials_and_loose_match_handles_both_sides():
    assert sc._norm_label("LE MANS C.S.S.G. - 3") == "LE MANS CSSG 3"
    assert sc.teams_match_loose("LE MANS C.S.S.G. - 3", "CSSG Le Mans Basket 3")
    # Sigles recollés : deux équipes féminines de catégories différentes ne fusionnent pas.
    assert not sc.teams_match_loose("U13 FEMININES", "U15 FEMININES")


def test_merge_poule_rencontres_dedupes_when_both_labels_differ():
    rencontres = [
        {
            "id": "200000014000001",
            "numeroJournee": "4",
            "nomEquipe1": "BEAUMONT A.S. - 1",
            "nomEquipe2": "LE MANS C.S.S.G. - 3",
            "date_rencontre": "2026-12-13T00:00:00",
            "horaire": "",
            "salle": None,
            "location": "",
            "joue": 0,
        }
    ]
    scorenco = [
        {
            "id": "sc_200000003000000_1",
            "numeroJournee": "4",
            "nomEquipe1": "Beaumont AS",
            "nomEquipe2": "CSSG Le Mans Basket 3",
            "date_rencontre": "2026-12-13T15:00:00",
            "horaire": "15:00",
            "salle": {"libelle": "HALLE DES SPORTS"},
            "location": "HALLE DES SPORTS Rue du Stade 72100 Le Mans",
            "joue": 0,
        }
    ]

    mf._merge_poule_rencontres(rencontres, scorenco)

    assert len(rencontres) == 1
    assert rencontres[0]["horaire"] == "15:00"
    assert rencontres[0]["salle"] == {"libelle": "HALLE DES SPORTS"}


def test_token_prefix_hit_links_root_variants():
    assert sc._token_prefix_hit("BC ORCHIES", "ORCHESIEN B C")
    assert sc._token_prefix_hit("STADE CLERMONTOIS", "CLERMONT BASKET")
    assert not sc._token_prefix_hit("BEAUMONT", "BEAUVAIS")


@pytest.mark.asyncio
async def test_resolve_club_id_negative_cache_retries_with_poule_ids():
    def responder(query: str, _variables: dict) -> dict:
        if "FfbbFindClub" in query:
            return {"clubs_club": []}
        if "FfbbPouleByUrl" in query:
            return {
                "competitions_competition": [
                    {
                        "fede_url": "https://competitions.ffbb.com/ligues/hdf/competitions/dmu11?phase=1&poule=200000003062744",
                        "rounds": [
                            {
                                "events": [
                                    {
                                        "playing_teams": [
                                            {
                                                "team_in_season": {
                                                    "team": {
                                                        "name": "Orchésien U11",
                                                        "club": {
                                                            "id": 4242,
                                                            "name": "BC Orchies",
                                                            "department": {
                                                                "code": "59"
                                                            },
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
        return {}

    with patch.object(sc, "_post_graphql", AsyncMock(side_effect=responder)):
        first = await sc.resolve_scorenco_club_id("ORCHESIEN B C", postal_code="59271")
        second = await sc.resolve_scorenco_club_id(
            "ORCHESIEN B C",
            postal_code="59271",
            poule_ids=["200000003062744"],
        )

    assert first is None
    assert second == 4242


@pytest.mark.asyncio
async def test_club_events_partial_failure_keeps_stale_cache():
    import time

    stale = [{"id": i} for i in range(5)]
    key = (126335, "2026-09-01T00:00:00Z", "2027-06-30T23:59:59Z")
    # Entrée expirée : elle doit servir de repli stale, jamais être écrasée par un échec.
    sc._CLUB_EVENTS_CACHE[key] = (time.monotonic() - 10_000, stale, 900.0)

    with (
        patch.object(sc, "resolve_scorenco_club_id", AsyncMock(return_value=126335)),
        patch.object(sc, "_post_graphql", AsyncMock(return_value=None)),
    ):
        events = await sc.fetch_scorenco_club_events(
            "STADE CLERMONTOIS BASKET AUVERGNE",
            date_start=key[1],
            date_end=key[2],
        )

    assert events == stale
    assert sc._CLUB_EVENTS_CACHE[key][1] == stale


def test_merge_poule_rencontres_dedupes_plural_and_cross_numbering():
    rencontres = [
        {
            "id": "200000014000010",
            "numeroJournee": "10",
            "nomEquipe1": "RUAUDIN JEUNESSES SPORTIVE - 1",
            "nomEquipe2": "SAVIGNE L'EVEQUE B.C. - 1",
            "date_rencontre": "2026-12-05T00:00:00",
            "horaire": "",
            "salle": None,
            "location": "",
            "joue": 0,
        },
        {
            "id": "200000014000011",
            "numeroJournee": "10",
            "nomEquipe1": "DRAGUIGNAN UNION CLUB",
            "nomEquipe2": "SIX FOURS BASKET CLUB - 1",
            "date_rencontre": "2026-12-05T00:00:00",
            "horaire": "",
            "salle": None,
            "location": "",
            "joue": 0,
        },
    ]
    scorenco = [
        {
            "id": "sc_1",
            "numeroJournee": "10",
            "nomEquipe1": "Jeunesse Sportive Ruaudin",
            "nomEquipe2": "Savigné Basket Club",
            "date_rencontre": "2026-12-05T20:30:00",
            "horaire": "20:30",
            "salle": {"libelle": "SALLE VINCENT COLLET"},
            "location": "SALLE VINCENT COLLET Rue Principale 72230 Ruaudin",
            "joue": 0,
        },
        {
            "id": "sc_2",
            "numeroJournee": "10",
            "nomEquipe1": "Draguignan Union Club",
            "nomEquipe2": "Six Fours Basket Club 2",
            "date_rencontre": "2026-12-05T20:30:00",
            "horaire": "20:30",
            "salle": {"libelle": "HALLE DES SPORTS"},
            "location": "HALLE DES SPORTS 83140 Six-Fours-les-Plages",
            "joue": 0,
        },
    ]

    mf._merge_poule_rencontres(rencontres, scorenco)

    assert len(rencontres) == 2
    assert all(m["horaire"] == "20:30" for m in rencontres)
    assert {m["id"] for m in rencontres} == {"200000014000010", "200000014000011"}


def test_merge_scorenco_club_events_targets_the_right_team_card():
    from ffbb_data_client.api import _merge_scorenco_club_events

    matches = [
        {
            "ffbbMatchId": "1",
            "team": "SCBA - 1",
            "opponent": "CLERMONT BASKET",
            "dateISO": "2026-12-12",
            "time": "00:00",
            "location": "",
            "isHome": True,
            "pouleId": "200000003062744",
            "poule": "Poule INTER 2",
            "competition": "Départementale masculine U18",
        },
        {
            "ffbbMatchId": "2",
            "team": "SCBA - 2",
            "opponent": "CLERMONT BASKET 2",
            "dateISO": "2026-12-12",
            "time": "00:00",
            "location": "",
            "isHome": True,
            "pouleId": "200000003062744",
            "poule": "Poule INTER 2",
            "competition": "Départementale masculine U18",
        },
    ]
    event = {
        "id": 555,
        "date": "2026-12-12",
        "time": "2026-12-12T15:00:00+00:00",
        "status": "to_come",
        "round": {"rank": 6},
        "competition": {
            "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/dmu18?phase=1&poule=200000003062744",
            "pool": "Poule INTER 2",
        },
        "place": {
            "name": "HALLE",
            "address": "Rue",
            "postal_code": "63170",
            "city": {"name": "Aubière"},
        },
        "teams": [
            {
                "role": "home",
                "is_team_of_club": 1,
                "name_in_club": "U18 M2",
                "name_in_competition": "SCBA 2",
                "score": None,
            },
            {
                "role": "away",
                "is_team_of_club": 0,
                "name_in_club": "",
                "name_in_competition": "CLERMONT BASKET 2",
                "score": None,
            },
        ],
    }

    _merge_scorenco_club_events(matches, [event], "STADE CLERMONTOIS", None)

    assert matches[0]["time"] == "00:00"  # la mauvaise carte ne doit pas être enrichie
    assert matches[1]["time"] == "16:00"


def test_fixture_score_refuses_symmetric_team_number_conflict():
    cand = {
        "nomEquipe1": "BEAUMONT - 1",
        "nomEquipe2": "LE MANS - 1",
        "date_rencontre": "2026-12-13T15:00:00",
    }
    inc = {
        "nomEquipe1": "BEAUMONT - 2",
        "nomEquipe2": "LE MANS - 2",
        "date_rencontre": "2026-12-13T15:00:00",
    }

    assert sc.teams_numeric_conflict("BEAUMONT - 1", "BEAUMONT - 2")
    assert mf._fixture_score(cand, inc) == 0.0
    rencontres = [dict(cand, id="officiel", numeroJournee="4", horaire="15:00", joue=0)]
    mf._merge_poule_rencontres(
        rencontres,
        [dict(inc, id="sc_x", numeroJournee="4", horaire="15:00", joue=0)],
    )
    assert len(rencontres) == 2


@pytest.mark.asyncio
async def test_resolve_club_id_by_poule_prefers_discriminant_token():
    def club(cid: int, name: str) -> dict:
        return {
            "id": cid,
            "name": name,
            "department": {"code": "72"},
        }

    def responder(query: str, _variables: dict) -> dict:
        if "FfbbFindClub" in query:
            return {"clubs_club": []}
        if "FfbbPouleByUrl" in query:
            return {
                "competitions_competition": [
                    {
                        "fede_url": "https://competitions.ffbb.com/ligues/pdl/competitions/dm?phase=1&poule=200000003054865",
                        "rounds": [
                            {
                                "events": [
                                    {
                                        "playing_teams": [
                                            {
                                                "team_in_season": {
                                                    "team": {
                                                        "name": "GSOS Basket Club | Le Mans U18",
                                                        "club": club(
                                                            777,
                                                            "GSOS Basket Club | Le Mans",
                                                        ),
                                                    }
                                                }
                                            },
                                            {
                                                "team_in_season": {
                                                    "team": {
                                                        "name": "Avenir Saint Pavin - Le Mans",
                                                        "club": club(
                                                            778,
                                                            "Avenir Saint Pavin - Le Mans",
                                                        ),
                                                    }
                                                }
                                            },
                                            {
                                                "team_in_season": {
                                                    "team": {
                                                        "name": "CSSG Le Mans Basket",
                                                        "club": club(
                                                            779, "CSSG Le Mans Basket"
                                                        ),
                                                    }
                                                }
                                            },
                                        ]
                                    }
                                ]
                            }
                        ],
                    }
                ]
            }
        return {}

    with patch.object(sc, "_post_graphql", AsyncMock(side_effect=responder)):
        resolved = await sc.resolve_scorenco_club_id(
            "GSOS BASKET CLUB | LE MANS",
            postal_code="72000",
            poule_ids=["200000003054865"],
        )

    assert resolved == 777


def test_fixture_score_does_not_merge_two_distinct_u9_matches():
    # Réel : Eguisheim et Ruelisheim partagent le suffixe « EISHEIM » mais sont deux clubs.
    cand = {
        "nomEquipe1": "Fcsl Eguisheim U9",
        "nomEquipe2": "Colmar Basket U9",
        "date_rencontre": "2026-10-17T13:30:00",
    }
    inc = {
        "nomEquipe1": "Nb Ruelisheim U9",
        "nomEquipe2": "Colmar Basket 2 U9",
        "date_rencontre": "2026-10-17T13:30:00",
    }

    assert mf._fixture_score(cand, inc) < 5.0
    rencontres = [dict(cand, id="a", numeroJournee="2", horaire="13:30", joue=0)]
    mf._merge_poule_rencontres(
        rencontres,
        [dict(inc, id="b", numeroJournee="2", horaire="13:30", joue=0)],
    )
    assert len(rencontres) == 2


def test_fixture_score_tolerates_one_sided_team_number_difference():
    # Une équipe ne peut pas jouer deux fois à la même heure : un numéro différent d'un
    # seul côté vient d'une numérotation FFBB ≠ Score'n'co, on fusionne pour ne pas dupliquer.
    cand = {
        "nomEquipe1": "BEAUMONT - 1",
        "nomEquipe2": "LE MANS - 1",
        "date_rencontre": "2026-12-13T15:00:00",
    }
    inc = {
        "nomEquipe1": "BEAUMONT - 1",
        "nomEquipe2": "LE MANS - 2",
        "date_rencontre": "2026-12-13T15:00:00",
    }

    assert mf._fixture_score(cand, inc) >= mf._FIXTURE_MERGE_THRESHOLD


def test_club_merge_keeps_single_card_when_scorenco_team_number_differs():
    from ffbb_data_client.api import _merge_scorenco_club_events

    matches = [
        {
            "ffbbMatchId": "1",
            "team": "ORCHESIEN B C - 2",
            "opponent": "US BASKET  DRANCY",
            "dateISO": "2026-12-05",
            "time": "20:30",
            "location": "",
            "isHome": True,
            "pouleId": "200000003054379",
            "poule": "Poule",
            "competition": "NATIONALE MASCULINE 3",
        }
    ]
    event = {
        "id": 15061759,
        "date": "2026-12-05",
        "time": "2026-12-05T19:30:00+00:00",
        "status": "to_come",
        "round": {"rank": 12},
        "competition": {
            "fede_url": "https://competitions.ffbb.com/ligues/fede/competitions/nm3?phase=1&poule=200000003054379"
        },
        "place": {"name": "GYM", "postal_code": "59310", "city": {"name": "Orchies"}},
        "teams": [
            {
                "role": "home",
                "is_team_of_club": 1,
                "name_in_club": "SENIOR M2",
                "name_in_competition": "ORCHESIEN B C - 3",
                "score": None,
            },
            {
                "role": "away",
                "is_team_of_club": 0,
                "name_in_club": "",
                "name_in_competition": "US BASKET  DRANCY",
                "score": None,
            },
        ],
    }

    _merge_scorenco_club_events(matches, [event], "ORCHESIEN B C", None)

    # Même rencontre, numérotée « - 3 » par Score'n'co et « - 2 » par la FFBB : on enrichit
    # la carte existante au lieu d'ajouter un doublon.
    assert len(matches) == 1
    assert matches[0]["time"] == "20:30"


def test_club_merge_skips_single_opponent_card_at_another_time():
    from ffbb_data_client.api import _merge_scorenco_club_events

    matches = [
        {
            "ffbbMatchId": "1",
            "team": "GERZAT BASKET - 2",
            "opponent": "MOZAC VOLVIC BASKET",
            "dateISO": "2026-12-12",
            "time": "11:00",
            "location": "",
            "isHome": False,
            "pouleId": "200000003099999",
            "poule": "Poule",
            "competition": "Départementale",
        }
    ]
    event = {
        "id": 777,
        "date": "2026-12-12",
        "time": "2026-12-12T13:30:00+00:00",
        "status": "to_come",
        "round": {"rank": 5},
        "competition": {
            "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/dm?phase=1&poule=200000003099999"
        },
        "place": {"name": "GYM", "postal_code": "63000", "city": {"name": "Clermont"}},
        "teams": [
            {
                "role": "home",
                "is_team_of_club": 1,
                "name_in_club": "SENIOR M1",
                "name_in_competition": "GERZAT BASKET - 1",
                "score": None,
            },
            {
                "role": "away",
                "is_team_of_club": 0,
                "name_in_club": "",
                "name_in_competition": "MOZAC VOLVIC BASKET",
                "score": None,
            },
        ],
    }

    _merge_scorenco_club_events(matches, [event], "GERZAT BASKET", None)

    # 11:00 ≠ 14:30 : autre équipe du club contre le même adversaire, on n'écrase pas l'heure.
    assert matches[0]["time"] == "11:00"
    assert len(matches) == 2


def test_club_merge_does_not_transfer_undated_event_to_dated_card():
    from ffbb_data_client.api import _merge_scorenco_club_events

    matches = [
        {
            "ffbbMatchId": "1",
            "team": "GERZAT BASKET - 2",
            "opponent": "MOZAC VOLVIC BASKET",
            "dateISO": "2026-12-12",
            "time": "11:00",
            "location": "",
            "isHome": False,
            "isPlayed": False,
            "pouleId": "200000003099999",
            "poule": "Poule",
            "competition": "Départementale",
        }
    ]
    event = {
        "id": 778,
        "date": "2026-12-12",
        "time": None,
        "status": "finish",
        "round": {"rank": 5},
        "competition": {
            "fede_url": "https://competitions.ffbb.com/ligues/0063/competitions/dm?phase=1&poule=200000003099999"
        },
        "place": {"name": "GYM", "postal_code": "63000", "city": {"name": "Clermont"}},
        "teams": [
            {
                "role": "home",
                "is_team_of_club": 1,
                "name_in_club": "SENIOR M1",
                "name_in_competition": "GERZAT BASKET - 1",
                "score": 50,
            },
            {
                "role": "away",
                "is_team_of_club": 0,
                "name_in_club": "",
                "name_in_competition": "MOZAC VOLVIC BASKET",
                "score": 40,
            },
        ],
    }

    _merge_scorenco_club_events(matches, [event], "GERZAT BASKET", None)

    # Heure Score'n'co absente + carte déjà datée : impossible de confirmer le même match,
    # on ne transfère ni salle, ni score, ni statut.
    assert matches[0]["time"] == "11:00"
    assert matches[0]["location"] == ""
    assert matches[0]["isPlayed"] is False
    assert len(matches) == 2
