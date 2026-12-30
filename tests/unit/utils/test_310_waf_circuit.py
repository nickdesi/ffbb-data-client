"""WAF circuit breaker and exact Meilisearch fallback."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ffbb_data_client.helpers import meilisearch_fallback as mf
from ffbb_data_client.utils import retry_utils
from ffbb_data_client.utils.retry_utils import (
    RetryConfig,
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


def test_explicit_retry_policy_still_does_not_retry_waf_denial() -> None:
    session = MagicMock()
    session.get.side_effect = [_blocked(), httpx.Response(200)]
    response = make_http_request_with_retry(
        "GET",
        URL,
        {},
        cached_session=session,
        retry_config=RetryConfig(retry_on_status_codes=[403], base_delay=0),
    )
    assert response.status_code == 403
    assert session.get.call_count == 1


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
async def test_waiting_request_does_not_leave_after_waf_denial(monkeypatch) -> None:
    semaphore = asyncio.Semaphore(1)
    queued = asyncio.Event()
    limiter = MagicMock()

    async def acquire() -> None:
        if semaphore.locked():
            queued.set()
        await semaphore.acquire()

    limiter.acquire = acquire
    limiter.release = semaphore.release
    monkeypatch.setattr(retry_utils, "get_directus_rate_limiter", lambda: limiter)
    sent: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        await asyncio.wait_for(queued.wait(), timeout=1)
        return _blocked()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        first, second = await asyncio.gather(
            make_http_request_with_retry_async("GET", URL, {}, cached_session=client),
            make_http_request_with_retry_async("GET", URL, {}, cached_session=client),
        )

    assert first.status_code == second.status_code == 403
    assert second.headers["x-ffbb-waf-circuit"] == "open"
    assert len(sent) == 1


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
        patch.object(mf, "fetch_scorenco_poule_rencontres", AsyncMock(return_value=[])),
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
        patch.object(mf, "fetch_scorenco_poule_rencontres", AsyncMock(return_value=[])),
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
        'idOrganismeEquipe1.code = "ARA0063074" OR idOrganismeEquipe2.code = "ARA0063074"'
    )
    assert search.await_count == 1


def _reset_sportsregions() -> None:
    mf._SPORTSREGIONS_CACHE.clear()
    mf._SPORTSREGIONS_INFLIGHT.clear()
    mf._SPORTSREGIONS_STATE["unavailable_until"] = 0.0
    mf._SPORTSREGIONS_STATE["half_open_probe"] = False
    mf._SPORTSREGIONS_CLIENT = None
    mf._SPORTSREGIONS_SEM = None


_SAMPLE_SR_HTML = (
    "<table>"
    "<tr><td>14/11/2026</td></tr>"
    "<tr><td></td><td>2</td><td>GERZAT BASKET</td><td>94</td><td>46</td><td>AL AUBIERE</td><td></td></tr>"
    "</table>"
)


@pytest.mark.asyncio
async def test_sportsregions_404_caches_per_poule_without_opening_global_circuit() -> (
    None
):
    _reset_sportsregions()
    created_clients = 0
    requested_urls: list[str] = []

    class _FakeClient:
        is_closed = False

        async def get(self, url: str) -> httpx.Response:
            requested_urls.append(url)
            if url.endswith("/200000003062745"):
                return httpx.Response(
                    200, text=_SAMPLE_SR_HTML, request=httpx.Request("GET", url)
                )
            return httpx.Response(404, request=httpx.Request("GET", url))

        async def aclose(self) -> None:
            self.is_closed = True

    def _make_client(*a: object, **k: object) -> _FakeClient:
        nonlocal created_clients
        created_clients += 1
        return _FakeClient()

    try:
        with patch.object(mf.httpx, "AsyncClient", _make_client):
            # Plusieurs 404 hors périmètre (ex: NM1, IDF) : cachés négativement par poule
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003054368") == []
            )
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003054965") == []
            )
            # Re-demander ces mêmes poules : 0 appel réseau
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003054368") == []
            )
            # Le circuit global reste FERMÉ -> une poule du 63 est servie normalement
            assert mf._SPORTSREGIONS_STATE["unavailable_until"] == 0.0
            res = await mf.fetch_sportsregions_poule_rencontres(
                "200000003062745", competition_id="99"
            )
            assert len(res) == 1
            assert res[0]["competitionId"] == "99"

        assert created_clients == 1
        assert len(requested_urls) == 3
    finally:
        _reset_sportsregions()


@pytest.mark.asyncio
async def test_sportsregions_5xx_opens_cooldown_and_serves_cached_and_stale() -> None:
    _reset_sportsregions()
    calls = 0

    class _FakeClient:
        is_closed = False

        async def get(self, url: str) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(503, request=httpx.Request("GET", url))

        async def aclose(self) -> None:
            self.is_closed = True

    try:
        # Pré-charge une poule fraîche et une poule expirée (stale)
        now = mf.time.monotonic()
        fresh_item = [{"id": "fresh", "competitionId": ""}]
        stale_item = [{"id": "stale", "competitionId": ""}]
        mf._SPORTSREGIONS_CACHE["200000003062700"] = (now, fresh_item, 900.0)
        mf._SPORTSREGIONS_CACHE["200000003062701"] = (now - 1000.0, stale_item, 900.0)

        with patch.object(mf.httpx, "AsyncClient", lambda *a, **k: _FakeClient()):
            # 1 seul 503 ouvre immédiatement le circuit global
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003062744") == []
            )
            assert calls == 1
            calls_after_open = calls
            assert mf._SPORTSREGIONS_STATE["unavailable_until"] > mf.time.monotonic()

            # Autre poule inconnue : court-circuitée (0 appel réseau)
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003062746") == []
            )
            # Poule fraîche en cache : toujours servie malgré le circuit ouvert
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003062700")
                == fresh_item
            )
            # Poule expirée en cache : servie en stale-if-error malgré le circuit ouvert
            assert (
                await mf.fetch_sportsregions_poule_rencontres("200000003062701")
                == stale_item
            )
            assert calls == calls_after_open
    finally:
        _reset_sportsregions()


@pytest.mark.asyncio
async def test_sportsregions_singleflight_and_bounded_5xx_burst() -> None:
    _reset_sportsregions()
    calls = 0

    class _FakeClient:
        is_closed = False

        async def get(self, url: str) -> httpx.Response:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return httpx.Response(503, request=httpx.Request("GET", url))

        async def aclose(self) -> None:
            self.is_closed = True

    try:
        with patch.object(mf.httpx, "AsyncClient", lambda *a, **k: _FakeClient()):
            # 5 requêtes concurrentes pour la MÊME poule -> 1 seule requête réseau (singleflight)
            results = await asyncio.gather(
                *(
                    mf.fetch_sportsregions_poule_rencontres("200000003062744")
                    for _ in range(5)
                )
            )
            assert all(r == [] for r in results)
            assert calls == 1

            # Reset cooldown puis 5 poules distinctes en panne 503 -> Semaphore(2) borne à 2 appels, puis circuit ouvert
            mf._SPORTSREGIONS_STATE["unavailable_until"] = 0.0
            await asyncio.gather(
                *(
                    mf.fetch_sportsregions_poule_rencontres(str(200000003062750 + i))
                    for i in range(5)
                )
            )
            assert calls == 3
            assert mf._SPORTSREGIONS_STATE["unavailable_until"] > mf.time.monotonic()
    finally:
        _reset_sportsregions()


def test_poule_archive_persists_history_without_score_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ffbb_data_client.helpers import poule_archive as pa

    db_file = tmp_path / "poule_archive.db"
    monkeypatch.setenv("FFBB_ARCHIVE_DB_PATH", str(db_file))
    pa.close_archive()
    try:
        # Semaine 1 : Meilisearch renvoie J1 jouée
        j1 = {
            "id": "m1",
            "numero": "1",
            "numeroJournee": "1",
            "idPoule": "200000003054368",
            "competitionId": "100",
            "resultatEquipe1": "82",
            "resultatEquipe2": "74",
            "joue": 1,
            "nomEquipe1": "PARIS BASKET",
            "nomEquipe2": "LYON SO",
            "logoEquipe1": "logo1",
            "logoEquipe2": "logo2",
            "date_rencontre": "2026-11-07T20:00:00",
        }
        assert pa.archive_rencontres("200000003054368", [j1]) == 1

        # Semaine 3 : J1 sortie de la fenêtre, J2 arrive + une copie non jouée de J1 ne doit PAS écraser le score
        j1_unplayed = {
            **j1,
            "joue": 0,
            "resultatEquipe1": "",
            "resultatEquipe2": "",
            "date_rencontre": "1970-01-01T00:00:00",
        }
        j2 = {
            "id": "m2",
            "numero": "2",
            "numeroJournee": "2",
            "idPoule": "200000003054368",
            "competitionId": "100",
            "resultatEquipe1": "70",
            "resultatEquipe2": "65",
            "joue": 1,
            "nomEquipe1": "LYON SO",
            "nomEquipe2": "PARIS BASKET",
            "logoEquipe1": "logo2",
            "logoEquipe2": "logo1",
            "date_rencontre": "2026-11-14T20:00:00",
        }
        assert pa.archive_rencontres("200000003054368", [j1_unplayed, j2]) == 1

        loaded = pa.load_archived_rencontres("200000003054368")
        assert len(loaded) == 2
        by_j = {m["numeroJournee"]: m for m in loaded}
        assert by_j["1"]["joue"] == 1
        assert by_j["1"]["resultatEquipe1"] == "82"
        assert by_j["1"]["date_rencontre"] == "2026-11-07T20:00:00"
        assert by_j["2"]["resultatEquipe2"] == "65"
    finally:
        pa.close_archive()


def test_poule_archive_switches_path_after_close_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ffbb_data_client.helpers import poule_archive as pa

    failed_connection = MagicMock()
    failed_connection.close.side_effect = sqlite3.Error("close failed")
    monkeypatch.setattr(pa, "_CONN", failed_connection)
    monkeypatch.setattr(pa, "_CONN_PATH", "old.db")
    monkeypatch.setenv("FFBB_ARCHIVE_DB_PATH", str(tmp_path / "new.db"))
    caplog.set_level("DEBUG", logger=pa.__name__)

    connection = pa._get_connection()

    try:
        assert connection is not None
        assert pa._CONN is connection
        assert pa._CONN_PATH == str(tmp_path / "new.db")
        failed_connection.close.assert_called_once_with()
        assert "ancienne connexion SQLite" in caplog.text
    finally:
        pa.close_archive()


def test_poule_archive_close_failure_resets_state(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ffbb_data_client.helpers import poule_archive as pa

    failed_connection = MagicMock()
    failed_connection.close.side_effect = sqlite3.Error("close failed")
    monkeypatch.setattr(pa, "_CONN", failed_connection)
    monkeypatch.setattr(pa, "_CONN_PATH", "old.db")
    caplog.set_level("DEBUG", logger=pa.__name__)

    pa.close_archive()

    failed_connection.close.assert_called_once_with()
    assert pa._CONN is None
    assert pa._CONN_PATH is None
    assert "connexion SQLite d'archive impossible" in caplog.text


@pytest.mark.asyncio
async def test_sportsregions_half_open_allows_only_one_probe() -> None:
    _reset_sportsregions()
    calls = 0

    class _FakeClient:
        is_closed = False

        async def get(self, url: str) -> httpx.Response:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return httpx.Response(
                200, text=_SAMPLE_SR_HTML, request=httpx.Request("GET", url)
            )

        async def aclose(self) -> None:
            self.is_closed = True

    try:
        # Simule un cooldown qui vient d'expirer (mode half-open)
        mf._SPORTSREGIONS_STATE["unavailable_until"] = mf.time.monotonic() - 1.0
        with patch.object(mf.httpx, "AsyncClient", lambda *a, **k: _FakeClient()):
            await asyncio.gather(
                mf.fetch_sportsregions_poule_rencontres("200000003062744"),
                mf.fetch_sportsregions_poule_rencontres("200000003062745"),
                mf.fetch_sportsregions_poule_rencontres("200000003062746"),
            )
            assert calls == 1
            assert mf._SPORTSREGIONS_STATE["unavailable_until"] == 0.0
    finally:
        _reset_sportsregions()


def test_reset_host_waf_block() -> None:
    session = MagicMock()
    session.get.return_value = _blocked()
    make_http_request_with_retry("GET", URL, {}, cached_session=session)
    assert waf_blocked_hosts().get("bo.ffbb.com") is not None

    retry_utils.reset_host_waf_block(URL)
    assert waf_blocked_hosts().get("bo.ffbb.com") is None


def test_http_get_stops_on_waf_denial() -> None:
    from ffbb_data_client.helpers.http_requests_utils import http_get

    retry_utils.reset_waf_circuit()
    session = MagicMock()
    session.get.side_effect = [
        _blocked(),
        httpx.Response(200, json={"status": "ok"}, request=httpx.Request("GET", URL)),
    ]

    headers = {"user-agent": "BlockedBot/1.0"}
    response = http_get(URL, headers, cached_session=session)

    assert response.status_code == 403
    assert session.get.call_count == 1


@pytest.mark.asyncio
async def test_http_get_async_stops_on_waf_denial() -> None:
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

    assert response.status_code == 403
    assert session.get.await_count == 1


def test_sportsregions_cache_is_bounded_lru() -> None:
    import ffbb_data_client.helpers.meilisearch_fallback as mf

    _reset_sportsregions()
    try:
        for i in range(mf._SPORTSREGIONS_CACHE_MAX + 5):
            mf._set_sportsregions_cache(str(i), (1.0, [], 900.0))
        assert len(mf._SPORTSREGIONS_CACHE) == mf._SPORTSREGIONS_CACHE_MAX
        assert "0" not in mf._SPORTSREGIONS_CACHE
        assert str(mf._SPORTSREGIONS_CACHE_MAX + 4) in mf._SPORTSREGIONS_CACHE
    finally:
        _reset_sportsregions()


def test_watchdog_thresholds_scale_for_multiworker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ffbb_data_client import api

    monkeypatch.delenv("FFBB_WATCHDOG_MAX_RSS_MB", raising=False)
    monkeypatch.setattr(api.os, "getppid", lambda: 1)
    assert api._resolve_watchdog_thresholds_mb() == (360.0, 500.0)

    monkeypatch.setattr(api.os, "getppid", lambda: 42)
    assert api._resolve_watchdog_thresholds_mb() == (216.0, 300.0)

    # Worker uvicorn (multiprocessing.spawn) sous master PID 1 en conteneur Docker
    import multiprocessing

    monkeypatch.setattr(api.os, "getppid", lambda: 1)
    monkeypatch.setattr(multiprocessing, "parent_process", object)
    assert api._resolve_watchdog_thresholds_mb() == (216.0, 300.0)


@pytest.mark.asyncio
async def test_open_waf_circuit_skips_fallback_ua_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once WAF circuit is open, http_get/http_get_async must not rotate UAs or hit network."""
    import time

    from ffbb_data_client.helpers.http_requests_utils import http_get, http_get_async

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    retry_utils.reset_waf_circuit()

    class _FakeSyncClient:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, url: str, **kwargs):
            self.calls += 1
            return httpx.Response(
                403,
                headers={"content-type": "text/html"},
                text="<html><body>BunnyCDN blocked</body></html>",
                request=httpx.Request("GET", url),
            )

    class _FakeAsyncClient:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, **kwargs):
            self.calls += 1
            return httpx.Response(
                403,
                headers={"content-type": "text/html"},
                text="<html><body>BunnyCDN blocked</body></html>",
                request=httpx.Request("GET", url),
            )

    sync_client = _FakeSyncClient()
    async_client = _FakeAsyncClient()
    url = "https://waf-circuit-no-bypass.example.com/items/test"
    try:
        # Simulate already-open circuit
        retry_utils._waf_blocked_until["waf-circuit-no-bypass.example.com"] = (
            time.monotonic() + 30.0
        )
        r_sync = http_get(
            url,
            {"user-agent": "TestAgent/1.0"},
            cached_session=sync_client,  # type: ignore[arg-type]
        )
        assert r_sync.status_code == 403
        assert r_sync.headers.get("x-ffbb-waf-circuit") == "open"
        assert sync_client.calls == 0

        r_async = await http_get_async(
            url,
            {"user-agent": "TestAgent/1.0"},
            cached_session=async_client,  # type: ignore[arg-type]
        )
        assert r_async.status_code == 403
        assert r_async.headers.get("x-ffbb-waf-circuit") == "open"
        assert async_client.calls == 0
    finally:
        retry_utils.reset_waf_circuit()


@pytest.mark.asyncio
async def test_proxy_request_skips_ua_rotation_and_logs_waf_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """In Worker proxy mode, a BunnyCDN 403 must not trigger 4x UA retries or log spam."""
    from ffbb_data_client.helpers.http_requests_utils import http_get_async

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    retry_utils.reset_waf_circuit()
    proxy_url = "https://ffbb-directus-proxy.example.workers.dev/items/test"
    session = MagicMock()
    session.get = AsyncMock(
        return_value=httpx.Response(
            403,
            headers={"content-type": "text/html"},
            text="<html><body>BunnyCDN WAF</body></html>",
            request=httpx.Request("GET", proxy_url),
        )
    )

    try:
        with caplog.at_level("WARNING", logger="ffbb_data_client.utils.retry_utils"):
            resp = await http_get_async(
                proxy_url,
                {
                    "user-agent": "FFBB/2.4.1",
                    "X-FFBB-Proxy-Secret": "test-secret",
                },
                cached_session=session,
            )

        assert resp.status_code == 403
        assert session.get.await_count == 1
        assert (
            waf_blocked_hosts().get("ffbb-directus-proxy.example.workers.dev")
            is not None
        )
        waf_warnings = [
            rec for rec in caplog.records if "BunnyCDN WAF 403" in rec.getMessage()
        ]
        assert len(waf_warnings) == 1
    finally:
        retry_utils.reset_waf_circuit()


@pytest.mark.asyncio
async def test_direct_request_logs_waf_warning_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Le refus ouvre le disjoncteur sans nouvelle requête sortante."""
    from ffbb_data_client.helpers.http_requests_utils import http_get_async

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    retry_utils.reset_waf_circuit()
    direct_url = "https://api.ffbb.com/items/ffbbserver_competitions/1"
    session = MagicMock()
    session.get = AsyncMock(
        return_value=httpx.Response(
            403,
            headers={"content-type": "text/html"},
            text="<html><body>BunnyCDN WAF</body></html>",
            request=httpx.Request("GET", direct_url),
        )
    )

    try:
        with caplog.at_level("WARNING", logger="ffbb_data_client.utils.retry_utils"):
            resp = await http_get_async(
                direct_url,
                {"user-agent": "BlockedBot/1.0"},
                cached_session=session,
            )

        assert resp.status_code == 403
        assert session.get.await_count == 1
        assert waf_blocked_hosts().get("api.ffbb.com") is not None
        waf_warnings = [
            rec for rec in caplog.records if "BunnyCDN WAF 403" in rec.getMessage()
        ]
        assert len(waf_warnings) == 1
    finally:
        retry_utils.reset_waf_circuit()
