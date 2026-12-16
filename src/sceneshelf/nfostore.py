"""NFOs read from the web, kept compressed so they open at once and offline.

They live in a database file of their own (/config/nfos.db): the main one and its backups stay
small, and deleting the file loses nothing that cannot be read again. An NFO takes about 2 KB.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
import zlib
from pathlib import Path

from .scene import nfo

log = logging.getLogger("sceneshelf")
MAX_TEXT = 1_000_000  # characters; no real NFO comes near
LOOK_AGAIN = 30 * 86400  # for a copy without a genre, which may be cut short


class NfoStore:
    """A full disk or a broken file must never break a page or a sync: errors are only logged."""

    def __init__(self, path: Path):
        self.path = path
        self._local = threading.local()

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            # whole: it names a genre, so it is not cut short, and its characters are intact.
            # searched: when every source was asked.
            conn.execute("CREATE TABLE IF NOT EXISTS nfo (name TEXT PRIMARY KEY COLLATE NOCASE, data BLOB NOT NULL, "
                         "origin TEXT NOT NULL, whole INTEGER NOT NULL, searched INTEGER NOT NULL DEFAULT 0)")
            self._local.conn = conn
        return conn

    def put(self, name: str, text: str, origin: str) -> None:
        """Keep an NFO. A whole one replaces one that is cut short or damaged, otherwise the first stays."""
        if not text.strip() or len(text) > MAX_TEXT:
            return
        whole = bool(nfo.extract_genre(text)) and not nfo.is_damaged(text)
        kept = self.get(name)
        mend = bool(kept) and nfo.is_damaged(kept[0]) and not nfo.is_damaged(text)
        try:
            self._connect().execute(
                "INSERT INTO nfo(name, data, origin, whole) VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                "data=excluded.data, origin=excluded.origin, whole=excluded.whole WHERE excluded.whole > nfo.whole OR ?",
                (name, zlib.compress(text.encode("utf-8", "replace"), 9), origin, int(whole), mend))
        except (sqlite3.Error, OSError) as exc:
            log.warning("NFO of %s not kept: %s", name, exc)

    def searched(self, name: str) -> None:
        """Every source was asked for this NFO: what is kept is the best there is for now."""
        if not self.path.exists():
            return
        try:
            self._connect().execute("UPDATE nfo SET searched=? WHERE name=?", (int(time.time()), name))
        except (sqlite3.Error, OSError) as exc:
            log.warning("NFO of %s: %s", name, exc)

    def get(self, name: str) -> tuple[str, str, bool] | None:
        """(text, where from, good enough to not look for a better one), or None."""
        if not self.path.exists():
            return None
        try:
            row = self._connect().execute("SELECT data, origin, whole, searched FROM nfo WHERE name=?", (name,)).fetchone()
            if row is None:
                return None
            text = zlib.decompress(row[0]).decode("utf-8")
            whole = bool(row[2]) and not nfo.is_damaged(text)
            return text, row[1], whole or time.time() - row[3] < LOOK_AGAIN
        except (sqlite3.Error, OSError, zlib.error, UnicodeDecodeError) as exc:
            log.warning("kept NFO of %s is not readable: %s", name, exc)
            return None
