"""WAF circuit breaker and exact Meilisearch fallback."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ffbb_data_client.helpers import meilisearch_fallback as mf
from ffbb_data_client.utils import retry_utils
from ffbb_data_client.utils.retry_utils import (
    make_http_request_with_retry,
    make_http_request_with_retry_async,
    waf_blocked_hosts,
)

URL = "https://bo.ffbb.com/items/ffbbserver_saisons"


def _blocked() -> httpx.Response:
    return httpx.Response(
        403,
        headers={"content-type": "text/html"},
        content=b"<html><body>BunnyCDN-FR1</body></html>",
        request=httpx.Request("GET", URL),
    )


def test_waf_block_opens_circuit_and_skips_network() -> None:
    session = MagicMock()
    session.get.return_value = _blocked()

    first = make_http_request_with_retry("GET", URL, {}, cached_session=session)
    second = make_http_request_with_retry("GET", URL, {}, cached_session=session)

    assert first.status_code == second.status_code == 403
    assert session.get.call_count == 1
    assert waf_blocked_hosts().get("bo.ffbb.com") is not None


def test_directus_json_403_does_not_open_circuit() -> None:
    session = MagicMock()
    session.get.return_value = httpx.Response(
        403,
        headers={"content-type": "application/json"},
        content=b'{"errors": []}',
        request=httpx.Request("GET", URL),
    )

    make_http_request_with_retry("GET", URL, {}, cached_session=session)

    assert waf_blocked_hosts() == {}


def test_circuit_half_opens_after_cooldown() -> None:
    session = MagicMock()
    session.get.return_value = _blocked()
    make_http_request_with_retry("GET", URL, {}, cached_session=session)

    with patch.object(retry_utils.time, "monotonic", return_value=1e12):
        make_http_request_with_retry("GET", URL, {}, cached_session=session)

    assert session.get.call_count == 2


def test_circuit_is_per_host() -> None:
    session = MagicMock()
    session.get.side_effect = [_blocked(), httpx.Response(200, json={})]
    make_http_request_with_retry("GET", URL, {}, cached_session=session)

    other = make_http_request_with_retry(
        "GET", "https://meilisearch-prod.ffbb.app/health", {}, cached_session=session
    )

    assert other.status_code == 200


@pytest.mark.asyncio
async def test_async_waf_block_opens_circuit() -> None:
    session = MagicMock()
    session.get = AsyncMock(return_value=_blocked())

    await make_http_request_with_retry_async("GET", URL, {}, cached_session=session)
    await make_http_request_with_retry_async("GET", URL, {}, cached_session=session)

    assert session.get.await_count == 1


@pytest.mark.asyncio
async def test_organisme_from_meilisearch_matches_exact_ids() -> None:
    org = {"id": "9326", "code": "ARA0063074", "nom": "SCBA"}
    engagements = [
        {
            "id": "1",
            "codeClub": "ARA0063074",
            "idPoule": {"id": "p1", "nom": "Poule A"},
            "idCompetition": {"id": "c1"},
        },
        {"id": "2", "codeClub": "ARA0063010"},
    ]
    search = AsyncMock(side_effect=[[{"id": "93260"}, org], engagements])
    with patch.object(mf, "meili_search_async", search):
        result = await mf.organisme_from_meilisearch(9326)

    assert result is not None
    assert result["id"] == "9326"
    assert [e["id"] for e in result["engagements"]] == ["1"]
    assert search.await_args_list[1].args[1]["attributesToSearchOn"] == ["codeClub"]
    assert mf._POULE_TO_COMP_CACHE.get("p1") == ("c1", "Poule A")


@pytest.mark.asyncio
async def test_poule_from_meilisearch_reconstructs_poule() -> None:
    mf.register_poule_competition("200000003055513", "200000002897652", "Poule B")
    comp_hit = {
        "id": "200000002897652",
        "nom": "PNM",
        "phases": ["200000002897652"],
        "saison": {"code": "26-27"},
        "poules": [
            {
                "id": "200000003055513",
                "nom": "Poule B",
                "engagements": [{"id": "eng1", "nom": "SCBA"}],
            }
        ],
    }
    rencontres_hits = [
        {
            "id": "m1",
            "numeroJournee": "1",
            "idPoule": {"id": "200000003055513", "nom": "Poule B"},
            "joue": True,
            "nomEquipe1": "SCBA",
            "nomEquipe2": "ADV",
            "resultatEquipe1": "80",
            "resultatEquipe2": "70",
            "date_rencontre": "2026-10-10T20:00:00",
        }
    ]
    search = AsyncMock(side_effect=[[comp_hit], rencontres_hits])
    with (
        patch.object(mf, "meili_search_async", search),
        patch.object(
            mf, "fetch_sportsregions_poule_rencontres", AsyncMock(return_value=[])
        ),
    ):
        poule = await mf.poule_from_meilisearch("200000003055513")

    assert poule is not None
    assert poule["id"] == "200000003055513"
    assert poule["nom"] == "Poule B"
    assert len(poule["rencontres"]) == 1
    assert poule["rencontres"][0]["resultatEquipe1"] == "80"
    assert len(poule["classements"]) == 1
    assert poule["classements"][0]["idEngagement"]["nom"] == "SCBA"


@pytest.mark.asyncio
async def test_poule_from_meilisearch_merges_sportsregions_history() -> None:
    mf.register_poule_competition("200000003062744", "200000002901284", "Poule INTER 2")
    comp_hit = {
        "id": "200000002901284",
        "nom": "Départementale masculine U18 - Phase 2",
        "phases": [],
        "saison": {"code": "26-27"},
        "poules": [
            {
                "id": "200000003062744",
                "nom": "Poule INTER 2",
                "engagements": [
                    {"id": "e1", "nom": "GERZAT BASKET"},
                    {"id": "e2", "nom": "AL AUBIERE"},
                ],
            }
        ],
    }
    meili_hits = [
        {
            "id": "m3",
            "numeroJournee": "3",
            "idPoule": {"id": "200000003062744", "nom": "Poule INTER 2"},
            "joue": True,
            "nomEquipe1": "GERZAT BASKET",
            "nomEquipe2": "AL AUBIERE",
            "resultatEquipe1": "94",
            "resultatEquipe2": "46",
            "date_rencontre": "2026-11-21T18:00:00",
        }
    ]
    sr_hits = [
        {
            "id": "sr_1",
            "numero": "",
            "numeroJournee": "1",
            "idPoule": "200000003062744",
            "competitionId": "200000002901284",
            "resultatEquipe1": "75",
            "resultatEquipe2": "77",
            "joue": 1,
            "nomEquipe1": "AL AUBIERE",
            "nomEquipe2": "GERZAT BASKET",
            "logoEquipe1": "",
            "logoEquipe2": "",
            "date_rencontre": "2026-11-07T00:00:00",
        },
        {
            "id": "sr_3_dup",
            "numero": "",
            "numeroJournee": "3",
            "idPoule": "200000003062744",
            "competitionId": "200000002901284",
            "resultatEquipe1": "94",
            "resultatEquipe2": "46",
            "joue": 1,
            "nomEquipe1": "GERZAT BASKET",
            "nomEquipe2": "AL AUBIERE",
            "logoEquipe1": "",
            "logoEquipe2": "",
            "date_rencontre": "2026-11-21T00:00:00",
        },
    ]
    search = AsyncMock(side_effect=[[comp_hit], meili_hits])
    with (
        patch.object(mf, "meili_search_async", search),
        patch.object(
            mf, "fetch_sportsregions_poule_rencontres", AsyncMock(return_value=sr_hits)
        ),
    ):
        poule = await mf.poule_from_meilisearch("200000003062744")

    assert poule is not None
    assert [r["numeroJournee"] for r in poule["rencontres"]] == ["1", "3"]
    assert poule["rencontres"][1]["date_rencontre"] == "2026-11-21T18:00:00"
    gerzat = next(
        c for c in poule["classements"] if c["organisme"]["nom"] == "GERZAT BASKET"
    )
    assert gerzat["matchJoues"] == 2
    assert gerzat["gagnes"] == 2
    assert gerzat["points"] == 4


@pytest.mark.asyncio
async def test_club_rencontres_uses_exact_code_filter() -> None:
    search = AsyncMock(return_value=[])
    with patch.object(mf, "meili_search_async", search):
        await mf.club_rencontres_from_meilisearch("ARA0063074")
        assert await mf.club_rencontres_from_meilisearch('X" OR id > 0') == []

    body = search.await_args.args[1]
    assert body["filter"] == (
        'idOrganismeEquipe1.code = "ARA0063074" '
        'OR idOrganismeEquipe2.code = "ARA0063074"'
    )
    assert search.await_count == 1


@pytest.mark.asyncio
async def test_sportsregions_404_opens_cooldown() -> None:
    mf._SPORTSREGIONS_CACHE.clear()
    mf._SPORTSREGIONS_STATE["unavailable_until"] = 0.0
    calls = 0

    class _FakeClient:
        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def get(self, url: str) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(404, request=httpx.Request("GET", url))

    try:
        with patch.object(mf.httpx, "AsyncClient", lambda *a, **k: _FakeClient()):
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003062744") == []
            )
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003062745") == []
            )

        assert calls == 1
    finally:
        mf._SPORTSREGIONS_STATE["unavailable_until"] = 0.0
        mf._SPORTSREGIONS_CACHE.clear()


@pytest.mark.asyncio
async def test_sportsregions_concurrent_probe_collapses_to_one() -> None:
    mf._SPORTSREGIONS_CACHE.clear()
    mf._SPORTSREGIONS_STATE["unavailable_until"] = 0.0
    calls = 0

    class _FakeClient:
        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def get(self, url: str) -> httpx.Response:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            return httpx.Response(404, request=httpx.Request("GET", url))

    try:
        with patch.object(mf.httpx, "AsyncClient", lambda *a, **k: _FakeClient()):
            await asyncio.gather(
                mf.fetch_sportsregions_poule_rencontres("200000003062744"),
                mf.fetch_sportsregions_poule_rencontres("200000003062745"),
            )

        assert calls == 1
    finally:
        mf._SPORTSREGIONS_STATE["unavailable_until"] = 0.0
        mf._SPORTSREGIONS_CACHE.clear()


def test_reset_host_waf_block() -> None:
    session = MagicMock()
    session.get.return_value = _blocked()
    make_http_request_with_retry("GET", URL, {}, cached_session=session)
    assert waf_blocked_hosts().get("bo.ffbb.com") is not None

    retry_utils.reset_host_waf_block(URL)
    assert waf_blocked_hosts().get("bo.ffbb.com") is None


def test_http_get_rotates_user_agent_on_bunnycdn_403() -> None:
    from ffbb_data_client.helpers.http_requests_utils import http_get

    retry_utils.reset_waf_circuit()
    session = MagicMock()
    # First call with initial UA returns blocked, second with fallback returns 200
    session.get.side_effect = [
        _blocked(),
        httpx.Response(200, json={"status": "ok"}, request=httpx.Request("GET", URL)),
    ]

    headers = {"user-agent": "BlockedBot/1.0"}
    response = http_get(URL, headers, cached_session=session)

    assert response.status_code == 200
    assert session.get.call_count == 2
    # Verify fallback UA was applied
    called_headers = session.get.call_args_list[1].kwargs["headers"]
    assert "FFBB/" in called_headers["user-agent"]


@pytest.mark.asyncio
async def test_http_get_async_rotates_user_agent_on_bunnycdn_403() -> None:
    from ffbb_data_client.helpers.http_requests_utils import http_get_async

    retry_utils.reset_waf_circuit()
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=[
            _blocked(),
            httpx.Response(
                200, json={"status": "ok"}, request=httpx.Request("GET", URL)
            ),
        ]
    )

    headers = {"user-agent": "BlockedBot/1.0"}
    response = await http_get_async(URL, headers, cached_session=session)

    assert response.status_code == 200
    assert session.get.await_count == 2
    called_headers = session.get.await_args_list[1].kwargs["headers"]
    assert "FFBB/" in called_headers["user-agent"]
