"""
Retry utilities for FFBB Data Client.

This module provides retry logic with exponential backoff for HTTP requests,
along with configurable timeout management.
"""

import asyncio
import atexit
import os
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, cast
from urllib.parse import urlparse

import httpx
from httpx import Client, Response

from ..config import DIRECTUS_HOSTS, is_directus_explicitly_disabled, is_directus_url
from .rate_limiter import get_directus_rate_limiter
from .secure_logging import get_secure_logger

logger = get_secure_logger(__name__)

_DEFAULT_CLIENT: httpx.Client | None = None
_DEFAULT_ASYNC_CLIENT: httpx.AsyncClient | None = None
_DEFAULT_CLIENT_LOCK = threading.Lock()

# ⚡ Performance optimization: Connection limits to keep TLS sockets warm across calls
_POOL_LIMITS = httpx.Limits(max_keepalive_connections=50, max_connections=200)
_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _validate_url(url: str) -> str:
    """Validate, sanitize and reconstruct URL to prevent SSRF (CWE-918)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    parsed = urlparse(url.strip())
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.netloc:
        raise ValueError(f"Invalid URL target: '{url}'")
    path = parsed.path or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}{query}"


def get_configured_egress_proxy() -> str | None:
    """Retourne le proxy de sortie configuré (HTTP_PROXY / HTTPS_PROXY).

    Si REQUIRE_EGRESS_PROXY est activé (mode conteneur/production anti-fuite IP résidentielle)
    et qu'aucun proxy n'est présent, une exception bloquante est levée pour empêcher
    toute requête directe non masquée vers l'API FFBB.
    """
    proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None
    if not proxy and os.getenv("REQUIRE_EGRESS_PROXY", "0") in (
        "1",
        "true",
        "yes",
        "on",
    ):
        raise RuntimeError(
            "CRITICAL SECURITY: REQUIRE_EGRESS_PROXY est actif mais aucun HTTP_PROXY/HTTPS_PROXY "
            "n'est configuré. Requête directe vers l'API FFBB avortée pour protéger l'IP résidentielle."
        )
    return proxy


def _get_default_client() -> httpx.Client:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None or _DEFAULT_CLIENT.is_closed:
        with _DEFAULT_CLIENT_LOCK:
            if _DEFAULT_CLIENT is None or _DEFAULT_CLIENT.is_closed:
                proxy = get_configured_egress_proxy()
                _DEFAULT_CLIENT = httpx.Client(limits=_POOL_LIMITS, proxy=proxy)
    return _DEFAULT_CLIENT


async def _get_default_async_client() -> httpx.AsyncClient:
    global _DEFAULT_ASYNC_CLIENT
    if _DEFAULT_ASYNC_CLIENT is None or _DEFAULT_ASYNC_CLIENT.is_closed:
        proxy = get_configured_egress_proxy()
        _DEFAULT_ASYNC_CLIENT = httpx.AsyncClient(limits=_POOL_LIMITS, proxy=proxy)
    return _DEFAULT_ASYNC_CLIENT


def close_default_clients() -> None:
    """Close module-level fallback clients synchronously."""
    global _DEFAULT_CLIENT, _DEFAULT_ASYNC_CLIENT
    if _DEFAULT_CLIENT is not None and not _DEFAULT_CLIENT.is_closed:
        _DEFAULT_CLIENT.close()
    _DEFAULT_CLIENT = None
    _DEFAULT_ASYNC_CLIENT = None


async def aclose_default_clients() -> None:
    """Close module-level fallback clients asynchronously."""
    global _DEFAULT_CLIENT, _DEFAULT_ASYNC_CLIENT
    if _DEFAULT_ASYNC_CLIENT is not None and not _DEFAULT_ASYNC_CLIENT.is_closed:
        await _DEFAULT_ASYNC_CLIENT.aclose()
    if _DEFAULT_CLIENT is not None and not _DEFAULT_CLIENT.is_closed:
        _DEFAULT_CLIENT.close()
    _DEFAULT_CLIENT = None
    _DEFAULT_ASYNC_CLIENT = None


atexit.register(close_default_clients)


class RetryConfig:
    """
    Configuration for retry behavior.

    Attributes:
        max_attempts: Maximum number of retry attempts.
        base_delay: Base delay in seconds between retries.
        max_delay: Maximum delay between retries.
        backoff_factor: Exponential backoff multiplier.
        jitter: Whether to add random jitter to delays.
        retry_on_status_codes: HTTP status codes to retry on.
        retry_on_exceptions: Exception types to retry on.
    """

    def __init__(
        self,
        max_attempts: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 60.0,
        backoff_factor: float = 2.0,
        jitter: bool = True,
        retry_on_status_codes: list[int] | None = None,
        retry_on_exceptions: tuple[type[Exception], ...] | None = None,
    ) -> None:
        """
        Initialize retry configuration.

        Args:
            max_attempts: Maximum number of retry attempts.
            base_delay: Base delay in seconds between retries.
            max_delay: Maximum delay between retries.
            backoff_factor: Exponential backoff multiplier.
            jitter: Whether to add random jitter to delays.
            retry_on_status_codes: HTTP status codes to retry on.
            retry_on_exceptions: Exception types to retry on.
        """
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.backoff_factor = backoff_factor
        self.jitter = jitter
        self.retry_on_status_codes = retry_on_status_codes or [
            429,
            500,
            502,
            503,
            504,
        ]
        self.retry_on_exceptions = retry_on_exceptions or (
            httpx.RequestError,
            ConnectionError,
            TimeoutError,
        )


class TimeoutConfig:
    """
    Configuration for timeout behavior.

    Attributes:
        connect_timeout: Connection timeout in seconds.
        read_timeout: Read timeout in seconds.
        total_timeout: Total request timeout in seconds.
    """

    def __init__(
        self,
        connect_timeout: float = 10.0,
        read_timeout: float = 30.0,
        total_timeout: float | None = None,
    ) -> None:
        """
        Initialize timeout configuration.

        Args:
            connect_timeout: Connection timeout in seconds.
            read_timeout: Read timeout in seconds.
            total_timeout: Total request timeout in seconds (overrides connect+read if set).
        """
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.total_timeout = total_timeout or (connect_timeout + read_timeout)

    def to_httpx(self) -> httpx.Timeout:
        """Build an HTTPX timeout preserving phase-specific limits."""
        return httpx.Timeout(
            self.total_timeout,
            connect=self.connect_timeout,
            read=self.read_timeout,
            write=self.read_timeout,
            pool=self.connect_timeout,
        )


# Default configurations
DEFAULT_RETRY_CONFIG = RetryConfig()
DEFAULT_TIMEOUT_CONFIG = TimeoutConfig()


def parse_retry_after(headers: Any, max_seconds: float = 120.0) -> float | None:
    """Parse numeric or HTTP-date Retry-After header into seconds."""
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    raw_str = str(raw).strip()
    if not raw_str:
        return None
    try:
        seconds = float(raw_str)
    except (ValueError, TypeError):
        try:
            dt = parsedate_to_datetime(raw_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = (dt - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    if seconds <= 0:
        return None
    return min(seconds, max_seconds)


def calculate_delay(
    attempt: int,
    config: RetryConfig,
    response: Response | None = None,
) -> float:
    """
    Calculate delay for the given retry attempt.

    Args:
        attempt: Current attempt number (0-based).
        config: Retry configuration.
        response: Optional HTTP response to extract Retry-After header.

    Returns:
        Delay in seconds.
    """
    # ⚡ Gestion intelligente HTTP 429 (Too Many Requests)
    if response is not None and getattr(response, "status_code", None) == 429:
        retry_after = parse_retry_after(getattr(response, "headers", None))
        if retry_after is not None and retry_after > 0:
            return retry_after + secrets.SystemRandom().uniform(0.1, 0.5)

        # Délai plancher de 3.0s pour laisser expirer la fenêtre de rate-limiting CDN
        base_429 = max(3.0, config.base_delay * 3.0)
        delay = base_429 * (config.backoff_factor**attempt)
        delay = min(delay, config.max_delay)
        if config.jitter:
            jitter_range = delay * 0.2
            delay += secrets.SystemRandom().uniform(-jitter_range, jitter_range)
        return max(2.5, delay)

    delay = config.base_delay * (config.backoff_factor**attempt)
    delay = min(delay, config.max_delay)

    if config.jitter:
        # Add random jitter (±25% of delay)
        jitter_range = delay * 0.25
        delay += secrets.SystemRandom().uniform(-jitter_range, jitter_range)
        delay = max(0.1, delay)  # Minimum 100ms delay

    return delay


def _is_bunnycdn_block(response: Any) -> bool:
    """Distingue un 403 BunnyCDN (WAF/HTML) d'un 403 Directus (JSON).

    BunnyCDN renvoie une page HTML (content-type text/html, marqueur
    "bunnycdn" ou document "<html") quand le User-Agent n'est pas whitelisté.
    Directus renvoie du JSON avec le code FORBIDDEN.
    Défensif : retourne False si la réponse est un Mock incomplet (tests).
    """
    if response is None:
        return False
    try:
        headers = getattr(response, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            content_type = headers.get("content-type", "")
            if isinstance(content_type, str) and "text/html" in content_type.lower():
                return True
    except Exception:
        # Ignore les erreurs d'inspection d'en-tête (ex: mocks partiels en tests)
        pass
    try:
        body = getattr(response, "text", "")
        if isinstance(body, str):
            lowered = body.lower()
            if "bunnycdn" in lowered:
                return True
            stripped = body.strip().lower()
            return stripped.startswith("<!doctype") or stripped.startswith("<html")
    except Exception:
        # Ignore les erreurs d'extraction de corps de réponse (ex: mocks partiels ou payloads binaires)
        pass
    return False


# Disjoncteur WAF : un 403 BunnyCDN coupe l'hôte pendant le cooldown (zéro requête sortante).
_WAF_COOLDOWN_SECONDS = float(os.getenv("FFBB_WAF_COOLDOWN_SECONDS", "30"))
_waf_blocked_until: dict[str, float] = {}
_waf_last_log_at: dict[str, float] = {}


def waf_blocked_hosts() -> dict[str, int]:
    """Hôtes actuellement coupés par le disjoncteur WAF → secondes restantes."""
    now = time.monotonic()
    return {h: int(t - now) for h, t in _waf_blocked_until.items() if t > now}


def reset_waf_circuit() -> None:
    _waf_blocked_until.clear()
    _waf_last_log_at.clear()


def reset_host_waf_block(url_or_host: str) -> None:
    """Clear WAF circuit breaker for a specific host (used during fallback UA retry)."""
    host = urlparse(url_or_host).netloc if "://" in url_or_host else url_or_host
    _waf_blocked_until.pop(host, None)


def _is_waf_short_circuit(response: Any) -> bool:
    """Return True if *response* is a synthetic 403 emitted by the open WAF circuit."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return False
    try:
        return bool(headers.get("x-ffbb-waf-circuit") == "open")
    except Exception:
        return False


def _waf_short_circuit(method: str, url: str) -> Response | None:
    host = urlparse(url).netloc
    until = _waf_blocked_until.get(host)
    if until is None:
        return None
    if time.monotonic() >= until:
        # Demi-ouvert : la prochaine requête sonde à nouveau l'hôte.
        _waf_blocked_until.pop(host, None)
        return None
    return Response(
        403,
        headers={
            "content-type": "text/html",
            "x-ffbb-waf-circuit": "open",
        },
        text="<html><body>BunnyCDN WAF circuit open</body></html>",
        request=httpx.Request(method, url),
    )


def _waf_record(response: Response, url: str) -> None:
    if (
        response.status_code != 403
        or _is_waf_short_circuit(response)
        or not _is_bunnycdn_block(response)
    ):
        return
    host = urlparse(url).netloc
    now = time.monotonic()
    last_logged = _waf_last_log_at.get(host)
    if host not in _waf_blocked_until and (
        last_logged is None or (now - last_logged) >= _WAF_COOLDOWN_SECONDS
    ):
        logger.warning(
            "BunnyCDN WAF 403 sur %s : hôte coupé %ss", host, int(_WAF_COOLDOWN_SECONDS)
        )
        _waf_last_log_at[host] = now
    _waf_blocked_until[host] = now + _WAF_COOLDOWN_SECONDS


def should_retry(
    attempt: int,
    response: Response | None,
    exception: Exception | None,
    config: RetryConfig,
) -> bool:
    """
    Determine if a request should be retried.

    Args:
        attempt: Current attempt number (0-based).
        response: HTTP response (if any).
        exception: Exception that occurred (if any).
        config: Retry configuration.

    Returns:
        True if request should be retried.
    """
    # Retry on exceptions
    if exception and isinstance(exception, config.retry_on_exceptions):
        return True

    # Retry on specific status codes
    if (
        response
        and hasattr(response, "status_code")
        and response.status_code in config.retry_on_status_codes
    ):
        # 403: never retry (neither BunnyCDN WAF blocks nor Directus permission errors)
        if response.status_code == 403:
            return False
        return True

    return False


def execute_with_retry(
    func: Callable[..., Response],
    *args: Any,
    config: RetryConfig = DEFAULT_RETRY_CONFIG,
    timeout_config: TimeoutConfig = DEFAULT_TIMEOUT_CONFIG,
    **kwargs: Any,
) -> Response:
    """
    Execute a function with retry logic.

    Args:
        func: Function to execute (should return a Response object).
        *args: Positional arguments for the function.
        config: Retry configuration.
        timeout_config: Timeout configuration.
        **kwargs: Keyword arguments for the function.

    Returns:
        The HTTP response.

    Raises:
        Exception: The last exception if all retries are exhausted.
    """
    last_exception: Exception | None = None

    # Update timeout in kwargs if not already set
    if "timeout" not in kwargs:
        kwargs["timeout"] = timeout_config.to_httpx()

    for attempt in range(config.max_attempts):
        try:
            response = func(*args, **kwargs)

            # Check if we should retry based on response
            if should_retry(attempt, response, None, config):
                if attempt < config.max_attempts - 1:
                    delay = calculate_delay(attempt, config, response)
                    time.sleep(delay)
                    continue

            return response

        except (
            httpx.RequestError,
            ConnectionError,
            TimeoutError,
            OSError,
        ) as e:
            last_exception = e

            # Check if we should retry based on exception
            if should_retry(attempt, None, e, config):
                if attempt < config.max_attempts - 1:
                    delay = calculate_delay(attempt, config)
                    time.sleep(delay)
                    continue
            # Don't retry this type of exception
            raise

    # All retries exhausted
    if last_exception:
        raise last_exception

    # This should never happen, but just in case
    raise RuntimeError("Retry logic failed unexpectedly")


def make_http_request_with_retry(
    method: str,
    url: str,
    headers: dict[str, str],
    data: dict[str, Any] | None = None,
    cached_session: Client | None = None,
    retry_config: RetryConfig = DEFAULT_RETRY_CONFIG,
    timeout_config: TimeoutConfig = DEFAULT_TIMEOUT_CONFIG,
    debug: bool = False,
    bypass_waf_circuit: bool = False,
) -> Response:
    """
    Make an HTTP request with retry logic.

    Args:
        method: HTTP method ('GET', 'POST', etc.).
        url: Request URL.
        headers: Request headers.
        data: Request data (for POST requests).
        cached_session: Cached session to use.
        retry_config: Retry configuration.
        timeout_config: Timeout configuration.
        debug: Whether to enable debug logging.
        bypass_waf_circuit: Skip short-circuit check (used for isolated UA probes).

    Returns:
        HTTP response.
    """

    url = _validate_url(url)
    if (
        not bypass_waf_circuit
        and (blocked := _waf_short_circuit(method, url)) is not None
    ):
        return blocked

    is_raw_directus = any(h in url for h in DIRECTUS_HOSTS)
    is_directus = is_directus_url(url)
    if is_directus and is_directus_explicitly_disabled():
        raise RuntimeError(
            "Directus HTTP calls are disabled (FFBB_ENABLE_DIRECTUS=0). "
            "Request aborted to avoid BunnyCDN WAF traffic."
        )
    if is_raw_directus and os.getenv("REQUIRE_EGRESS_PROXY", "0") in (
        "1",
        "true",
        "yes",
        "on",
    ):
        if not get_configured_egress_proxy():
            raise RuntimeError(
                "CRITICAL SECURITY FAIL-CLOSED: REQUIRE_EGRESS_PROXY est actif mais aucun HTTP_PROXY "
                "n'est configuré. Requête vers api.ffbb.com avortée pour protéger l'IP résidentielle."
            )

    limiter = get_directus_rate_limiter() if is_directus else None

    def _make_request(**_kwargs: Any) -> Response:
        if debug:
            logger.debug(f"Making {method} request to {url}")

        if cached_session:
            session = cached_session
        else:
            session = _get_default_client()

        if limiter:
            limiter.acquire_sync()
        try:
            if (
                not bypass_waf_circuit
                and (blocked := _waf_short_circuit(method, url)) is not None
            ):
                return blocked

            if method.upper() == "GET":
                resp = session.get(
                    url, headers=headers, timeout=timeout_config.to_httpx()
                )
            elif method.upper() == "POST":
                resp = session.post(
                    url,
                    headers=headers,
                    json=data,
                    timeout=timeout_config.to_httpx(),
                )
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")

            _waf_record(resp, url)

            status = getattr(resp, "status_code", None)
            if limiter:
                if status == 429:
                    limiter.report_rate_limit(parse_retry_after(resp.headers))
                elif isinstance(status, int) and status < 500 and status != 403:
                    limiter.report_success()

            return resp
        finally:
            if limiter:
                limiter.release_sync()

    response = execute_with_retry(
        _make_request, config=retry_config, timeout_config=timeout_config
    )
    _waf_record(response, url)
    return response


async def execute_with_retry_async(
    func: Callable[..., Any],
    *args: Any,
    config: RetryConfig = DEFAULT_RETRY_CONFIG,
    timeout_config: TimeoutConfig = DEFAULT_TIMEOUT_CONFIG,
    **kwargs: Any,
) -> Any:
    """
    Execute an async function with retry logic.

    Args:
        func: Async function to execute.
        *args: Positional arguments for the function.
        config: Retry configuration.
        timeout_config: Timeout configuration.
        **kwargs: Keyword arguments for the function.

    Returns:
        The result of the function.

    Raises:
        Exception: The last exception if all retries are exhausted.
    """
    last_exception: Exception | None = None

    # Update timeout in kwargs if not already set
    if "timeout" not in kwargs:
        kwargs["timeout"] = timeout_config.to_httpx()

    for attempt in range(config.max_attempts):
        try:
            response = await func(*args, **kwargs)

            # Check if we should retry based on response
            if should_retry(
                attempt,
                response if isinstance(response, Response) else None,
                None,
                config,
            ):
                if attempt < config.max_attempts - 1:
                    delay = calculate_delay(
                        attempt,
                        config,
                        response if isinstance(response, Response) else None,
                    )
                    await asyncio.sleep(delay)
                    continue

            return response

        except (
            httpx.RequestError,
            ConnectionError,
            TimeoutError,
            OSError,
        ) as e:
            last_exception = e

            # Check if we should retry based on exception
            if should_retry(attempt, None, e, config):
                if attempt < config.max_attempts - 1:
                    delay = calculate_delay(attempt, config)
                    await asyncio.sleep(delay)
                    continue
            # Don't retry this type of exception
            raise

    # All retries exhausted
    if last_exception:
        raise last_exception

    # This should never happen, but just in case
    raise RuntimeError("Retry logic failed unexpectedly")


async def make_http_request_with_retry_async(
    method: str,
    url: str,
    headers: dict[str, str],
    data: dict[str, Any] | None = None,
    cached_session: httpx.AsyncClient | None = None,
    retry_config: RetryConfig = DEFAULT_RETRY_CONFIG,
    timeout_config: TimeoutConfig = DEFAULT_TIMEOUT_CONFIG,
    debug: bool = False,
    bypass_waf_circuit: bool = False,
) -> Response:
    """
    Make an async HTTP request with retry logic.

    Args:
        method: HTTP method ('GET', 'POST', etc.).
        url: Request URL.
        headers: Request headers.
        data: Request data (for POST requests).
        cached_session: Async cached session to use.
        retry_config: Retry configuration.
        timeout_config: Timeout configuration.
        debug: Whether to enable debug logging.
        bypass_waf_circuit: Skip short-circuit check (used for isolated UA probes).

    Returns:
        HTTP response.
    """

    url = _validate_url(url)
    if (
        not bypass_waf_circuit
        and (blocked := _waf_short_circuit(method, url)) is not None
    ):
        return blocked

    is_raw_directus = any(h in url for h in DIRECTUS_HOSTS)
    is_directus = is_directus_url(url)
    if is_directus and is_directus_explicitly_disabled():
        raise RuntimeError(
            "Directus HTTP calls are disabled (FFBB_ENABLE_DIRECTUS=0). "
            "Request aborted to avoid BunnyCDN WAF traffic."
        )
    if is_raw_directus and os.getenv("REQUIRE_EGRESS_PROXY", "0") in (
        "1",
        "true",
        "yes",
        "on",
    ):
        if not get_configured_egress_proxy():
            raise RuntimeError(
                "CRITICAL SECURITY FAIL-CLOSED: REQUIRE_EGRESS_PROXY est actif mais aucun HTTP_PROXY "
                "n'est configuré. Requête vers api.ffbb.com avortée pour protéger l'IP résidentielle."
            )

    limiter = get_directus_rate_limiter() if is_directus else None

    async def _make_request(**_kwargs: Any) -> Response:
        if debug:
            logger.debug(f"Making async {method} request to {url}")

        session: httpx.AsyncClient
        if cached_session:
            session = cached_session
        else:
            session = await _get_default_async_client()

        if limiter:
            await limiter.acquire()
        try:
            if (
                not bypass_waf_circuit
                and (blocked := _waf_short_circuit(method, url)) is not None
            ):
                return blocked

            if method.upper() == "GET":
                resp = await session.get(
                    url, headers=headers, timeout=timeout_config.to_httpx()
                )
            elif method.upper() == "POST":
                resp = await session.post(
                    url,
                    headers=headers,
                    json=data,
                    timeout=timeout_config.to_httpx(),
                )
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")

            _waf_record(resp, url)

            status = getattr(resp, "status_code", None)
            if limiter:
                if status == 429:
                    limiter.report_rate_limit(parse_retry_after(resp.headers))
                elif isinstance(status, int) and status < 500 and status != 403:
                    limiter.report_success()

            return resp
        finally:
            if limiter:
                limiter.release()

    response = cast(
        Response,
        await execute_with_retry_async(
            _make_request, config=retry_config, timeout_config=timeout_config
        ),
    )
    _waf_record(response, url)
    return response


# Convenience functions for backward compatibility
def get_default_retry_config() -> RetryConfig:
    """Get default retry configuration."""
    return DEFAULT_RETRY_CONFIG


def get_default_timeout_config() -> TimeoutConfig:
    """Get default timeout configuration."""
    return DEFAULT_TIMEOUT_CONFIG


def create_custom_retry_config(
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
) -> RetryConfig:
    """
    Create a custom retry configuration.

    Args:
        max_attempts: Maximum number of retry attempts.
        base_delay: Base delay in seconds.
        max_delay: Maximum delay in seconds.

    Returns:
        Custom retry configuration.
    """
    return RetryConfig(
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
    )


def create_custom_timeout_config(
    connect_timeout: float = 10.0,
    read_timeout: float = 30.0,
) -> TimeoutConfig:
    """
    Create a custom timeout configuration.

    Args:
        connect_timeout: Connection timeout in seconds.
        read_timeout: Read timeout in seconds.

    Returns:
        Custom timeout configuration.
    """
    return TimeoutConfig(
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )
