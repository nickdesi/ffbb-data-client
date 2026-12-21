import time

import pytest
from httpx import Request, Response

from ffbb_data_client.utils.rate_limiter import DirectusRateLimiter
from ffbb_data_client.utils.retry_utils import RetryConfig, calculate_delay


@pytest.mark.asyncio
async def test_directus_rate_limiter_acquire_release():
    limiter = DirectusRateLimiter(rate=10.0, burst=5, max_concurrency=2)
    t0 = time.monotonic()
    await limiter.acquire()
    limiter.release()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2


@pytest.mark.asyncio
async def test_directus_rate_limiter_cooldown_on_429():
    limiter = DirectusRateLimiter(rate=10.0, burst=2, max_concurrency=2)
    limiter.report_rate_limit(retry_after=0.5)
    t0 = time.monotonic()
    await limiter.acquire()
    limiter.release()
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.45


def test_calculate_delay_with_429_retry_after():
    config = RetryConfig(base_delay=1.0)
    req = Request("GET", "https://api.ffbb.com/test")
    resp_429 = Response(429, headers={"Retry-After": "4.0"}, request=req)
    delay = calculate_delay(0, config, resp_429)
    assert 4.0 <= delay <= 4.6


def test_calculate_delay_with_429_default_floor():
    config = RetryConfig(base_delay=1.0)
    req = Request("GET", "https://api.ffbb.com/test")
    resp_429 = Response(429, request=req)
    delay = calculate_delay(0, config, resp_429)
    # Floor delay for 429 is at least 2.5s
    assert delay >= 2.5


def test_directus_rate_limiter_adaptive_backoff_and_aimd_recovery():
    limiter = DirectusRateLimiter(rate=3.0, burst=3, max_concurrency=2)
    assert limiter.cooldown_remaining() == 0.0

    cd1 = limiter.report_rate_limit()
    assert 3.5 <= cd1 <= 4.5
    assert limiter._effective_rate == pytest.approx(1.5)
    assert limiter.cooldown_remaining() > 3.0

    cd2 = limiter.report_rate_limit()
    assert 7.0 <= cd2 <= 8.0
    assert limiter._effective_rate == pytest.approx(0.75)

    # Un Retry-After plus long est respecté sans raccourcir un cooldown existant
    cd3 = limiter.report_rate_limit(retry_after=25.0)
    assert 25.0 <= cd3 <= 26.0
    cd4 = limiter.report_rate_limit(retry_after=2.0)
    assert cd4 >= cd3 - 1.0

    # Plafond défensif sur un Retry-After aberrant
    cd5 = limiter.report_rate_limit(retry_after=9999.0)
    assert cd5 <= 121.0

    # Récupération AIMD progressive après succès
    limiter.report_success()
    assert limiter._consecutive_429 == 0
    assert limiter._effective_rate == pytest.approx(1.0)
    for _ in range(10):
        limiter.report_success()
    assert limiter._effective_rate == pytest.approx(3.0)


def test_parse_retry_after_and_exception_metadata():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    from ffbb_data_client.exceptions import FFBBRateLimitError
    from ffbb_data_client.helpers.http_requests_utils import _raise_for_status
    from ffbb_data_client.utils.retry_utils import parse_retry_after

    assert parse_retry_after({"Retry-After": "4"}) == pytest.approx(4.0)
    assert parse_retry_after({"retry-after": "2.5"}) == pytest.approx(2.5)
    assert parse_retry_after({"Retry-After": "0"}) is None
    assert parse_retry_after({"Retry-After": "-3"}) is None
    assert parse_retry_after({"Retry-After": "invalid"}) is None
    assert parse_retry_after({"Retry-After": "999"}) == pytest.approx(120.0)

    future = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=12), usegmt=True
    )
    parsed_date = parse_retry_after({"Retry-After": future})
    assert parsed_date is not None and 8.0 <= parsed_date <= 13.0

    req = Request("GET", "https://api.ffbb.com/items/test")
    resp = Response(429, headers={"Retry-After": "9"}, request=req)
    with pytest.raises(FFBBRateLimitError) as exc_info:
        _raise_for_status(resp)
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_rate_limiter_acquire_cancellation_does_not_leak_semaphore():
    import asyncio

    limiter = DirectusRateLimiter(rate=10.0, burst=2, max_concurrency=1)
    limiter.report_rate_limit(retry_after=5.0)

    # Cancel twice while sleeping on cooldown (exceeds max_concurrency=1)
    for _ in range(2):
        task = asyncio.create_task(limiter.acquire())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # Clear cooldown and verify semaphore was NOT leaked (acquire succeeds immediately)
    limiter._cooldown_until = 0.0
    limiter._tokens = 2.0
    await asyncio.wait_for(limiter.acquire(), timeout=0.5)
    limiter.release()


@pytest.mark.asyncio
async def test_singleflight_organisme_isolates_caller_cancellation():
    import asyncio

    from ffbb_data_client.server import cache as server_cache

    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    class _FakeClient:
        async def get_organisme_async(self, oid: int):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"id": oid, "nom": "Club Test"}

    server_cache._org_cache._cache.clear()
    client = _FakeClient()

    t1 = asyncio.create_task(server_cache.get_cached_organisme_async(client, 999991))
    await started.wait()
    t2 = asyncio.create_task(server_cache.get_cached_organisme_async(client, 999991))
    await asyncio.sleep(0.01)

    # Cancelling caller 1 must NOT abort the shared fetch for caller 2
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    release.set()
    res2 = await asyncio.wait_for(t2, timeout=1.0)
    assert res2 == {"id": 999991, "nom": "Club Test"}
    assert calls == 1


@pytest.mark.asyncio
async def test_poule_endpoint_fast_fails_during_directus_cooldown(
    monkeypatch: pytest.MonkeyPatch,
):
    from fastapi import Response as FastAPIResponse

    from ffbb_data_client.server.routers import poules as poules_router
    from ffbb_data_client.utils.rate_limiter import get_directus_rate_limiter

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    directus_called = False

    class FFBBDataClient:
        async def get_poule_async(self, poule_id: int, fields=None):
            nonlocal directus_called
            directus_called = True
            return None

    async def _fake_poule_meili(poule_id: int, competition_id=None):
        return {
            "id": str(poule_id),
            "nom": "Poule Fallback",
            "rencontres": [],
            "classements": [{"position": 1}],
        }

    limiter = get_directus_rate_limiter()
    old_until = limiter._cooldown_until
    try:
        limiter._cooldown_until = time.monotonic() + 30.0
        monkeypatch.setattr(poules_router, "get_client", lambda: FFBBDataClient())
        monkeypatch.setattr(
            "ffbb_data_client.helpers.meilisearch_fallback.poule_from_meilisearch",
            _fake_poule_meili,
        )

        resp = FastAPIResponse()
        data = await poules_router.get_poule(resp, poule_id=123456, competition_id=None)
        assert directus_called is False
        assert data["nom"] == "Poule Fallback"

        resp_cls = FastAPIResponse()
        cls_data = await poules_router.get_poule_classement(resp_cls, poule_id=123456)
        assert directus_called is False
        assert cls_data["count"] == 1
    finally:
        limiter._cooldown_until = old_until


@pytest.mark.asyncio
async def test_salle_resolution_coalesces_concurrent_requests():
    import asyncio
    from types import SimpleNamespace

    from ffbb_data_client.server import cache as server_cache
    from ffbb_data_client.server.routers import clubs as clubs_router

    calls = 0

    class _FakeClient:
        async def get_salle_async(self, sid: str):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return SimpleNamespace(
                libelle="Maison des Sports",
                adresse="Place des Bughes",
                codePostal="63000",
                ville="Clermont-Ferrand",
            )

    server_cache._salle_cache._cache.clear()
    client = _FakeClient()

    results = await asyncio.gather(
        *(
            clubs_router.resolve_exact_salle_address_async(
                client, salle_id="999888", org_id="9326"
            )
            for _ in range(10)
        )
    )
    assert calls == 1
    assert all("Maison des Sports" in r for r in results)


@pytest.mark.asyncio
async def test_asset_endpoint_etag_304_and_singleflight(
    monkeypatch: pytest.MonkeyPatch,
):
    import asyncio
    from unittest.mock import AsyncMock

    from starlette.requests import Request as StarletteRequest

    from ffbb_data_client.server.routers import assets as assets_router

    asset_uuid = "11111111-2222-3333-4444-555555555555"
    assets_router._asset_bytes_cache.pop(asset_uuid, None)
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    monkeypatch.setattr(assets_router, "_load_local_logo", lambda _cid: None)

    class _FakeApiClient:
        headers = {"user-agent": "FFBB/test"}
        async_cached_session = None

    class _FakeClient:
        api_ffbb_client = _FakeApiClient()

    async def _fake_http_get_async(url: str, headers: dict, cached_session=None):
        await asyncio.sleep(0.03)
        return Response(
            200,
            content=b"WEBP_BYTES",
            headers={"content-type": "image/webp"},
            request=Request("GET", url),
        )

    fake_get = AsyncMock(side_effect=_fake_http_get_async)
    monkeypatch.setattr(assets_router, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(
        "ffbb_data_client.helpers.http_requests_utils.http_get_async",
        fake_get,
    )

    def _make_req(if_none_match: str | None = None) -> StarletteRequest:
        raw_headers = []
        if if_none_match is not None:
            raw_headers.append((b"if-none-match", if_none_match.encode()))
        return StarletteRequest(
            {"type": "http", "method": "GET", "path": "/", "headers": raw_headers}
        )

    resps = await asyncio.gather(
        *(assets_router.get_asset(_make_req(), asset_id=asset_uuid) for _ in range(5))
    )
    assert fake_get.await_count == 1
    assert all(r.status_code == 200 and r.body == b"WEBP_BYTES" for r in resps)
    etag = resps[0].headers["ETag"]
    assert etag.startswith(f'"{asset_uuid}-') and etag.endswith('"')

    # Revalidation with matching ETag returns 304 Not Modified without body
    resp_304 = await assets_router.get_asset(
        _make_req(if_none_match=etag), asset_id=asset_uuid
    )
    assert resp_304.status_code == 304
    assert resp_304.body == b""
    fake_get.assert_awaited_once()

    # Updated bytes produce a different ETag so stale 304 is never returned
    assets_router._asset_bytes_cache[asset_uuid] = (b"WEBP_BYTES_V2", "image/webp")
    resp_v2 = await assets_router.get_asset(
        _make_req(if_none_match=etag), asset_id=asset_uuid
    )
    assert resp_v2.status_code == 200
    assert resp_v2.headers["ETag"] != etag


@pytest.mark.asyncio
async def test_asset_upstream_transient_errors_return_503_and_429(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from starlette.requests import Request as StarletteRequest

    from ffbb_data_client.exceptions import FFBBRateLimitError
    from ffbb_data_client.server.routers import assets as assets_router

    assets_router._asset_bytes_cache.clear()
    assets_router._asset_inflight.clear()
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    monkeypatch.setattr(assets_router, "_load_local_logo", lambda _cid: None)

    class _FakeClient:
        api_ffbb_client = type("C", (), {"headers": {}, "async_cached_session": None})()

    monkeypatch.setattr(assets_router, "get_client", lambda: _FakeClient())

    req = StarletteRequest(
        {"type": "http", "method": "GET", "path": "/", "headers": []}
    )
    asset_uuid = "22222222-3333-4444-5555-666666666666"

    monkeypatch.setattr(
        "ffbb_data_client.helpers.http_requests_utils.http_get_async",
        AsyncMock(side_effect=RuntimeError("upstream timeout")),
    )
    with pytest.raises(HTTPException) as exc_503:
        await assets_router.get_asset(req, asset_id=asset_uuid)
    assert exc_503.value.status_code == 503
    assert exc_503.value.headers == {"Cache-Control": "no-store"}

    monkeypatch.setattr(
        "ffbb_data_client.helpers.http_requests_utils.http_get_async",
        AsyncMock(side_effect=FFBBRateLimitError("429", retry_after=9.0)),
    )
    with pytest.raises(HTTPException) as exc_429:
        await assets_router.get_asset(req, asset_id=asset_uuid)
    assert exc_429.value.status_code == 429
    assert exc_429.value.headers is not None
    assert exc_429.value.headers["Retry-After"] == "9"


@pytest.mark.asyncio
async def test_pipeline_double_failure_returns_formatted_500(monkeypatch) -> None:
    from fastapi import HTTPException

    from ffbb_data_client.server.pipeline import DataSourcePipeline
    from ffbb_data_client.utils.rate_limiter import get_directus_rate_limiter

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    get_directus_rate_limiter()._cooldown_until = 0.0

    class FFBBDataClient:
        pass

    async def _fail_directus():
        raise RuntimeError("Directus down")

    async def _fail_meili():
        raise RuntimeError("Meilisearch down")

    with pytest.raises(HTTPException) as exc:
        await DataSourcePipeline.resolve(
            FFBBDataClient(),
            meilisearch_fn=_fail_meili,
            directus_fn=_fail_directus,
            error_context="Erreur test double panne",
        )
    assert exc.value.status_code == 500


@pytest.mark.asyncio
async def test_get_poule_and_classement_do_not_cache_meilisearch_fallback(
    monkeypatch,
) -> None:
    from unittest.mock import AsyncMock

    from fastapi import Response

    from ffbb_data_client.server.cache import (
        DEGRADED_CACHE_CONTROL,
        _poule_classement_cache,
        _poule_detail_cache,
    )
    from ffbb_data_client.server.routers import poules as poules_router
    from ffbb_data_client.utils.rate_limiter import get_directus_rate_limiter

    _poule_detail_cache.clear()
    _poule_classement_cache.clear()
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    get_directus_rate_limiter()._cooldown_until = 0.0

    directus_mock = AsyncMock(
        side_effect=[
            RuntimeError("Directus timeout"),
            {"id": "123", "nom": "Directus OK", "classements": [{"id": 1}]},
        ]
    )

    class _FakeClient:
        get_poule_async = directus_mock

    monkeypatch.setattr(poules_router, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(
        "ffbb_data_client.helpers.meilisearch_fallback.poule_from_meilisearch",
        AsyncMock(
            return_value={
                "id": "123",
                "nom": "Meili stale",
                "classements": [{"id": 99}],
            }
        ),
    )

    resp1 = Response()
    out1 = await poules_router.get_poule(resp1, poule_id=123, competition_id=None)
    assert out1["nom"] == "Meili stale"
    assert resp1.headers["Cache-Control"] == DEGRADED_CACHE_CONTROL

    # Second call must retry Directus because the fallback was not cached
    resp2 = Response()
    out2 = await poules_router.get_poule(resp2, poule_id=123, competition_id=None)
    assert out2["nom"] == "Directus OK"
    assert resp2.headers["Cache-Control"] != DEGRADED_CACHE_CONTROL
    assert directus_mock.await_count == 2


@pytest.mark.asyncio
async def test_rencontre_cache_key_isolates_directus_mode(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from fastapi import Response

    from ffbb_data_client.server.cache import _rencontre_detail_cache
    from ffbb_data_client.server.routers import rencontres as rencontres_router
    from ffbb_data_client.utils.rate_limiter import get_directus_rate_limiter

    _rencontre_detail_cache.clear()
    get_directus_rate_limiter()._cooldown_until = 0.0

    class FFBBDataClient:
        get_rencontre_async = AsyncMock(return_value={"id": "42", "source": "directus"})

    client = FFBBDataClient()
    monkeypatch.setattr(rencontres_router, "get_client", lambda: client)
    monkeypatch.setattr(
        "ffbb_data_client.helpers.meilisearch_fallback.rencontre_from_meilisearch",
        AsyncMock(return_value={"id": "42", "source": "meilisearch"}),
    )

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "0")
    out_meili = await rencontres_router.get_rencontre_detail(
        Response(), rencontre_id="42"
    )
    assert out_meili["source"] == "meilisearch"

    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    out_directus = await rencontres_router.get_rencontre_detail(
        Response(), rencontre_id="42"
    )
    assert out_directus["source"] == "directus"
