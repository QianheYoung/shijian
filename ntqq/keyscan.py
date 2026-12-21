# -*- coding: utf-8 -*-
"""
keyscan —— 从本机 QQ 进程内存直接取 nt_msg.db 密钥（零交互）

不需要：协议端、代理、登录操作、启动服务、配置、点击。
只需要：QQ 正在运行（且已登录过，库已被打开过一次）。

原理
----
SQLCipher 打开数据库时会为每个库建立 codec 上下文，里面同时持有：

    salt（16 字节，取自文件头）
    key material（由 dbKey 经 PBKDF2 派生，或 dbKey 原文）

这两个东西在同一块结构体内、距离很近。所以：

    ① 从 nt_msg.db 第 47..175 字节读 128 位十六进制 dbSalt（明文）
    ② 在 QQ 各进程内存里搜这个 salt（ASCII 128 字节 / 内嵌形式）
    ③ 命中点附近扫描 16 字节可打印 ASCII 串 → 候选
    ④ 每个候选直接拿去开库验证（读 sqlite_master 即可）
    ⑤ 第一个成功的即真密钥

相比"全内存盲扫 16 字节串再批量验证"（实测 3 万候选 0 命中），
先定位 salt 能把候选压到个位数，验证成本几乎为零。

兜底：salt 搜不到时（QQ 用了别的存储形态），退回分区扫描 + 边扫边验。

用法
----
    from ntqq import keyscan
    key = keyscan.grab("F:\\...\\nt_msg.db")           # 返回 dbKey 或 None
    key = keyscan.grab(path, work_db="nt_msg_work.db") # 指定验证用副本

    python -m ntqq.keyscan "<nt_msg.db>"
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Iterator, Optional

SALT_OFFSET = 47
SALT_LEN = 128

# ── Win32 ──────────────────────────────────────────────
if sys.platform == "win32":
    from ctypes import wintypes as w
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    MEM_COMMIT = 0x1000
    PAGE_READABLE = (0x02, 0x04, 0x20, 0x40, 0x80)

    class MEMORY_BASIC_INFORMATION64(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_ulonglong),
            ("AllocationBase", ctypes.c_ulonglong),
            ("AllocationProtect", w.DWORD),
            ("__alignment1", w.DWORD),
            ("RegionSize", ctypes.c_ulonglong),
            ("State", w.DWORD),
            ("Protect", w.DWORD),
            ("Type", w.DWORD),
            ("__alignment2", w.DWORD),
        ]

    k32.OpenProcess.restype = w.HANDLE
    k32.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    k32.CloseHandle.argtypes = (w.HANDLE,)
    k32.ReadProcessMemory.argtypes = (w.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
    k32.VirtualQueryEx.argtypes = (w.HANDLE, ctypes.c_void_p,
                                   ctypes.POINTER(MEMORY_BASIC_INFORMATION64), ctypes.c_size_t)
    k32.VirtualQueryEx.restype = ctypes.c_size_t
else:
    w = None
    k32 = None
    MEMORY_BASIC_INFORMATION64 = None


# ══════════════════════════════════════════════════════
# 一、进程枚举与内存读取
# ══════════════════════════════════════════════════════

def qq_pids(name_hints=("qq.exe", "qqex.exe")) -> list[int]:
    """
    列出所有 QQ 进程 PID（按内存占用降序，主进程在前）。
    """
    if sys.platform == "darwin":
        import psutil
        out_mac: list[tuple[int, int]] = []
        for p in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                nm = (p.info["name"] or "").casefold()
                if nm == "qq":
                    out_mac.append((p.info["pid"], p.info["memory_info"].rss))
            except (psutil.Error, PermissionError):
                continue
        return [pid for pid, _ in sorted(out_mac, key=lambda x: x[1], reverse=True)]

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID = w.HANDLE(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", w.DWORD),
            ("cntThreads", w.DWORD), ("th32ParentProcessID", w.DWORD),
            ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
            ("szExeFile", w.WCHAR * 260),
        ]

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID or snap is None:
        return []

    out: list[tuple[int, str]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            nm = entry.szExeFile.casefold()
            if nm in name_hints:
                out.append((entry.th32ProcessID, nm))
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)

    # 按工作集排序需要额外查询；这里简易地按 PID 逆序（主进程通常较小）不可靠，
    # 故直接全部返回，由调用方按可读性过滤。
    return [pid for pid, _ in out]


def _open(pid: int):
    if sys.platform == "darwin":
        from .wechat4_pc import _MacMem
        return _MacMem(pid)
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    return h if h else None


def _close(h):
    if sys.platform == "darwin":
        h.close()
    elif k32 is not None:
        k32.CloseHandle(h)


def readable_regions(h) -> Iterator[tuple[int, int]]:
    """枚举可读的已提交内存区间 (base, size)。"""
    if sys.platform == "darwin":
        yield from h.regions()
        return
    addr = 0
    mbi = MEMORY_BASIC_INFORMATION64()
    limit = 0x7FFFFFFFFFFF
    while addr < limit:
        got = k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                 ctypes.sizeof(mbi))
        if not got:
            break
        base, size, state, prot = mbi.BaseAddress, mbi.RegionSize, mbi.State, mbi.Protect
        if state == MEM_COMMIT and prot in PAGE_READABLE and size:
            yield base, size
        nxt = base + size
        if nxt <= addr:
            break
        addr = nxt


def read_mem(h, base: int, size: int) -> Optional[bytes]:
    if sys.platform == "darwin":
        data = h.read(base, size)
        return data if data else None
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    if k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size, ctypes.byref(got)) and got.value:
        return buf.raw[:got.value]
    return None


# ══════════════════════════════════════════════════════
# 二、salt 读取
# ══════════════════════════════════════════════════════

def read_salt(db_path: str) -> str:
    with open(db_path, "rb") as f:
        head = f.read(SALT_OFFSET + SALT_LEN)
    if len(head) < SALT_OFFSET + SALT_LEN:
        raise ValueError("文件不足 175 字节，不是 NTQQ 数据库。")
    salt = head[SALT_OFFSET:SALT_OFFSET + SALT_LEN].decode("ascii", "replace")
    if not re.fullmatch(r"[0-9a-fA-F]{128}", salt):
        raise ValueError("第 47–175 字节不是 128 位十六进制 dbSalt。")
    return salt


def salt_patterns(salt_hex: str) -> list[bytes]:
    """
    salt 在内存里可能的几种形态，按命中概率排序。

    128 hex 字符 = 64 字节。SQLCipher 标准 salt 是 16 字节，
    故 128 hex 可能是 4 段 16 字节，也可能是 NTQQ 自有格式。
    全试。
    """
    pats: list[bytes] = []

    # ① 原文 128 字节 ASCII
    pats.append(salt_hex.encode("ascii"))
    pats.append(salt_hex.upper().encode("ascii"))
    # ② 转成 64 字节二进制
    try:
        pats.append(bytes.fromhex(salt_hex))
    except ValueError:
        pass
    # ③ 前/后 32 hex → 16 字节二进制（SQLCipher 标准 salt）
    for seg in (salt_hex[:32], salt_hex[-32:], salt_hex[32:64], salt_hex[64:96]):
        try:
            pats.append(bytes.fromhex(seg))
        except ValueError:
            pass
    # ④ UTF-16LE 的 128 字符
    pats.append(salt_hex.encode("utf-16-le"))

    # 去重、去空
    seen, out = set(), []
    for p in pats:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


# ══════════════════════════════════════════════════════
# 三、候选提取
# ══════════════════════════════════════════════════════

_PRINT16 = re.compile(rb"[\x20-\x7e]{16}")


def candidates_near(blob: bytes, window: int = 8192) -> list[str]:
    """
    在 salt 命中点附近窗口内提取 16 字节可打印 ASCII 候选。
    """
    out: list[str] = []
    for m in _PRINT16.finditer(blob):
        s = m.group()
        if s in out:
            continue
        out.append(s.decode("ascii"))
        if len(out) >= 64:
            break
    return out


def candidates_whole(blob: bytes, cap: int = 4000) -> list[str]:
    """整块内存里的 16 字节可打印串（兜底用，按出现顺序）。"""
    out: list[str] = []
    for m in _PRINT16.finditer(blob):
        s = m.group().decode("ascii")
        out.append(s)
        if len(out) >= cap:
            break
    return out


# ══════════════════════════════════════════════════════
# 四、验证
# ══════════════════════════════════════════════════════

def make_verifier(work_db: str):
    """
    返回 verify(key)->bool。

    优先用 sqlcipher3 直接开库（权威）；没有 sqlcipher3 时用弱校验（长度/字符集）。
    """
    try:
        from sqlcipher3 import dbapi2 as sc
    except ImportError:
        sc = None

    if sc is None:
        def weak(key: str) -> bool:
            return 8 <= len(key) <= 64 and all(0x20 <= ord(ch) < 0x7f for ch in key)
        return weak

    def strict(key: str) -> bool:
        try:
            conn = sc.connect(work_db)
            conn.execute("PRAGMA cipher_page_size = 4096")
            conn.execute(f"PRAGMA key = '{key}'")
            conn.execute("PRAGMA kdf_iter = 4000")
            conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA1")
            conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512")
            n = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
            conn.close()
            return n > 0
        except Exception:                                     # noqa: BLE001
            return False

    return strict


# ══════════════════════════════════════════════════════
# 五、主流程
# ══════════════════════════════════════════════════════

def prepare_work(db_path: str, work_db: Optional[str] = None) -> str:
    """剥头生成验证用副本（保留 WAL）。"""
    if work_db is None:
        work_db = os.path.join(os.path.dirname(os.path.abspath(db_path)), ".nt_msg_work.db")
    expected_size = os.path.getsize(db_path) - 1024
    if os.path.exists(work_db) and os.path.getsize(work_db) == expected_size:
        return work_db

    size = os.path.getsize(db_path) - 1024
    with open(db_path, "rb") as f, open(work_db, "wb") as o:
        f.seek(1024)
        left = size
        while left > 0:
            buf = f.read(min(8 << 20, left))
            if not buf:
                break
            o.write(buf)
            left -= len(buf)

    wal = db_path + "-wal"
    if os.path.exists(wal):
        import shutil
        try:
            shutil.copy2(wal, work_db + "-wal")
        except OSError:
            pass
    return work_db


def _qq_cache_path() -> Path:
    from .appdirs import app_dir
    return app_dir() / "qq" / "keys.json"


def _load_cached_qq_key(salt: str, verify) -> Optional[str]:
    candidates: list[str] = []
    env_k = (os.environ.get("SHIJIAN_QQ_KEY") or "").strip()
    if env_k:
        candidates.append(env_k)
    cf = _qq_cache_path()
    if cf.is_file():
        try:
            data = json.loads(cf.read_text("utf-8"))
            if isinstance(data, dict):
                if salt in data:
                    candidates.insert(0, str(data[salt]))
                for v in data.values():
                    candidates.append(str(v))
        except Exception:
            pass
    for k in dict.fromkeys(candidates):
        if k and verify(k):
            return k
    return None


def _save_cached_qq_key(salt: str, key: str) -> None:
    cf = _qq_cache_path()
    try:
        cf.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(cf.read_text("utf-8")) if cf.is_file() else {}
        if not isinstance(data, dict):
            data = {}
        data[salt] = key
        cf.write_text(json.dumps(data, indent=2), "utf-8")
    except Exception:
        pass


def grab(db_path: str, work_db: Optional[str] = None,
         verbose: bool = True) -> Optional[str]:
    """
    从 QQ 进程内存直接取密钥。

    返回 dbKey（成功）或 None（失败）。
    """
    log = (lambda m: print(m, flush=True)) if verbose else (lambda m: None)

    salt = read_salt(db_path)
    log(f"[1/4] dbSalt = {salt[:36]}…")

    work = prepare_work(db_path, work_db)
    verify = make_verifier(work)

    cached = _load_cached_qq_key(salt, verify)
    if cached:
        log("[+] 已从本地缓存命中 QQ dbKey（无需扫描内存）")
        return cached

    pats = salt_patterns(salt)
    # 同时把偏移 1024 处的 16 字节 SQLCipher 真实 salt 加入搜索模式
    try:
        with open(db_path, "rb") as _f:
            _f.seek(1024)
            _csalt = _f.read(16)
            if len(_csalt) == 16 and _csalt not in pats:
                pats.insert(0, _csalt)
    except OSError:
        pass
    log(f"[2/4] salt 形态 {len(pats)} 种，扫 QQ 进程…")

    pids = qq_pids()
    if not pids:
        log("[-] 未找到 QQ 进程。请先启动并登录 QQ。")
        return None
    log(f"      PID: {pids}")

    tried: set[str] = set()

    # ── 第一轮：salt 附近取候选
    log("[3/4] 第一轮：定位 salt，就近提取候选")
    for pid in pids:
        h = _open(pid)
        if not h:
            continue
        try:
            for base, size in readable_regions(h):
                if size > 512 << 20:                 # 超大区一次读不完，跳过
                    continue
                blob = read_mem(h, base, size)
                if not blob:
                    continue
                for pat in pats:
                    start = 0
                    while True:
                        idx = blob.find(pat, start)
                        if idx < 0:
                            break
                        start = idx + 1
                        lo = max(0, idx - 8192)
                        hi = min(len(blob), idx + 8192)
                        for cand in candidates_near(blob[lo:hi]):
                            if cand in tried:
                                continue
                            tried.add(cand)
                            if verify(cand):
                                log(f"[+] 命中 pid={pid} offset=0x{base + idx:x}")
                                log(f"    dbKey = {cand!r}  ({len(cand)} B)")
                                _save_cached_qq_key(salt, cand)
                                return cand
        finally:
            _close(h)

    log(f"      第一轮试了 {len(tried)} 个候选，未命中")

    # ── 第二轮：全内存扫 16 字节串（兜底）
    log("[4/4] 第二轮：全内存扫描（兜底）")
    for pid in pids:
        h = _open(pid)
        if not h:
            continue
        try:
            for base, size in readable_regions(h):
                if size > 256 << 20:
                    continue
                blob = read_mem(h, base, size)
                if not blob:
                    continue
                for cand in candidates_whole(blob):
                    if cand in tried:
                        continue
                    tried.add(cand)
                    if verify(cand):
                        log(f"[+] 命中 pid={pid} offset=0x{base:x}")
                        log(f"    dbKey = {cand!r}  ({len(cand)} B)")
                        _save_cached_qq_key(salt, cand)
                        return cand
        finally:
            _close(h)

    log(f"[-] 共试 {len(tried)} 个候选，未命中。")
    log("    可能原因：QQ 尚未登录 / 库未被打开过 / QQ 版本改变了存储形态。")
    return None


# ══════════════════════════════════════════════════════
# 六、CLI
# ══════════════════════════════════════════════════════

if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                        # noqa: BLE001
        pass

    if len(sys.argv) < 2:
        print("用法: python -m ntqq.keyscan <nt_msg.db> [work_db]")
        sys.exit(1)

    t0 = time.time()
    k = grab(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
    print(f"耗时 {time.time() - t0:.1f}s")
    sys.exit(0 if k else 1)
