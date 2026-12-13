"""Local music pre database: imports, lookups and genre enrichment.

Genres are ranked by trust. A genre is only overwritten by a better source::

    nfo (parsed from the NFO text)  >  id3 (tag of a local file)  >  predb (site field)
      >  search (a predataba.se genre search found it; a placeholder until the NFO is read)
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ..db import Database
from ..scene import genres, nfo
from . import timefix
from ..sources import dumps
from ..sources.predatabase import PreDatabase, PreEntry
from ..sources.predbnet import PredbNet

log = logging.getLogger(__name__)
GENRE_RANK = {"nfo": 3, "id3": 2, "predb": 1, "nfodbru": 0.8, "search": 0.5, None: 0}
# Sources whose date is only the day a release was listed, not its pre time. They fill
# the pre browser and watch rules, but never sort a release into a folder.
APPROXIMATE = {"nfodbru", "m2v", "daylist"}
_APPROX = "(" + ",".join(f"'{s}'" for s in sorted(APPROXIMATE)) + ")"
# Checked against nZEDb's IRC captures of 2014 to 2024 (see timefix.py): predb.net's times are
# off by an hour or two from 2013 to mid-2016 and in some later months, NGP.re's often until
# mid-2015. Such a time sorts a release only when the folder would be the same anywhere within
# a few hours, and predataba.se (corrected) replaces it.
SHAKY = {"predbnet": (1356998400, 1704067200),  # 2013-01-01 to 2024-01-01 UTC
         "ngp": (1325376000, 1435708800),       # 2012-01-01 to 2015-07-01 UTC
         # An older dump from another pre database: in its own time zone once nZEDb's local times spread.
         "olddump": (timefix.FIRST, 1 << 40)}
SHAKY_HOURS = 5
_SHAKY_ROW = " OR ".join(f"(pre.source='{s}' AND pre.pretime >= {a} AND pre.pretime < {b})"
                         for s, (a, b) in sorted(SHAKY.items()))
_SHAKY_NAMES = "(" + ",".join(f"'{s}'" for s in sorted(SHAKY)) + ")"
# An existing pre time that an incoming one (source ?11) replaces.
_REPLACEABLE = (f"((pre.source IN {_APPROX} AND ?11 NOT IN {_APPROX}) OR "
                f"(({_SHAKY_ROW}) AND ?11 NOT IN {_APPROX} AND ?11 NOT IN {_SHAKY_NAMES}))")
_TAKES_TIME = f"(pre.pretime IS NULL OR pre.pretime=0 OR ({_REPLACEABLE} AND excluded.pretime IS NOT NULL))"
# Sources whose times come from predataba.se's database: stored already corrected (timefix.fix).
CORRECTED = ("dump", "predatabase")


def _shaky_source(source: str | None, pretime: int) -> bool:
    window = SHAKY.get(source or "")
    return bool(window and window[0] <= pretime < window[1])


def uncertain_hours(source: str | None, pretime: int | None) -> int:
    """How many hours a pre time may be off; 0 for an exact one."""
    if not pretime or source in APPROXIMATE:
        return 0
    return SHAKY_HOURS if timefix.unsure(pretime) or _shaky_source(source, pretime) else 0


def better_elsewhere(source: str | None, pretime: int | None) -> bool:
    """Another source may know this time exactly (not so where no source can be trusted)."""
    return bool(pretime) and _shaky_source(source, pretime) and not timefix.unsure(pretime)


def uncertain_reason(source: str | None, pretime: int | None) -> str | None:
    """Why a pre time may be off by a few hours, for a tooltip; None for an exact one."""
    if not uncertain_hours(source, pretime):
        return None
    if timefix.unsure(pretime):
        return "The sources disagree by a few hours on the pre times of these days, and none can be checked."
    name = {"predbnet": "predb.net", "ngp": "NGP.re", "olddump": "an older dump"}.get(source or "", source)
    return f"From {name}, whose times of these years can be off by a few hours. predataba.se replaces it."


def api_ext_id(ext_id: str | None) -> str | None:
    """predataba.se's API id ('<id>:<hash>'), not a dump row or another site's id."""
    return ext_id if ext_id and ext_id.split(":", 1)[0].isdigit() else None
Progress = Callable[[float, str], None]


@dataclass(slots=True)
class PreInfo:
    name: str
    pretime: int
    source: str
    genre: str | None = None


class PreStore:
    def __init__(self, db: Database):
        self.db = db

    # -- writes ----------------------------------------------------------------
    def upsert(self, rows: list[tuple], source: str, genre_source: str = "predb") -> None:
        """rows: (name, section, grp, pretime, size, files, nuked, reason, genre, ext_id)."""
        self.db.connect().executemany(
            "INSERT INTO pre(name, section, grp, pretime, size, files, nuked, reason, genre, genre_source, "
            "source, ext_id, time_fixed) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,CASE WHEN ?9 IS NULL THEN NULL ELSE ?12 END,"
            f"?11,?10,?11 IN {CORRECTED}) "
            "ON CONFLICT(name) DO UPDATE SET "
            f"pretime=CASE WHEN {_TAKES_TIME} THEN excluded.pretime ELSE pre.pretime END, "
            f"time_fixed=CASE WHEN {_TAKES_TIME} THEN excluded.time_fixed ELSE pre.time_fixed END, "
            f"source=CASE WHEN {_REPLACEABLE} AND excluded.pretime IS NOT NULL "
            "THEN excluded.source ELSE pre.source END, "
            "section=COALESCE(pre.section, excluded.section), grp=COALESCE(pre.grp, excluded.grp), "
            "size=COALESCE(excluded.size, pre.size), files=COALESCE(excluded.files, pre.files), "
            "nuked=MAX(pre.nuked, excluded.nuked), reason=COALESCE(excluded.reason, pre.reason), "
            "genre=CASE WHEN pre.genre IS NULL THEN excluded.genre ELSE pre.genre END, "
            "genre_source=CASE WHEN pre.genre IS NULL THEN excluded.genre_source ELSE pre.genre_source END, "
            "ext_id=COALESCE(excluded.ext_id, pre.ext_id)",
            [(*row, source, genre_source) for row in rows],
        )

    def fix_times(self) -> int:
        """Correct predataba.se times not corrected yet (from before this fix, or an older backup)."""
        marks = ",".join("?" * len(CORRECTED))
        rows = self.db.query(f"SELECT id, pretime FROM pre WHERE source IN ({marks}) AND time_fixed=0 "
                             "AND pretime >= ? AND pretime < ?", (*CORRECTED, timefix.FIRST, timefix.LAST))
        with self.db.tx() as conn:
            conn.executemany("UPDATE pre SET pretime=?, time_fixed=1 WHERE id=?",
                             [(timefix.fix(row["pretime"]), row["id"]) for row in rows])
        return len(rows)

    def set_genre(self, name: str, genre: str, source: str) -> bool:
        row = self.db.one("SELECT genre_source FROM pre WHERE name=?", (name,))
        if row is None or GENRE_RANK.get(source, 0) < GENRE_RANK.get(row["genre_source"], 0):
            return False
        self.db.execute("UPDATE pre SET genre=?, genre_source=? WHERE name=?", (genre, source, name))
        return True

    def merge_nfodbru(self, entries: list) -> tuple[int, int]:
        """Take genres (and, for releases not known yet, names) from nfodb.ru.

        nfodb.ru sometimes drops the group from a name, so ``Artist-Album-CD-2019``
        also gives its genre to a known ``Artist-Album-CD-2019-GRP``.
        Returns (genres added to known releases, new releases).
        """
        known = added = 0
        conn = self.db.connect()
        new_rows = []
        for entry in entries:
            if not genres.is_plausible(entry.genre):
                continue
            genre = genres.normalize(entry.genre)
            targets = [entry.name] if conn.execute("SELECT 1 FROM pre WHERE name=?", (entry.name,)).fetchone() else [
                r[0] for r in conn.execute("SELECT name FROM pre WHERE name >= ? AND name < ?",
                                            (entry.name + "-", entry.name + "."))
                if "-" not in r[0][len(entry.name) + 1:]]
            if targets:
                for name in targets:
                    known += conn.execute(
                        "UPDATE pre SET genre=?, genre_source='nfodbru' WHERE name=? AND "
                        "(genre IS NULL OR genre_source IN ('search'))", (genre, name)).rowcount
            else:
                new_rows.append((entry.name, "MP3", None, entry.timestamp, None, None, 0, None, genre,
                                 f"nfodbru:{entry.site_id}"))
        if new_rows:
            self.upsert(new_rows, "nfodbru", "nfodbru")
            added = len(new_rows)
        return known, added

    def add_ngp(self, entries: list, sections: set[str]) -> int:
        """Pres from NGP.re with their exact time, in the sections SceneShelf keeps.

        Its genre is an ID3 genre ("Black Metal"), kept as a first guess: an NFO genre replaces it,
        and m2v.ru still reads the NFO for the exact one.
        """
        rows = []
        for e in entries:
            if e.section.split("-", 1)[0] not in sections and e.section not in sections:
                continue
            genre = genres.normalize(e.genre) if e.genre and genres.is_plausible(e.genre) else None
            rows.append((e.name, e.section, e.group, e.pretime, e.size, e.files, int(bool(e.nuke)), e.nuke,
                         genre, e.ext_id))
        self.upsert(rows, "ngp", "search")
        return len(rows)

    def add_m2v(self, entries: list) -> int:
        """Releases from an m2v.ru day list that the PreDB lacks; known ones keep their better data."""
        conn = self.db.connect()
        new = [e for e in entries if conn.execute("SELECT 1 FROM pre WHERE name=?", (e.name,)).fetchone() is None]
        if new:
            with self.db.tx():
                self.upsert([(e.name, e.section, e.group or None, e.timestamp, e.size_mb, e.files, 0, None, None,
                              f"m2v:{e.site_id}") for e in new], "m2v")
        return len(new)

    def import_old_pres(self, path: Path, sections: set[str], progress: Progress | None = None,
                        start: int = 0, checkpoint: Callable[[int], None] | None = None) -> tuple[int, int]:
        """Add the pres an older dump or day list has and the PreDB lacks; known pres stay as they are.
        Returns (pres read, pres added).

        A day list fills only the days the PreDB lacks: those it has under a tenth as many pres of as
        the list. On other days the pres only the list knows are mostly garbled copies of known
        names ("Beastie_BoYs", "FM-25-01-213") or file names.
        A list may also carry the day a pre was copied into it instead of the day of the pre: nZEDb
        took in hundreds of thousands of old releases in 2012 and April 2014 and dated them then.
        Such a day shows in the pres the PreDB knows from earlier; on it, only pres whose name
        carries that year are added."""
        day_list = dumps.is_day_list(path)
        gaps, backfill = self._day_list_days(path, sections, progress) if day_list else (set(), set())
        batch: list[tuple] = []
        read = added = 0

        def flush() -> None:
            nonlocal added
            if batch:
                with self.db.tx() as conn:
                    added += conn.executemany(
                        "INSERT OR IGNORE INTO pre(name, section, grp, pretime, size, files, nuked, reason, genre, "
                        "genre_source, source) VALUES(?,?,?,?,?,?,?,?,?,CASE WHEN ?9 IS NULL THEN NULL ELSE "
                        "'search' END,?)", batch).rowcount
                batch.clear()

        def on_chunk(offset: int) -> None:
            flush()
            if checkpoint:
                checkpoint(offset)

        def on_progress(done: int, total: int) -> None:
            if progress and total:
                progress(done / total, f"{read:,} music pres read, {added:,} of them new")

        for pre in dumps.iter_old_pres(path, sections, on_progress, start, on_chunk):
            read += 1
            day = pre.pretime // 86400
            if day_list and (day not in gaps or (day in backfill and
                                                 dumps.name_year(pre.name) != time.gmtime(pre.pretime).tm_year)):
                continue
            genre = genres.normalize(pre.genre) if pre.genre and genres.is_plausible(pre.genre) else None
            batch.append((pre.name, pre.section, pre.group, pre.pretime, pre.size, pre.files, int(pre.nuked),
                          pre.reason, genre, "olddump" if pre.exact else "daylist"))
            if len(batch) >= 20000:
                flush()
        flush()
        return read, added

    BACKFILL_MIN = 25  # pres a day list dates at least two days after the PreDB does, in one day
    GAP_MIN = 20  # pres a day list must give for a day to fill it: a lone old pre is more likely misdated

    def _day_list_days(self, path: Path, sections: set[str], progress: Progress | None) -> tuple[set[int], set[int]]:
        """Unix days a day list may fill (the PreDB has under a tenth as many pres of the day as
        the list), and days on which it dated many pres the PreDB knows from earlier."""
        listed: dict[int, list[int]] = {}  # day: [pres, known on that day, known from earlier]
        conn = self.db.connect()
        have = dict(conn.execute("SELECT pretime / 86400, COUNT(*) FROM pre WHERE source != 'daylist' "
                                 "AND pretime > 0 GROUP BY pretime / 86400").fetchall())

        def on_progress(done: int, total: int) -> None:
            if progress and total:
                progress(done / total, "Comparing the list's days with the PreDB")

        for pre in dumps.iter_old_pres(path, sections, on_progress):
            counts = listed.setdefault(pre.pretime // 86400, [0, 0, 0])
            counts[0] += 1
            row = conn.execute("SELECT pretime FROM pre WHERE name=? AND source != 'daylist'", (pre.name,)).fetchone()
            if row and row[0]:
                counts[2 if row[0] < pre.pretime - 2 * 86400 else 1] += 1
        gaps = {day for day, (pres, _, late) in listed.items()
                if pres - late >= self.GAP_MIN and have.get(day, 0) * 10 < pres - late}
        return gaps, {day for day, (_, _, late) in listed.items() if late >= self.BACKFILL_MIN}

    def without_genre(self, names: list[str]) -> set[str]:
        """Which of these releases still lack a genre from an NFO and were not looked up on m2v.ru yet."""
        found: set[str] = set()
        for start in range(0, len(names), 500):
            chunk = names[start:start + 500]
            found.update(r[0].lower() for r in self.db.query(
                f"SELECT name FROM pre WHERE name IN ({','.join('?' * len(chunk))}) AND m2v_tried=0 "
                "AND (genre IS NULL OR genre_source='search')", tuple(chunk)))
        return found

    def import_predb_dump(self, path: Path, sections: set[str], progress: Progress | None = None,
                          start: int = 0, checkpoint: Callable[[int], None] | None = None,
                          field_genres: bool = False) -> int:
        """Import the pre list. ``start``/``checkpoint`` let a stopped import go on where it was."""
        batch: list[tuple] = []
        count = 0

        def on_chunk(offset: int) -> None:
            if batch:
                with self.db.tx():
                    self.upsert(batch, "dump")
                batch.clear()
            if checkpoint:
                checkpoint(offset)

        def on_progress(done: int, total: int) -> None:
            if progress and total:
                progress(done / total, f"{count:,} music releases imported")

        # One transaction per batch: progress stays visible, and a stopped import keeps what it has.
        for row in dumps.iter_predb(path, sections, on_progress, start, on_chunk):
            # The list's own genre is a loose tag mix ("Tribalhouse/Electroacoustic"); the NFO genre wins anyway.
            genre = (genres.normalize(row.genre) if field_genres and row.genre and genres.is_plausible(row.genre)
                     else None)
            batch.append((row.name, row.section, row.group, timefix.fix(row.pretime), row.size, row.files,
                          int(row.nuked), row.reason, genre, f"dump:{row.id}"))
            count += 1
            if len(batch) >= 20000:
                with self.db.tx():
                    self.upsert(batch, "dump")
                batch.clear()
        if batch:
            with self.db.tx():
                self.upsert(batch, "dump")
        return count

    def import_nfo_dump(self, path: Path, progress: Progress | None = None, start: int = 0,
                        checkpoint: Callable[[int], None] | None = None) -> int:
        """Read genres from the NFO pack for releases imported from the predb dump."""
        # Only the dump ids are held in memory (a bitmap), not the millions of names.
        ids = dumps.IdSet()
        for (ext_id,) in self.db.connect().execute(
                "SELECT ext_id FROM pre WHERE ext_id LIKE 'dump:%' AND (genre_source IS NULL OR genre_source != 'nfo')"):
            ids.add(int(ext_id[5:]))
        found = 0
        updates: list[tuple[str, str]] = []

        def on_progress(done: int, total: int) -> None:
            if progress and total:
                progress(done / total, f"{found:,} genres read from NFOs")

        def flush() -> None:
            with self.db.tx() as conn:
                conn.executemany("UPDATE pre SET genre=?, genre_source='nfo' WHERE ext_id=?", updates)
            updates.clear()

        def on_chunk(offset: int) -> None:
            if updates:
                flush()
            if checkpoint:
                checkpoint(offset)

        for dump_id, _filename, data in dumps.iter_nfos(path, ids, on_progress, start, on_chunk):
            hit = nfo.extract_genre_bytes(data)
            if hit:
                updates.append((hit.genre, f"dump:{dump_id}"))
                found += 1
                if len(updates) >= 5000:
                    flush()
        if updates:
            flush()
        return found

    def import_files_dump(self, path: Path, progress: Progress | None = None, start: int = 0,
                          checkpoint: Callable[[int], None] | None = None) -> int:
        """Read the exact file list of every music release from files.sql (for checks without srrdb)."""
        ids = dumps.IdSet()
        for (ext_id,) in self.db.connect().execute("SELECT ext_id FROM pre WHERE ext_id LIKE 'dump:%'"):
            ids.add(int(ext_id[5:]))
        batch: list[tuple[int, str, int]] = []
        count = 0

        def flush() -> None:
            with self.db.tx() as conn:
                conn.executemany("INSERT OR REPLACE INTO pre_file(predb_id, name, size) VALUES(?,?,?)", batch)
            batch.clear()

        def on_chunk(offset: int) -> None:
            if batch:
                flush()
            if checkpoint:
                checkpoint(offset)

        def on_progress(done: int, total: int) -> None:
            if progress and total:
                progress(done / total, f"{count:,} files of music releases read")

        for predb_id, name, size in dumps.iter_files(path, ids, on_progress, start, on_chunk):
            batch.append((predb_id, name, size))
            count += 1
            if len(batch) >= 50000:
                flush()
        if batch:
            flush()
        return count

    # -- nuke history (predataba.se nukehistory.sql) -----------------------------------
    NUKE, UNNUKE, DELPRE, MODNUKE, UNDELPRE = 1, 0, 2, 3, 4

    @staticmethod
    def predb_id(ext_id: str | None) -> int | None:
        """predataba.se's id of a pre: ext_id is 'dump:<id>' (dump) or '<id>:<hash>' (API)."""
        if not ext_id:
            return None
        head = ext_id[5:] if ext_id.startswith("dump:") else ext_id.split(":", 1)[0]
        return int(head) if head.isdigit() else None

    def import_nuke_dump(self, path: Path, progress: Progress | None = None) -> tuple[int, int]:
        """Read every nuke, unnuke and delete of the music pres, then set each pre's state from its last one.

        Returns (history rows read, pres whose nuke state changed).
        """
        ids = dumps.IdSet()
        for (ext_id,) in self.db.connect().execute("SELECT ext_id FROM pre WHERE ext_id IS NOT NULL"):
            if (pid := self.predb_id(ext_id)) is not None:
                ids.add(pid)
        batch: list[tuple] = []
        count = 0

        def flush() -> None:
            with self.db.tx() as conn:
                conn.executemany("INSERT OR REPLACE INTO pre_nuke(id, predb_id, status, reason, network, ctime) "
                                 "VALUES(?,?,?,?,?,?)", batch)
            batch.clear()

        def on_progress(done: int, total: int) -> None:
            if progress and total:
                progress(0.9 * done / total, f"{count:,} nukes of music releases read")

        for row in dumps.iter_nukes(path, ids, on_progress):
            batch.append((row.id, row.predb_id, row.status, row.reason, row.network, row.ctime))
            count += 1
            if len(batch) >= 20000:
                flush()
        if batch:
            flush()
        if progress:
            progress(0.95, "setting the nuke state of every pre from its history")
        return count, self.apply_nuke_state()

    def apply_nuke_state(self) -> int:
        """Nuked or not, as the last entry of each pre's history says (an unnuke lifts a nuke)."""
        last = self.db.query(
            "SELECT n.predb_id, n.status, n.reason FROM pre_nuke n WHERE n.status IN (0,1,2,3,4) AND n.id = ("
            "SELECT m.id FROM pre_nuke m WHERE m.predb_id = n.predb_id AND m.status IN (0,1,2,3,4) "
            "ORDER BY COALESCE(m.ctime, 0) DESC, m.id DESC LIMIT 1)")
        changed = 0
        with self.db.tx() as conn:
            for row in last:
                if row["status"] in (self.NUKE, self.MODNUKE):
                    nuked, reason = 1, row["reason"] or None
                elif row["status"] == self.DELPRE:
                    nuked, reason = 1, "deleted"
                else:
                    nuked, reason = 0, None
                pid = row["predb_id"]
                for where, params in (("ext_id = ?", (f"dump:{pid}",)),
                                      ("ext_id >= ? AND ext_id < ?", (f"{pid}:", f"{pid};"))):
                    changed += conn.execute(
                        f"UPDATE pre SET nuked=?, reason=? WHERE {where} AND (nuked != ? OR reason IS NOT ?)",
                        (nuked, reason, *params, nuked, reason)).rowcount
        return changed

    def nuke_history(self, ext_id: str | None) -> list:
        """Every nuke, unnuke and delete of one pre, oldest first."""
        pid = self.predb_id(ext_id)
        if pid is None:
            return []
        return self.db.query("SELECT status, reason, network, ctime FROM pre_nuke WHERE predb_id=? "
                             "ORDER BY COALESCE(ctime, 0), id", (pid,))

    def file_list(self, name: str) -> list[tuple[str, int]]:
        """The released files of a release as (name, size), or [] when files.sql does not know it."""
        return [(r["name"], r["size"]) for r in self.db.query(
            "SELECT f.name, f.size FROM pre p JOIN pre_file f ON f.predb_id = CAST(substr(p.ext_id, 6) AS INTEGER) "
            "WHERE p.name = ? AND p.ext_id LIKE 'dump:%'", (name,))]

    def _store_entries(self, entries: list[PreEntry], genre: str | None = None) -> None:
        self.upsert([(e.name, e.section, e.group, e.pretime, e.size, e.files, int(e.nuked), e.reason, genre,
                      e.ext_id) for e in entries], "predatabase", "search")

    def sync_latest(self, client: PreDatabase, section: str, since: int, progress: Progress | None = None) -> int:
        """New pres of a section since ``since``. Their genres come later, from the NFOs."""
        batch: list[PreEntry] = []
        count = 0

        def on_page(page: int, found: int) -> None:
            if progress:
                progress(0.0, f"{section}: page {page + 1}")

        for entry in client.latest(section, since, on_page=on_page):
            batch.append(entry)
            if len(batch) >= 500:
                self._store_entries(batch)
                count += len(batch)
                batch.clear()
        self._store_entries(batch)
        return count + len(batch)

    def sync_genre(self, client: PreDatabase, genre: str, sections: list[str], since: int,
                   progress: Progress | None = None) -> int:
        """Everything predataba.se files under a genre, back to ``since``.

        The genre filter there is loose, so the rows get ``genre`` only as a
        placeholder (rank "search"); reading the NFO replaces it with the real one.
        """
        batch: list[PreEntry] = []
        count = 0
        total = 0

        def on_page(page: int, found: int) -> None:
            nonlocal total
            total = total or found
            if progress:
                progress(min(1.0, page * 25 / max(1, total)), f"{genre}: page {page + 1}")

        for entry in client.by_genre(genre, sections, since, on_page=on_page):
            batch.append(entry)
            if len(batch) >= 500:
                self._store_entries(batch, genre)
                count += len(batch)
                batch.clear()
        self._store_entries(batch, genre)
        return count + len(batch)

    def enrich_from_nfos(self, client: PreDatabase, sections: list[str], limit: int,
                         progress: Progress | None = None,
                         other_nfos: Callable[[str, int], Iterable[tuple[str, str]]] | None = None) -> int:
        """Read genres from predataba.se NFOs, newest first, at most ``limit`` per run.

        Rows with only a placeholder genre come first, because watch rules count them.
        When predataba.se has no NFO or one without a genre (some of its copies are cut
        short), ``other_nfos`` offers the NFO from further sources, tried in order.
        """
        clauses = " OR ".join("section=? OR section LIKE ?" for _ in sections) or "1"
        params: list = []
        for section in sections:
            params += [section.upper(), section.upper() + "-%"]
        rows = self.db.query(
            "SELECT name, ext_id, pretime FROM pre WHERE nfo_tried=0 AND ext_id GLOB '[0-9]*:*' "
            f"AND (genre_source IS NULL OR genre_source='search') AND ({clauses}) "
            "ORDER BY genre_source IS NULL, pretime DESC LIMIT ?", (*params, limit))
        found = 0
        for index, row in enumerate(rows):
            text = client.nfo(row["ext_id"])
            hit = nfo.extract_genre(text) if text else None
            if hit is None and other_nfos is not None:
                hit = next((h for t, _ in other_nfos(row["name"], row["pretime"]) if (h := nfo.extract_genre(t))), None)
            if hit and self.set_genre(row["name"], hit.genre, "nfo"):
                found += 1
            self.db.execute("UPDATE pre SET nfo_tried=1 WHERE name=?", (row["name"],))
            if progress and index % 25 == 0:
                progress(index / max(1, len(rows)), f"reading NFO genres ({index}/{len(rows)})")
        return found

    # -- reads -----------------------------------------------------------------
    def get(self, name: str) -> PreInfo | None:
        row = self.db.one("SELECT name, pretime, source, genre FROM pre WHERE name=?", (name,))
        if row and row["pretime"]:
            return PreInfo(row["name"], row["pretime"], row["source"], row["genre"])
        return None

    def count(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM pre") or 0)


class PreResolver:
    """Find a pre time for a release name, trying the configured sources in order."""

    def __init__(self, store: PreStore, order: list[str], predatabase: PreDatabase | None = None,
                 predbnet: PredbNet | None = None, ngp=None, sections: set[str] | None = None):
        self.store = store
        self.order = order
        self.predatabase = predatabase
        self.predbnet = predbnet
        self.ngp = ngp
        self.sections = sections or {"MP3", "FLAC"}

    def resolve(self, name: str) -> PreInfo | None:
        """The first exact pre time; a time that is only good to a few hours only when no source has better."""
        fallback: PreInfo | None = None
        for source in self.order:
            if fallback and source == fallback.source:
                continue  # already known from an earlier lookup: asking again gives the same time
            try:
                info = self._try(source, name)
            except Exception as exc:  # one broken source must not stop the others
                log.warning("pre lookup via %s failed for %s: %s", source, name, exc)
                continue
            if info and better_elsewhere(info.source, info.pretime):
                fallback = fallback or info
            elif info:
                return info
        return fallback

    def _try(self, source: str, name: str) -> PreInfo | None:
        if source == "local":
            info = self.store.get(name)
            return info if info and info.source not in APPROXIMATE else None
        if source == "predatabase" and self.predatabase and self.predatabase.has_key:
            entry = self.predatabase.lookup(name)
            if entry and entry.pretime:
                self.store.upsert([(entry.name, entry.section, entry.group, entry.pretime, entry.size,
                                    entry.files, int(entry.nuked), entry.reason, None, entry.ext_id)], "predatabase")
                return PreInfo(entry.name, entry.pretime, "predatabase")
        if source == "ngp" and self.ngp and self.ngp.has_key:
            entry = self.ngp.release(name)
            if entry and entry.pretime:
                self.store.add_ngp([entry], self.sections | {entry.section})
                return PreInfo(entry.name, entry.pretime, "ngp")
        if source == "predbnet" and self.predbnet:
            found = self.predbnet.pretime(name)
            if found:
                exact, pretime = found
                self.store.upsert([(exact, None, None, pretime, None, None, 0, None, None, None)], "predbnet")
                return PreInfo(exact, pretime, "predbnet")
        return None
