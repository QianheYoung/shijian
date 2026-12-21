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
            if (p.info["name"] or "").lower().startswith("weixin"):
                out.append((p.info["pid"], p.info["memory_info"].rss))
        except (psutil.Error, PermissionError):
            continue
    return [pid for pid, _ in sorted(out, key=lambda x: x[1], reverse=True)]


# ── 内存读取 ─────────────────────────────────────────
class _Mem:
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

    pid = next(iter(_pids()), 0)
    if not pid:
        raise ValueError("微信没有运行，请先登录微信")
    say(f"扫描 Weixin.exe PID={pid} 的 Config.Cipher…")
    mem = _Mem(pid)
    try:
        regions = list(mem.regions())
        needle_addrs = set()
        for base, size in regions:
            off = 0
            while off < size:
                chunk = mem.read(base + off, min(2 << 20, size - off))
                if not chunk:
                    break
                pos = chunk.find(CONFIG_NEEDLE)
                while pos >= 0:
                    needle_addrs.add(base + off + pos)
                    pos = chunk.find(CONFIG_NEEDLE, pos + 1)
                off += len(chunk)
        if not needle_addrs:
            raise ValueError("内存里没有 Config.Cipher，微信版本可能不支持")
        patterns = [struct.pack("<Q", a) + struct.pack("<Q", len(CONFIG_NEEDLE))
                    for a in needle_addrs]
        found: dict[str, str] = {}
        seen = set()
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
            raise ValueError("扫描到 Config.Cipher，但没有密钥通过 HMAC 校验")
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


# ── 解析 ─────────────────────────────────────────────
def load_contacts(contact_db: Path) -> dict[str, dict]:
    import sqlite3
    out = {}
    try:
        con = sqlite3.connect(str(contact_db))
        for row in con.execute(
                "SELECT username, remark, nick_name, alias FROM contact"):
            u, remark, nick, alias = row
            if u:
                out[u] = {"remark": remark or "", "nick": nick or "", "alias": alias or ""}
        con.close()
    except Exception:                                         # noqa: BLE001
        pass
    return out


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


def iter_messages(msg_db: Path, contacts: dict,
                  stop: Optional[Callable[[], bool]] = None,
                  progress: Optional[Callable[[str], None]] = None) -> Iterable[dict]:
    import sqlite3
    say = progress or (lambda m: None)
    con = sqlite3.connect(str(msg_db))
    con.row_factory = sqlite3.Row
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'").fetchone():
        con.close()
        return
    id2name = {r["rowid"]: r["user_name"] for r in con.execute(
        "SELECT rowid,user_name FROM Name2Id")}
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
        say(f"读取 {owner}")
        for row in con.execute(f'SELECT * FROM "{t}" ORDER BY sort_seq ASC'):
            if stop and stop():
                raise InterruptedError("已停止")
            typ_raw = int(row["local_type"] or 0)
            typ = typ_raw & 0xFFFFFFFF
            sub = typ_raw >> 32
            raw = _decompress(row["message_content"])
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
            sender = id2name.get(row["real_sender_id"], "")
            kind = "group" if owner.endswith("@chatroom") else "private"
            info = contacts.get(owner) or {}
            title = (info.get("remark") or info.get("nick") or owner)
            if kind == "group":
                sinfo = contacts.get(sender) or {}
                nick = sinfo.get("remark") or sinfo.get("nick") or ""
            else:
                nick = title if sender and sender != owner else ""
            yield {
                "conv": f"wechat:{owner}",
                "kind": kind, "peer": owner, "title": title,
                "time": int(row["create_time"] or 0),
                "sender_uin": sender, "sender_uid": sender,
                "nickname": nick,
                "type": "text" if typ == 1 else "media",
                "type_label": TYPE_LABEL.get(typ, f"类型{typ}"),
                "text": text,
                "msg_id": str(row["local_id"]),
                "seq": str(row["sort_seq"]),
            }
    con.close()
