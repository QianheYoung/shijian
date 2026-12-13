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
                    self._source = f"微信 {Path(db_dir).parent.name}"
                finally:
                    staging.unlink(missing_ok=True)
                return {"account": Path(db_dir).parent.name,
                        "messages": info.get("messages", 0),
                        "chats": info.get("chats", 0),
                        "contacts": len(contacts),
                        "source": self._source}
            finally:
                shutil.rmtree(work, ignore_errors=True)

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
