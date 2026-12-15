import asyncio
import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite


def now():
    return int(time.time())


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


async def one(conn, sql, args=()):
    async with conn.execute(sql, args) as rows:
        return await rows.fetchone()


async def all_rows(conn, sql, args=()):
    async with conn.execute(sql, args) as rows:
        return await rows.fetchall()


class DB:
    def __init__(self, path):
        self.path = Path(path)

    async def open(self):
        conn = await aiosqlite.connect(self.path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @asynccontextmanager
    async def connect(self, write=False):
        conn = await self.open()
        try:
            if write:
                await conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                await conn.commit()
        except BaseException:
            if write:
                await conn.rollback()
            raise
        finally:
            await conn.close()

    async def migrate(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        async with self.connect() as conn:
            await conn.execute("PRAGMA journal_mode=WAL")
            current = (await one(conn, "PRAGMA user_version"))[0]
            files = sorted(Path(__file__).with_name("migrations").glob("*.sql"))
            if current > len(files):
                raise RuntimeError("Версия базы новее версии приложения")
            for path in files[current:]:
                version = int(path.name.split("_")[0])
                await conn.executescript(
                    f"BEGIN IMMEDIATE;\n{path.read_text()}\nPRAGMA user_version={version};\nCOMMIT;"
                )
        os.chmod(self.path, 0o600)

    async def backup(self, directory):
        def snapshot():
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            dest = directory / f"{now()}.sqlite3"
            temp = dest.with_suffix(".tmp")
            temp.touch(mode=0o600, exist_ok=True)
            from contextlib import closing
            with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(temp)) as target:
                source.backup(target)
            temp.replace(dest)
            for old in sorted(directory.glob("*.sqlite3"), reverse=True)[7:]:
                old.unlink()

        await asyncio.to_thread(snapshot)


async def audit(conn, admin, action, target):
    await conn.execute(
        "INSERT INTO admin_audit(actor,action,target,created) VALUES(?,?,?,?)",
        (admin, action, str(target), now()),
    )
