# -*- coding: utf-8 -*-
"""Runtime feature flags.

Flags are opt-in environment switches so experimental functionality can ship
in a pre-release without changing the default path:

    SHIJIAN_FEATURE_EXPERIMENTAL_AI=1
"""
from __future__ import annotations

import os


def enabled(name: str, default: bool = False) -> bool:
    raw = os.environ.get("SHIJIAN_FEATURE_" + name.upper().replace("-", "_"))
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def experimental_ai() -> bool:
    """Enable the enhanced MCP tools added with the macOS port."""
    return enabled("EXPERIMENTAL_AI", False)
