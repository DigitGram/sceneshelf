"""Backups of SceneShelf's own data: settings, library state, rules, wanted list and history.

A backup is a small ZIP with a SQLite file and a manifest. The PreDB is left out:
it is most of the database and has a backup of its own (below). So are the
Discover caches and the job list. SRR files live next to the database in /config
and are not part of it either.

A PreDB backup is a ZIP of JSON-lines parts, 20,000 rows each, written one after the
other so that a PreDB of several gigabytes never has to fit into memory. Restoring it adds
what is missing and never removes a pre: a PreDB built over months in free mode
must survive a broken disk or a bad import.

This module only builds and reads bytes; ``core.py`` writes the files.
"""

from __future__ import annotations

import io
import json
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import IO, Callable

from . import i18n
from .i18n import _
from . import APP_NAME, __version__
from .db import Database

DB_NAME = "sceneshelf.db"
MANIFEST = "manifest.json"
MAX_UPLOAD = 512 * 1024 * 1024  # a backup without the PreDB stays far below this
# Not backed up: the PreDB (re-imported), caches that refill themselves, and running jobs.
# The journal stays as it is: it records what really happened on disk since, and a restored one
# would offer to undo runs that were undone already.
SKIPPED = {"discover_cache", "discover_cover", "jobs", "journal"}
STATE_PREFIX = "_state."  # sync cursors, last runs, the session secret: they belong to this install


# Largest unpacked size SceneShelf reads from a backup into memory: a small ZIP could unpack to
# far more than the machine has (a "zip bomb"). The sizes are known before anything is unpacked.
# The database without the PreDB stays far below 1 GB, even for a large library; it is read into memory.
UNPACKED_MAX = {MANIFEST: 16 * 1024 ** 2, DB_NAME: 1024 ** 3}
PART_MAX = 512 * 1024 ** 2  # one PreDB part of 20,000 rows is a few MB


def read_member(zf: zipfile.ZipFile, name: str, limit: int | None = None) -> bytes:
    """A file from a backup ZIP, refused when it would unpack to more than ``limit`` bytes."""
    size = zf.getinfo(name).file_size
    if size > (limit or UNPACKED_MAX.get(name, PART_MAX)):
        raise BackupError(_("%(name)s in this backup would unpack to %(size)s GB; that is no SceneShelf backup",
                            name=name, size=i18n.decimal(size / 1e9, 1)))
    return zf.read(name)  # zipfile stops at the stated size, so the check holds


class BackupError(Exception):
    pass


def tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    return [r[0] for r in rows if r[0] not in SKIPPED and r[0] != "pre" and not r[0].startswith(("sqlite_", "pre_"))]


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
            # The session secret stays out: whoever holds it can sign in as the user.
            where, args = ("WHERE key != ?", (STATE_PREFIX + "session_secret",)) if table == "settings" else ("", ())
            cursor = src.execute(f'SELECT * FROM "{table}" {where}', args)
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


def manifest(data: bytes | Path) -> dict:
    """The manifest of a backup; from a path only that part of the file is read."""
    try:
        with zipfile.ZipFile(data if isinstance(data, Path) else io.BytesIO(data)) as zf:
            info = json.loads(read_member(zf, MANIFEST))
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise BackupError(_("this is not a SceneShelf backup")) from exc
    if not isinstance(info, dict) or info.get("app") != APP_NAME or not isinstance(info.get("schema"), int):
        raise BackupError(_("this is not a SceneShelf backup"))
    return info


def open_backup(data: bytes, current_schema: int) -> tuple[dict, sqlite3.Connection]:
    """Check a backup and open its database in memory; nothing is written anywhere."""
    info = manifest(data)
    if info["schema"] > current_schema:
        raise BackupError(_("this backup comes from a newer SceneShelf (%(version)s); update first",
                            version=info.get('version')))
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        try:
            payload = read_member(zf, DB_NAME)
        except KeyError as exc:
            raise BackupError(_("the backup has no database in it")) from exc
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(payload)
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BackupError(_("the database in the backup is damaged"))
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise BackupError(_("the database in the backup cannot be read: %(exc)s", exc=exc)) from exc
    return info, conn


def backup_settings(backup: sqlite3.Connection) -> dict:
    """The settings stored in a backup, and its install state under the key ``_state``."""
    out: dict = {"_state": {}}
    for key, value in backup.execute("SELECT key, value FROM settings"):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            continue
        if key.startswith(STATE_PREFIX):
            out["_state"][key[len(STATE_PREFIX):]] = value
        else:
            out[key] = value
    return out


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


# -- the PreDB --------------------------------------------------------------------------
PREDB_TABLES = ("pre", "pre_nuke", "pre_file")
# Install state that belongs to the PreDB: sync cursors and import progress. Without them a
# restored PreDB would fetch everything again, or think a sync had already run.
PREDB_STATE = ("predatabase_", "files.", "nfodbru.", "predbnet.", "m2v.", "ngp.", "last_predb_sync")
PREDB_BATCH = 20000
Progress = Callable[[float, str], None]


def write_predb(db_path: Path, handle: IO[bytes], progress: Progress | None = None) -> dict:
    """Stream the PreDB into ``handle`` as a ZIP, read in one snapshot. Returns the manifest."""
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    counts: dict[str, int] = {}
    columns: dict[str, list[str]] = {}
    try:
        src.execute("BEGIN")
        schema = src.execute("PRAGMA user_version").fetchone()[0]
        totals = {t: src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in PREDB_TABLES}
        everything = max(1, sum(totals.values()))
        state = {key[len(STATE_PREFIX):]: value for key, value in src.execute("SELECT key, value FROM settings")
                 if key.startswith(STATE_PREFIX) and key[len(STATE_PREFIX):].startswith(PREDB_STATE)}
        done = 0
        with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for table in PREDB_TABLES:
                cursor = src.execute(f'SELECT * FROM "{table}"')
                columns[table] = [d[0] for d in cursor.description]
                counts[table] = 0
                part = 0
                while rows := cursor.fetchmany(PREDB_BATCH):
                    part += 1
                    zf.writestr(f"{table}/{part:06d}.jsonl", "".join(
                        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows))
                    counts[table] += len(rows)
                    done += len(rows)
                    if progress:
                        progress(done / everything, _("%(done)s of %(total)s rows written",
                                                      done=done, total=everything))
            info = {"app": APP_NAME, "kind": "predb", "version": __version__, "schema": schema,
                    "created": int(time.time()), "tables": counts, "columns": columns, "state": state}
            zf.writestr(MANIFEST, json.dumps(info, indent=1))
        src.execute("COMMIT")
    finally:
        src.close()
    return info


def predb_manifest(zf: zipfile.ZipFile) -> dict:
    try:
        info = json.loads(read_member(zf, MANIFEST))
    except (KeyError, ValueError) as exc:
        raise BackupError(_("this is not a SceneShelf PreDB backup")) from exc
    if not isinstance(info, dict) or info.get("app") != APP_NAME or info.get("kind") != "predb":
        raise BackupError(_("this is not a SceneShelf PreDB backup"))
    return info


def read_predb_manifest(path: Path) -> dict:
    """The manifest of a PreDB backup file; reads only the ZIP's directory and the manifest."""
    try:
        with zipfile.ZipFile(path) as zf:
            return predb_manifest(zf)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BackupError(_("this is not a SceneShelf PreDB backup")) from exc


# A pre from the backup that the PreDB lacks is added; a known one only gets what it lacks:
# a genre where it has none or only a search placeholder, a pre time, an external id. Every
# expression on the right reads the row as it was, so the genre and its source change together.
_FILL_PRE = (
    "UPDATE pre SET "
    "genre=CASE WHEN (genre IS NULL OR genre_source='search') AND :genre IS NOT NULL THEN :genre ELSE genre END, "
    "genre_source=CASE WHEN (genre IS NULL OR genre_source='search') AND :genre IS NOT NULL THEN :genre_source "
    "ELSE genre_source END, "
    "pretime=COALESCE(NULLIF(pretime, 0), :pretime), ext_id=COALESCE(ext_id, :ext_id), "
    "time_fixed=CASE WHEN NULLIF(pretime, 0) IS NULL AND :pretime IS NOT NULL THEN COALESCE(:time_fixed, 0) "
    "ELSE time_fixed END, nfo_tried=MAX(nfo_tried, :nfo_tried) "
    "WHERE name=:name AND (((genre IS NULL OR genre_source='search') AND :genre IS NOT NULL) "
    "OR (NULLIF(pretime, 0) IS NULL AND :pretime IS NOT NULL) OR (ext_id IS NULL AND :ext_id IS NOT NULL) "
    "OR nfo_tried < :nfo_tried)")
_FILLED = ("genre", "genre_source", "pretime", "ext_id", "nfo_tried", "time_fixed")


def merge_predb(db: Database, path: Path, current_schema: int, progress: Progress | None = None) -> dict[str, int]:
    """Add a PreDB backup's rows to the PreDB. Returns how many rows each table gained."""
    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BackupError(_("this is not a SceneShelf PreDB backup")) from exc
    with zf:
        info = predb_manifest(zf)
        if info.get("schema", 0) > current_schema:
            raise BackupError(_("this backup comes from a newer SceneShelf (%(version)s); update first",
                                version=info.get('version')))
        everything = max(1, sum(info.get("tables", {}).values()))
        conn = db.connect()
        gained: dict[str, int] = {}
        done = 0
        for table in PREDB_TABLES:
            parts = sorted(n for n in zf.namelist() if n.startswith(f"{table}/") and n.endswith(".jsonl"))
            if not parts:
                continue
            mine = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            theirs = info["columns"][table]
            # pre.id is this install's own row number (and the search index's); a restored pre gets a new one.
            keep = [i for i, c in enumerate(theirs) if c in mine and not (table == "pre" and c == "id")]
            names = ",".join(f'"{theirs[i]}"' for i in keep)
            insert = f'INSERT OR IGNORE INTO "{table}" ({names}) VALUES ({",".join("?" * len(keep))})'
            position = {c: i for i, c in enumerate(theirs)}
            gained[table] = 0
            for name in parts:
                rows = [json.loads(line) for line in read_member(zf, name).decode("utf-8").splitlines() if line]
                with db.tx() as tx:
                    # Counted inside the transaction: other jobs may add pres at the same time.
                    changes = tx.total_changes
                    tx.executemany(insert, [[row[i] for i in keep] for row in rows])
                    gained[table] += tx.total_changes - changes
                    if table == "pre":
                        tx.executemany(_FILL_PRE, [
                            {"name": row[position["name"]],
                             **{c: row[position[c]] if c in position else None for c in _FILLED},
                             "nfo_tried": row[position["nfo_tried"]] if "nfo_tried" in position else 0}
                            for row in rows])
                done += len(rows)
                if progress:
                    progress(done / everything, _("%(done)s of %(total)s rows read",
                                                  done=done, total=everything))
        # Cursors only where this install has none: a newer cursor here must not be set back.
        with db.tx() as tx:
            tx.executemany("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)",
                           [(STATE_PREFIX + key, value) for key, value in info.get("state", {}).items()
                            if key.startswith(PREDB_STATE)])
    return gained
