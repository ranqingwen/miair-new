"""SQLite 存储：管理员账号、音箱、键值设置。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .security import hash_password, password_stamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT NOT NULL UNIQUE,
    pwd_hash    TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS speakers (
    id            TEXT PRIMARY KEY,
    device_id     TEXT NOT NULL,
    name          TEXT NOT NULL,
    hardware      TEXT DEFAULT '',
    play_api      TEXT DEFAULT 'music',
    chunk_seconds INTEGER DEFAULT 20,
    -- 每台音箱两个服务开关：允许多音箱里只让其中一台能被发现
    airplay_enabled INTEGER DEFAULT 1,
    dlna_enabled    INTEGER DEFAULT 1,
    created_at    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """老库补列。SQLite 的 ADD COLUMN 带默认值会把已有行填成默认值，正好。"""
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(speakers)")}
        for name, ddl in (("airplay_enabled", "INTEGER DEFAULT 1"),
                          ("dlna_enabled", "INTEGER DEFAULT 1")):
            if name not in cols:
                self._conn.execute(f"ALTER TABLE speakers ADD COLUMN {name} {ddl}")

    # ---------------- 基础
    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # ---------------- 用户
    def count_users(self) -> int:
        row = self.one("SELECT COUNT(*) AS c FROM users")
        return int(row["c"]) if row else 0

    def ensure_admin(self, username: str, password: str) -> bool:
        if self.count_users():
            return False
        if not username or not password:
            return False
        now = int(time.time())
        self.execute(
            "INSERT INTO users(username, pwd_hash, created_at, updated_at) VALUES(?,?,?,?)",
            (username, hash_password(password), now, now),
        )
        return True

    def get_user(self, username: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM users WHERE username=?", (username,))

    def set_password(self, username: str, password: str) -> None:
        self.execute(
            "UPDATE users SET pwd_hash=?, updated_at=? WHERE username=?",
            (hash_password(password), int(time.time()), username),
        )

    def rename_user(self, old: str, new: str) -> None:
        self.execute(
            "UPDATE users SET username=?, updated_at=? WHERE username=?",
            (new, int(time.time()), old),
        )

    @staticmethod
    def stamp(user_row: sqlite3.Row | None) -> str:
        if not user_row:
            return ""
        return password_stamp(user_row["pwd_hash"])

    # ---------------- 音箱
    def list_speakers(self) -> list[dict]:
        return [dict(r) for r in self.all("SELECT * FROM speakers ORDER BY created_at")]

    def get_speaker(self, sid: str) -> dict | None:
        row = self.one("SELECT * FROM speakers WHERE id=?", (sid,))
        return dict(row) if row else None

    def add_speaker(self, sid: str, device_id: str, name: str, hardware: str,
                    play_api: str = "music", chunk_seconds: int = 20,
                    airplay_enabled: bool = True, dlna_enabled: bool = True) -> None:
        self.execute(
            "INSERT OR REPLACE INTO speakers(id, device_id, name, hardware, play_api,"
            " chunk_seconds, airplay_enabled, dlna_enabled, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (sid, device_id, name, hardware, play_api, chunk_seconds,
             int(airplay_enabled), int(dlna_enabled), int(time.time())),
        )

    def update_speaker(self, sid: str, **fields: Any) -> None:
        allowed = {"name", "play_api", "chunk_seconds", "hardware", "device_id",
                   "airplay_enabled", "dlna_enabled"}
        pairs = {k: v for k, v in fields.items() if k in allowed}
        if not pairs:
            return
        cols = ", ".join(f"{k}=?" for k in pairs)
        self.execute(f"UPDATE speakers SET {cols} WHERE id=?", (*pairs.values(), sid))

    def delete_speaker(self, sid: str) -> None:
        self.execute("DELETE FROM speakers WHERE id=?", (sid,))

    # ---------------- 键值
    def get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return default

    def put(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), int(time.time())),
        )

    def delete(self, key: str) -> None:
        self.execute("DELETE FROM kv WHERE key=?", (key,))

    def close(self) -> None:
        with self._lock:
            self._conn.close()
