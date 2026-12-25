"""SQLite storage. One file in the config volume, WAL mode, plain SQL."""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

SCHEMA = [
    # 1: initial schema
    """
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

    -- Releases found on disk (library and inbox).
    CREATE TABLE releases (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        path TEXT NOT NULL UNIQUE,
        location TEXT NOT NULL DEFAULT 'library',      -- library | inbox
        artist TEXT, title TEXT, grp TEXT, year INTEGER,
        genre TEXT, genre_source TEXT,
        pretime INTEGER, pretime_source TEXT,
        status TEXT NOT NULL DEFAULT 'new',             -- new|ok|repaired|attention|unverified|error
        status_detail TEXT,
        files INTEGER, size INTEGER,
        checked_at INTEGER, seen_at INTEGER NOT NULL
    );
    CREATE INDEX releases_name ON releases(name COLLATE NOCASE);
    CREATE INDEX releases_status ON releases(status);

    -- Findings of the last health check, one row per file issue.
    CREATE TABLE findings (
        id INTEGER PRIMARY KEY,
        release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
        filename TEXT NOT NULL,
        kind TEXT NOT NULL,
        action TEXT NOT NULL,          -- keep | replace | review | redownload | info
        detail TEXT,
        upload_candidate INTEGER NOT NULL DEFAULT 0,
        resolved INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX findings_release ON findings(release_id);

    -- CRC cache: hashing a NAS share is slow, so remember (path, size, mtime).
    CREATE TABLE crc_cache (
        path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, crc TEXT NOT NULL
    );

    -- srrdb answers, cached so a rescan costs no requests.
    CREATE TABLE srrdb_cache (
        name TEXT PRIMARY KEY COLLATE NOCASE, found INTEGER NOT NULL, payload TEXT, fetched_at INTEGER NOT NULL
    );
    CREATE TABLE srrdb_downloads (day TEXT PRIMARY KEY, count INTEGER NOT NULL);

    -- Music pre database (dumps, APIs).
    CREATE TABLE pre (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        section TEXT, grp TEXT, pretime INTEGER,
        size INTEGER, files INTEGER,
        nuked INTEGER NOT NULL DEFAULT 0, reason TEXT,
        genre TEXT, genre_source TEXT,
        source TEXT NOT NULL,
        ext_id TEXT,
        nfo_tried INTEGER NOT NULL DEFAULT 0     -- NFO fetched from predataba.se (found or not)
    );
    CREATE INDEX pre_time ON pre(pretime);
    CREATE INDEX pre_genre ON pre(genre);

    -- Watch rules ("all MP3 Hard Rock since 2014") and their wanted list.
    CREATE TABLE rules (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        genre TEXT NOT NULL,
        match_mode TEXT NOT NULL DEFAULT 'contains',
        sections TEXT NOT NULL DEFAULT 'MP3',
        date_from TEXT, date_to TEXT,
        exclude TEXT NOT NULL DEFAULT '',
        include_nuked INTEGER NOT NULL DEFAULT 0,
        skip_dupes INTEGER NOT NULL DEFAULT 1,
        auto_grab TEXT NOT NULL DEFAULT 'off',          -- off | usenet | soulseek
        enabled INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE wanted (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        rule_id INTEGER REFERENCES rules(id) ON DELETE SET NULL,
        state TEXT NOT NULL DEFAULT 'wanted',           -- wanted|searching|grabbed|done|failed|ignored
        attempts INTEGER NOT NULL DEFAULT 0,
        last_try INTEGER, note TEXT, updated_at INTEGER NOT NULL
    );

    -- Every move/link SceneShelf did, so it can be undone.
    CREATE TABLE journal (
        id INTEGER PRIMARY KEY,
        batch TEXT NOT NULL,
        op TEXT NOT NULL,                               -- move | hardlink | copy | client | replace | retag | trash
        src TEXT NOT NULL, dst TEXT NOT NULL,
        backup TEXT,
        created_at INTEGER NOT NULL,
        undone INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX journal_batch ON journal(batch);

    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL, title TEXT NOT NULL,
        state TEXT NOT NULL,                            -- queued|running|done|failed|cancelled
        progress REAL NOT NULL DEFAULT 0, message TEXT,
        created_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER
    );
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        ts INTEGER NOT NULL, level TEXT NOT NULL, area TEXT NOT NULL, message TEXT NOT NULL,
        release TEXT
    );
    CREATE INDEX events_ts ON events(ts);
    """,
    # 2: the NFO pack import updates rows by their dump id.
    """
    CREATE INDEX pre_ext ON pre(ext_id);
    """,
    # 3: the official release date (street date), next to the pre time.
    """
    ALTER TABLE releases ADD COLUMN release_date TEXT;
    ALTER TABLE releases ADD COLUMN release_date_source TEXT;
    """,
    # 4: what an interrupted job needs to start again after a restart.
    """
    ALTER TABLE jobs ADD COLUMN args TEXT;
    """,
    # 5: a full-text index of release names for the pre browser (filled in the background).
    """
    CREATE VIRTUAL TABLE pre_fts USING fts5(name, content='pre', content_rowid='id',
        tokenize='unicode61 remove_diacritics 2', detail=none, columnsize=0);
    """,
    # 6: exact file names and sizes per release (predataba.se files.sql), for checks without srrdb.
    """
    CREATE TABLE pre_file (
        predb_id INTEGER NOT NULL,   -- the id in predataba.se's dumps (pre.ext_id = 'dump:<id>')
        name TEXT NOT NULL,
        size INTEGER NOT NULL,
        PRIMARY KEY (predb_id, name)
    ) WITHOUT ROWID;
    """,
    # 7: band information for the release page (MusicBrainz, Wikipedia, Deezer); payload NULL = not found
    """
    CREATE TABLE artist_info (
        key TEXT PRIMARY KEY,
        payload TEXT,
        fetched_at INTEGER NOT NULL
    );
    """,
    # 8: genre_exact keeps the genre as the NFO or tags state it; genre becomes the ID3 main genre
    # (filled in by SceneShelf.sync_main_genres() at start)
    """
    ALTER TABLE releases ADD COLUMN genre_exact TEXT;
    UPDATE releases SET genre_exact = genre;
    """,
    # 9: the Discover page: cached lists (MusicBrainz, Deezer) and small cover previews
    """
    CREATE TABLE discover_cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL, fetched_at INTEGER NOT NULL);
    CREATE TABLE discover_cover (key TEXT PRIMARY KEY, data BLOB, fetched_at INTEGER NOT NULL);
    """,
    # 10: every nuke, unnuke and delete of a pre over time (predataba.se nukehistory.sql)
    """
    CREATE TABLE pre_nuke (
        id INTEGER PRIMARY KEY,      -- the id in predataba.se's nukehistory
        predb_id INTEGER NOT NULL,   -- pre.ext_id = 'dump:<id>' or '<id>:<hash>'
        status INTEGER NOT NULL,     -- 1 nuke, 0 unnuke, 3 modnuke, 2 delpre, 4 undelpre, other: unknown
        reason TEXT, network TEXT, ctime INTEGER
    );
    CREATE INDEX pre_nuke_predb ON pre_nuke(predb_id);
    """,
    # 11: requests (an album you want, from the scene, P2P or both) and where a release came from
    """
    CREATE TABLE requests (
        id INTEGER PRIMARY KEY,
        artist TEXT NOT NULL,
        title TEXT,                                     -- NULL: the artist's next album
        source TEXT NOT NULL DEFAULT 'both',            -- scene | p2p | both (whichever comes first)
        format TEXT NOT NULL DEFAULT 'MP3',             -- MP3 | FLAC
        keep_scene INTEGER NOT NULL DEFAULT 1,          -- the scene release replaces a P2P copy
        state TEXT NOT NULL DEFAULT 'waiting',          -- waiting|scene-found|scene-grabbed|p2p-loading|choose|p2p|done
        note TEXT,
        found_title TEXT, tracks INTEGER, released TEXT, -- what the PreDB or iTunes told about the album
        scene_name TEXT,
        p2p_user TEXT, p2p_folder TEXT, p2p_files TEXT, p2p_path TEXT,
        searched_at INTEGER,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    );
    ALTER TABLE releases ADD COLUMN origin TEXT;        -- NULL: scene; 'p2p': a P2P copy from a request
    """,
    """
    ALTER TABLE pre ADD COLUMN m2v_tried INTEGER NOT NULL DEFAULT 0;  -- NFO looked up on m2v.ru (found or not)
    """,
    """
    -- 1: a predataba.se time already turned into real UTC (see predb/timefix.py), so it is never moved twice.
    ALTER TABLE pre ADD COLUMN time_fixed INTEGER NOT NULL DEFAULT 0;
    """,
    """
    -- a request for one exact scene release: only this name counts, Usenet and Soulseek search for it
    ALTER TABLE requests ADD COLUMN exact_name TEXT;
    """,
    # the release name of a folder that is not named like it (NULL: none was found)
    """
    CREATE TABLE release_name (
        folder TEXT PRIMARY KEY,
        name TEXT,
        fetched_at INTEGER NOT NULL
    );
    """,
    """
    -- 1: you asked for a new copy of a release you have; a download that checks out replaces it
    ALTER TABLE wanted ADD COLUMN renew INTEGER NOT NULL DEFAULT 0;
    """,
]


def any_of(clauses: Iterable[str]) -> str:
    """``(a OR b OR …)``, in groups: SQLite refuses an expression nested deeper than 1000."""
    items = list(clauses)
    if len(items) > 50:
        items = [any_of(items[at:at + 50]) for at in range(0, len(items), 50)]
    return "(" + " OR ".join(items) + ")"


class Database:
    """Thread-safe enough for a single-process app: one connection per thread."""

    def __init__(self, path: Path):
        self.path = path
        self._local = threading.local()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.migrate()

    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
            # Keys, passwords and the login are in here: readable by SceneShelf's user only.
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.chmod(f"{self.path}{suffix}", 0o600)
                except OSError:
                    pass
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self.connect().execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        return self.connect().execute(sql, params).fetchone()

    def scalar(self, sql: str, params: tuple | dict = ()):
        row = self.one(sql, params)
        return row[0] if row else None

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        return self.connect().execute(sql, params)

    def migrate(self) -> None:
        conn = self.connect()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for number, script in enumerate(SCHEMA[version:], start=version + 1):
            conn.executescript(f"BEGIN; {script}; PRAGMA user_version={number}; COMMIT;")
