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
