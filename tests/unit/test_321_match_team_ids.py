"""Ids d'engagement FFBB et d'équipe Score'n'co sur les rencontres."""

import pytest

from ffbb_data_client.helpers.meilisearch_fallback import _fill_engagement_ids
from ffbb_data_client.server.routers.clubs import (
    _meili_hit_to_match_card,
    _merge_official_poule_rencontres_to_club,
    _merge_scorenco_club_events,
)

PID = "200000000000077"


def _ranking(*engagements):
    return [{"idEngagement": {"id": i, "nom": name}} for i, name in engagements]


def _engagement_ids(row):
    return row["idEngagementEquipe1"], row["idEngagementEquipe2"]


def _hit(**extra):
    return {
        "id": "500",
        "nomEquipe1": "VILLENEUVE AS",
        "nomEquipe2": "BEAULIEU BASKET - 2",
        "date_rencontre": "2027-01-09T15:30:00",
        "idPoule": {"id": PID, "nom": "Poule A"},
        "idOrganismeEquipe1": {"id": "1", "code": "VIL"},
        "idOrganismeEquipe2": {"id": "2", "code": "BEA"},
        "idEngagementEquipe1": {"id": "10"},
        "idEngagementEquipe2": {"id": "20"},
        **extra,
    }


def _event():
    return {
        "id": 9,
        "date": "2027-01-09",
        "time": "2027-01-09T14:30:00+00:00",
        "competition": {"fede_url": f"https://competitions.ffbb.com/x?poule={PID}"},
        "teams": [
            {
                "role": "away",
                "team_id": 222,
                "is_team_of_club": 0,
                "name_in_competition": "Beaulieu Basket 2",
            },
            {
                "role": "home",
                "team_id": 111,
                "is_team_of_club": 1,
                "name_in_competition": "Villeneuve AS",
            },
        ],
    }


def test_poule_ids_come_from_the_ranking_then_from_other_games():
    rows = [
        {"nomEquipe1": "VILLENEUVE AS", "nomEquipe2": "Beaulieu  Basket"},
        {"nomEquipe1": "DAX US - 2", "nomEquipe2": "INCONNU"},
        {
            "nomEquipe1": "DAX US - 2",
            "nomEquipe2": "VILLENEUVE AS",
            "idEngagementEquipe1": "30",
            "idEngagementEquipe2": "10",
        },
    ]
    _fill_engagement_ids(
        rows, _ranking(("10", "VILLENEUVE AS"), ("20", "BEAULIEU BASKET"))
    )

    assert [_engagement_ids(r) for r in rows] == [
        ("10", "20"),
        ("30", ""),
        ("30", "10"),
    ]


def test_poule_ids_stay_empty_when_two_teams_share_a_name():
    rows = [{"nomEquipe1": "VILLENEUVE AS", "nomEquipe2": "DAX US"}]
    _fill_engagement_ids(
        rows,
        _ranking(("10", "VILLENEUVE AS"), ("11", "VILLENEUVE AS"), ("30", "DAX US")),
    )

    assert _engagement_ids(rows[0]) == ("", "30")


def test_club_card_exposes_official_engagements():
    assert _engagement_ids(_meili_hit_to_match_card(_hit(), "BEA", None)) == (
        "10",
        "20",
    )


def test_club_card_without_engagement_has_no_field():
    hit = _hit(idEngagementEquipe1=None, idEngagementEquipe2=None)

    assert "idEngagementEquipe1" not in _meili_hit_to_match_card(hit, "BEA", None)


@pytest.mark.parametrize("already_listed", [True, False])
def test_club_card_takes_engagements_of_the_poule_row(already_listed):
    hit = _hit(idEngagementEquipe1=None, idEngagementEquipe2=None)
    cards = [_meili_hit_to_match_card(hit, "VIL", None)] if already_listed else []
    row = _hit(idEngagementEquipe1="10", idEngagementEquipe2="20")
    _merge_official_poule_rencontres_to_club(
        cards, {PID: [row]}, "VILLENEUVE AS", None, "", "", organisme_id=1
    )

    assert len(cards) == 1
    assert _engagement_ids(cards[0]) == ("10", "20")


@pytest.mark.parametrize(
    ("cards", "expected"),
    [
        ([], ("111", "222")),
        ([_meili_hit_to_match_card(_hit(), "VIL", None)], ("111", "222")),
        (
            [
                _meili_hit_to_match_card(
                    _hit(
                        nomEquipe1="BEAULIEU BASKET - 2",
                        nomEquipe2="VILLENEUVE AS",
                        idOrganismeEquipe1={"id": "2", "code": "BEA"},
                        idOrganismeEquipe2={"id": "1", "code": "VIL"},
                    ),
                    "VIL",
                    None,
                )
            ],
            ("222", "111"),
        ),
    ],
    ids=["new card", "same sides", "swapped sides"],
)
def test_club_card_scorenco_ids_follow_the_team(cards, expected):
    _merge_scorenco_club_events(cards, [_event()], "VILLENEUVE AS", None)

    assert len(cards) == 1
    assert (cards[0]["idScorencoEquipe1"], cards[0]["idScorencoEquipe2"]) == expected
