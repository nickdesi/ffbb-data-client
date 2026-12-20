"""Unit tests for SundayHeroes fallback and Phase 3 poule metadata propagation."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest

from ffbb_data_client.api import app
from ffbb_data_client.helpers import sundayheroes_fallback as sh
from ffbb_data_client.server.routers.clubs import (
    _merge_official_poule_rencontres_to_club,
    _merge_sundayheroes_club_games,
)

_PARIS_TZ = ZoneInfo("Europe/Paris")


def _ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=_PARIS_TZ).timestamp())


def test_pick_matching_club_prefers_ffbb_code_in_email() -> None:
    candidates = [
        {
            "id": "wrong",
            "name": "GERZAT BASKET",
            "email": "contact@other.fr",
            "location": {"postalCode": "63360"},
        },
        {
            "id": "right",
            "name": "GERZAT BASKET",
            "email": "ARA0063029@basket63.com",
            "location": {"postalCode": "63360"},
        },
    ]
    picked = sh._pick_matching_club(
        candidates, "GERZAT BASKET", club_code="ARA0063029", postal_code="63360"
    )
    assert picked is not None
    assert picked["id"] == "right"


def test_pick_matching_club_uses_postal_code_when_no_email_code() -> None:
    candidates = [
        {
            "id": "paris",
            "name": "UNION BASKET",
            "email": "contact@ub-paris.fr",
            "location": {"postalCode": "75011"},
        },
        {
            "id": "lyon",
            "name": "UNION BASKET",
            "email": "contact@ub-lyon.fr",
            "location": {"postalCode": "69007"},
        },
    ]
    picked = sh._pick_matching_club(candidates, "UNION BASKET", postal_code="69007")
    assert picked is not None
    assert picked["id"] == "lyon"


def test_pick_matching_club_rejects_ambiguity() -> None:
    candidates = [
        {"id": "a", "name": "BASKET CLUB", "location": {"postalCode": "69001"}},
        {"id": "b", "name": "BASKET CLUB", "location": {"postalCode": "69002"}},
    ]
    assert sh._pick_matching_club(candidates, "BASKET CLUB") is None


def test_normalize_sundayheroes_game_formats_fields_and_midnight() -> None:
    raw = {
        "id": "game_1",
        "startTime": _ts(2027, 1, 16, 16, 0),
        "team1": {
            "name": "GERZAT BASKET",
            "number": None,
            "club": {"id": "sh_gerzat", "name": "GERZAT BASKET"},
        },
        "team2": {
            "name": "CLERMONT BASKET",
            "number": 2,
            "club": {"id": "sh_cb", "name": "CLERMONT BASKET"},
        },
        "venue": {
            "name": "GYMNASE GEORGES FUSTIER",
            "location": {
                "street": "Place Marcel COLLANGE",
                "postalCode": "63360",
                "city": "GERZAT",
            },
        },
        "group": {
            "name": "Poule D1 B",
            "competition": {"name": "Départementale masculine U18"},
            "phase": {
                "name": "Départementale masculine U18 - Phase 3",
                "phaseCode": "P3",
            },
        },
        "played": False,
        "team1Score": None,
        "team2Score": None,
    }
    item = sh.normalize_sundayheroes_game(
        raw, sh_club_id="sh_gerzat", club_name="GERZAT BASKET", club_code="ARA0063029"
    )
    assert item is not None
    assert item["date_iso"] == "2027-01-16"
    assert item["time"] == "16:00"
    assert item["is_home"] is True
    assert item["team_label"] == "GERZAT BASKET"
    assert item["opp_label"] == "CLERMONT BASKET - 2"
    assert item["competition"] == "Départementale masculine U18 - Phase 3"
    assert item["poule"] == "Poule D1 B"
    assert "GYMNASE GEORGES FUSTIER" in item["location"]

    # Midnight (unscheduled) converts to empty string
    raw_midnight = dict(raw, id="game_2", startTime=_ts(2027, 1, 9, 0, 0))
    item_mid = sh.normalize_sundayheroes_game(
        raw_midnight, sh_club_id="sh_gerzat", club_name="GERZAT BASKET"
    )
    assert item_mid is not None
    assert item_mid["time"] == ""


def test_merge_official_poule_rencontres_uses_poule_meta_seed() -> None:
    matches: list[dict] = []
    rows = {
        "200000003067593": [
            {
                "id": "sr_200000003067593_abc",
                "date_rencontre": "2027-01-16T00:00:00",
                "nomEquipe1": "GERZAT BASKET",
                "nomEquipe2": "US VIC LE COMTE BASKET",
                "numeroJournee": "2",
                "joue": 0,
            }
        ]
    }
    seed = {
        "200000003067593": {
            "competition": "Départementale masculine U18 - Phase 3",
            "poule": "Poule D1 B",
        }
    }
    changed = _merge_official_poule_rencontres_to_club(
        matches,
        rows,
        "GERZAT BASKET",
        "/api/v1/assets/logo1",
        "2026-12-01",
        "2027-06-30",
        organisme_id=9282,
        poule_meta_seed=seed,
    )
    assert changed is True
    assert len(matches) == 1
    assert matches[0]["competition"] == "Départementale masculine U18 - Phase 3"
    assert matches[0]["poule"] == "Poule D1 B"
    assert matches[0]["time"] == "00:00"


def test_merge_sundayheroes_upgrades_missing_time_and_appends_missing_game() -> None:
    matches = [
        {
            "ffbbMatchId": "sr_200000003067593_abc",
            "team": "GERZAT BASKET",
            "opponent": "US VIC LE COMTE BASKET",
            "date": "Samedi 16 Janvier 2027",
            "dateISO": "2027-01-16",
            "time": "00:00",
            "location": "",
            "isHome": True,
            "competition": "Départementale masculine U18 - Phase 3",
            "poule": "Poule D1 B",
            "pouleId": "200000003067593",
            "isPlayed": False,
        },
        {
            "ffbbMatchId": "official_1",
            "team": "GERZAT BASKET",
            "opponent": "ALFA SAINT JACQUES - 1",
            "date": "Samedi 20 Mars 2027",
            "dateISO": "2027-03-20",
            "time": "18:30",
            "location": "Salle Officielle",
            "isHome": True,
            "competition": "Départementale masculine U18 - Phase 3",
            "poule": "Poule D1 B",
            "pouleId": "200000003067593",
            "isPlayed": False,
        },
    ]
    sh_games = [
        {
            "id": "sh_1",
            "date_iso": "2027-01-16",
            "time": "16:00",
            "is_home": True,
            "team_label": "GERZAT BASKET",
            "opp_label": "US VIC LE COMTE BASKET",
            "location": "GYMNASE GEORGES FUSTIER, 63360 GERZAT",
            "competition": "Départementale masculine U18 - Phase 3",
            "poule": "Poule D1 B",
            "is_played": False,
            "score_e1": None,
            "score_e2": None,
        },
        {
            # Must NOT overwrite existing official 18:30 time / location
            "id": "sh_2",
            "date_iso": "2027-03-20",
            "time": "18:00",
            "is_home": True,
            "team_label": "GERZAT BASKET",
            "opp_label": "ALFA SAINT JACQUES - 1",
            "location": "Autre Salle",
            "competition": "Départementale masculine U18 - Phase 3",
            "poule": "Poule D1 B",
            "is_played": False,
            "score_e1": None,
            "score_e2": None,
        },
        {
            # Missing match from National/Regional scope
            "id": "sh_3",
            "date_iso": "2027-02-07",
            "time": "15:30",
            "is_home": False,
            "team_label": "GERZAT BASKET",
            "opp_label": "ROANNE BASKET - 2",
            "location": "HALLE VACHIERES, 42300 ROANNE",
            "competition": "Nationale Masculine 3",
            "poule": "Poule K",
            "is_played": False,
            "score_e1": None,
            "score_e2": None,
        },
    ]
    changed = _merge_sundayheroes_club_games(matches, sh_games, "/api/v1/assets/logo1")
    assert changed is True
    assert len(matches) == 3
    # Upgraded 00:00 -> 16:00 and filled location
    assert matches[0]["ffbbMatchId"] == "sr_200000003067593_abc"
    assert matches[0]["time"] == "16:00"
    assert "GYMNASE GEORGES FUSTIER" in matches[0]["location"]
    # Preserved official 18:30 and location
    assert matches[1]["time"] == "18:30"
    assert matches[1]["location"] == "Salle Officielle"
    # Appended missing match
    assert matches[2]["ffbbMatchId"] == "sh_sh_3"
    assert matches[2]["competition"] == "Nationale Masculine 3"
    assert matches[2]["poule"] == "Poule K"
    assert matches[2]["time"] == "15:30"


@pytest.mark.asyncio
async def test_circuit_breaker_trips_on_429() -> None:
    sh._STATE["unavailable_until"] = 0.0
    sh._STATE["half_open_probe"] = False
    fake_resp = httpx.Response(
        429, request=httpx.Request("GET", "https://example.test")
    )
    mock_client = AsyncMock()
    mock_client.is_closed = False
    mock_client.request = AsyncMock(return_value=fake_resp)
    with patch.object(sh, "_get_client", return_value=mock_client):
        res1 = await sh._request_json("GET", "/club/abc/teams")
        assert res1 is None
        assert sh._STATE["unavailable_until"] > 0.0
        res2 = await sh._request_json("GET", "/club/abc/teams")
        assert res2 is None
        # Second call blocked by open circuit without hitting network
        assert mock_client.request.await_count == 1
    sh._STATE["unavailable_until"] = 0.0


@pytest.mark.asyncio
async def test_club_matches_endpoint_propagates_p3_meta_and_sundayheroes_time() -> None:
    org_hit = {
        "id": "9282",
        "nom": "GERZAT BASKET",
        "code": "ARA0063029",
        "commune": {"codePostal": "63360"},
        "engagements": [],
    }
    discovered_teams = [
        {
            "competition": "Départementale masculine U18 - Phase 3",
            "competition_id": "200000002898789",
            "poule_id": "200000003067593",
            "poule_nom": "Poule D1 B",
        }
    ]
    sr_rows = [
        {
            "id": "sr_200000003067593_abc",
            "date_rencontre": "2027-01-16T00:00:00",
            "nomEquipe1": "GERZAT BASKET",
            "nomEquipe2": "US VIC LE COMTE BASKET",
            "numeroJournee": "2",
            "joue": 0,
        }
    ]
    sh_games = [
        {
            "id": "sh_16",
            "date_iso": "2027-01-16",
            "time": "16:00",
            "is_home": True,
            "team_label": "GERZAT BASKET",
            "opp_label": "US VIC LE COMTE BASKET",
            "location": "GYMNASE GEORGES FUSTIER, 63360 GERZAT",
            "competition": "Départementale masculine U18 - Phase 3",
            "poule": "Poule D1 B",
            "is_played": False,
            "score_e1": None,
            "score_e2": None,
        }
    ]
    with (
        patch.dict(
            "os.environ", {"FFBB_ENABLE_DIRECTUS": "0", "FFBB_ENABLE_SUNDAYHEROES": "1"}
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.organisme_from_meilisearch",
            new=AsyncMock(return_value=org_hit),
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.club_rencontres_from_meilisearch",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.fetch_scorenco_club_events",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.discover_sportsregions_club_phase_teams",
            new=AsyncMock(return_value=discovered_teams),
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.fetch_sportsregions_poule_rencontres",
            new=AsyncMock(return_value=sr_rows),
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.load_archived_rencontres",
            return_value=[],
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.fetch_sundayheroes_club_games",
            new=AsyncMock(return_value=sh_games),
        ),
        patch(
            "ffbb_data_client.server.routers.clubs.get_client",
            return_value=type("FFBBDataClient", (), {})(),
        ),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(
                "/api/v1/club/9282/matches?date_from=2027-01-01&date_to=2027-06-30"
            )
    assert resp.status_code == 200
    assert "sundayheroes" in resp.headers.get("X-FFBB-Data-Source", "")
    matches = resp.json()["matches"]
    assert len(matches) == 1
    assert matches[0]["competition"] == "Départementale masculine U18 - Phase 3"
    assert matches[0]["poule"] == "Poule D1 B"
    assert matches[0]["time"] == "16:00"
