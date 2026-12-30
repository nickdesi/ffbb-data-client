"""Engagements officiels d'une poule absente de ffbbserver_competitions."""

from unittest.mock import AsyncMock, patch

import pytest

from ffbb_data_client.config import MEILISEARCH_INDEX_ENGAGEMENTS
from ffbb_data_client.helpers import meilisearch_fallback as mf
from ffbb_data_client.helpers import scorenco_fallback as sc

PID = "200000000000077"
COMP = "Départementale U15 - Phase 2"


@pytest.fixture(autouse=True)
def _clear_caches():
    sc.clear_scorenco_cache()
    mf.clear_poule_competition_cache()
    yield
    sc.clear_scorenco_cache()
    mf.clear_poule_competition_cache()


def _team(name):
    return {"team_in_season": {"team": {"id": 1, "name": name, "club": {}}}}


def _graphql(home, away):
    event = {
        "id": 9,
        "date": "2027-01-09",
        "time": "2027-01-09T14:30:00+00:00",
        "status": "finish",
        "playing_teams": [
            {"role": "home", "score": 60, **_team(home)},
            {"role": "away", "score": 50, **_team(away)},
        ],
    }
    return {
        "competitions_competition": [
            {
                "fede_url": f"https://competitions.ffbb.com/x?phase=5&poule={PID}",
                "phase": COMP,
                "pool": "Poule A",
                "rounds": [{"rank": 1, "events": [event]}],
            }
        ]
    }


def _engagement(eng_id, name, number="", poule=PID, **extra):
    return {
        "id": eng_id,
        "nomOrganisme": name,
        "numeroEquipe": number,
        "idCompetition": {"id": "5", "nom": COMP},
        "idPoule": {"id": poule, "nom": "Poule A"},
        **extra,
    }


async def _poule(engagements, home="Villeneuve AS U15", away="Beaulieu Basket 2 U15"):
    async def search(index, body):
        if index != MEILISEARCH_INDEX_ENGAGEMENTS:
            return []
        assert body["filter"] == (
            f'idCompetition.nom = "{COMP}" AND idPoule.nom = "Poule A"'
        )
        if isinstance(engagements, Exception):
            raise engagements
        return engagements

    with (
        patch.object(mf, "meili_search_async", search),
        patch.object(sc, "_post_graphql", AsyncMock(return_value=_graphql(home, away))),
        patch.object(
            mf, "fetch_sportsregions_poule_rencontres", AsyncMock(return_value=[])
        ),
    ):
        return await mf.poule_from_meilisearch(PID)


def _ranking(poule):
    return [
        (c["idEngagement"]["id"], c["idEngagement"]["nom"], c["matchJoues"])
        for c in poule["classements"]
    ]


@pytest.mark.asyncio
async def test_ranking_uses_official_engagements():
    engagements = [
        _engagement("10", "VILLENEUVE AS"),
        _engagement("20", "BEAULIEU BASKET", "2"),
        _engagement("99", "VILLENEUVE AS", poule="200000000000078"),
    ]
    first = await _poule(engagements)
    # Second appel : la compétition de la poule est désormais connue.
    second = await _poule(engagements)

    for poule in (first, second):
        assert _ranking(poule) == [
            ("10", "VILLENEUVE AS", 1),
            ("20", "BEAULIEU BASKET - 2", 1),
        ]
        assert poule["rencontres"][0]["nomEquipe1"] == "VILLENEUVE AS"
        assert poule["classements"][0]["idCompetition"] == "5"


@pytest.mark.asyncio
async def test_shared_team_keeps_its_engagement_name():
    poule = await _poule(
        [
            _engagement("10", "VILLENEUVE AS"),
            _engagement("20", "CTC DU LAC", nomEquipe="IE - CTC DU LAC - BEAULIEU"),
        ]
    )

    assert _ranking(poule)[1][1] == "IE - CTC DU LAC - BEAULIEU"


@pytest.mark.asyncio
async def test_unknown_team_does_not_drop_the_game():
    poule = await _poule([_engagement("10", "VILLENEUVE AS"), _engagement("20", "")])

    assert len(poule["rencontres"]) == 1
    assert _ranking(poule) == [
        ("10", "VILLENEUVE AS", 1),
        (f"meili_{PID}_1", "Beaulieu Basket 2 U15", 1),
        ("20", "", 0),
    ]


@pytest.mark.asyncio
async def test_unknown_team_is_kept_when_the_competition_is_indexed():
    entry = {"id": PID, "nom": "Poule A", "engagements": [{"id": "10", "nom": "DAX"}]}
    competition = AsyncMock(return_value={"id": "5", "poules": [entry]})
    mf.register_poule_competition(PID, "5", "Poule A")
    with patch.object(mf, "competition_from_meilisearch", competition):
        poule = await _poule([], home="Dax", away="Beaulieu Basket")

    assert _ranking(poule) == [
        ("10", "DAX", 1),
        (f"meili_{PID}_1", "Beaulieu Basket", 1),
    ]
    assert len(entry["engagements"]) == 1


def test_pairing_is_one_to_one():
    teams = ["Saint Saulve BC U15", "Saint Amand Hainaut-Basket 2 U15"]
    rows = [{"nomEquipe1": teams[0], "nomEquipe2": teams[1]}]

    assert mf._pair_with_engagements(rows, ["ST AMAND P H", "SAINT SAULVE BC", ""]) == {
        teams[0]: "SAINT SAULVE BC",
        teams[1]: "ST AMAND P H",
    }


def test_last_team_takes_the_last_engagement_only_when_all_are_named():
    rows = [{"nomEquipe1": "Villeneuve AS", "nomEquipe2": "US St Jacques"}]

    names = ["VILLENEUVE AS", "USSJ BASKET BALL"]
    assert mf._pair_with_engagements(rows, names)["US St Jacques"] == names[1]
    assert "US St Jacques" not in mf._pair_with_engagements(rows, [*names, ""])


@pytest.mark.asyncio
@pytest.mark.parametrize("engagements", [[], RuntimeError("index indisponible")])
async def test_without_engagements_the_ranking_comes_from_the_games(engagements):
    poule = await _poule(engagements)

    assert [r[0] for r in _ranking(poule)] == [f"meili_{PID}_1", f"meili_{PID}_2"]
