# python3, db.py, CPython 3.11+, Railway
"""SQLite persistence for ig-watcher."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Optional

import aiosqlite

DB_PATH = os.environ.get("DB_PATH", "igwatch.db")


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class DB:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        self.conn: Optional[aiosqlite.Connection] = None

    async def open(self) -> None:
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA foreign_keys=ON")
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS allowed (
                telegram_id INTEGER PRIMARY KEY,
                added_by INTEGER,
                added_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                client_name TEXT,
                username TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                added_at TEXT NOT NULL,
                last_checked TEXT,
                last_result TEXT,
                unbanned_at TEXT,
                UNIQUE(owner_id, username)
            );
            CREATE TABLE IF NOT EXISTS settings (
                owner_id INTEGER PRIMARY KEY,
                discord_webhook TEXT
            );
            CREATE TABLE IF NOT EXISTS stats (
                owner_id INTEGER PRIMARY KEY,
                checks INTEGER NOT NULL DEFAULT 0,
                blocked INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_watches_pending
                ON watches(status, last_checked);
            """
        )
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    async def seed_owners(self, owner_ids: set[int]) -> None:
        assert self.conn
        for oid in owner_ids:
            await self.conn.execute(
                "INSERT OR IGNORE INTO allowed(telegram_id, added_by, added_at) VALUES (?, ?, ?)",
                (oid, oid, utcnow()),
            )
        await self.conn.commit()

    async def is_allowed(self, telegram_id: int) -> bool:
        assert self.conn
        cur = await self.conn.execute(
            "SELECT 1 FROM allowed WHERE telegram_id = ?", (telegram_id,)
        )
        return await cur.fetchone() is not None

    async def allow(self, telegram_id: int, added_by: int) -> bool:
        assert self.conn
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO allowed(telegram_id, added_by, added_at) VALUES (?, ?, ?)",
            (telegram_id, added_by, utcnow()),
        )
        await self.conn.commit()
        return cur.rowcount == 1

    async def deny(self, telegram_id: int) -> bool:
        assert self.conn
        cur = await self.conn.execute(
            "DELETE FROM allowed WHERE telegram_id = ?", (telegram_id,)
        )
        await self.conn.commit()
        return cur.rowcount == 1

    async def list_allowed(self) -> list[aiosqlite.Row]:
        assert self.conn
        cur = await self.conn.execute(
            "SELECT telegram_id, added_by, added_at FROM allowed ORDER BY added_at"
        )
        return list(await cur.fetchall())

    async def add_watch(
        self, owner_id: int, username: str, client_name: Optional[str]
    ) -> str:
        assert self.conn
        username = username.lower()
        cur = await self.conn.execute(
            "SELECT id, status FROM watches WHERE owner_id = ? AND username = ?",
            (owner_id, username),
        )
        row = await cur.fetchone()
        if row:
            if row["status"] == "unbanned":
                await self.conn.execute(
                    """UPDATE watches
                       SET status='pending', client_name=COALESCE(?, client_name),
                           unbanned_at=NULL, last_result=NULL
                       WHERE id=?""",
                    (client_name, row["id"]),
                )
                await self.conn.commit()
                return "rewatch"
            if client_name:
                await self.conn.execute(
                    "UPDATE watches SET client_name=? WHERE id=?",
                    (client_name, row["id"]),
                )
                await self.conn.commit()
            return "exists"
        await self.conn.execute(
            """INSERT INTO watches(owner_id, client_name, username, status, added_at)
               VALUES (?, ?, ?, 'pending', ?)""",
            (owner_id, client_name, username, utcnow()),
        )
        await self.conn.commit()
        return "added"

    async def get_watch(self, owner_id: int, username: str) -> Optional[aiosqlite.Row]:
        assert self.conn
        cur = await self.conn.execute(
            "SELECT * FROM watches WHERE owner_id=? AND username=?",
            (owner_id, username.lower()),
        )
        return await cur.fetchone()

    async def mark_checked(
        self, watch_id: int, result: str, became_live: bool
    ) -> None:
        assert self.conn
        if became_live:
            await self.conn.execute(
                """UPDATE watches
                   SET status='unbanned', last_checked=?, last_result=?, unbanned_at=?
                   WHERE id=?""",
                (utcnow(), result, utcnow(), watch_id),
            )
        else:
            await self.conn.execute(
                "UPDATE watches SET last_checked=?, last_result=? WHERE id=?",
                (utcnow(), result, watch_id),
            )
        await self.conn.commit()

    async def pending_batch(self, limit: int) -> list[aiosqlite.Row]:
        assert self.conn
        cur = await self.conn.execute(
            """SELECT * FROM watches
               WHERE status='pending'
               ORDER BY last_checked IS NOT NULL, last_checked ASC
               LIMIT ?""",
            (limit,),
        )
        return list(await cur.fetchall())

    async def list_pending(self, owner_id: int) -> list[aiosqlite.Row]:
        assert self.conn
        cur = await self.conn.execute(
            """SELECT username, client_name, added_at, last_checked, last_result
               FROM watches WHERE owner_id=? AND status='pending'
               ORDER BY client_name, username""",
            (owner_id,),
        )
        return list(await cur.fetchall())

    async def list_unbanned(self, owner_id: int) -> list[aiosqlite.Row]:
        assert self.conn
        cur = await self.conn.execute(
            """SELECT username, client_name, unbanned_at
               FROM watches WHERE owner_id=? AND status='unbanned'
               ORDER BY client_name, unbanned_at DESC""",
            (owner_id,),
        )
        return list(await cur.fetchall())

    async def remove_watch(self, owner_id: int, username: str) -> bool:
        assert self.conn
        cur = await self.conn.execute(
            "DELETE FROM watches WHERE owner_id=? AND username=?",
            (owner_id, username.lower()),
        )
        await self.conn.commit()
        return cur.rowcount == 1

    async def clear_done(self, owner_id: int) -> int:
        assert self.conn
        cur = await self.conn.execute(
            "DELETE FROM watches WHERE owner_id=? AND status='unbanned'",
            (owner_id,),
        )
        await self.conn.commit()
        return cur.rowcount

    async def wipe(self, owner_id: int) -> int:
        assert self.conn
        cur = await self.conn.execute(
            "DELETE FROM watches WHERE owner_id=?", (owner_id,)
        )
        await self.conn.execute("DELETE FROM stats WHERE owner_id=?", (owner_id,))
        await self.conn.execute("DELETE FROM settings WHERE owner_id=?", (owner_id,))
        await self.conn.commit()
        return cur.rowcount

    async def bump_stats(self, owner_id: int, kind: str) -> None:
        assert self.conn
        await self.conn.execute(
            "INSERT OR IGNORE INTO stats(owner_id) VALUES (?)", (owner_id,)
        )
        col = {"check": "checks", "blocked": "blocked", "error": "errors"}[kind]
        await self.conn.execute(
            f"UPDATE stats SET {col} = {col} + 1 WHERE owner_id=?", (owner_id,)
        )
        await self.conn.commit()

    async def get_stats(self, owner_id: int) -> dict[str, Any]:
        assert self.conn
        cur = await self.conn.execute(
            "SELECT checks, blocked, errors FROM stats WHERE owner_id=?", (owner_id,)
        )
        row = await cur.fetchone()
        if not row:
            return {"checks": 0, "blocked": 0, "errors": 0}
        return dict(row)

    async def set_webhook(self, owner_id: int, url: Optional[str]) -> None:
        assert self.conn
        if url is None:
            await self.conn.execute(
                "DELETE FROM settings WHERE owner_id=?", (owner_id,)
            )
        else:
            await self.conn.execute(
                """INSERT INTO settings(owner_id, discord_webhook) VALUES (?, ?)
                   ON CONFLICT(owner_id) DO UPDATE SET discord_webhook=excluded.discord_webhook""",
                (owner_id, url),
            )
        await self.conn.commit()

    async def get_webhook(self, owner_id: int) -> Optional[str]:
        assert self.conn
        cur = await self.conn.execute(
            "SELECT discord_webhook FROM settings WHERE owner_id=?", (owner_id,)
        )
        row = await cur.fetchone()
        return row["discord_webhook"] if row else None
