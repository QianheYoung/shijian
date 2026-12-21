# -*- coding: utf-8 -*-
"""微信 4.x 页面后端：扫描密钥 → 解密 → 建索引 → 查询/导出。"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import desktop_store as store
from . import wechat4_pc
from .appdirs import app_dir


class WeChat4Core:
    platform = "wechat4"

    def __init__(self, workdir=None):
        self._dir = Path(workdir) if workdir else app_dir() / "wechat4"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._index = self._dir / "messages.sqlite"
        self._source = ""
        self._status = ""
        self._busy = False
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._db_dir = ""
        self._opened_db_dir = ""
        self._last_sig = ""

    # ── 状态 ────────────────────────────────────────
    def _set_status(self, text):
        self._status = text or ""

    def _check(self):
        if self._cancel.is_set():
            raise InterruptedError("已停止")

    @contextmanager
    def _job(self, text):
        with self._lock:
            self._busy = True
            self._cancel.clear()
            self._set_status(text)
            try:
                yield
            finally:
                self._busy = False

    def job(self):
        return {"busy": self._busy, "text": self._status}

    def cancel(self):
        self._cancel.set()
        return True

    # ── 检测 ────────────────────────────────────────
    def detect(self):
        return {"accounts": wechat4_pc.accounts()}

    # ── 打开 ────────────────────────────────────────
    def open(self, db_dir=None):
        accs = wechat4_pc.accounts()
        if not accs:
            raise ValueError("没有找到微信 4.x 数据目录。")
        if not db_dir:
            db_dir = accs[0]["db_dir"]
        db_dir = str(db_dir)

        with self._job("正在读取微信…"):
            self._set_status("扫描 Config.Cipher 取密钥…")
            keys = wechat4_pc.scan_keys(db_dir, progress=self._set_status,
                                        stop=self._cancel.is_set)
            if not keys:
                raise ValueError("没有取到可用密钥。")
            work = Path(tempfile.mkdtemp(prefix="shijian-wx4-"))
            try:
                self._set_status("解密数据库…")
                wechat4_pc.decrypt_all(db_dir, keys, work,
                                       progress=self._set_status,
                                       stop=self._cancel.is_set)
                contact_db = work / "contact" / "contact.db"
                contacts = wechat4_pc.load_contacts(contact_db) if contact_db.is_file() else {}

                msg_dbs = sorted((work / "message").glob("message_*.db"))
                msg_dbs = [p for p in msg_dbs if p.name[8:-3].isdigit()]
                if not msg_dbs:
                    raise ValueError("解密后没有找到 message_*.db")

                def rows():
                    for db in msg_dbs:
                        yield from wechat4_pc.iter_messages(
                            db, contacts, stop=self._cancel.is_set,
                            progress=self._set_status)

                staging = self._dir / (uuid.uuid4().hex + ".building")
                try:
                    self._set_status("建立索引…")
                    store.build_index(staging, rows(), self._set_status,
                                      self._check, fast=False)
                    info = store.describe_index(staging)
                    owned = self._dir / "messages.sqlite"
                    staging.replace(owned)
                    self._index = owned
                    self._db_dir = db_dir
                    self._opened_db_dir = str(Path(db_dir).resolve())
                    self._last_sig = wechat4_pc.db_signature(db_dir)
                    self._source = f"微信 {Path(db_dir).parent.name}"
                finally:
                    staging.unlink(missing_ok=True)
                return {"account": Path(db_dir).parent.name,
                        "db_dir": self._opened_db_dir,
                        "messages": info.get("messages", 0),
                        "chats": info.get("chats", 0),
                        "contacts": len(contacts),
                        "source": self._source}
            finally:
                shutil.rmtree(work, ignore_errors=True)

    # ── 实时增量同步（WAL 热克隆 + SQLCipher 直连）────
    def sync_incremental(self, db_dir=None, force=False, allow_default=False):
        """
        检测已打开账号的 message_*.db 与 *-wal 变化，若有新消息则秒级增量写入 messages.sqlite。
        严格绑定当前已打开账号与索引，防止切换未完成时串刷其他账号。
        """
        if not self._index.is_file():
            return {"updated": False, "added": 0, "reason": "no_index"}
        if not self._sync_lock.acquire(blocking=False):
            return {"updated": False, "added": 0, "reason": "busy"}
        try:
            opened_dir = self._opened_db_dir
            req_dir = str(Path(db_dir).resolve()) if db_dir else ""
            if opened_dir:
                if req_dir and req_dir != opened_dir:
                    return {"updated": False, "added": 0, "reason": "account_mismatch"}
                target_dir = opened_dir
            elif req_dir:
                target_dir = req_dir
            elif allow_default:
                accs = wechat4_pc.accounts()
                if not accs:
                    return {"updated": False, "added": 0, "reason": "no_account"}
                target_dir = str(Path(accs[0]["db_dir"]).resolve())
            else:
                return {"updated": False, "added": 0, "reason": "not_opened"}

            sig = wechat4_pc.db_signature(target_dir)
            if not sig:
                return {"updated": False, "added": 0, "reason": "no_db"}
            if not force and sig == self._last_sig:
                return {"updated": False, "added": 0}

            keys = wechat4_pc.scan_keys(target_dir)
            if not keys:
                return {"updated": False, "added": 0, "reason": "no_keys"}

            con_idx = sqlite3.connect(str(self._index))
            try:
                max_ts = int(con_idx.execute("SELECT COALESCE(MAX(ts), 0) FROM msg").fetchone()[0] or 0)
            finally:
                con_idx.close()
            since_ts = max(0, max_ts - 5)

            added = 0
            work = Path(tempfile.mkdtemp(prefix="shijian-wx4-sync-"))
            try:
                contacts = {}
                contact_rel = next((r for r in keys if r.replace("\\", "/").endswith("contact/contact.db")), None)
                if contact_rel:
                    try:
                        c_con = wechat4_pc.open_cipher_clone(Path(target_dir) / contact_rel, keys[contact_rel]["key"], work)
                        try:
                            contacts = wechat4_pc.load_contacts_from_conn(c_con)
                        finally:
                            c_con.close()
                    except Exception:
                        pass

                new_rows = []
                for rel, info in sorted(keys.items()):
                    norm = rel.replace("\\", "/")
                    if not (norm.startswith("message/message_") and norm.endswith(".db")):
                        continue
                    stem = Path(norm).name[8:-3]
                    if not stem.isdigit():
                        continue
                    m_con = wechat4_pc.open_cipher_clone(Path(target_dir) / rel, info["key"], work)
                    try:
                        for rec in wechat4_pc.iter_messages_from_conn(m_con, contacts, since_ts=since_ts):
                            new_rows.append(rec)
                    finally:
                        m_con.close()

                if new_rows:
                    con_idx = sqlite3.connect(str(self._index))
                    try:
                        existing = set(
                            con_idx.execute(
                                "SELECT conv, mid, ts FROM msg WHERE ts >= ?", (since_ts,)
                            ).fetchall()
                        )
                        has_ft = bool(
                            con_idx.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ft'"
                            ).fetchone()
                        )
                        touched_convs: dict[str, tuple[str, str, str]] = {}
                        with con_idx:
                            for rec in new_rows:
                                kind = rec["kind"]
                                peer = str(rec["peer"])
                                conv = f"{kind}:{peer}"
                                mid = str(rec.get("msg_id") or "")
                                ts = int(rec.get("time") or 0)
                                if (conv, mid, ts) in existing:
                                    continue
                                existing.add((conv, mid, ts))
                                body = str(rec.get("text") or "")
                                nick = str(rec.get("nickname") or "")
                                sender = str(rec.get("sender_uin") or "")
                                uid = str(rec.get("sender_uid") or "")
                                typ = str(rec.get("type_label") or "")
                                seq = str(rec.get("seq") or "")
                                search_txt = body.casefold()
                                cur = con_idx.execute(
                                    "INSERT INTO msg(conv,ts,sender,uid,nick,role,typ,body,mid,seq,extra,search) "
                                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (conv, ts, sender, uid, nick, "", typ, body, mid, seq, "{}", search_txt),
                                )
                                if has_ft and search_txt:
                                    con_idx.execute(
                                        "INSERT INTO ft(rowid, search) VALUES(?, ?)",
                                        (cur.lastrowid, search_txt),
                                    )
                                touched_convs[conv] = (kind, peer, str(rec.get("title") or peer))
                                added += 1
                            for conv, (kind, peer, title) in touched_convs.items():
                                cnt, last_t = con_idx.execute(
                                    "SELECT COUNT(*), MAX(ts) FROM msg WHERE conv = ?", (conv,)
                                ).fetchone()
                                con_idx.execute(
                                    "INSERT INTO chat(conv,kind,peer,title,total,last) VALUES(?,?,?,?,?,?) "
                                    "ON CONFLICT(conv) DO UPDATE SET title=excluded.title, total=excluded.total, last=excluded.last",
                                    (conv, kind, peer, title, int(cnt or 0), int(last_t or 0)),
                                )
                    finally:
                        con_idx.close()
                self._last_sig = sig
                return {"updated": added > 0, "added": added, "max_ts": max(max_ts, max((r["time"] for r in new_rows), default=max_ts))}
            finally:
                shutil.rmtree(work, ignore_errors=True)
        finally:
            self._sync_lock.release()

    # ── 查询 ────────────────────────────────────────
    def chats(self):
        if not self._index.is_file():
            return []
        con = sqlite3.connect(str(self._index))
        try:
            rows = con.execute(
                "SELECT m.conv,c.title,c.kind,COUNT(*),MAX(m.ts) "
                "FROM msg m JOIN chat c ON c.conv=m.conv "
                "GROUP BY m.conv ORDER BY MAX(m.ts) DESC").fetchall()
        finally:
            con.close()
        return [{"conv": r[0], "title": r[1], "kind": r[2],
                 "count": r[3], "time": r[4]} for r in rows]

    def messages(self, conv, q="", cursor=None):
        return store.page(str(self._index), {"conv": conv, "q": q}, cursor)

    def export(self, conv, fmt="jsonl", out=None):
        if not out:
            raise ValueError("需要输出路径")
        with self._job("正在导出微信记录…"):
            n = store.export_file(self._index, out, fmt, {"conv": conv},
                                  self._set_status, self._check)
        return {"out": out, "count": n}
