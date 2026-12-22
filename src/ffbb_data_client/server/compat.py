"""Compatibility helper so monkeypatches on ``ffbb_data_client.api`` propagate to ``server``."""

from __future__ import annotations

import sys
from typing import Any

from ..clients.ffbb_data_client import FFBBDataClient

_client: FFBBDataClient | None = None


def api_attr(name: str, default: Any) -> Any:
    """Return ``getattr(ffbb_data_client.api, name)`` if the facade module is loaded."""
    mod = sys.modules.get("ffbb_data_client.api")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


def get_client() -> FFBBDataClient:
    """Return the global FFBBDataClient singleton."""
    global _client
    if _client is None:
        _client = FFBBDataClient.create()
    return _client


async def aclose_client() -> None:
    """Close and reset the global FFBBDataClient singleton if initialized."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
