"""Une panne de Score'n'co ne doit jamais passer pour une réponse complète."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from ffbb_data_client.api import app
from ffbb_data_client.helpers import meilisearch_fallback as mf
from ffbb_data_client.helpers import scorenco_fallback as sc
from ffbb_data_client.server import cache
from ffbb_data_client.server.cache import DEGRADED_CACHE_CONTROL

PID = "200000000000077"
CLUB = {"id": "1", "nom": "VILLENEUVE AS", "code": "VIL", "engagements": []}
COMPETITION = {
    "id": "5",
    "poules": [
        {
            "id": PID,
            "nom": "Poule A",
            "engagements": [{"id": "10", "nom": "VILLENEUVE AS"}],
        }
    ],
}
FOUND_CLUB = {"clubs_club": [{"id": 7, "name": "VILLENEUVE AS"}]}
NO_EVENT = {"competitions_event_detail_by_club_id_between_dates": []}


def _clear():
    sc.clear_scorenco_cache()
    mf.clear_poule_competition_cache()
    cache._poule_detail_cache.clear()
    cache._poule_classement_cache.clear()


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    monkeypatch.setenv("FFBB_ENABLE_SPORTSREGIONS", "0")
    _clear()
    with (
        patch.object(
            mf, "_ensure_poule_competition_cached", AsyncMock(return_value=("5", "A"))
        ),
        patch.object(
            mf, "competition_from_meilisearch", AsyncMock(return_value=COMPETITION)
        ),
        patch(
            "ffbb_data_client.api.organisme_from_meilisearch",
            AsyncMock(return_value=CLUB),
        ),
        patch.object(mf, "meili_search_async", AsyncMock(return_value=[])),
    ):
        yield TestClient(app)
    _clear()


def _scorenco(**kwargs):
    return patch.object(sc, "_post_graphql", AsyncMock(**kwargs))


def _club_answers(club, events):
    async def answer(query, _variables):
        return club if query == sc._QUERY_FIND_CLUB else events

    return _scorenco(side_effect=answer)


@pytest.mark.parametrize("path", [f"poule/{PID}", f"poule/{PID}/classement"])
def test_poule_is_degraded_until_scorenco_answers(api, path):
    with _scorenco(return_value=None):
        response = api.get(f"/api/v1/{path}")
    assert response.json()["degraded"] is True
    assert response.headers["Cache-Control"] == DEGRADED_CACHE_CONTROL

    with _scorenco(return_value={"competitions_competition": []}):
        response = api.get(f"/api/v1/{path}")
    assert not response.json().get("degraded")
    assert response.headers["Cache-Control"] != DEGRADED_CACHE_CONTROL


@pytest.mark.asyncio
async def test_stale_poule_is_reported_as_incomplete():
    sc.clear_scorenco_cache()
    sc._POULE_CACHE[PID] = (0.0, [{"id": "sc_1"}], -1.0)
    with _scorenco(return_value=None):
        assert await sc.fetch_scorenco_poule_rencontres(PID) == [{"id": "sc_1"}]
        # Servie ensuite depuis le cache, la réponse reste ancienne.
        await sc.fetch_scorenco_poule_rencontres(PID)
    assert sc.scorenco_poule_incomplete(PID) is True
    sc.clear_scorenco_cache()


@pytest.mark.parametrize(
    "club", [None, FOUND_CLUB], ids=["club lookup fails", "club events fail"]
)
def test_club_matches_are_degraded_until_scorenco_answers(api, club):
    path = "/api/v1/club/1/matches"
    with _club_answers(club, None):
        response = api.get(path)
    assert response.json()["degraded"] is True
    assert response.headers["Cache-Control"] == DEGRADED_CACHE_CONTROL

    # Une panne ne fait pas passer le club pour inconnu : l'appel suivant le retrouve.
    sc._CLUB_EVENTS_CACHE.clear()
    with _club_answers(FOUND_CLUB, NO_EVENT):
        response = api.get(path)
    assert "degraded" not in response.json()
    assert response.headers["Cache-Control"] != DEGRADED_CACHE_CONTROL


def test_unknown_club_is_not_an_outage(api):
    with _scorenco(return_value={"clubs_club": []}):
        response = api.get("/api/v1/club/1/matches")

    assert response.status_code == 200
    assert "degraded" not in response.json()
