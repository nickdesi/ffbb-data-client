"""Compatibility helper so monkeypatches on ``ffbb_data_client.api`` propagate to ``server``."""

from __future__ import annotations

import sys
from typing import Any


def api_attr(name: str, default: Any) -> Any:
    """Return ``getattr(ffbb_data_client.api, name)`` if the facade module is loaded."""
    mod = sys.modules.get("ffbb_data_client.api")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default
