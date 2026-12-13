# -*- coding: utf-8 -*-
"""appdirs —— 用户数据目录（Windows）。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def app_dir(name: str = "Shijian") -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / name
