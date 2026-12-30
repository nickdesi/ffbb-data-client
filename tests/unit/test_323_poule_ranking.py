"""Classement calculé d'une poule : une équipe ne compte que sur une ligne."""

from unittest.mock import AsyncMock, patch

import pytest

from ffbb_data_client.helpers import scorenco_fallback as sc
from ffbb_data_client.helpers.meilisearch_fallback import _match_ranking_teams


@pytest.mark.parametrize(
    ("engagements", "teams", "expected"),
    [
        (
            ["ANNECY BASKET", "CRAN PRINGY ANNECY BASKET"],
            ["CRAN PRINGY ANNECY BASKET"],
            {1: "CRAN PRINGY ANNECY BASKET"},
        ),
        (["BC LYON", "BC LYON - 2"], ["BC LYON - 2"], {1: "BC LYON - 2"}),
        (["BC LYON"], ["Bc  Lyon - 2"], {0: "Bc  Lyon - 2"}),
        (
            ["BC LYON", "BC LYON"],
            ["BC LYON - 2", "BC LYON - 1"],
            {0: "BC LYON - 1", 1: "BC LYON - 2"},
        ),
        (["BC LYON", "BC LYON"], ["BC LYON"], {0: "BC LYON"}),
        (["AS METZ"], ["IE - CTC EST - AS METZ"], {0: "IE - CTC EST - AS METZ"}),
        (["METZ"], ["AS METZ", "US METZ"], {}),
        (["", "AS METZ"], ["AS METZ"], {1: "AS METZ"}),
    ],
    ids=[
        "name included in another club",
        "second team only",
        "number omitted by the ranking",
        "two teams with the same engagement name",
        "same engagement name, one team",
        "shared team prefix",
        "ambiguous",
        "withdrawn entry",
    ],
)
def test_each_team_feeds_one_ranking_line(engagements, teams, expected):
    assert _match_ranking_teams(engagements, teams) == expected


@pytest.mark.asyncio
async def test_scorenco_cache_is_not_shared_with_the_caller():
    sc.clear_scorenco_cache()
    team = {"team_in_season": {"team": {"name": "Villeneuve"}}}
    event = {
        "id": 1,
        "date": "2027-01-09",
        "playing_teams": [{"role": "home", **team}, {"role": "away", **team}],
    }
    answer = {
        "competitions_competition": [
            {"fede_url": "https://x?poule=77", "rounds": [{"events": [event]}]}
        ]
    }
    with patch.object(sc, "_post_graphql", AsyncMock(return_value=answer)):
        for _ in range(3):
            [match] = await sc.fetch_scorenco_poule_rencontres("77")
            assert match["nomEquipe1"] == "Villeneuve"
            match["nomEquipe1"] = "RENOMMÉE"
    sc.clear_scorenco_cache()
