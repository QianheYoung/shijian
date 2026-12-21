#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LLDB 插件脚本：在 macOS QQ (NTQQ) 登录时拦截 PBKDF2 密钥派生，捕获 nt_msg.db 的 dbKey。

用法（需先关闭 SIP，退出 QQ 并停留在登录界面，先不要点登录）：
    sudo lldb -p $(pgrep -x QQ) -o "command script import /Users/qianhe666/.gemini/antigravity/scratch/shijian/tools/macos_qq_lldb.py" -o "continue"
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import lldb

SEEN: set[str] = set()
CACHE_FILE = Path("/Users/qianhe666/Library/Application Support/Shijian/qq/keys.json")


def _read_bytes(process, addr: int, length: int) -> bytes:
    if not addr or length <= 0 or length > 256:
        return b""
    err = lldb.SBError()
    data = process.ReadMemory(addr, length, err)
    return bytes(data) if err.Success() and data else b""


def _record(tag: str, pwd: bytes, salt: bytes, rounds: int):
    if not pwd:
        return
    try:
        text = pwd.decode("ascii")
    except UnicodeDecodeError:
        text = ""
    sig = f"{tag}:{pwd.hex()}:{salt.hex()}:{rounds}"
    if sig in SEEN:
        return
    SEEN.add(sig)
    print(
        f"\n[SHIJIAN-QQ] hit {tag}: passlen={len(pwd)} saltlen={len(salt)} rounds={rounds}\n"
        f"  pass(ascii) = {text!r}\n"
        f"  pass(hex)   = {pwd.hex()}\n"
        f"  salt(hex)   = {salt.hex()}",
        flush=True,
    )
    # 如果 rounds == 4000（NTQQ SQLCipher 标准参数），自动写入候选缓存
    if rounds == 4000 and text:
        try:
            CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            data = json.loads(CACHE_FILE.read_text("utf-8")) if CACHE_FILE.is_file() else {}
            if not isinstance(data, dict):
                data = {}
            data[salt.hex() or f"hit_{len(data)}"] = text
            CACHE_FILE.write_text(json.dumps(data, indent=2), "utf-8")
            print(f"  [SAVED] 已自动保存到 {CACHE_FILE}", flush=True)
        except Exception as e:
            print(f"  [WARN] 写入缓存失败: {e}", flush=True)


def _on_cc_pbkdf(frame, bp_loc, internal_dict):
    # CCKeyDerivationPBKDF(alg=x0, pass=x1, passlen=x2, salt=x3, saltlen=x4, prf=x5, rounds=x6)
    proc = frame.GetThread().GetProcess()
    p_addr = frame.FindRegister("x1").GetValueAsUnsigned()
    p_len = frame.FindRegister("x2").GetValueAsUnsigned()
    s_addr = frame.FindRegister("x3").GetValueAsUnsigned()
    s_len = frame.FindRegister("x4").GetValueAsUnsigned()
    rounds = frame.FindRegister("x6").GetValueAsUnsigned()
    _record("CCKeyDerivationPBKDF", _read_bytes(proc, p_addr, p_len), _read_bytes(proc, s_addr, s_len), rounds)
    return False  # 自动继续执行，不卡住 QQ


def _on_openssl_pbkdf(frame, bp_loc, internal_dict):
    # PKCS5_PBKDF2_HMAC(pass=x0, passlen=x1, salt=x2, saltlen=x3, iter=x4, ...)
    proc = frame.GetThread().GetProcess()
    p_addr = frame.FindRegister("x0").GetValueAsUnsigned()
    p_len = frame.FindRegister("x1").GetValueAsUnsigned()
    s_addr = frame.FindRegister("x2").GetValueAsUnsigned()
    s_len = frame.FindRegister("x3").GetValueAsUnsigned()
    rounds = frame.FindRegister("x4").GetValueAsUnsigned()
    _record("PKCS5_PBKDF2_HMAC", _read_bytes(proc, p_addr, p_len), _read_bytes(proc, s_addr, s_len), rounds)
    return False


def __lldb_init_module(debugger, internal_dict):
    target = debugger.GetSelectedTarget()
    bp1 = target.BreakpointCreateByName("CCKeyDerivationPBKDF")
    bp1.SetScriptCallbackFunction("macos_qq_lldb._on_cc_pbkdf")
    bp2 = target.BreakpointCreateByName("PKCS5_PBKDF2_HMAC")
    bp2.SetScriptCallbackFunction("macos_qq_lldb._on_openssl_pbkdf")
    print(
        f"[SHIJIAN-QQ] 断点已就绪: CCKeyDerivationPBKDF({bp1.GetNumLocations()} locs), "
        f"PKCS5_PBKDF2_HMAC({bp2.GetNumLocations()} locs)。现在请在 QQ 窗口点击登录…",
        flush=True,
    )
