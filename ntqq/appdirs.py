# -*- coding: utf-8 -*-
"""appdirs —— 用户数据目录（跨平台）。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def app_dir(name: str = "Shijian") -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / name
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / name
