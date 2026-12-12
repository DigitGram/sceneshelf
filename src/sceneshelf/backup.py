"""Backups of SceneShelf's own data: settings, library state, rules, wanted list and history.

A backup is a small ZIP with a SQLite file and a manifest. The PreDB is left out:
it is most of the database and comes back with a new import or sync. So are the
Discover caches and the job list. SRR files live next to the database in /config
and are not part of it either.

This module only builds and reads bytes; ``core.py`` writes the files.
"""

from __future__ import annotations

import io
import json
import sqlite3
import time
import zipfile
from pathlib import Path

from . import APP_NAME, __version__
from .db import Database

DB_NAME = "sceneshelf.db"
MANIFEST = "manifest.json"
MAX_UPLOAD = 512 * 1024 * 1024  # a backup without the PreDB stays far below this
# Not backed up: the PreDB (re-imported), caches that refill themselves, and running jobs.
SKIPPED = {"pre", "pre_file", "discover_cache", "discover_cover", "jobs"}
STATE_PREFIX = "_state."  # sync cursors, last runs, the session secret: they belong to this install


class BackupError(Exception):
    pass


def tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    return [r[0] for r in rows if r[0] not in SKIPPED and not r[0].startswith(("sqlite_", "pre_fts"))]


def build(db_path: Path) -> tuple[bytes, dict]:
    """A ZIP with a consistent copy of every table worth keeping, read in one snapshot."""
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(":memory:")
    counts: dict[str, int] = {}
    try:
        src.execute("BEGIN")  # one read snapshot: the copy is consistent while SceneShelf keeps working
        schema = src.execute("PRAGMA user_version").fetchone()[0]
        for table in tables(src):
            sql = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
            dst.execute(sql)
            cursor = src.execute(f'SELECT * FROM "{table}"')
            marks = ",".join("?" * len(cursor.description))
            counts[table] = 0
            while rows := cursor.fetchmany(5000):
                dst.executemany(f'INSERT INTO "{table}" VALUES ({marks})', rows)
                counts[table] += len(rows)
        src.execute("COMMIT")
        dst.commit()
        data = dst.serialize()
    finally:
        src.close()
        dst.close()
    manifest = {"app": APP_NAME, "version": __version__, "schema": schema, "created": int(time.time()),
                "tables": counts}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(MANIFEST, json.dumps(manifest, indent=1))
        zf.writestr(DB_NAME, data)
    return out.getvalue(), manifest


def manifest(data: bytes) -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            info = json.loads(zf.read(MANIFEST))
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise BackupError("this is not a SceneShelf backup") from exc
    if not isinstance(info, dict) or info.get("app") != APP_NAME or not isinstance(info.get("schema"), int):
        raise BackupError("this is not a SceneShelf backup")
    return info


def open_backup(data: bytes, current_schema: int) -> tuple[dict, sqlite3.Connection]:
    """Check a backup and open its database in memory; nothing is written anywhere."""
    info = manifest(data)
    if info["schema"] > current_schema:
        raise BackupError(f"this backup comes from a newer SceneShelf ({info.get('version')}); update first")
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        try:
            payload = zf.read(DB_NAME)
        except KeyError as exc:
            raise BackupError("the backup has no database in it") from exc
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(payload)
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BackupError("the database in the backup is damaged")
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise BackupError(f"the database in the backup cannot be read: {exc}") from exc
    return info, conn


def restore(db: Database, backup: sqlite3.Connection) -> dict[str, int]:
    """Replace SceneShelf's own data with the backup's, in one transaction.

    Tables an older backup does not have keep their rows; columns it lacks get their
    defaults. The PreDB and this install's state (sync cursors, session secret) stay.
    """
    restored: dict[str, int] = {}
    with db.tx() as conn:
        current = set(tables(conn))
        wanted = [t for t in tables(backup) if t in current]
        conn.execute("PRAGMA defer_foreign_keys=ON")
        for table in wanted:
            if table == "settings":
                conn.execute("DELETE FROM settings WHERE key NOT LIKE ?", (STATE_PREFIX + "%",))
            else:
                conn.execute(f'DELETE FROM "{table}"')
        for table in wanted:
            mine = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            cols = [r[1] for r in backup.execute(f'PRAGMA table_info("{table}")') if r[1] in mine]
            names = ",".join(f'"{c}"' for c in cols)
            sql = f'SELECT {names} FROM "{table}"'
            params: tuple = ()
            if table == "settings":
                sql += " WHERE key NOT LIKE ?"
                params = (STATE_PREFIX + "%",)
            cursor = backup.execute(sql, params)
            restored[table] = 0
            while rows := cursor.fetchmany(5000):
                conn.executemany(f'INSERT INTO "{table}" ({names}) VALUES ({",".join("?" * len(cols))})', rows)
                restored[table] += len(rows)
    return restored
