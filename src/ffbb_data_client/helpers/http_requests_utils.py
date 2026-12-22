from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from urllib.parse import urlencode, urlparse

try:
    import orjson  # type: ignore

    _JSON_LOADS = orjson.loads
except ImportError:
    try:
        import ujson  # type: ignore

        _JSON_LOADS = ujson.loads
    except ImportError:
        _JSON_LOADS = json.loads

import httpx
from httpx import Client, Response

from ..exceptions import (
    FFBBAuthenticationError,
    FFBBHTTPError,
    FFBBNotFoundError,
    FFBBRateLimitError,
    FFBBResponseValidationError,
    FFBBServerError,
    FFBBTransportError,
)
from ..utils.retry_utils import (
    RetryConfig,
    TimeoutConfig,
    _is_bunnycdn_block,
    _is_waf_short_circuit,
    make_http_request_with_retry,
    make_http_request_with_retry_async,
    parse_retry_after,
)
from ..utils.retry_utils import close_default_clients as _close_shared_clients
from ..utils.secure_logging import get_secure_logger

logger = get_secure_logger(__name__)


# _is_bunnycdn_block is imported from ..utils.retry_utils to avoid duplication and import cycles


def _raise_for_status(response: Response) -> None:
    """Translate HTTPX status failures into stable public SDK exceptions."""
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = response.status_code
        exception_type: type[FFBBHTTPError]
        if status_code == 404:
            exception_type = FFBBNotFoundError
            message = f"FFBB service returned HTTP {status_code}"
        elif status_code in (401, 403):
            exception_type = FFBBAuthenticationError
            if status_code == 403 and _is_bunnycdn_block(response):
                message = (
                    "FFBB access blocked by CDN (403 BunnyCDN WAF). "
                    "Directus unreachable from this IP; use Meilisearch-backed data."
                )
            else:
                message = (
                    f"FFBB access denied by Directus (HTTP {status_code}). "
                    "Probable cause: archived-season item or restricted field. "
                    "Use filter listing or a current-season id."
                )
        elif status_code == 429:
            retry_after = parse_retry_after(getattr(response, "headers", None))
            raise FFBBRateLimitError(
                f"FFBB service returned HTTP {status_code}",
                status_code,
                retry_after=retry_after,
            ) from exc
        elif status_code >= 500:
            exception_type = FFBBServerError
            message = f"FFBB service returned HTTP {status_code}"
        else:
            exception_type = FFBBHTTPError
            message = f"FFBB service returned HTTP {status_code}"
        raise exception_type(message, status_code) from exc


_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _is_proxy_request(headers: dict[str, str]) -> bool:
    """Return True when the request targets the Cloudflare Worker Directus proxy."""
    return any(k.lower() == "x-ffbb-proxy-secret" for k in headers)


def _sanitize_url(url: str) -> str:
    """Validate, sanitize and reconstruct URL target to prevent SSRF (CWE-918)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    parsed = urlparse(url.strip())
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.netloc:
        raise ValueError(
            f"Invalid URL target: '{url}' - only HTTP and HTTPS protocols with a valid hostname are allowed"
        )
    path = parsed.path or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}{query}"


def close_default_clients() -> None:
    """Ferme le pool de clients partagé (délégué à retry_utils)."""
    _close_shared_clients()


_token_refresh_locks: dict[int, asyncio.Lock] = {}


def _get_token_refresh_lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    lock = _token_refresh_locks.get(loop_id)
    if lock is None:
        if len(_token_refresh_locks) > 8:
            _token_refresh_locks.clear()
        lock = asyncio.Lock()
        _token_refresh_locks[loop_id] = lock
    return lock


async def _handle_token_refresh_async(
    url: str, headers: dict[str, str], debug: bool = False
) -> bool:
    """Non-blocking token refresh with single-flight coalescing per event loop."""
    if "Authorization" not in headers:
        return False
    original_auth = headers.get("Authorization")
    async with _get_token_refresh_lock():
        # Si une coroutine concurrente a déjà rafraîchi ce même dict d'en-têtes,
        # inutile de relancer un appel réseau.
        if headers.get("Authorization") != original_auth:
            return True
        return await asyncio.to_thread(_handle_token_refresh, url, headers, debug)


def _handle_token_refresh(
    url: str, headers: dict[str, str], debug: bool = False
) -> bool:
    """
    Tente de rafraîchir les tokens de la FFBB via TokenManager.
    Met à jour l'en-tête 'Authorization' dans le dictionnaire headers.
    """
    if "Authorization" not in headers:
        return False
    try:
        if debug:
            logger.info(
                "Détection d'une erreur 401/403 de sécurité. Tentative de rafraîchissement automatique du token..."
            )

        from ..utils.token_manager import TokenManager

        tokens = TokenManager.get_tokens(use_cache=False)

        if "meilisearch" in url.lower():
            new_token = tokens.meilisearch_token
        else:
            new_token = tokens.api_token

        headers["Authorization"] = f"Bearer {new_token}"
        if debug:
            logger.info(
                "Le token a été rafraîchi et mis à jour dynamiquement dans les headers."
            )
        return True
    except Exception as e:
        logger.error(f"Échec du rafraîchissement automatique du token : {e}")
        return False


def to_json_from_response(response: Response) -> Any:
    """
    Converts the HTTP response to a JSON dictionary.

    Args:
        response (Response): The HTTP response.

    Returns:
        Any: Parsed JSON payload (dict, list, etc.).
    """
    # Fast path: parse raw bytes directly via _JSON_LOADS to bypass UTF-8 decoding overhead
    try:
        return _JSON_LOADS(response.content)
    except Exception:
        pass

    data_str = response.text.strip()

    try:
        return _JSON_LOADS(data_str)
    except Exception:
        # Fallback to sanitizing trailing commas before re-attempting JSON parsing
        pass

    if data_str.endswith(","):
        data_str = data_str[:-1]

    data_str = data_str.replace("][", ",")
    data_str = data_str.replace("KO", "")

    if data_str.startswith('""'):
        data_str = data_str[2:]

    try:
        return _JSON_LOADS(data_str)
    except Exception as e:
        logger.warning(f"Error in to_json_from_response: {e}")
        try:
            return response.json()
        except Exception as fallback_error:
            raise FFBBResponseValidationError(
                "FFBB service returned invalid JSON"
            ) from fallback_error


def http_get(
    url: str,
    headers: dict[str, str],
    debug: bool = False,
    cached_session: Client | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Response:
    """
    Performs an HTTP GET request with retry logic.

    Args:
        url (str): The URL of the request.
        headers (Dict[str, str]): The headers of the request.
        debug (bool): Whether to enable debug mode or not. Default is False.
        cached_session (CachedSession): Cached session to use. Default is None.
        timeout (int): The timeout value in seconds. Default is 20.
        retry_config (RetryConfig): Retry configuration. Default is None.
        timeout_config (TimeoutConfig): Timeout configuration. Default is None.

    Returns:
        Response: The HTTP response.
    """
    url = _sanitize_url(url)
    start_time: float = 0.0
    if debug:
        logger.debug(f"Making GET request to {url}")
        start_time = time.time()

    t_config = timeout_config or TimeoutConfig(total_timeout=timeout)
    r_config = retry_config or RetryConfig(max_attempts=1)

    response = make_http_request_with_retry(
        "GET",
        url,
        headers,
        cached_session=cached_session,
        retry_config=r_config,
        timeout_config=t_config,
        debug=debug,
    )

    if (
        response.status_code == 403
        and _is_bunnycdn_block(response)
        and not _is_waf_short_circuit(response)
        and not _is_proxy_request(headers)
    ):
        from ..config import FALLBACK_USER_AGENTS
        from ..utils.retry_utils import reset_host_waf_block

        current_ua = headers.get("user-agent") or headers.get("User-Agent", "")
        for fallback_ua in FALLBACK_USER_AGENTS:
            if fallback_ua == current_ua:
                continue
            headers_copy = dict(headers)
            headers_copy["user-agent"] = fallback_ua
            if "User-Agent" in headers_copy:
                del headers_copy["User-Agent"]
            fallback_resp = make_http_request_with_retry(
                "GET",
                url,
                headers_copy,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
                bypass_waf_circuit=True,
            )
            if fallback_resp.status_code == 200 or not _is_bunnycdn_block(
                fallback_resp
            ):
                headers["user-agent"] = fallback_ua
                if "User-Agent" in headers:
                    del headers["User-Agent"]
                reset_host_waf_block(url)
                response = fallback_resp
                break

    if (
        response.status_code in (401, 403)
        and "Authorization" in headers
        and not _is_bunnycdn_block(response)
    ):
        if _handle_token_refresh(url, headers, debug):
            response = make_http_request_with_retry(
                "GET",
                url,
                headers,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
            )

    if debug:
        end_time = time.time()
        logger.debug(f"GET request to {url} took {end_time - start_time} seconds.")
        logger.debug(f"GET response: {response.text}")

    return response


def http_post(
    url: str,
    headers: dict[str, str],
    data: dict[str, Any] | None = None,
    debug: bool = False,
    cached_session: Client | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Response:
    """
    Performs an HTTP POST request with retry logic.

    Args:
        url (str): The URL of the request.
        headers (Dict[str, str]): The headers of the request.
        data (Dict[str, Any]): The data of the request.
        debug (bool): Whether to enable debug mode or not. Default is False.
        cached_session (CachedSession): Cached session to use. Default is None.
        timeout (int): The timeout value in seconds. Default is 20.
        retry_config (RetryConfig): Retry configuration. Default is None.
        timeout_config (TimeoutConfig): Timeout configuration. Default is None.

    Returns:
        Response: The HTTP response.
    """
    url = _sanitize_url(url)
    start_time: float = 0.0
    data_str: str = ""
    if debug:
        data_str = ", ".join([f"{k}:{v}" for k, v in data.items()]) if data else ""
        logger.debug(f"Making POST request to {url} {data_str}")
        start_time = time.time()

    t_config = timeout_config or TimeoutConfig(total_timeout=timeout)
    r_config = retry_config or RetryConfig(max_attempts=1)

    response = make_http_request_with_retry(
        "POST",
        url,
        headers,
        data=data,
        cached_session=cached_session,
        retry_config=r_config,
        timeout_config=t_config,
        debug=debug,
    )

    if (
        response.status_code == 403
        and _is_bunnycdn_block(response)
        and not _is_waf_short_circuit(response)
        and not _is_proxy_request(headers)
    ):
        from ..config import FALLBACK_USER_AGENTS
        from ..utils.retry_utils import reset_host_waf_block

        current_ua = headers.get("user-agent") or headers.get("User-Agent", "")
        for fallback_ua in FALLBACK_USER_AGENTS:
            if fallback_ua == current_ua:
                continue
            headers_copy = dict(headers)
            headers_copy["user-agent"] = fallback_ua
            if "User-Agent" in headers_copy:
                del headers_copy["User-Agent"]
            fallback_resp = make_http_request_with_retry(
                "POST",
                url,
                headers_copy,
                data=data,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
                bypass_waf_circuit=True,
            )
            if fallback_resp.status_code == 200 or not _is_bunnycdn_block(
                fallback_resp
            ):
                headers["user-agent"] = fallback_ua
                if "User-Agent" in headers:
                    del headers["User-Agent"]
                reset_host_waf_block(url)
                response = fallback_resp
                break

    if (
        response.status_code in (401, 403)
        and "Authorization" in headers
        and not _is_bunnycdn_block(response)
    ):
        if _handle_token_refresh(url, headers, debug):
            response = make_http_request_with_retry(
                "POST",
                url,
                headers,
                data=data,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
            )

    if debug:
        end_time = time.time()
        logger.debug(
            f"POST request to {url} {data_str} took {end_time - start_time} seconds."
        )
        logger.debug(f"POST response: {response.text}")

    return response


def http_get_json(
    url: str,
    headers: dict[str, str],
    debug: bool = False,
    cached_session: Client | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Any:
    """
    Performs an HTTP GET request and returns the result in JSON format.

    Args:
        url (str): The URL of the request.
        headers (Dict[str, str]): The headers of the request.
        debug (bool): Whether to enable debug mode or not. Default is False.
        cached_session (CachedSession): Cached session to use. Default is None.
        timeout (int): The timeout value in seconds. Default is 20.
        retry_config (RetryConfig): Retry configuration. Default is None.
        timeout_config (TimeoutConfig): Timeout configuration. Default is None.

    Returns:
        Dict[str, Any]: The result of the request in JSON format.
    """
    try:
        response = http_get(
            url,
            headers,
            debug=debug,
            cached_session=cached_session,
            timeout=timeout,
            retry_config=retry_config,
            timeout_config=timeout_config,
        )
    except httpx.RequestError as exc:
        raise FFBBTransportError("Unable to reach FFBB service") from exc
    _raise_for_status(response)
    return to_json_from_response(response)


def http_post_json(
    url: str,
    headers: dict[str, str],
    data: dict[str, Any] | None = None,
    debug: bool = False,
    cached_session: Client | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Any:
    """
    Performs an HTTP POST request and returns the result in JSON format.

    Args:
        url (str): The URL of the request.
        headers (Dict[str, str]): The headers of the request.
        data (Dict[str, Any]): The data of the request.
        debug (bool): Whether to enable debug mode or not. Default is False.
        cached_session (CachedSession): Cached session to use. Default is None.
        timeout (int): The timeout value in seconds. Default is 20.
        retry_config (RetryConfig): Retry configuration. Default is None.
        timeout_config (TimeoutConfig): Timeout configuration. Default is None.

    Returns:
        Dict[str, Any]: The result of the request in JSON format.
    """
    filtered_data = {k: v for k, v in data.items() if v is not None} if data else None

    try:
        response = http_post(
            url,
            headers,
            filtered_data,
            debug=debug,
            cached_session=cached_session,
            timeout=timeout,
            retry_config=retry_config,
            timeout_config=timeout_config,
        )
    except httpx.RequestError as exc:
        raise FFBBTransportError("Unable to reach FFBB service") from exc
    _raise_for_status(response)
    return to_json_from_response(response)


async def http_get_async(
    url: str,
    headers: dict[str, str],
    debug: bool = False,
    cached_session: httpx.AsyncClient | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Response:
    """
    Performs an HTTP GET request asynchroniously.
    """
    url = _sanitize_url(url)
    start_time: float = 0.0
    if debug:
        logger.debug(f"Making async GET request to {url}")
        start_time = time.time()

    t_config = timeout_config or TimeoutConfig(total_timeout=timeout)
    r_config = retry_config or RetryConfig(max_attempts=1)

    response = await make_http_request_with_retry_async(
        "GET",
        url,
        headers,
        cached_session=cached_session,
        retry_config=r_config,
        timeout_config=t_config,
        debug=debug,
    )

    if (
        response.status_code == 403
        and _is_bunnycdn_block(response)
        and not _is_waf_short_circuit(response)
        and not _is_proxy_request(headers)
    ):
        from ..config import FALLBACK_USER_AGENTS
        from ..utils.retry_utils import reset_host_waf_block

        current_ua = headers.get("user-agent") or headers.get("User-Agent", "")
        for fallback_ua in FALLBACK_USER_AGENTS:
            if fallback_ua == current_ua:
                continue
            headers_copy = dict(headers)
            headers_copy["user-agent"] = fallback_ua
            if "User-Agent" in headers_copy:
                del headers_copy["User-Agent"]
            fallback_resp = await make_http_request_with_retry_async(
                "GET",
                url,
                headers_copy,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
                bypass_waf_circuit=True,
            )
            if fallback_resp.status_code == 200 or not _is_bunnycdn_block(
                fallback_resp
            ):
                headers["user-agent"] = fallback_ua
                if "User-Agent" in headers:
                    del headers["User-Agent"]
                reset_host_waf_block(url)
                response = fallback_resp
                break

    if (
        response.status_code in (401, 403)
        and "Authorization" in headers
        and not _is_bunnycdn_block(response)
    ):
        if await _handle_token_refresh_async(url, headers, debug):
            response = await make_http_request_with_retry_async(
                "GET",
                url,
                headers,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
            )

    if debug:
        end_time = time.time()
        logger.debug(
            f"Async GET request to {url} took {end_time - start_time} seconds."
        )
        logger.debug(f"Async GET response: {response.text}")

    return response


async def http_get_json_async(
    url: str,
    headers: dict[str, str],
    debug: bool = False,
    cached_session: httpx.AsyncClient | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Any:
    """
    Performs an HTTP GET request and returns the result in JSON format asynchroniously.
    """
    try:
        response = await http_get_async(
            url,
            headers,
            debug=debug,
            cached_session=cached_session,
            timeout=timeout,
            retry_config=retry_config,
            timeout_config=timeout_config,
        )
    except httpx.RequestError as exc:
        raise FFBBTransportError("Unable to reach FFBB service") from exc
    _raise_for_status(response)
    return to_json_from_response(response)


async def http_post_async(
    url: str,
    headers: dict[str, str],
    data: dict[str, Any] | None = None,
    debug: bool = False,
    cached_session: httpx.AsyncClient | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Response:
    """
    Performs an HTTP POST request asynchroniously.
    """
    url = _sanitize_url(url)
    start_time: float = 0.0
    data_str: str = ""
    if debug:
        data_str = ", ".join([f"{k}:{v}" for k, v in data.items()]) if data else ""
        logger.debug(f"Making async POST request to {url} {data_str}")
        start_time = time.time()

    filtered_data = {k: v for k, v in data.items() if v is not None} if data else None

    t_config = timeout_config or TimeoutConfig(total_timeout=timeout)
    r_config = retry_config or RetryConfig(max_attempts=1)

    response = await make_http_request_with_retry_async(
        "POST",
        url,
        headers,
        data=filtered_data,
        cached_session=cached_session,
        retry_config=r_config,
        timeout_config=t_config,
        debug=debug,
    )

    if (
        response.status_code == 403
        and _is_bunnycdn_block(response)
        and not _is_waf_short_circuit(response)
        and not _is_proxy_request(headers)
    ):
        from ..config import FALLBACK_USER_AGENTS
        from ..utils.retry_utils import reset_host_waf_block

        current_ua = headers.get("user-agent") or headers.get("User-Agent", "")
        for fallback_ua in FALLBACK_USER_AGENTS:
            if fallback_ua == current_ua:
                continue
            headers_copy = dict(headers)
            headers_copy["user-agent"] = fallback_ua
            if "User-Agent" in headers_copy:
                del headers_copy["User-Agent"]
            fallback_resp = await make_http_request_with_retry_async(
                "POST",
                url,
                headers_copy,
                data=filtered_data,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
                bypass_waf_circuit=True,
            )
            if fallback_resp.status_code == 200 or not _is_bunnycdn_block(
                fallback_resp
            ):
                headers["user-agent"] = fallback_ua
                if "User-Agent" in headers:
                    del headers["User-Agent"]
                reset_host_waf_block(url)
                response = fallback_resp
                break

    if (
        response.status_code in (401, 403)
        and "Authorization" in headers
        and not _is_bunnycdn_block(response)
    ):
        if await _handle_token_refresh_async(url, headers, debug):
            response = await make_http_request_with_retry_async(
                "POST",
                url,
                headers,
                data=filtered_data,
                cached_session=cached_session,
                retry_config=r_config,
                timeout_config=t_config,
                debug=debug,
            )

    if debug:
        end_time = time.time()
        logger.debug(
            f"Async POST request to {url} {data_str} took {end_time - start_time} seconds."
        )
        logger.debug(f"Async POST response: {response.text}")

    return response


async def http_post_json_async(
    url: str,
    headers: dict[str, str],
    data: dict[str, Any] | None = None,
    debug: bool = False,
    cached_session: httpx.AsyncClient | None = None,
    timeout: int = 20,
    retry_config: RetryConfig | None = None,
    timeout_config: TimeoutConfig | None = None,
) -> Any:
    """
    Performs an HTTP POST request and returns the result in JSON format asynchroniously.
    """
    try:
        response = await http_post_async(
            url,
            headers,
            data,
            debug=debug,
            cached_session=cached_session,
            timeout=timeout,
            retry_config=retry_config,
            timeout_config=timeout_config,
        )
    except httpx.RequestError as exc:
        raise FFBBTransportError("Unable to reach FFBB service") from exc
    _raise_for_status(response)
    return to_json_from_response(response)


def encode_params(params: dict[str, Any]) -> str:
    """
    Encodes the request parameters into a query string.
    Handles array parameters correctly (fields[], etc.)

    Args:
        params (Dict[str, Any]): The request parameters.

    Returns:
        str: The encoded query string.
    """
    # ⚡ Bolt optimization: using urlencode with doseq=True is ~3x faster than manual loop concatenation
    # It correctly handles array parameters (e.g., fields[]) natively in C/optimized Python.
    return urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)


def url_with_params(url: str, params: dict[str, Any]) -> str:
    """
    Adds the request parameters to the URL.

    Args:
        url (str): The URL of the request.
        params (Dict[str, Any]): The request parameters.

    Returns:
        str: The URL with the request parameters.
    """
    if encoded_params := encode_params(params):
        return f"{url}?{encoded_params}"
    else:
        return url
