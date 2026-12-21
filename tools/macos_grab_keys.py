#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
macOS 一键获取微信 4.x 与 QQ 数据库密钥并写入本地缓存。

用法（需先短暂关闭 SIP，并确保微信 / QQ 已登录）：
    sudo .venv/bin/python tools/macos_grab_keys.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ntqq import desktop_windows as win
from ntqq import keyscan, wechat4_pc


def main() -> int:
    print("=== [1/2] 扫描微信 4.x 密钥 ===", flush=True)
    accs = wechat4_pc.accounts()
    if not accs:
        print("未检测到微信 4.x 账号目录。", flush=True)
    for acc in accs:
        print(f"账号: {acc['account']} ({acc['db_dir']})", flush=True)
        try:
            res = wechat4_pc.scan_keys(acc["db_dir"], progress=lambda m: print("  ", m, flush=True))
            wechat4_pc._save_cached_keys({v["salt"]: v["key"] for v in res.values()})
            print(f"  [OK] 命中 {len(res)} 个库，已安全存入 macOS 系统钥匙串（{wechat4_pc.WX_KEYCHAIN_SERVICE}）", flush=True)
        except Exception as e:
            print(f"  [失败] {e}", flush=True)

    print("\n=== [2/2] 扫描 QQ (NTQQ) 密钥 ===", flush=True)
    stores = sorted(win.find_stores(win.roots()), key=lambda x: x.get("size", 0), reverse=True)
    if not stores:
        print("未检测到本机 QQ nt_msg.db（请确认 QQ 已登录，或手动传路径运行：sudo .venv/bin/python desktop_main.py --grab-key <nt_msg.db>）。", flush=True)
    for st in stores:
        print(f"QQ 账号: {st.get('account') or '未知'} ({st['path']}, {st.get('size', 0) // (1024*1024)} MB)", flush=True)
        try:
            k = keyscan.grab(st["path"], verbose=True)
            if k:
                keyscan._save_cached_qq_key(keyscan.read_salt(st["path"]), k)
                print(f"  [OK] 已安全存入 macOS 系统钥匙串（{keyscan.QQ_KEYCHAIN_SERVICE}）", flush=True)
        except Exception as e:
            print(f"  [失败] {e}", flush=True)

    print("\n全部完成。密钥已缓存到本地，现在可以重新开启 SIP（csrutil enable）。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
