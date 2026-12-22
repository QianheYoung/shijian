# -*- coding: utf-8 -*-
"""
ai_tools —— 面向 AI / MCP 的高级搜索、会话定位、上下文展开、最近动态与统计工具。

特点：
- 零依赖 Windows DLL，跨平台可用；
- 微信端直接复用持久化索引 ~/Library/Application Support/Shijian/wechat4/messages.sqlite；
- QQ 端支持已打开索引 + 本地缓存 dbKey 离线读 group_info.db / profile_info.db。
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import chats as qq_chats
from . import desktop_windows as win
from . import keyscan, localprofile
from .appdirs import app_dir


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, ValueError, OverflowError):
        return str(ts)


def _parse_ts(val) -> int:
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except ValueError:
            continue
    raise ValueError(f"无法解析时间：{s}（支持时间戳或 YYYY-MM-DD HH:MM:SS）")


def _date_bounds(start: str = "", end: str = "") -> tuple[int, int]:
    lo = _parse_ts(start) if start else 0
    hi = 0
    if end:
        s = end.strip()
        if len(s) == 10:
            hi = _parse_ts(s + " 23:59:59")
        else:
            hi = _parse_ts(s)
    return lo, hi


def default_wx_index() -> Optional[Path]:
    p = app_dir() / "wechat4" / "messages.sqlite"
    return p if p.is_file() else None


def default_qq_index() -> Optional[Path]:
    p = app_dir() / "qq" / "messages.sqlite"
    return p if p.is_file() else None


def open_readonly(index_path: Path) -> sqlite3.Connection:
    """以纯只读模式打开 SQLite 索引，绝不写入临时文件或 WAL/SHM。"""
    uri_base = Path(index_path).resolve().as_uri()
    try:
        return sqlite3.connect(uri_base + "?mode=ro", uri=True)
    except sqlite3.OperationalError:
        return sqlite3.connect(uri_base + "?mode=ro&immutable=1", uri=True)


def _primary_qq_store_and_key() -> tuple[Optional[str], Optional[str]]:
    stores = sorted(win.find_stores(win.roots()), key=lambda x: x.get("size", 0), reverse=True)
    if not stores:
        return None, None
    from . import keychain
    cached = keychain.load_json_map(keyscan.QQ_KEYCHAIN_SERVICE)
    for st in stores:
        db_path = st["path"]
        try:
            salt = keyscan.read_salt(db_path)
        except Exception:
            continue
        if salt in cached:
            return db_path, str(cached[salt])
    return stores[0]["path"], None


def local_qq_groups(q: str = "") -> list[dict]:
    """离线读取本机 QQ group_info.db 的全部群列表（无需 Windows DLL）。"""
    db_path, key = _primary_qq_store_and_key()
    if not db_path or not key:
        return []
    groups = qq_chats.load_group_names(str(Path(db_path).parent), key)
    ql = (q or "").strip().lower()
    out = []
    for uin, info in groups.items():
        name = str(info.get("name") or "")
        if ql and ql not in name.lower() and ql not in str(uin).lower():
            continue
        out.append({
            "uin": str(uin),
            "conv": f"group:{uin}",
            "name": name or f"群 {uin}",
            "members": int(info.get("members") or 0),
            "max_members": int(info.get("max_members") or 0),
        })
    out.sort(key=lambda x: x["members"], reverse=True)
    return out


def current_time_info() -> dict:
    """返回本机精确时间、时区与今天/昨天/本周一日期，供 AI 换算相对时间。"""
    from datetime import timedelta
    now = datetime.now().astimezone()
    today = now.date()
    yesterday = today - timedelta(days=1)
    monday = today - timedelta(days=today.weekday())
    return {
        "iso": now.isoformat(timespec="seconds"),
        "timestamp": int(now.timestamp()),
        "timezone": str(now.tzinfo or "local"),
        "today": today.isoformat(),
        "yesterday": yesterday.isoformat(),
        "week_start": monday.isoformat(),
    }


def resolve_conv(index_path: Path, conv_or_name: str) -> str:
    """支持直接传群名/好友昵称，自动解析为标准 conv（group:... / private:...）。"""
    val = (conv_or_name or "").strip()
    if not val:
        return ""
    if val.startswith(("group:", "private:")):
        return val
    con = open_readonly(index_path)
    try:
        # 1) 精确匹配 title 或 peer
        row = con.execute(
            "SELECT conv FROM chat WHERE title = ? OR peer = ? ORDER BY last DESC LIMIT 1",
            (val, val),
        ).fetchone()
        if row:
            return row[0]
        # 2) 模糊匹配 title / peer
        like = f"%{val.lower()}%"
        row = con.execute(
            "SELECT conv FROM chat WHERE LOWER(title) LIKE ? OR LOWER(peer) LIKE ? "
            "ORDER BY last DESC LIMIT 1",
            (like, like),
        ).fetchone()
        return row[0] if row else val
    finally:
        con.close()


def search_index(index_path: Path, q: str = "", conv: str = "", sender: str = "",
                 typ: str = "", start: str = "", end: str = "",
                 limit: int = 30) -> dict:
    """在标准 desktop_store SQLite 索引（微信或 QQ）中执行全局/多条件搜索。"""
    limit = max(1, min(int(limit or 30), 200))
    lo, hi = _date_bounds(start, end)
    where = []
    params: list = []

    if conv:
        conv = resolve_conv(index_path, conv)
        where.append("m.conv = ?")
        params.append(conv)
    if typ:
        where.append("m.typ = ?")
        params.append(typ)
    if lo:
        where.append("m.ts >= ?")
        params.append(lo)
    if hi:
        where.append("m.ts <= ?")
        params.append(hi)
    if sender:
        like_s = f"%{sender}%"
        where.append("(m.nick LIKE ? OR m.sender LIKE ? OR m.uid LIKE ?)")
        params.extend([like_s, like_s, like_s])

    q = (q or "").strip()
    con = open_readonly(index_path)
    try:
        use_fts = False
        if q:
            if len(q) >= 3:
                try:
                    # 检查 ft 是否有数据
                    has_ft = con.execute("SELECT 1 FROM ft LIMIT 1").fetchone()
                    if has_ft:
                        use_fts = True
                except sqlite3.Error:
                    use_fts = False
            if use_fts:
                escaped = '"' + q.replace('"', '""') + '"'
                where.append("m.id IN (SELECT rowid FROM ft WHERE ft MATCH ?)")
                params.append(escaped)
            else:
                where.append("(m.body LIKE ? OR m.search LIKE ?)")
                like_q = f"%{q}%"
                params.extend([like_q, like_q])

        clause = ("WHERE " + " AND ".join(where)) if where else ""
        total = con.execute(f"SELECT COUNT(*) FROM msg m {clause}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT m.id, m.conv, COALESCE(c.title, m.conv), m.ts, "
            f"COALESCE(NULLIF(m.nick, ''), NULLIF(m.sender, ''), m.uid, '?'), "
            f"m.typ, m.body "
            f"FROM msg m LEFT JOIN chat c ON c.conv = m.conv "
            f"{clause} ORDER BY m.ts DESC, m.id DESC LIMIT ?",
            params + [limit],
        ).fetchall()
    finally:
        con.close()

    items = [{
        "id": r[0], "conv": r[1], "title": r[2], "ts": r[3],
        "time_iso": _fmt_ts(r[3]), "sender": r[4], "type": r[5], "text": r[6] or "",
    } for r in rows]
    return {"total": int(total), "items": items}


def find_chat(q: str, wx_index: Optional[Path] = None,
              qq_index: Optional[Path] = None, limit: int = 30) -> list[dict]:
    """跨微信与 QQ 按名称/ID 模糊查找群聊和私聊。"""
    ql = (q or "").strip().lower()
    out: list[dict] = []

    # 1) 微信索引中的会话
    if wx_index and wx_index.is_file():
        con = open_readonly(wx_index)
        try:
            if ql:
                like = f"%{ql}%"
                rows = con.execute(
                    "SELECT conv, title, kind, total, last FROM chat "
                    "WHERE LOWER(title) LIKE ? OR LOWER(conv) LIKE ? OR LOWER(peer) LIKE ? "
                    "ORDER BY last DESC LIMIT ?",
                    (like, like, like, limit),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT conv, title, kind, total, last FROM chat "
                    "ORDER BY last DESC LIMIT ?", (limit,)
                ).fetchall()
            for r in rows:
                out.append({
                    "platform": "wechat", "conv": r[0], "title": r[1] or r[0],
                    "kind": r[2] or "", "total": int(r[3] or 0),
                    "last_iso": _fmt_ts(r[4] or 0),
                })
        finally:
            con.close()

    # 2) QQ 已打开索引中的会话
    seen_qq: set[str] = set()
    if qq_index and qq_index.is_file():
        con = open_readonly(qq_index)
        try:
            if ql:
                like = f"%{ql}%"
                rows = con.execute(
                    "SELECT conv, title, kind, total, last FROM chat "
                    "WHERE LOWER(title) LIKE ? OR LOWER(conv) LIKE ? OR LOWER(peer) LIKE ? "
                    "ORDER BY last DESC LIMIT ?",
                    (like, like, like, limit),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT conv, title, kind, total, last FROM chat "
                    "ORDER BY last DESC LIMIT ?", (limit,)
                ).fetchall()
            for r in rows:
                seen_qq.add(r[0])
                out.append({
                    "platform": "qq", "conv": r[0], "title": r[1] or r[0],
                    "kind": r[2] or "", "total": int(r[3] or 0),
                    "last_iso": _fmt_ts(r[4] or 0),
                })
        finally:
            con.close()

    # 3) QQ 离线 group_info.db + profile_info.db
    for g in local_qq_groups(q):
        if g["conv"] in seen_qq:
            continue
        seen_qq.add(g["conv"])
        out.append({
            "platform": "qq", "conv": g["conv"], "title": g["name"],
            "kind": "group", "total": g["members"], "last_iso": "(未索引，可调用 shijian_open 打开)",
        })
        if len(out) >= limit * 2:
            break

    if ql:
        db_path, key = _primary_qq_store_and_key()
        if db_path and key:
            p_db = localprofile.locate(db_path)
            if p_db:
                names = localprofile.load(p_db, key)
                hits = 0
                for uin, info in names.items():
                    nick = str(info.get("nick") or "")
                    remark = str(info.get("remark") or "")
                    if ql in nick.lower() or ql in remark.lower() or ql in str(uin):
                        conv = f"private:{uin}"
                        if conv not in seen_qq:
                            seen_qq.add(conv)
                            label = f"{remark} ({nick})" if remark and nick and remark != nick else (remark or nick or uin)
                            out.append({
                                "platform": "qq", "conv": conv, "title": label,
                                "kind": "private", "total": 0, "last_iso": "(联系人，可调用 shijian_open 打开)",
                            })
                            hits += 1
                            if hits >= 15:
                                break
    return out[:limit * 2]


def get_context(index_path: Path, conv: str, ts, before: int = 10, after: int = 10) -> dict:
    """获取某会话在指定时间点前后的完整对话上下文。"""
    conv = resolve_conv(index_path, conv)
    anchor_ts = _parse_ts(ts)
    before = max(0, min(int(before or 10), 50))
    after = max(0, min(int(after or 10), 50))
    con = open_readonly(index_path)
    try:
        title_row = con.execute("SELECT title FROM chat WHERE conv = ?", (conv,)).fetchone()
        title = title_row[0] if title_row else conv
        prev_rows = con.execute(
            "SELECT id, ts, COALESCE(NULLIF(nick, ''), NULLIF(sender, ''), uid, '?'), typ, body "
            "FROM msg WHERE conv = ? AND ts <= ? ORDER BY ts DESC, id DESC LIMIT ?",
            (conv, anchor_ts, before + 1),
        ).fetchall()
        prev_rows.reverse()
        next_rows = con.execute(
            "SELECT id, ts, COALESCE(NULLIF(nick, ''), NULLIF(sender, ''), uid, '?'), typ, body "
            "FROM msg WHERE conv = ? AND ts > ? ORDER BY ts ASC, id ASC LIMIT ?",
            (conv, anchor_ts, after),
        ).fetchall()
    finally:
        con.close()

    items = [{
        "id": r[0], "ts": r[1], "time_iso": _fmt_ts(r[1]),
        "sender": r[2], "type": r[3], "text": r[4] or "",
        "is_anchor": (r[1] == anchor_ts),
    } for r in (prev_rows + next_rows)]
    return {"conv": conv, "title": title, "anchor_ts": anchor_ts, "items": items}


def get_recent(wx_index: Optional[Path] = None, qq_index: Optional[Path] = None,
               hours: float = 24, platform: str = "all", conv: str = "",
               limit: int = 50) -> list[dict]:
    """拉取最近 N 小时的聊天消息（支持跨微信和 QQ 合并按时间倒序）。"""
    cutoff = int(time.time() - max(0.1, float(hours or 24)) * 3600)
    limit = max(1, min(int(limit or 50), 200))
    out: list[dict] = []

    targets = []
    if platform in ("all", "wechat") and wx_index and wx_index.is_file():
        targets.append(("wechat", wx_index))
    if platform in ("all", "qq") and qq_index and qq_index.is_file():
        targets.append(("qq", qq_index))

    for plat, idx in targets:
        con = open_readonly(idx)
        try:
            params: list = [cutoff]
            where = "WHERE m.ts >= ?"
            if conv:
                where += " AND m.conv = ?"
                params.append(conv)
            rows = con.execute(
                f"SELECT m.conv, COALESCE(c.title, m.conv), m.ts, "
                f"COALESCE(NULLIF(m.nick, ''), NULLIF(m.sender, ''), m.uid, '?'), "
                f"m.typ, m.body "
                f"FROM msg m LEFT JOIN chat c ON c.conv = m.conv "
                f"{where} ORDER BY m.ts DESC, m.id DESC LIMIT ?",
                params + [limit],
            ).fetchall()
            for r in rows:
                out.append({
                    "platform": plat, "conv": r[0], "title": r[1],
                    "ts": r[2], "time_iso": _fmt_ts(r[2]),
                    "sender": r[3], "type": r[4], "text": r[5] or "",
                })
        finally:
            con.close()

    out.sort(key=lambda x: x["ts"], reverse=True)
    return out[:limit]


def get_stats(index_path: Path, conv: str = "", start: str = "", end: str = "") -> dict:
    """统计总消息数、活跃天数、Top 发言人排行与消息类型分布。"""
    lo, hi = _date_bounds(start, end)
    where = []
    params: list = []
    if conv:
        conv = resolve_conv(index_path, conv)
        where.append("conv = ?")
        params.append(conv)
    if lo:
        where.append("ts >= ?")
        params.append(lo)
    if hi:
        where.append("ts <= ?")
        params.append(hi)
    clause = ("WHERE " + " AND ".join(where)) if where else ""

    con = open_readonly(index_path)
    try:
        total, min_ts, max_ts, active_days = con.execute(
            f"SELECT COUNT(*), MIN(ts), MAX(ts), "
            f"COUNT(DISTINCT date(ts, 'unixepoch', 'localtime')) "
            f"FROM msg {clause}", params
        ).fetchone()
        top_senders = con.execute(
            f"SELECT COALESCE(NULLIF(nick, ''), NULLIF(sender, ''), uid, '?') AS who, COUNT(*) AS n "
            f"FROM msg {clause} GROUP BY who ORDER BY n DESC LIMIT 10", params
        ).fetchall()
        type_dist = con.execute(
            f"SELECT COALESCE(NULLIF(typ, ''), '未知') AS t, COUNT(*) AS n "
            f"FROM msg {clause} GROUP BY t ORDER BY n DESC LIMIT 10", params
        ).fetchall()
    finally:
        con.close()

    return {
        "total": int(total or 0),
        "active_days": int(active_days or 0),
        "first_iso": _fmt_ts(min_ts or 0),
        "last_iso": _fmt_ts(max_ts or 0),
        "top_senders": [{"sender": r[0], "count": int(r[1])} for r in top_senders],
        "types": [{"type": r[0], "count": int(r[1])} for r in type_dist],
    }
