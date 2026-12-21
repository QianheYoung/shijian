# -*- coding: utf-8 -*-
"""
keychain —— macOS 系统钥匙串（Keychain）安全凭据读写封装。

使用 macOS 系统自带 `/usr/bin/security` CLI 读写 generic-password，
避免将敏感连接令牌或数据库密钥以明文形式写入磁盘文件。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Optional


def available() -> bool:
    return sys.platform == "darwin"


def set_secret(service: str, account: str, secret: str) -> None:
    if not available():
        raise RuntimeError("当前平台不支持 macOS Keychain")
    # 先删旧条目（避免同 service 下残留不同 account 的条目）
    delete_secret(service, account=None)
    res = subprocess.run(
        ["/usr/bin/security", "add-generic-password", "-U",
         "-s", str(service), "-a", str(account), "-w", str(secret)],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        raise OSError(res.stderr.strip() or f"Keychain 写入失败（exit={res.returncode}）")


def get_secret(service: str, account: Optional[str] = None) -> Optional[tuple[str, str]]:
    """返回 (account, secret) 或 None。"""
    if not available():
        return None
    cmd = ["/usr/bin/security", "find-generic-password", "-s", str(service)]
    if account is not None:
        cmd += ["-a", str(account)]
    meta = subprocess.run(cmd, capture_output=True, text=True)
    if meta.returncode != 0:
        return None
    acct = account or ""
    if not acct:
        m = re.search(r'"acct"<blob>="([^"]*)"', meta.stdout)
        if m:
            acct = m.group(1)
    pw = subprocess.run(cmd + ["-w"], capture_output=True, text=True)
    if pw.returncode != 0:
        return None
    return acct, pw.stdout.rstrip("\r\n")


def delete_secret(service: str, account: Optional[str] = None) -> None:
    if not available():
        return
    cmd = ["/usr/bin/security", "delete-generic-password", "-s", str(service)]
    if account is not None:
        cmd += ["-a", str(account)]
    subprocess.run(cmd, capture_output=True, text=True)


def load_json_map(service: str, account: str = "default") -> dict[str, str]:
    pair = get_secret(service, account=account)
    if not pair:
        return {}
    try:
        data = json.loads(pair[1])
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:                                         # noqa: BLE001
        return {}


def save_json_map(service: str, updates: dict[str, str], account: str = "default") -> None:
    if not available() or not updates:
        return
    existing = load_json_map(service, account=account)
    existing.update({str(k): str(v) for k, v in updates.items()})
    set_secret(service, account, json.dumps(existing, ensure_ascii=False))
