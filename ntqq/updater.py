# -*- coding: utf-8 -*-
"""
updater —— macOS 应用内检查更新与一键更新重启（零外部依赖）。

流程：
1. check_update() 请求 GitHub Releases API，对比本地版本与最新 tag；
2. apply_update() 下载对应架构的 .dmg 并用 SHA256SUMS-macos.txt 做完整性校验；
3. 打包版 (.app) 通过 hdiutil 静默挂载、启动脱离进程脚本替换当前 .app 并自动重开。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable, Optional

APP_VERSION = "1.0.1"
DEFAULT_REPO = "QianheYoung/shijian"


def _ver_tuple(s: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(s or ""))
    return tuple(int(x) for x in nums[:4]) if nums else (0,)


def _current_app_bundle() -> Optional[Path]:
    """若当前以 PyInstaller .app 运行，返回 Shijian.app 路径；否则返回 None。"""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable).resolve()
    for p in exe.parents:
        if p.suffix == ".app":
            return p
    return None


def _http_get_json(url: str, timeout: int = 12) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Shijian/{APP_VERSION}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _http_get_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": f"Shijian/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def check_update(repo: str = DEFAULT_REPO) -> dict:
    """检查 GitHub 最新 Release，返回版本对比与下载资产信息。"""
    repo = (repo or DEFAULT_REPO).strip()
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    data = _http_get_json(url)
    tag = str(data.get("tag_name") or "").strip()
    arch = platform.machine() or "arm64"
    assets = data.get("assets") or []

    dmg_asset = None
    sha_asset = None
    for a in assets:
        name = str(a.get("name") or "")
        low = name.lower()
        if low.endswith(".dmg") and (arch.lower() in low or "macos" in low):
            dmg_asset = a
        elif "sha256" in low and "macos" in low:
            sha_asset = a

    cur_v = _ver_tuple(APP_VERSION)
    new_v = _ver_tuple(tag)
    has_update = new_v > cur_v
    app_bundle = _current_app_bundle()

    return {
        "repo": repo,
        "current": APP_VERSION,
        "latest": tag or APP_VERSION,
        "has_update": has_update,
        "notes": str(data.get("body") or "").strip(),
        "html_url": str(data.get("html_url") or f"https://github.com/{repo}/releases"),
        "dmg_name": str(dmg_asset.get("name") or "") if dmg_asset else "",
        "dmg_url": str(dmg_asset.get("browser_download_url") or "") if dmg_asset else "",
        "dmg_size": int(dmg_asset.get("size") or 0) if dmg_asset else 0,
        "sha_url": str(sha_asset.get("browser_download_url") or "") if sha_asset else "",
        "can_self_replace": bool(app_bundle and dmg_asset),
        "app_bundle": str(app_bundle) if app_bundle else "",
    }


def _download(url: str, dst: Path, total: int = 0,
              progress: Optional[Callable[[dict], None]] = None) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": f"Shijian/{APP_VERSION}"})
    h = hashlib.sha256()
    got = 0
    with urllib.request.urlopen(req, timeout=60) as resp, dst.open("wb") as out:
        clen = total or int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            h.update(chunk)
            got += len(chunk)
            if progress and clen > 0:
                progress({"text": f"正在下载更新… {got // (1024*1024)}/{clen // (1024*1024)} MB",
                          "pct": min(99.0, 100.0 * got / clen)})
    return h.hexdigest()


def apply_update(repo: str = DEFAULT_REPO,
                 progress: Optional[Callable[[dict], None]] = None) -> dict:
    """下载最新 DMG、校验 SHA-256、静默挂载并在退出后原子替换当前 Shijian.app 自动重启。"""
    if sys.platform != "darwin":
        raise ValueError("应用内一键更新目前仅支持 macOS 版本。")
    info = check_update(repo)
    if not info.get("dmg_url"):
        raise ValueError(f"最新 Release（{info['latest']}）中未找到适配本机的 macOS .dmg 安装包。")

    app_bundle = _current_app_bundle()
    if not app_bundle:
        # 源码运行模式：直接打开 Release 页面
        subprocess.Popen(["open", info["html_url"]])
        return {"ok": True, "mode": "browser", "url": info["html_url"],
                "message": "当前为源码运行模式，已为你打开 Release 页面。"}

    tmp_dir = Path(tempfile.mkdtemp(prefix="shijian-update-"))
    dmg_path = tmp_dir / (info["dmg_name"] or "Shijian-update.dmg")
    if progress:
        progress({"text": "正在下载最新版安装包…", "pct": 5.0})
    actual_sha = _download(info["dmg_url"], dmg_path, info.get("dmg_size", 0), progress)

    # SHA-256 校验（若 Release 提供了 SHA256SUMS-macos.txt）
    if info.get("sha_url"):
        if progress:
            progress({"text": "正在校验安装包完整性…", "pct": 99.0})
        sha_text = _http_get_text(info["sha_url"])
        expected = ""
        for line in sha_text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[-1].endswith(dmg_path.name):
                expected = parts[0].lower()
                break
        if expected and expected != actual_sha.lower():
            raise ValueError("安装包 SHA-256 校验失败，已中止更新。")

    # 静默挂载 DMG
    mount_point = tmp_dir / "mnt"
    mount_point.mkdir(exist_ok=True)
    res = subprocess.run(
        ["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mount_point), str(dmg_path)],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"挂载安装包失败：{res.stderr.strip() or res.stdout.strip()}")

    new_app = mount_point / "Shijian.app"
    if not new_app.is_dir():
        subprocess.run(["hdiutil", "detach", "-quiet", str(mount_point)], check=False)
        raise RuntimeError("DMG 镜像中未找到 Shijian.app。")

    # 生成脱离父进程的替换并重启脚本
    pid = os.getpid()
    script_path = tmp_dir / "apply.sh"
    backup_app = app_bundle.parent / f".{app_bundle.name}.old"
    script = f"""#!/usr/bin/env bash
set -e
for _ in $(seq 1 40); do
  kill -0 {pid} 2>/dev/null || break
  sleep 0.25
done
rm -rf {shlex.quote(str(backup_app))}
mv {shlex.quote(str(app_bundle))} {shlex.quote(str(backup_app))}
if ditto {shlex.quote(str(new_app))} {shlex.quote(str(app_bundle))}; then
  rm -rf {shlex.quote(str(backup_app))}
  xattr -cr {shlex.quote(str(app_bundle))} 2>/dev/null || true
else
  mv {shlex.quote(str(backup_app))} {shlex.quote(str(app_bundle))}
fi
hdiutil detach -quiet {shlex.quote(str(mount_point))} 2>/dev/null || true
rm -rf {shlex.quote(str(tmp_dir))}
open {shlex.quote(str(app_bundle))}
"""
    script_path.write_text(script, "utf-8")
    os.chmod(script_path, 0o700)
    subprocess.Popen(
        ["/bin/bash", str(script_path)],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {"ok": True, "mode": "restarting", "latest": info["latest"],
            "message": f"正在安装 {info['latest']} 并自动重启…"}
