# -*- coding: utf-8 -*-
r"""
wechat4_pc —— Windows 微信 4.x 本地库读取

能力
----
· 定位 `xwechat_files\<账号>\db_storage`
· 只读扫描进程里的 `Config.Cipher` 对象，取 enc_key（HMAC 校验）
· 按 SQLCipher 4 页面格式解密数据库
· 解析联系人 / 会话 / 消息（zstd 解压）

Config.Cipher 的对象布局参考 wcdb-key-tool（MIT）：
https://github.com/TANGandXUE/wcdb-key-tool
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac as hmac_mod
import json
import os
import re
import struct
import sys
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Optional

if sys.platform == "win32":
    import ctypes.wintypes as wt
else:
    wt = None

import psutil

try:
    from Crypto.Cipher import AES
except ImportError:                                           # pragma: no cover
    AES = None

try:
    import zstandard as zstd
except ImportError:                                           # pragma: no cover
    zstd = None

PAGE = 4096
KEY_SZ = 32
SALT_SZ = 16
RESERVE = 80
SQLITE_HDR = b"SQLite format 3\x00"

CONFIG_NEEDLE = b"com.Tencent.WCDB.Config.Cipher"
CONFIG_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
MAX_USER_ADDR = 0x0000_8000_0000_0000
BLOB_MAX = 1024
LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")

TYPE_LABEL = {
    1: "文本", 3: "图片", 34: "语音", 42: "名片", 43: "视频",
    47: "表情", 48: "位置", 49: "链接/文件", 50: "通话",
    10000: "系统", 10002: "系统",
}


# ── 数据目录 ─────────────────────────────────────────
def data_roots() -> list[Path]:
    out = []
    for env in ("SHIJIAN_WECHAT_ROOT", "WECHAT_ROOT"):
        v = os.environ.get(env)
        if v:
            out.append(Path(v))
    cfg = Path(os.environ.get("APPDATA", "")) / "Tencent" / "xwechat" / "config"
    if cfg.is_dir():
        for ini in cfg.glob("*.ini"):
            try:
                text = ini.read_text("utf-8", "ignore")
            except OSError:
                continue
            for m in re.finditer(r"([A-Za-z]:\\[^\r\n\"']{2,200})", text):
                p = Path(m.group(1).strip())
                if p.name.lower() == "xwechat_files" or p.is_dir():
                    out.append(p)
                    if p.name.lower() != "xwechat_files":
                        out.append(p / "xwechat_files")
    home = Path.home()
    if sys.platform == "darwin":
        out += [
            home / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files",
            home / "Library/Containers/com.tencent.xinWeChat/Data/Library/Application Support/com.tencent.xinWeChat",
            home / "Documents/xwechat_files",
        ]
    else:
        out += [home / "Documents" / "xwechat_files",
                home / "Documents" / "WeChat Files"]
    return [p for p in dict.fromkeys(out) if p.is_dir()]


def accounts() -> list[dict]:
    out = []
    seen = set()
    for root in data_roots():
        roots = [root] if root.name.lower() == "xwechat_files" else [root / "xwechat_files", root]
        for base in roots:
            if not base.is_dir():
                continue
            for acc in base.iterdir():
                db = acc / "db_storage"
                if not db.is_dir() or str(db).lower() in seen:
                    continue
                seen.add(str(db).lower())
                msg_db = next((p for p in sorted((db / "message").glob("message_*.db"))
                               if not p.name.endswith("_fts.db")), None)
                out.append({"account": acc.name, "root": str(acc),
                            "db_dir": str(db), "message_db": str(msg_db or "")})
    return out


def _pids() -> list[int]:
    out = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            name = (p.info["name"] or "").lower()
            if sys.platform == "darwin":
                if name != "wechat":
                    continue
            elif not name.startswith("weixin"):
                continue
            out.append((p.info["pid"], p.info["memory_info"].rss))
        except (psutil.Error, PermissionError):
            continue
    return [pid for pid, _ in sorted(out, key=lambda x: x[1], reverse=True)]


# ── 内存读取 ─────────────────────────────────────────
def _sip_enabled() -> bool:
    import subprocess
    try:
        r = subprocess.run(["csrutil", "status"], capture_output=True, text=True, timeout=3)
        return "enabled" in (r.stdout or "").lower()
    except Exception:
        return False


class _MacMem:
    """macOS 进程只读内存访问（基于 Mach VM API，递归遍历 submap）。"""
    VM_REGION_SUBMAP_SHORT_INFO_COUNT_64 = 12
    VM_PROT_READ = 1

    def __init__(self, pid: int):
        self.lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self.lib.mach_task_self.restype = ctypes.c_uint32
        self.lib.task_for_pid.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.POINTER(ctypes.c_uint32)]
        self.lib.task_for_pid.restype = ctypes.c_int
        self.lib.mach_vm_region_recurse.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self.lib.mach_vm_region_recurse.restype = ctypes.c_int
        self.lib.mach_vm_read_overwrite.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint64,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint64),
        ]
        self.lib.mach_vm_read_overwrite.restype = ctypes.c_int
        self.lib.mach_port_deallocate.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        self.lib.mach_port_deallocate.restype = ctypes.c_int

        self.self_task = self.lib.mach_task_self()
        self.task = ctypes.c_uint32(0)
        kr = self.lib.task_for_pid(self.self_task, int(pid), ctypes.byref(self.task))
        if kr != 0 or not self.task.value:
            if _sip_enabled():
                raise PermissionError(
                    "无法读取微信进程内存：macOS SIP 已开启。请短暂关闭 SIP 后用 sudo 运行获取一次密钥"
                    "（获取后会自动缓存，之后可重新开启 SIP），或在环境变量 SHIJIAN_WECHAT_KEY 中提供密钥。"
                )
            if os.geteuid() != 0:
                raise PermissionError("无法读取微信进程内存：请使用 sudo 运行以获取调试权限。")
            raise PermissionError(f"task_for_pid 失败（kr={kr}），无法打开微信进程。")

    def regions(self):
        addr = ctypes.c_uint64(0)
        size = ctypes.c_uint64(0)
        depth = ctypes.c_uint32(0)
        info = (ctypes.c_uint32 * 16)()
        while True:
            count = ctypes.c_uint32(self.VM_REGION_SUBMAP_SHORT_INFO_COUNT_64)
            kr = self.lib.mach_vm_region_recurse(
                self.task, ctypes.byref(addr), ctypes.byref(size),
                ctypes.byref(depth), ctypes.byref(info), ctypes.byref(count),
            )
            if kr != 0 or size.value == 0:
                break
            # vm_region_submap_short_info_64 (packed 4-byte):
            # info[0]=protection, info[1]=max_protection, info[2]=inheritance,
            # info[3..4]=offset(u64), info[5]=user_tag, info[6]=ref_count,
            # info[7]=shadow_depth(u16)+external_pager(u8)+share_mode(u8),
            # info[8]=is_submap(boolean_t)
            prot = int(info[0])
            is_submap = int(info[8])
            if is_submap:
                depth.value += 1
                continue
            base, sz = int(addr.value), int(size.value)
            if prot & self.VM_PROT_READ:
                yield base, sz
            nxt = base + sz
            if nxt <= base:
                break
            addr.value = nxt

    def read(self, addr: int, size: int) -> bytes:
        if size <= 0:
            return b""
        buf = ctypes.create_string_buffer(size)
        out_size = ctypes.c_uint64(0)
        kr = self.lib.mach_vm_read_overwrite(
            self.task, ctypes.c_uint64(addr), ctypes.c_uint64(size),
            buf, ctypes.byref(out_size),
        )
        if kr != 0 or out_size.value == 0:
            return b""
        return buf.raw[:out_size.value]

    def close(self):
        try:
            if self.task.value:
                self.lib.mach_port_deallocate(self.self_task, self.task)
                self.task.value = 0
        except Exception:                                     # noqa: BLE001
            pass


class _Mem:
    def __new__(cls, pid: int):
        if sys.platform == "darwin":
            return _MacMem(pid)
        return super().__new__(cls)

    def __init__(self, pid: int):
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.h = self.k32.OpenProcess(0x0010 | 0x0400, False, pid)
        if not self.h:
            raise PermissionError("无法打开微信进程（需要管理员权限）")

    def regions(self):
        class MBI(ctypes.Structure):
            _fields_ = [("Base", ctypes.c_uint64), ("AllocBase", ctypes.c_uint64),
                        ("AllocProtect", wt.DWORD), ("_p1", wt.DWORD),
                        ("Size", ctypes.c_uint64), ("State", wt.DWORD),
                        ("Protect", wt.DWORD), ("Type", wt.DWORD), ("_p2", wt.DWORD)]

        mbi = MBI()
        addr = 0
        while self.k32.VirtualQueryEx(self.h, ctypes.c_uint64(addr),
                                      ctypes.byref(mbi), ctypes.sizeof(mbi)):
            base, size = int(mbi.Base), int(mbi.Size)
            if size <= 0:
                break
            if mbi.State == 0x1000 and mbi.Protect in (0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80):
                yield base, size
            addr = base + size
            if addr <= base:
                break

    def read(self, addr: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t(0)
        if not self.k32.ReadProcessMemory(self.h, ctypes.c_uint64(addr), buf, size, ctypes.byref(n)):
            return b""
        return buf.raw[:n.value]

    def close(self):
        try:
            self.k32.CloseHandle(self.h)
        except Exception:                                     # noqa: BLE001
            pass


def _xor(data: bytes) -> bytes:
    m = CONFIG_XOR_MASK
    return bytes(b ^ m[i % len(m)] for i, b in enumerate(data))


def _u64(data: bytes, off: int) -> int:
    return struct.unpack_from("<Q", data, off)[0] if 0 <= off and off + 8 <= len(data) else 0


def _plain_candidates(blob: bytes) -> list[tuple[str, str | None]]:
    if not blob or len(blob) > BLOB_MAX:
        return []
    decoded = _xor(blob)
    out, seen = [], set()
    for m in LITERAL_RE.finditer(decoded):
        run = m.group(1).decode("ascii").lower()
        starts = [0]
        if len(run) > 96:
            starts += list(range(0, len(run) - 63, 32)) + [len(run) - 64]
        for s in dict.fromkeys(starts):
            if s < 0 or s + 64 > len(run):
                continue
            key = run[s:s + 64]
            raw = bytes.fromhex(key)
            if len(set(raw)) < 15:
                continue
            salt = run[s + 64:s + 96] if s + 96 <= len(run) else None
            item = (key, salt)
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _verify(enc_key: bytes, page1: bytes) -> bool:
    salt = page1[:SALT_SZ]
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key,
                                  bytes(b ^ 0x3A for b in salt), 2, dklen=KEY_SZ)
    h = hmac_mod.new(mac_key, page1[SALT_SZ: PAGE - RESERVE + 16], hashlib.sha512)
    h.update(struct.pack("<I", 1))
    return hmac_mod.compare_digest(h.digest(), page1[PAGE - 64: PAGE])


def _key_cache_path() -> Path:
    from .appdirs import app_dir
    return app_dir() / "wechat4" / "keys.json"


def _load_cached_keys(salt_pages: dict[str, bytes]) -> dict[str, str]:
    """从本地缓存或环境变量 SHIJIAN_WECHAT_KEY 中验证可用密钥（无需读进程内存）。"""
    exact_map: dict[str, str] = {}
    master_candidates: list[str] = []
    other_candidates: list[str] = []

    env_key = (os.environ.get("SHIJIAN_WECHAT_KEY") or "").strip().lower().removeprefix("0x")
    if len(env_key) == 64:
        master_candidates.append(env_key)

    cache_file = _key_cache_path()
    if cache_file.is_file():
        try:
            data = json.loads(cache_file.read_text("utf-8"))
            if isinstance(data, dict):
                for k_name, v in data.items():
                    k = str(v).strip().lower().removeprefix("0x")
                    if len(k) != 64:
                        continue
                    if k_name == "_account_master_key":
                        master_candidates.append(k)
                    elif len(k_name) == 32:
                        exact_map[k_name.lower()] = k
                    else:
                        other_candidates.append(k)
        except Exception:
            pass

    found: dict[str, str] = {}
    # 1) 按 salt 精确命中（O(N)，毫秒级）
    for sh, page1 in salt_pages.items():
        k_hex = exact_map.get(sh.lower())
        if not k_hex:
            continue
        try:
            raw = bytes.fromhex(k_hex)
        except ValueError:
            continue
        if _verify(raw, page1):
            found[sh] = k_hex

    if len(found) >= len(salt_pages):
        return found

    # 2) 对尚未命中的 salt，先试直接 enc_key 校验（无 PBKDF2 开销）
    for key_hex in dict.fromkeys(master_candidates + other_candidates):
        try:
            raw = bytes.fromhex(key_hex)
        except ValueError:
            continue
        for sh, page1 in salt_pages.items():
            if sh not in found and _verify(raw, page1):
                found[sh] = key_hex

    if len(found) >= len(salt_pages):
        return found

    # 3) 仅对仍未命中的新库，使用账号主密钥做 PBKDF2-HMAC-SHA512 (256000 轮) 派生并回写缓存
    newly_derived: dict[str, str] = {}
    for key_hex in dict.fromkeys(master_candidates):
        try:
            raw = bytes.fromhex(key_hex)
        except ValueError:
            continue
        for sh, page1 in salt_pages.items():
            if sh in found:
                continue
            derived = hashlib.pbkdf2_hmac("sha512", raw, page1[:SALT_SZ], 256000, dklen=KEY_SZ)
            if _verify(derived, page1):
                found[sh] = derived.hex()
                newly_derived[sh] = derived.hex()
    if newly_derived:
        _save_cached_keys(newly_derived)
    return found


def _save_cached_keys(found: dict[str, str]) -> None:
    if not found:
        return
    cache_file = _key_cache_path()
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        existing = {}
        if cache_file.is_file():
            existing = json.loads(cache_file.read_text("utf-8"))
            if not isinstance(existing, dict):
                existing = {}
        existing.update(found)
        cache_file.write_text(json.dumps(existing, indent=2), "utf-8")
    except Exception:
        pass


def scan_keys(db_dir: str,
              progress: Optional[Callable[[str], None]] = None,
              stop: Optional[Callable[[], bool]] = None) -> dict:
    """返回 {相对路径: {"salt":..., "key": 64hex}}。"""
    say = progress or (lambda m: None)
    dbs = []
    for p in Path(db_dir).rglob("*.db"):
        if p.name.endswith(("-wal", "-shm")) or p.stat().st_size < PAGE:
            continue
        page1 = p.open("rb").read(PAGE)
        dbs.append((str(p.relative_to(db_dir)), p, page1[:SALT_SZ].hex(), page1))
    if not dbs:
        raise ValueError("没有找到可解密的微信数据库")
    salt_pages = {}
    for rel, _p, salt, page1 in dbs:
        salt_pages.setdefault(salt, page1)
    say(f"发现 {len(dbs)} 个库，{len(salt_pages)} 个 salt")

    cached = _load_cached_keys(salt_pages)
    if len(cached) >= len(salt_pages):
        say(f"已从本地缓存命中全部 {len(cached)} 个密钥（无需扫描内存）")
        return {rel: {"salt": salt, "key": cached[salt]} for rel, _p, salt, _page in dbs if salt in cached}

    pid = next(iter(_pids()), 0)
    if not pid:
        if cached:
            return {rel: {"salt": salt, "key": cached[salt]} for rel, _p, salt, _page in dbs if salt in cached}
        raise ValueError("微信没有运行，请先登录微信")
    say(f"扫描微信进程 PID={pid} 的密钥…")
    mem = _Mem(pid)
    try:
        regions = list(mem.regions())
        found: dict[str, str] = dict(cached)
        needle_addrs = set()
        # 准备每个 salt 的二进制和 ASCII hex 形态，用于邻域扫描
        salt_bins = {bytes.fromhex(sh): sh for sh in salt_pages}
        hex64_re = re.compile(rb"[0-9a-fA-F]{64}")

        def _check_window(chunk: bytes, hit_pos: int, target_sh: str) -> None:
            if target_sh in found:
                return
            page1 = salt_pages[target_sh]
            lo = max(0, hit_pos - 2048)
            hi = min(len(chunk), hit_pos + 2048)
            win_buf = chunk[lo:hi]
            # 1) 优先检查窗口内 64 位 hex 字符串
            for m in hex64_re.finditer(win_buf):
                k_hex = m.group(0).decode("ascii").lower()
                raw = bytes.fromhex(k_hex)
                if len(set(raw)) >= 12 and _verify(raw, page1):
                    found[target_sh] = k_hex
                    return
            # 2) 检查窗口内 8 字节对齐的 32 字节原始 enc_key（SQLCipher codec_ctx 常见布局）
            for off in range(0, len(win_buf) - KEY_SZ + 1, 8):
                raw = win_buf[off:off + KEY_SZ]
                if len(set(raw)) >= 16 and _verify(raw, page1):
                    found[target_sh] = raw.hex()
                    return

        for base, size in regions:
            if len(found) >= len(salt_pages):
                break
            if stop and stop():
                break
            off = 0
            while off < size:
                chunk = mem.read(base + off, min(2 << 20, size - off))
                if not chunk:
                    break
                pos = chunk.find(CONFIG_NEEDLE)
                while pos >= 0:
                    needle_addrs.add(base + off + pos)
                    pos = chunk.find(CONFIG_NEEDLE, pos + 1)
                # 通用兜底 1：直接匹配内存中明文 x'<64hex><32hex>' 密钥字面量
                for m in LITERAL_RE.finditer(chunk):
                    run = m.group(1).decode("ascii").lower()
                    if len(run) >= 64:
                        key_hex = run[:64]
                        salt_hex = run[64:96] if len(run) >= 96 else None
                        if salt_hex and salt_hex in salt_pages and salt_hex not in found:
                            if _verify(bytes.fromhex(key_hex), salt_pages[salt_hex]):
                                found[salt_hex] = key_hex
                # 通用兜底 2：按 salt 命中点邻域扫描 64hex / 32B 原始 enc_key
                for s_bin, sh in salt_bins.items():
                    if sh in found:
                        continue
                    sp = chunk.find(s_bin)
                    while sp >= 0 and sh not in found:
                        _check_window(chunk, sp, sh)
                        sp = chunk.find(s_bin, sp + 1)
                off += len(chunk)
        if len(found) < len(salt_pages) and needle_addrs:
            patterns = [struct.pack("<Q", a) + struct.pack("<Q", len(CONFIG_NEEDLE))
                        for a in needle_addrs]
            for base, size in regions:
                if len(found) >= len(salt_pages):
                    break
                if stop and stop():
                    break
                data = mem.read(base, size)
                if not data:
                    continue
                for pat in patterns:
                    pos = data.find(pat)
                    while pos >= 0:
                        node = data[max(0, pos - 0x10): pos - 0x10 + 0x50]
                        if len(node) >= 0x40 and _u64(node, 0x10) in needle_addrs \
                                and _u64(node, 0x18) == len(CONFIG_NEEDLE):
                            cfg = _u64(node, 0x28)
                            obj = mem.read(cfg + 0x88, 0x28)
                            if len(obj) >= 0x18:
                                ptr, ln = _u64(obj, 8), _u64(obj, 0x10)
                                if 0 < ln <= BLOB_MAX:
                                    blob = mem.read(ptr, ln)
                                    for key_hex, salt_hex in _plain_candidates(blob):
                                        if salt_hex and salt_hex in salt_pages:
                                            if _verify(bytes.fromhex(key_hex), salt_pages[salt_hex]):
                                                found[salt_hex] = key_hex
                                        elif not salt_hex:
                                            for sh, page1 in salt_pages.items():
                                                if sh not in found and _verify(bytes.fromhex(key_hex), page1):
                                                    found[sh] = key_hex
                        pos = data.find(pat, pos + 1)
        if not found:
            raise ValueError("未在微信进程内存中找到通过 HMAC 校验的密钥")
        _save_cached_keys(found)
        out = {}
        for rel, _p, salt, _page in dbs:
            if salt in found:
                out[rel] = {"salt": salt, "key": found[salt]}
        say(f"密钥命中 {len(found)}/{len(salt_pages)} 个 salt")
        return out
    finally:
        mem.close()


# ── 解密 ─────────────────────────────────────────────
def decrypt_database(src: Path, dst: Path, enc_key_hex: str,
                     progress: Optional[Callable[[str], None]] = None) -> None:
    if AES is None:
        raise RuntimeError("缺少 pycryptodome")
    key = bytes.fromhex(enc_key_hex)
    dst.parent.mkdir(parents=True, exist_ok=True)
    total = max(1, src.stat().st_size // PAGE)
    with src.open("rb") as fi, dst.open("wb") as fo:
        for pgno in range(1, total + 1):
            page = fi.read(PAGE)
            if not page:
                break
            if len(page) < PAGE:
                page += b"\x00" * (PAGE - len(page))
            iv = page[PAGE - RESERVE: PAGE - RESERVE + 16]
            if pgno == 1:
                body = AES.new(key, AES.MODE_CBC, iv).decrypt(page[SALT_SZ: PAGE - RESERVE])
                fo.write(SQLITE_HDR + body + b"\x00" * RESERVE)
            else:
                body = AES.new(key, AES.MODE_CBC, iv).decrypt(page[: PAGE - RESERVE])
                fo.write(body + b"\x00" * RESERVE)
            if progress and pgno % 5000 == 0:
                progress(f"{dst.name}: {pgno}/{total} 页")


def decrypt_all(db_dir: str, keys: dict, out_dir: Path,
                progress: Optional[Callable[[str], None]] = None,
                stop: Optional[Callable[[], bool]] = None) -> Path:
    say = progress or (lambda m: None)
    for rel, info in keys.items():
        if stop and stop():
            break
        src = Path(db_dir) / rel
        dst = out_dir / rel
        say(f"解密 {rel}")
        decrypt_database(src, dst, info["key"])
    return out_dir


def _clone_with_wal(src: Path, dst: Path) -> None:
    """用 APFS cp -c（失败则普通复制）把主库及 -wal/-shm 热克隆到目标路径。"""
    import shutil
    import subprocess
    dst.parent.mkdir(parents=True, exist_ok=True)
    for suf in ("", "-wal", "-shm"):
        s = Path(str(src) + suf)
        d = Path(str(dst) + suf)
        if not s.is_file():
            continue
        if sys.platform == "darwin":
            r = subprocess.run(["cp", "-c", str(s), str(d)], capture_output=True)
            if r.returncode == 0:
                continue
        shutil.copy2(s, d)


def open_cipher_clone(src_db: Path, enc_key_hex: str, tmp_dir: Path):
    """热克隆加密库（含 -wal）并用 sqlcipher3 直连打开。"""
    from sqlcipher3 import dbapi2 as sc
    dst = tmp_dir / src_db.name
    _clone_with_wal(src_db, dst)
    salt = dst.open("rb").read(SALT_SZ).hex()
    con = sc.connect(str(dst))
    con.execute("PRAGMA cipher_page_size = 4096")
    con.execute(f"PRAGMA key = \"x'{enc_key_hex}{salt}'\"")
    con.execute("PRAGMA cipher_compatibility = 4")
    return con


def db_signature(db_dir: str) -> str:
    """极速指纹：检测 message_*.db 及其 -wal 是否有新写入。"""
    msg_dir = Path(db_dir) / "message"
    if not msg_dir.is_dir():
        return ""
    parts = []
    for p in sorted(msg_dir.glob("message_*.db*")):
        if "_fts" in p.name or p.name.endswith("-shm"):
            continue
        try:
            st = p.stat()
            parts.append(f"{p.name}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            continue
    return "|".join(parts)


# ── 解析 ─────────────────────────────────────────────
def load_contacts_from_conn(con) -> dict[str, dict]:
    out = {}
    try:
        for row in con.execute(
                "SELECT username, remark, nick_name, alias FROM contact"):
            u, remark, nick, alias = row
            if u:
                out[u] = {"remark": remark or "", "nick": nick or "", "alias": alias or ""}
    except Exception:                                         # noqa: BLE001
        pass
    return out


def load_contacts(contact_db: Path) -> dict[str, dict]:
    import sqlite3
    try:
        con = sqlite3.connect(str(contact_db))
        try:
            return load_contacts_from_conn(con)
        finally:
            con.close()
    except Exception:                                         # noqa: BLE001
        return {}


def _decompress(blob) -> bytes:
    if not blob:
        return b""
    if isinstance(blob, str):
        try:
            blob = bytes.fromhex(blob)
        except ValueError:
            blob = blob.encode("utf-8", "replace")
    if zstd is None:
        return bytes(blob)
    try:
        return zstd.ZstdDecompressor().decompress(bytes(blob), max_output_size=4 << 20)
    except Exception:                                         # noqa: BLE001
        return bytes(blob)


def iter_messages_from_conn(con, contacts: dict,
                            since_ts: int = 0,
                            stop: Optional[Callable[[], bool]] = None,
                            progress: Optional[Callable[[str], None]] = None) -> Iterable[dict]:
    say = progress or (lambda m: None)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'").fetchone():
        return
    id2name = {r[0]: r[1] for r in con.execute("SELECT rowid,user_name FROM Name2Id")}
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")]
    by_hash = {t[4:]: t for t in tables}
    table_owner = {}
    for _rid, name in id2name.items():
        h = hashlib.md5(name.encode()).hexdigest()
        if h in by_hash:
            table_owner[by_hash[h]] = name
    for t in tables:
        owner = table_owner.get(t, "")
        if not owner:
            continue
        if since_ts <= 0:
            say(f"读取 {owner}")
        sql = (
            f'SELECT local_id, sort_seq, local_type, create_time, real_sender_id, message_content '
            f'FROM "{t}" '
            + ("WHERE create_time >= ? " if since_ts > 0 else "")
            + "ORDER BY sort_seq ASC"
        )
        args = (since_ts,) if since_ts > 0 else ()
        for row in con.execute(sql, args):
            if stop and stop():
                raise InterruptedError("已停止")
            local_id, sort_seq, typ_raw, create_time, real_sender_id, msg_content = row
            typ_raw = int(typ_raw or 0)
            typ = typ_raw & 0xFFFFFFFF
            raw = _decompress(msg_content)
            text = ""
            if typ == 1:
                text = raw.decode("utf-8", "replace")
            elif typ == 49:
                body = raw.decode("utf-8", "replace")
                m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", body, re.S)
                if m:
                    text = m.group(1).strip()
            if not text:
                text = f"[{TYPE_LABEL.get(typ, '类型' + str(typ))}]"
            sender = id2name.get(real_sender_id, "")
            kind = "group" if owner.endswith("@chatroom") else "private"
            info = contacts.get(owner) or {}
            title = (info.get("remark") or info.get("nick") or owner)
            sinfo = contacts.get(sender) or {}
            if kind == "group":
                nick = sinfo.get("remark") or sinfo.get("nick") or ""
            else:
                if sender == owner:
                    nick = title
                else:
                    nick = sinfo.get("remark") or sinfo.get("nick") or "我"
            yield {
                "conv": f"wechat:{owner}",
                "kind": kind, "peer": owner, "title": title,
                "time": int(create_time or 0),
                "sender_uin": sender, "sender_uid": sender,
                "nickname": nick,
                "type": "text" if typ == 1 else "media",
                "type_label": TYPE_LABEL.get(typ, f"类型{typ}"),
                "text": text,
                "msg_id": str(local_id),
                "seq": str(sort_seq),
            }


def iter_messages(msg_db: Path, contacts: dict,
                  stop: Optional[Callable[[], bool]] = None,
                  progress: Optional[Callable[[str], None]] = None) -> Iterable[dict]:
    import sqlite3
    con = sqlite3.connect(str(msg_db))
    try:
        yield from iter_messages_from_conn(con, contacts, since_ts=0, stop=stop, progress=progress)
    finally:
        con.close()
