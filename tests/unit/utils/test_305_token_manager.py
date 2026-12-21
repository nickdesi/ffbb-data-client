"""
Tests for TokenManager.
"""

import os
import unittest
from unittest.mock import patch

import pytest

from ffbb_data_client import FFBBResponseValidationError, FFBBTokens, TokenManager
from ffbb_data_client.config import (
    DEFAULT_FALLBACK_API_TOKEN,
    DEFAULT_FALLBACK_MEILISEARCH_TOKEN,
    ENV_API_TOKEN,
    ENV_MEILISEARCH_TOKEN,
)


class Test020TokenManager(unittest.TestCase):
    """Test cases for TokenManager functionality."""

    def setUp(self):
        """Set up test fixtures."""
        # Save original env values
        self.original_api = os.environ.get(ENV_API_TOKEN)
        self.original_ms = os.environ.get(ENV_MEILISEARCH_TOKEN)
        self.original_directus = os.environ.get("FFBB_ENABLE_DIRECTUS")

    def tearDown(self):
        """Restore environment after each test."""
        # Restore original env values
        if self.original_api:
            os.environ[ENV_API_TOKEN] = self.original_api
        else:
            os.environ.pop(ENV_API_TOKEN, None)
        if self.original_ms:
            os.environ[ENV_MEILISEARCH_TOKEN] = self.original_ms
        else:
            os.environ.pop(ENV_MEILISEARCH_TOKEN, None)
        if self.original_directus is not None:
            os.environ["FFBB_ENABLE_DIRECTUS"] = self.original_directus
        else:
            os.environ.pop("FFBB_ENABLE_DIRECTUS", None)

    def test_ffbb_tokens_creation(self):
        """Test FFBBTokens can be created with both tokens."""
        tokens = FFBBTokens(api_token="api_123", meilisearch_token="ms_456")
        self.assertEqual(tokens.api_token, "api_123")
        self.assertEqual(tokens.meilisearch_token, "ms_456")

    @patch.dict(
        os.environ,
        {ENV_API_TOKEN: "env_api_token", ENV_MEILISEARCH_TOKEN: "env_ms_token"},
    )
    def test_get_tokens_from_env(self):
        """Test tokens are retrieved from environment variables."""
        tokens = TokenManager.get_tokens()

        self.assertEqual(tokens.api_token, "env_api_token")
        self.assertEqual(tokens.meilisearch_token, "env_ms_token")

    @patch.dict(
        os.environ,
        {ENV_API_TOKEN: "env_api_token", ENV_MEILISEARCH_TOKEN: "env_ms_token"},
    )
    def test_get_tokens_multiple_calls_from_env(self):
        """Test multiple calls to get_tokens return correct values from env."""
        tokens1 = TokenManager.get_tokens()
        tokens2 = TokenManager.get_tokens()

        # Both calls should return tokens from environment
        self.assertEqual(tokens1.api_token, "env_api_token")
        self.assertEqual(tokens2.api_token, "env_api_token")

    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_skips_directus_when_disabled(self, mock_http):
        """When FFBB_ENABLE_DIRECTUS is unset or 0, get_tokens never calls Directus."""
        os.environ.pop(ENV_API_TOKEN, None)
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)
        os.environ.pop("FFBB_ENABLE_DIRECTUS", None)

        tokens = TokenManager.get_tokens()

        self.assertEqual(tokens.api_token, DEFAULT_FALLBACK_API_TOKEN)
        self.assertEqual(tokens.meilisearch_token, DEFAULT_FALLBACK_MEILISEARCH_TOKEN)
        mock_http.assert_not_called()

    @patch.dict(os.environ, {"FFBB_ENABLE_DIRECTUS": "1"})
    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_from_api_when_env_missing(self, mock_http):
        """Test tokens are fetched from API when env vars are missing."""
        # Clear env vars
        os.environ.pop(ENV_API_TOKEN, None)
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)

        from unittest.mock import MagicMock

        mock_response = MagicMock()
        mock_response.text = (
            '{"data": {"id": 1, "key_dh": "api_from_fetch", "key_ms": "ms_from_fetch"}}'
        )
        mock_response.status_code = 200
        mock_http.return_value = mock_response

        tokens = TokenManager.get_tokens()

        self.assertEqual(tokens.api_token, "api_from_fetch")
        self.assertEqual(tokens.meilisearch_token, "ms_from_fetch")
        mock_http.assert_called_once()

    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_api_failure(self, mock_http):
        """Test error handling when API fetch fails."""
        # Clear env vars
        os.environ.pop(ENV_API_TOKEN, None)
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)

        from unittest.mock import MagicMock

        mock_response = MagicMock()
        mock_response.text = '{"data": null}'
        mock_response.status_code = 200
        mock_http.return_value = mock_response

        # _fetch_configuration raises RuntimeError
        with self.assertRaises(RuntimeError) as context:
            TokenManager._fetch_configuration()

        self.assertIn("Failed to fetch configuration", str(context.exception))

        # get_tokens() falls back resiliently to default official tokens
        tokens = TokenManager.get_tokens()
        self.assertEqual(tokens.api_token, DEFAULT_FALLBACK_API_TOKEN)
        self.assertEqual(tokens.meilisearch_token, DEFAULT_FALLBACK_MEILISEARCH_TOKEN)

    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_rejects_missing_token_fields(self, mock_http):
        os.environ.pop(ENV_API_TOKEN, None)
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)
        mock_http.return_value.text = '{"data": {"id": 1}}'

        # _fetch_configuration raises FFBBResponseValidationError
        with self.assertRaises(FFBBResponseValidationError):
            TokenManager._fetch_configuration()

        # get_tokens() falls back resiliently
        tokens = TokenManager.get_tokens()
        self.assertEqual(tokens.api_token, DEFAULT_FALLBACK_API_TOKEN)
        self.assertEqual(tokens.meilisearch_token, DEFAULT_FALLBACK_MEILISEARCH_TOKEN)

    @patch.dict(os.environ, {"FFBB_ENABLE_DIRECTUS": "1"})
    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_partial_env_fetches_from_api(self, mock_http):
        """Test API fetch when only one env var is set."""
        # Set only one env var
        os.environ[ENV_API_TOKEN] = "partial_token"
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)

        from unittest.mock import MagicMock

        mock_response = MagicMock()
        mock_response.text = (
            '{"data": {"id": 1, "key_dh": "api_from_fetch", "key_ms": "ms_from_fetch"}}'
        )
        mock_response.status_code = 200
        mock_http.return_value = mock_response

        tokens = TokenManager.get_tokens()

        # Should fetch from API since meilisearch token is missing
        self.assertEqual(tokens.api_token, "api_from_fetch")
        self.assertEqual(tokens.meilisearch_token, "ms_from_fetch")

    @patch.dict(os.environ, {"FFBB_ENABLE_DIRECTUS": "1"})
    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_fallback_host_on_bunnycdn_403(self, mock_http):
        """A BunnyCDN block on all candidate UAs of one host moves to the next host."""
        os.environ.pop(ENV_API_TOKEN, None)
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)

        from unittest.mock import MagicMock

        from httpx import Request, Response

        from ffbb_data_client.config import FALLBACK_USER_AGENTS

        req = Request("GET", "https://bo.ffbb.com/items/configuration")
        blocked_resp = Response(
            403,
            request=req,
            headers={"content-type": "text/html"},
            content=b"<html><body>BunnyCDN blocked okhttp</body></html>",
        )
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = (
            '{"data": {"id": 1, "key_dh": "fallback_token", "key_ms": "fallback_ms"}}'
        )

        mock_http.side_effect = [blocked_resp] * len(FALLBACK_USER_AGENTS) + [ok_resp]

        tokens = TokenManager.get_tokens()
        self.assertEqual(tokens.api_token, "fallback_token")
        self.assertEqual(tokens.meilisearch_token, "fallback_ms")
        self.assertEqual(mock_http.call_count, len(FALLBACK_USER_AGENTS) + 1)
        hosts = [c.args[1].split("/items")[0] for c in mock_http.call_args_list]
        self.assertNotEqual(hosts[0], hosts[-1])

    @patch.dict(os.environ, {"FFBB_ENABLE_DIRECTUS": "1"})
    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_fallback_ua_on_same_host_on_bunnycdn_403(self, mock_http):
        """A BunnyCDN block on first UA triggers fallback UA on the same host."""
        os.environ.pop(ENV_API_TOKEN, None)
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)

        from unittest.mock import MagicMock

        from httpx import Request, Response

        req = Request("GET", "https://bo.ffbb.com/items/configuration")
        blocked_resp = Response(
            403,
            request=req,
            headers={"content-type": "text/html"},
            content=b"<html><body>BunnyCDN blocked UA1</body></html>",
        )
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = '{"data": {"id": 1, "key_dh": "ua2_token", "key_ms": "ua2_ms"}}'

        mock_http.side_effect = [blocked_resp, ok_resp]

        tokens = TokenManager.get_tokens()
        self.assertEqual(tokens.api_token, "ua2_token")
        self.assertEqual(tokens.meilisearch_token, "ua2_ms")
        self.assertEqual(mock_http.call_count, 2)
        hosts = [c.args[1].split("/items")[0] for c in mock_http.call_args_list]
        self.assertEqual(hosts[0], hosts[1])

    @patch.dict(os.environ, {"FFBB_ENABLE_DIRECTUS": "1"})
    @patch("ffbb_data_client.utils.token_manager.make_http_request_with_retry")
    def test_get_tokens_fallback_to_default_tokens_when_all_uas_blocked_by_bunnycdn(
        self, mock_http
    ):
        """Test engaging resilient fallback tokens when all endpoints and UAs are blocked by BunnyCDN WAF."""
        os.environ.pop(ENV_API_TOKEN, None)
        os.environ.pop(ENV_MEILISEARCH_TOKEN, None)

        from httpx import Request, Response

        from ffbb_data_client.config import (
            DEFAULT_FALLBACK_API_TOKEN,
            DEFAULT_FALLBACK_MEILISEARCH_TOKEN,
        )

        req = Request("GET", "https://bo.ffbb.com/items/configuration")
        blocked_resp = Response(
            403,
            request=req,
            headers={"content-type": "text/html"},
            content=b"<html><body>403 Forbidden BunnyCDN WAF</body></html>",
        )
        mock_http.return_value = blocked_resp

        tokens = TokenManager.get_tokens()
        self.assertEqual(tokens.api_token, DEFAULT_FALLBACK_API_TOKEN)
        self.assertEqual(tokens.meilisearch_token, DEFAULT_FALLBACK_MEILISEARCH_TOKEN)

    def test_discovered_healthy_origin_lifecycle(self):
        """Test that TokenManager can store, use, and clear a discovered healthy origin."""
        TokenManager.clear_discovered_origin()
        self.assertIsNone(TokenManager._discovered_healthy_origin)

        TokenManager._discovered_healthy_origin = "https://bo.ffbb.app/"
        self.assertEqual(
            TokenManager._discovered_healthy_origin, "https://bo.ffbb.app/"
        )

        TokenManager.clear_discovered_origin()
        self.assertIsNone(TokenManager._discovered_healthy_origin)


@unittest.skipUnless(
    os.getenv("RUN_FFBB_INTEGRATION") == "1",
    "set RUN_FFBB_INTEGRATION=1 to call the live FFBB API",
)
class Test020TokenManagerIntegration(unittest.TestCase):
    """Integration tests for TokenManager with real API."""

    def test_integration_fetch_real_tokens(self):
        """Integration test: fetch real tokens from FFBB API."""
        # Save and clear env vars to force API fetch
        original_api = os.environ.pop(ENV_API_TOKEN, None)
        original_ms = os.environ.pop(ENV_MEILISEARCH_TOKEN, None)

        try:
            tokens = TokenManager.get_tokens()

            # Verify we got valid tokens
            self.assertIsNotNone(tokens.api_token)
            self.assertIsNotNone(tokens.meilisearch_token)
            self.assertGreater(len(tokens.api_token), 10)
            self.assertGreater(len(tokens.meilisearch_token), 10)

        finally:
            # Restore env vars
            if original_api:
                os.environ[ENV_API_TOKEN] = original_api
            if original_ms:
                os.environ[ENV_MEILISEARCH_TOKEN] = original_ms


def test_proxy_mode_never_falls_back_to_direct_ffbb_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a Cloudflare Worker proxy is configured, TokenManager must never probe raw api.ffbb.com."""
    from unittest.mock import patch

    import httpx

    worker_url = "https://ffbb-directus-proxy.example.workers.dev/"
    monkeypatch.setenv("FFBB_ENABLE_DIRECTUS", "1")
    monkeypatch.setenv("API_FFBB_BASE_URL", worker_url)
    monkeypatch.setenv("FFBB_DIRECTUS_PROXY_SECRET", "top-secret")
    monkeypatch.delenv(ENV_API_TOKEN, raising=False)
    monkeypatch.delenv(ENV_MEILISEARCH_TOKEN, raising=False)
    TokenManager.clear_discovered_origin()

    called_urls: list[str] = []
    web_probe_called = False

    def _fake_request(method: str, url: str, headers: dict, **kwargs):
        called_urls.append(url)
        return httpx.Response(
            502, text="Bad Gateway", request=httpx.Request(method, url)
        )

    def _fake_probe():
        nonlocal web_probe_called
        web_probe_called = True
        return {"healthy_directus_urls": ["https://api.ffbb.com/"]}

    with (
        patch(
            "ffbb_data_client.utils.token_manager.make_http_request_with_retry",
            side_effect=_fake_request,
        ),
        patch(
            "ffbb_data_client.utils.web_probe.probe_ffbb_web_origins",
            side_effect=_fake_probe,
        ),
    ):
        tokens = TokenManager.get_tokens()

    assert tokens.api_token
    assert tokens.meilisearch_token
    assert called_urls, "Worker URL should have been attempted"
    assert all(u.startswith(worker_url) for u in called_urls), called_urls
    assert web_probe_called is False


if __name__ == "__main__":
    unittest.main()
