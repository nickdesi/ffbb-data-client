"""Ids d'équipe Score'n'co exposés sur les rencontres d'une poule."""

from ffbb_data_client.helpers.meilisearch_fallback import _merge_poule_rencontres
from ffbb_data_client.helpers.scorenco_fallback import _parse_poule_competition


def _side(role, team_id, name):
    team = {"name": name, "club": {"id": 1, "name": name}}
    if team_id is not None:
        team["id"] = team_id
    return {"role": role, "score": None, "team_in_season": {"team": team}}


def _parse(*teams):
    event = {"id": 9, "date": "2027-01-09", "time": "14:30:00", "status": "scheduled"}
    comp = {"rounds": [{"rank": 1, "events": [{**event, "playing_teams": teams}]}]}
    return _parse_poule_competition(comp, "77", "5")


def _row(match_id, home, away, **extra):
    return {
        "id": match_id,
        "numeroJournee": "1",
        "nomEquipe1": home,
        "nomEquipe2": away,
        "joue": 0,
        "date_rencontre": "2027-01-09T15:30:00",
        **extra,
    }


def test_team_ids_follow_the_role_not_the_order():
    [match] = _parse(_side("away", 20, "AS Villeneuve"), _side("home", 10, "Beaulieu"))

    assert (match["nomEquipe1"], match["idScorencoEquipe1"]) == ("Beaulieu", "10")
    assert (match["nomEquipe2"], match["idScorencoEquipe2"]) == ("AS Villeneuve", "20")


def test_missing_team_id_is_empty():
    [match] = _parse(
        _side("home", None, "Beaulieu"), _side("away", 20, "AS Villeneuve")
    )

    assert match["idScorencoEquipe1"] == ""


def test_merge_keeps_ids_on_the_official_row():
    rows = [_row("200", "VILLENEUVE AS", "BEAULIEU BASKET")]
    ids = {"idScorencoEquipe1": "20", "idScorencoEquipe2": "10"}
    _merge_poule_rencontres(
        rows, [_row("sc_1", "Villeneuve AS", "Beaulieu Basket", **ids)]
    )

    assert len(rows) == 1 and rows[0]["id"] == "200"
    assert (rows[0]["idScorencoEquipe1"], rows[0]["idScorencoEquipe2"]) == ("20", "10")


def test_merge_crosses_ids_when_home_and_away_are_swapped():
    rows = [_row("200", "VILLENEUVE AS", "BEAULIEU BASKET")]
    ids = {"idScorencoEquipe1": "10", "idScorencoEquipe2": "20"}
    _merge_poule_rencontres(
        rows, [_row("sc_1", "Beaulieu Basket", "Villeneuve AS", **ids)]
    )

    assert len(rows) == 1
    assert (rows[0]["idScorencoEquipe1"], rows[0]["idScorencoEquipe2"]) == ("20", "10")
