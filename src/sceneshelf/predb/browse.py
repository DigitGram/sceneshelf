"""Browse the pre database: filters, a full-text name index, day by day like a pre site.

The name index (SQLite FTS5, words split at ``-``, ``_`` and ``.``) makes a
search through millions of releases take milliseconds. It is built once in the
background, in batches, so nothing else waits; until it is ready a plain (slow)
substring search is used.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from .. import i18n
from ..i18n import _
from ..db import Database, any_of
from ..scene.genres import split
from .store import PreStore

PAGE = 100
BATCH = 50_000
READY_KEY = "_state.pre_fts_ready"
CURSOR_KEY = "_state.pre_fts_built_to"

TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS pre_fts_ai AFTER INSERT ON pre BEGIN
  INSERT INTO pre_fts(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER IF NOT EXISTS pre_fts_ad AFTER DELETE ON pre BEGIN
  INSERT INTO pre_fts(pre_fts, rowid, name) VALUES ('delete', old.id, old.name);
END;
CREATE TRIGGER IF NOT EXISTS pre_fts_au AFTER UPDATE OF name ON pre BEGIN
  INSERT INTO pre_fts(pre_fts, rowid, name) VALUES ('delete', old.id, old.name);
  INSERT INTO pre_fts(rowid, name) VALUES (new.id, new.name);
END;
"""


def index_ready(db: Database) -> bool:
    return db.scalar("SELECT value FROM settings WHERE key=?", (READY_KEY,)) == "1"


def build_index(db: Database, progress: Callable[[float, str], None] | None = None) -> str:
    """Fill the name index in batches; picks up where an interrupted build stopped.

    Rows up to the highest id at the start are indexed batch by batch, each in its
    own short transaction. The triggers that keep the index current afterwards
    are created together with the last catch-up batch, so no row is missed or
    indexed twice.
    """
    if index_ready(db):
        return _("search index is ready")
    top = db.scalar("SELECT MAX(id) FROM pre") or 0
    done = int(db.scalar("SELECT value FROM settings WHERE key=?", (CURSOR_KEY,)) or 0)
    while done < top:
        upto = min(top, done + BATCH)
        with db.tx() as conn:
            conn.execute("INSERT INTO pre_fts(rowid, name) SELECT id, name FROM pre WHERE id > ? AND id <= ?",
                         (done, upto))
            conn.execute("INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE "
                         "SET value=excluded.value", (CURSOR_KEY, str(upto)))
        done = upto
        if progress:
            progress(done / max(1, top), _("%(done)s of %(top)s names indexed", done=done, top=top))
    with db.tx() as conn:
        conn.execute("INSERT INTO pre_fts(rowid, name) SELECT id, name FROM pre WHERE id > ?", (done,))
        for statement in TRIGGERS.split("END;"):  # executescript() would end the transaction
            if statement.strip():
                conn.execute(statement + "END;")
        conn.execute("INSERT INTO settings(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value='1'",
                     (READY_KEY,))
    return _("search index ready (%(top)s names)", top=top)


def fts_query(text: str) -> str:
    """User words to an FTS5 query: every word must appear, as a word prefix."""
    words = [w for w in re.split(r"[\W_]+", text, flags=re.UNICODE) if w]
    return " AND ".join(f'"{w}"*' for w in words)


@dataclass
class Filters:
    q: str = ""
    genre: str = ""  # one genre or several, split by commas: "House, Black Metal"
    no_genre: str = ""  # "1": only releases whose genre is still unknown
    section: str = ""  # "MP3" includes MP3-WEB etc.; "MP3-WEB" is exact; "MUSIC" is all but audiobooks
    group: str = ""
    date_from: str = ""  # YYYY-MM-DD
    date_to: str = ""
    nuked: str = ""  # "" all | "yes" | "no"
    have: str = ""  # "" all | "yes" | "no"

    @property
    def active(self) -> bool:
        return any(getattr(self, f) for f in self.__dataclass_fields__)

    @property
    def genres(self) -> list[str]:
        return split(self.genre)


@dataclass
class Day:
    label: str
    rows: list[dict] = field(default_factory=list)


def _day_bounds(value: str, tz: ZoneInfo, end: bool = False) -> int | None:
    try:
        day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=tz)
    except ValueError:
        return None
    return int(day.timestamp()) + (86400 if end else 0)


OWNED_JOIN = "FROM releases r CROSS JOIN pre p ON p.name = r.name WHERE r.location='library' AND"
OWNED = "EXISTS (SELECT 1 FROM releases r WHERE r.name = p.name COLLATE NOCASE AND r.location='library')"


def where(db: Database, f: Filters, tz: ZoneInfo, with_genre: bool = True) -> tuple[str, list[str], list, bool]:
    """The join, conditions and parameters for the filters. Returns (join, clauses, params, used_index)."""
    # Some pres carry impossible future times (nuked as "invalid.time"); they would top the list forever.
    clauses, params = ["p.pretime <= ?"], [int(time.time()) + 86400]
    join = ""
    used_index = False
    if f.q.strip():
        query = fts_query(f.q)
        if query and index_ready(db):
            join = "JOIN pre_fts ON pre_fts.rowid = p.id"
            clauses.append("pre_fts MATCH ?")
            params.append(query)
            used_index = True
        else:
            for word in re.split(r"\s+", f.q.strip()):
                clauses.append("p.name LIKE ?")
                params.append(f"%{word}%")
    if with_genre:
        if f.no_genre:
            clauses.append("(p.genre IS NULL OR p.genre_source = 'search')")
        elif f.genres:
            # "Tech House" also finds "Tech-House" and "Techhouse": the genre lists show them as one.
            spellings = {s for g in f.genres for s in (g, *(sep.join(re.split(r"[\s-]+", g)) for sep in (" ", "-", "")))}
            clauses.append(any_of("p.genre LIKE ?" for _ in spellings))
            params += [f"%{s}%" for s in sorted(spellings)]
    if f.section.upper() == "MUSIC":
        clauses.append("COALESCE(p.section, '') NOT LIKE 'AUDIOBOOK%'")
    elif f.section:
        clauses.append("(p.section = ? OR p.section LIKE ?)")
        params += [f.section.upper(), f.section.upper() + "-%"]
    if f.group.strip():
        # XTC also finds its internal releases (XTC_iNT).
        clauses.append("p.grp COLLATE NOCASE IN (?, ?)")
        params += [f.group.strip(), f.group.strip() + "_int"]
    if f.date_from and (start := _day_bounds(f.date_from, tz)) is not None:
        clauses.append("p.pretime >= ?")
        params.append(start)
    if f.date_to and (stop := _day_bounds(f.date_to, tz, end=True)) is not None:
        clauses.append("p.pretime < ?")
        params.append(stop)
    if f.nuked == "yes":
        clauses.append("p.nuked != 0")
    elif f.nuked == "no":
        clauses.append("p.nuked = 0")
    if f.have == "yes":
        clauses.append(OWNED)
    elif f.have == "no":
        clauses.append("NOT " + OWNED)
    return join, clauses, params, used_index


def without_genre(db: Database, f: Filters, tz_name: str) -> int:
    """How many releases the other filters would show whose genre is still unknown.

    A genre filter cannot find them, so the page says how many it leaves out.
    """
    join, clauses, params, _unused = where(db, f, ZoneInfo(tz_name), with_genre=False)
    clauses.append("(p.genre IS NULL OR p.genre_source = 'search')")
    return int(db.scalar(f"SELECT COUNT(*) FROM pre p {join} WHERE {' AND '.join(clauses)}", tuple(params)) or 0)


def search(db: Database, f: Filters, page: int, tz_name: str) -> tuple[list[Day], bool, bool]:
    """One page of releases, newest first, grouped by day. Returns (days, has_more, used_index)."""
    tz = ZoneInfo(tz_name)
    join, clauses, params, used_index = where(db, f, tz)
    sql = (f"SELECT p.*, (SELECT r.id FROM releases r WHERE r.name = p.name COLLATE NOCASE "
           f"AND r.location='library' LIMIT 1) AS owned_id FROM pre p {join} WHERE {' AND '.join(clauses)} "
           f"ORDER BY p.pretime DESC LIMIT ? OFFSET ?")
    rows = db.query(sql, (*params, PAGE + 1, max(0, page - 1) * PAGE))
    has_more = len(rows) > PAGE
    history = nuke_summary(db, [PreStore.predb_id(r["ext_id"]) for r in rows[:PAGE]])
    days: list[Day] = []
    for row in rows[:PAGE]:
        moment = datetime.fromtimestamp(row["pretime"] or 0, tz)
        label = i18n.long_date(moment) if row["pretime"] else _("Date unknown")
        if not days or days[-1].label != label:
            days.append(Day(label))
        last = history.get(PreStore.predb_id(row["ext_id"]))
        days[-1].rows.append({**dict(row), "clock": moment.strftime("%H:%M") if row["pretime"] else "–",
                              "lifted": last if last is not None and not row["nuked"] else None})
    return days, has_more, used_index


def nuke_summary(db: Database, ids: list[int | None]) -> dict[int, str]:
    """predb id -> reason of the last history entry, for the pres of one page that have a nuke history."""
    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return {}
    rows = db.query(f"SELECT predb_id, reason FROM pre_nuke WHERE predb_id IN ({','.join('?' * len(wanted))}) "
                    "ORDER BY COALESCE(ctime, 0), id", wanted)
    return {r["predb_id"]: r["reason"] or "" for r in rows}
