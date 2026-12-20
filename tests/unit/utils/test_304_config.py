"""
Tests for centralized configuration.
"""

import os
import unittest
from unittest.mock import patch

from ffbb_data_client import config
from ffbb_data_client.clients.api_ffbb_app_client import ApiFFBBAppClient
from ffbb_data_client.utils.secure_logging import SecureLogger


class Test019Config(unittest.TestCase):
    """Test cases for config module constants."""

    def test_api_url_format(self):
        """Test API URL is valid and ends with slash."""
        self.assertTrue(config.API_FFBB_BASE_URL.startswith("https://"))
        self.assertTrue(config.API_FFBB_BASE_URL.endswith("/"))

    def test_meilisearch_url_format(self):
        """Test Meilisearch URL is valid and ends with slash."""
        self.assertTrue(config.MEILISEARCH_BASE_URL.startswith("https://"))
        self.assertTrue(config.MEILISEARCH_BASE_URL.endswith("/"))

    def test_user_agent_not_empty(self):
        """Test user agent is defined."""
        self.assertIsNotNone(config.DEFAULT_USER_AGENT)
        self.assertTrue(
            config.DEFAULT_USER_AGENT.startswith("FFBB/")
            or config.DEFAULT_USER_AGENT.startswith("Mozilla/")
            or "okhttp" in config.DEFAULT_USER_AGENT
        )

    def test_fallback_user_agents_defined(self):
        """Test fallback user agents list is defined and contains official mobile UAs."""
        self.assertIsNotNone(config.FALLBACK_USER_AGENTS)
        self.assertGreaterEqual(len(config.FALLBACK_USER_AGENTS), 3)
        self.assertIn(config.DEFAULT_ANDROID_USER_AGENT, config.FALLBACK_USER_AGENTS)
        self.assertIn(config.DEFAULT_IOS_USER_AGENT, config.FALLBACK_USER_AGENTS)

    def test_env_token_names_defined(self):
        """Test environment variable names are defined."""
        self.assertEqual(config.ENV_API_TOKEN, "API_FFBB_APP_BEARER_TOKEN")
        self.assertEqual(config.ENV_MEILISEARCH_TOKEN, "MEILISEARCH_BEARER_TOKEN")

    def test_fallback_tokens_defined(self):
        """Test default fallback tokens are defined and non-empty."""
        self.assertIsNotNone(config.DEFAULT_FALLBACK_API_TOKEN)
        self.assertIsNotNone(config.DEFAULT_FALLBACK_MEILISEARCH_TOKEN)
        self.assertGreater(len(config.DEFAULT_FALLBACK_API_TOKEN), 10)
        self.assertGreater(len(config.DEFAULT_FALLBACK_MEILISEARCH_TOKEN), 10)

    def test_api_endpoint_constants_defined(self):
        """Test API endpoint constants are defined."""
        self.assertEqual(config.ENDPOINT_CONFIGURATION, "items/configuration")
        self.assertEqual(config.ENDPOINT_LIVES, "json/lives.json")
        self.assertEqual(config.ENDPOINT_COMPETITIONS, "items/ffbbserver_competitions")
        self.assertEqual(config.ENDPOINT_POULES, "items/ffbbserver_poules")
        self.assertEqual(config.ENDPOINT_SAISONS, "items/ffbbserver_saisons")
        self.assertEqual(config.ENDPOINT_ORGANISMES, "items/ffbbserver_organismes")

    def test_meilisearch_endpoint_constants_defined(self):
        """Test Meilisearch endpoint constants are defined."""
        self.assertEqual(config.MEILISEARCH_ENDPOINT_MULTI_SEARCH, "multi-search")

    def test_get_directus_proxy_headers(self):
        """Test Cloudflare Worker proxy secret header helper."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(config.ENV_DIRECTUS_PROXY_SECRET, None)
            self.assertEqual(config.get_directus_proxy_headers(), {})

        with patch.dict(os.environ, {config.ENV_DIRECTUS_PROXY_SECRET: "   "}):
            self.assertEqual(config.get_directus_proxy_headers(), {})

        with patch.dict(
            os.environ, {config.ENV_DIRECTUS_PROXY_SECRET: "worker-secret-123"}
        ):
            self.assertEqual(
                config.get_directus_proxy_headers(),
                {config.DIRECTUS_PROXY_SECRET_HEADER: "worker-secret-123"},
            )

    def test_is_directus_url_recognizes_custom_worker_proxy(self):
        """Test is_directus_url detects default Directus hosts and configured proxy."""
        self.assertTrue(config.is_directus_url("https://api.ffbb.com/items/saisons"))
        self.assertFalse(
            config.is_directus_url("https://meilisearch-prod.ffbb.app/multi-search")
        )
        with patch.dict(
            os.environ,
            {"API_FFBB_BASE_URL": "https://ffbb-directus-proxy.example.workers.dev"},
        ):
            self.assertTrue(
                config.is_directus_url(
                    "https://ffbb-directus-proxy.example.workers.dev/items/configuration"
                )
            )
            self.assertFalse(
                config.is_directus_url("https://meilisearch-prod.ffbb.app/multi-search")
            )

    def test_api_client_injects_proxy_secret_header(self):
        """Test ApiFFBBAppClient includes X-FFBB-Proxy-Secret only when configured."""
        with patch.dict(
            os.environ, {config.ENV_DIRECTUS_PROXY_SECRET: "proxy-secret-xyz"}
        ):
            client = ApiFFBBAppClient(bearer_token="test-token")
            self.assertEqual(
                client.headers.get(config.DIRECTUS_PROXY_SECRET_HEADER),
                "proxy-secret-xyz",
            )

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(config.ENV_DIRECTUS_PROXY_SECRET, None)
            client = ApiFFBBAppClient(bearer_token="test-token")
            self.assertNotIn(config.DIRECTUS_PROXY_SECRET_HEADER, client.headers)

    def test_secure_logger_masks_proxy_secret(self):
        """Test SecureLogger redacts X-FFBB-Proxy-Secret values."""
        logger = SecureLogger("test.proxy.mask")
        masked = logger._mask_sensitive_data(
            "Headers: X-FFBB-Proxy-Secret: shortsecret123"
        )
        self.assertNotIn("shortsecret123", masked)
        self.assertIn("***MASKED***", masked)


if __name__ == "__main__":
    unittest.main()
