#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
macOS QQ (NTQQ) 免关 SIP 一键获取 dbKey 脚本。

原理（参考 GPL-3.0 项目 qqnt-export-macos）：
1. 在临时目录创建 ad-hoc 签名的 QQ.app 副本（不修改原 QQ.app，不需要关闭 SIP）；
2. 解析 wrapper.node 的 Mach-O，定位 sqlite3_key_v2 函数虚拟地址；
3. 启动 LLDB 并在 wrapper.node+<va> 下断点，登录 QQ 后自动捕获密钥候选；
4. 逐一用 SQLCipher 4 校验本机所有 nt_msg.db，命中后自动写入 Shijian 本地缓存：
   ~/Library/Application Support/Shijian/qq/keys.json
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ntqq import desktop_windows as win
from ntqq import keyscan
from tools.macos_qq_helper.appcopy import prepare_app
from tools.macos_qq_helper.macho import locate_key_function


def find_qq_app(explicit: str = "") -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_app = (os.environ.get("SHIJIAN_QQ_APP") or "").strip()
    if env_app:
        candidates.append(Path(env_app).expanduser())
    candidates.extend([
        Path("/Applications/QQ.app"),
        Path.home() / "Applications/QQ.app",
    ])
    for c in candidates:
        try:
            resolved = c.resolve()
        except OSError:
            resolved = c
        if resolved.is_dir() and (resolved / "Contents/Resources/app/wrapper.node").is_file():
            return resolved
    raise FileNotFoundError(
        "未找到 QQ.app（或其中缺少 wrapper.node）。可通过 --qq-app /path/to/QQ.app 或环境变量 SHIJIAN_QQ_APP 指定路径。"
    )


def verify_and_cache(key_dir: Path) -> int:
    key_files = sorted(key_dir.glob("*.key"))
    if not key_files:
        print("[-] 未捕获到任何密钥候选文件。", flush=True)
        return 1
    print(f"\n[*] 共捕获 {len(key_files)} 个密钥候选，开始校验本机 QQ 数据库…", flush=True)
    stores = sorted(win.find_stores(win.roots()), key=lambda x: x.get("size", 0), reverse=True)
    matched = 0
    for st in stores:
        db_path = st["path"]
        salt = keyscan.read_salt(db_path)
        work = keyscan.prepare_work(db_path)
        verify = keyscan.make_verifier(work)
        hit = None
        for kf in key_files:
            try:
                cand = kf.read_bytes().decode("ascii").strip()
            except UnicodeDecodeError:
                continue
            if cand and verify(cand):
                hit = cand
                break
        if hit:
            keyscan._save_cached_qq_key(salt, hit)
            matched += 1
            print(f"[+] 校验通过！账号目录: {st.get('account')} ({st.get('size', 0)//(1024*1024)} MB)", flush=True)
            print(f"    已安全存入 macOS 系统钥匙串（{keyscan.QQ_KEYCHAIN_SERVICE}）", flush=True)
    if matched == 0:
        print("[-] 候选密钥均未能打开本机 nt_msg.db，请确认登录的是对应账号。", flush=True)
        return 1
    return 0


def sync_sandbox_db_to_non_sandbox() -> None:
    """
    ad-hoc 签名的临时 QQ 副本没有 App Sandbox，会读写 ~/Library/Application Support/QQ/。
    把沙盒里的真实 nt_msg.db 用 APFS cp -c 秒级克隆过去，临时副本登录时就会用真实 dbSalt 请求对应 dbKey。
    """
    home = Path.home()
    sandbox_qq = home / "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ"
    non_sandbox_qq = home / "Library/Application Support/QQ"
    if not sandbox_qq.is_dir():
        return
    for acc_dir in sandbox_qq.iterdir():
        if not acc_dir.is_dir() or not acc_dir.name.startswith("nt_qq_"):
            continue
        src_db = acc_dir / "nt_db" / "nt_msg.db"
        if not src_db.is_file() or src_db.stat().st_size < 1024 * 1024:
            continue
        dst_dir = non_sandbox_qq / acc_dir.name / "nt_db"
        dst_db = dst_dir / "nt_msg.db"
        dst_dir.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            s = Path(str(src_db) + suffix)
            d = Path(str(dst_db) + suffix)
            if d.exists():
                d.unlink()
            if s.is_file():
                res = subprocess.run(["cp", "-c", str(s), str(d)], capture_output=True)
                if res.returncode != 0:
                    shutil.copy2(s, d)
        print(f"[*] 已将沙盒真实库克隆到非沙盒目录供取密钥: {acc_dir.name} ({src_db.stat().st_size // (1024*1024)} MB)", flush=True)


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="macOS QQ (NTQQ) 免关 SIP 获取 dbKey 并写入本地缓存")
    parser.add_argument("--qq-app", default="", help="手动指定 QQ.app 路径（默认自动查找 /Applications/QQ.app）")
    args = parser.parse_args()

    work_root = Path("/tmp/shijian-qq-grab")
    key_dir = work_root / "keys"
    app_copy = work_root / "QQ.app"
    key_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    sync_sandbox_db_to_non_sandbox()

    qq_app = find_qq_app(args.qq_app)
    wrapper = qq_app / "Contents/Resources/app/wrapper.node"
    loc = locate_key_function(wrapper)
    va_hex = hex(loc.function_va)
    print(f"[1/4] 定位成功: {wrapper} -> {va_hex}", flush=True)

    if not app_copy.is_dir():
        print(f"[2/4] 正在创建临时 ad-hoc 签名 QQ 副本到 {app_copy}（约 10-20 秒，不改动原 QQ）…", flush=True)
        prepare_app(app_copy, source=qq_app)
    else:
        print(f"[2/4] 复用已有临时副本: {app_copy}", flush=True)

    lldb_script = Path(__file__).resolve().parent / "macos_qq_helper" / "lldb_capture.py"
    qq_bin = app_copy / "Contents/MacOS/QQ"
    env = os.environ.copy()
    env["QQNT_KEY_DIR"] = str(key_dir)

    print(
        "\n[3/4] 即将启动 LLDB 调试临时 QQ 副本（全程无需关闭 SIP）：\n"
        "  1. 等 QQ 登录窗口弹出后，正常点击登录并进入主界面；\n"
        "  2. 看到终端出现 `[qqnt-key] candidate saved privately` 后，直接关闭 QQ 窗口（或在终端按 Ctrl+C 输入 quit）；\n"
        "  3. 退出 LLDB 后脚本会自动校验并写入 Shijian 本地缓存。\n",
        flush=True,
    )
    cmd = [
        "lldb",
        str(qq_bin),
        "-o", f"command script import {lldb_script}",
        "-o", f"qqnt-install {va_hex}",
        "-o", "run",
    ]
    subprocess.run(cmd, env=env, check=False)

    print("\n[4/4] 校验并保存密钥…", flush=True)
    rc = verify_and_cache(key_dir)
    if rc == 0:
        print("\n[*] 正在清理临时 QQ 副本和候选目录…", flush=True)
        shutil.rmtree(work_root, ignore_errors=True)
        print("[OK] 完成！现在可以直接运行 .venv/bin/python desktop_main.py 打开 QQ 聊天记录！", flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
