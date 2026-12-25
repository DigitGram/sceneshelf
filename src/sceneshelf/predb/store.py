"""Local music pre database: imports, lookups and genre enrichment.

Genres are ranked by trust. A genre is only overwritten by a better source::

    nfo (parsed from the NFO text)  >  id3 (tag of a local file)  >  predb (site field)
      >  search (a predataba.se genre search found it; a placeholder until the NFO is read)
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ..i18n import _
from ..db import Database
from ..scene import genres, nfo
from ..scene.names import in_sections, is_audiobook, music_section
from . import timefix
from ..sources import dumps
from ..sources.predatabase import PreDatabase, PreDatabaseError, PreEntry
from ..sources.predbnet import PredbNet

log = logging.getLogger(__name__)
GENRE_RANK = {"nfo": 3, "id3": 2, "predb": 1, "nfodbru": 0.8, "search": 0.5, None: 0}
# Sources whose date is only the day a release was listed, not its pre time. They fill
# the pre browser and watch rules, but never sort a release into a folder.
APPROXIMATE = {"nfodbru", "m2v", "daylist"}
# Some pre lists drop the brackets of a scene name (NGP.re lists "Artist-Title_Live" for
# "Artist-Title_(Live)"). A pre whose name differs only in brackets and whose time is the same
# (sources round a second or two apart) is the same release; the name with brackets is the scene's own and wins.
_BRACKETS = re.compile(r"[()\[\]{}]")
TWIN_SECONDS = 5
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

YEAR_0 = 365 * 86400  # times within 1970 are a zero that went through a time zone
MP3_SCENE = 838857600  # 1 August 1996: no MP3 groups before it
FIRST_YEARS_END = 915148800  # 1 January 1999
_YEAR_NAME = re.compile(r"-(?:19|20)\d\d-[^-]+$")


def _bare_group(group: str | None) -> str:
    """XTC for XTC and XTC_iNT, in lower case."""
    return (group or "").lower().removesuffix("_int")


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
        return _("The sources disagree by a few hours on the pre times of these days, and none can be checked.")
    name = {"predbnet": "predb.net", "ngp": "NGP.re", "olddump": _("an older dump")}.get(source or "", source)
    return _("From %(name)s, whose times of these years can be off by a few hours. predataba.se replaces "
             "it.", name=name)


def api_ext_id(ext_id: str | None) -> str | None:
    """predataba.se's API id ('<id>:<hash>'), not a dump row or another site's id."""
    return ext_id if ext_id and ext_id.split(":", 1)[0].isdigit() else None
Progress = Callable[[float, str], None]
# Sources that copy the scene's own names: a name without brackets from them is the real one.
SCENE_NAMED = ("dump", "predatabase", "m2v", "daylist", "nfodbru", "nzedb")


@dataclass(slots=True)
class PreInfo:
    name: str
    pretime: int
    source: str
    genre: str | None = None
    genre_source: str | None = None  # 'search': a placeholder (NGP's ID3 genre) until the NFO says


class PreStore:
    def __init__(self, db: Database):
        self.db = db

    # -- writes ----------------------------------------------------------------
    def upsert(self, rows: list[tuple], source: str, genre_source: str = "predb", twins: bool = True) -> None:
        """rows: (name, section, grp, pretime, size, files, nuked, reason, genre, ext_id).

        ``twins``: first match each name with a pre of the same release that only differs in
        brackets (see TWIN_SECONDS). A bulk import skips that and calls merge_twins() afterwards.
        """
        if twins and source not in APPROXIMATE:
            rows = [self._scene_name(row) for row in rows]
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

    def _twin(self, name: str, pretime: int | None):
        """The pre of the same release under a name that differs only in brackets, if there is one."""
        if not pretime:
            return None
        bare = _BRACKETS.sub("", name).lower()
        for row in self.db.connect().execute(
                "SELECT id, name, source FROM pre WHERE pretime BETWEEN ? AND ? AND name != ?",
                (pretime - TWIN_SECONDS, pretime + TWIN_SECONDS, name)):
            if row[2] not in APPROXIMATE and _BRACKETS.sub("", row[1]).lower() == bare:
                return row
        return None

    def _scene_name(self, row: tuple) -> tuple:
        """A new pre under the scene's own name: a known name with brackets wins over one without,
        and a known name without brackets takes the new one's."""
        twin = self._twin(row[0], row[3])
        if twin is None:
            return row
        if _BRACKETS.search(twin[1]) and not _BRACKETS.search(row[0]):
            return (twin[1], *row[1:])
        if _BRACKETS.search(row[0]) and not _BRACKETS.search(twin[1]):
            self._rename(twin[1], row[0], twin[0])
        return row

    def _rename(self, old: str, new: str, pre_id: int) -> None:
        conn = self.db.connect()
        known = conn.execute("SELECT id FROM pre WHERE name=? AND id != ?", (new, pre_id)).fetchone()
        if known:
            # The scene's name is there already (from a dump, with its own time): one release, one pre.
            self._absorb(pre_id, known[0])
            return
        conn.execute("UPDATE pre SET name=? WHERE id=?", (new, pre_id))
        self._move_wanted(old, new)

    def _move_wanted(self, old: str, new: str) -> None:
        conn = self.db.connect()
        if conn.execute("SELECT 1 FROM wanted WHERE name=?", (new,)).fetchone():
            conn.execute("DELETE FROM wanted WHERE name=?", (old,))
        else:
            conn.execute("UPDATE wanted SET name=? WHERE name=?", (new, old))

    def _absorb(self, bare_id: int, keep_id: int) -> None:
        """The pre without brackets gives what the other lacks (size, files, genre, nuke) and goes."""
        conn = self.db.connect()
        bare = conn.execute("SELECT * FROM pre WHERE id=?", (bare_id,)).fetchone()
        keep = conn.execute("SELECT name, ext_id FROM pre WHERE id=?", (keep_id,)).fetchone()
        # predataba.se's id leads to the file list and the nuke history: keep it, whichever row had it.
        ext_id = keep[1]
        if bare["ext_id"] and (ext_id is None or (self.predb_id(ext_id) is None and self.predb_id(bare["ext_id"]))):
            ext_id = bare["ext_id"]
        conn.execute(
            "UPDATE pre SET size=COALESCE(size, ?), files=COALESCE(files, ?), nuked=MAX(nuked, ?), "
            "reason=COALESCE(reason, ?), genre_source=CASE WHEN genre IS NULL THEN ? ELSE genre_source END, "
            "genre=COALESCE(genre, ?), ext_id=? WHERE id=?",
            (bare["size"], bare["files"], bare["nuked"], bare["reason"], bare["genre_source"], bare["genre"],
             ext_id, keep_id))
        conn.execute("DELETE FROM pre WHERE id=?", (bare_id,))
        self._move_wanted(bare["name"], keep[0])

    def merge_twins(self, since_id: int = 0, until_id: int | None = None) -> tuple[int, int]:
        """Merge pres that lost their brackets into the pre under the scene's own name.

        Looks at the pres from id ``since_id`` on: one without brackets that has a twin with them,
        and one with brackets whose twin without them came earlier (sources that copy the scene's
        names, the dumps and predataba.se, never count as the one without). The pre without
        brackets gives what the other lacks (size, files, genre) and goes.
        ``until_id`` ends the stretch, so a large one can go in several short transactions.
        Returns (merged, highest id looked at).
        """
        conn = self.db.connect()
        top = max(since_id, conn.execute("SELECT MAX(id) FROM pre").fetchone()[0] or 0)
        if until_id is not None:
            top = min(top, until_id)
        merged = 0
        rows = conn.execute(
            f"SELECT * FROM pre WHERE id > ? AND id <= ? AND pretime > 0 AND source NOT IN {SCENE_NAMED} "
            "AND name NOT LIKE '%(%' AND name NOT LIKE '%[%'", (since_id, top)).fetchall()
        for bare in rows:
            twin = self._twin(bare["name"], bare["pretime"])
            if twin is None or not _BRACKETS.search(twin[1]):
                continue
            self._absorb(bare["id"], twin[0])
            merged += 1
        rows = conn.execute("SELECT id, name, pretime, source FROM pre WHERE id > ? AND id <= ? AND pretime > 0 "
                            "AND (name LIKE '%(%' OR name LIKE '%[%')", (since_id, top)).fetchall()
        for keep in rows:
            if keep["source"] in APPROXIMATE:  # its time is a guess: it must not take in a precise pre
                continue
            twin = self._twin(keep["name"], keep["pretime"])
            if twin is None or _BRACKETS.search(twin[1]) or twin[2] in SCENE_NAMED:
                continue
            self._absorb(twin[0], keep["id"])
            merged += 1
        return merged, top

    TWIN_CHUNK = 20_000  # pres per transaction: other tasks never wait long for the database

    def merge_twin_steps(self, since_id: int = 0, note: Callable[[int, int], object] | None = None) -> int:
        """merge_twins() for every pre after ``since_id``, in short transactions. ``note`` gets (id reached, last id)."""
        top = int(self.db.scalar("SELECT MAX(id) FROM pre") or 0)
        merged = 0
        while since_id < top:
            end = min(since_id + self.TWIN_CHUNK, top)
            with self.db.tx():
                merged += self.merge_twins(since_id, end)[0]
            since_id = end
            if note:
                note(end, top)
        return merged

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
            if not in_sections(e.section, sections):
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
                progress(done / total, _("%(read)s music pres read, %(added)s of them new", read=read, added=added))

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

    NZEDB_CHUNK = 20_000  # pres per transaction: other tasks never wait long for the database
    # A pre the PreDB knows takes nZEDb's time where its own is a day only or off by hours, and where
    # predataba.se's time needed correcting: an estimate, or two to fourteen hours early. Audiobooks
    # may be off by up to three hours.
    _NZEDB_TIMES = (
        f"pre.pretime IS NULL OR pre.pretime=0 OR pre.source IN {_APPROX} OR {_SHAKY_ROW} OR "
        f"(pre.source IN ('dump','predatabase') AND ("
        f"(pre.time_fixed={timefix.ESTIMATE} AND ABS(n.pretime - pre.pretime) <= 86400) OR "
        "n.pretime - pre.pretime BETWEEN 7201 AND 50400 OR "
        "(pre.section LIKE 'AUDIOBOOK%' AND ABS(n.pretime - pre.pretime) BETWEEN 3 AND 10800)))")

    def import_nzedb(self, path: Path, sections: set[str], progress: Progress | None = None) -> tuple[int, int, int]:
        """Add the pres nZEDb's daily lists have and the PreDB lacks, and give known ones their exact
        time where the PreDB's is not. Returns (pres read, pres added, pre times corrected).
        Running it again changes nothing."""
        conn = self.db.connect()
        for table in ("nzedb", "nzedb_changed"):
            conn.execute(f"DROP TABLE IF EXISTS temp.{table}")
        conn.execute("CREATE TEMP TABLE nzedb(name TEXT PRIMARY KEY COLLATE NOCASE, section TEXT, grp TEXT, "
                     "pretime INTEGER, size INTEGER) WITHOUT ROWID")
        conn.execute("CREATE TEMP TABLE nzedb_changed(name TEXT PRIMARY KEY COLLATE NOCASE) WITHOUT ROWID")
        batch: list[tuple] = []
        read = added = corrected = 0

        def flush() -> None:
            if batch:
                conn.execute("BEGIN")  # writes the temporary table only: the PreDB stays free
                with conn:  # ends it, also when the insert fails
                    conn.executemany("INSERT OR IGNORE INTO temp.nzedb VALUES(?,?,?,?,?)", batch)
                batch.clear()

        def on_progress(done: int, total: int) -> None:
            flush()
            if progress:
                progress(0.6 * done / total, _("%(read)s music pres read", read=read))

        try:
            for pre in dumps.iter_nzedb(path, sections, on_progress):
                read += 1
                batch.append((pre.name, pre.section, pre.group, pre.pretime,
                              None if pre.size is None else round(pre.size)))
            flush()
            total = conn.execute("SELECT COUNT(*) FROM temp.nzedb").fetchone()[0]
            done, last = 0, ""
            while done < total:
                upto = conn.execute("SELECT MAX(name) FROM (SELECT name FROM temp.nzedb WHERE name > ? "
                                    "ORDER BY name LIMIT ?)", (last, self.NZEDB_CHUNK)).fetchone()[0]
                span = (last, upto)
                with self.db.tx():
                    conn.execute("INSERT OR IGNORE INTO temp.nzedb_changed SELECT n.name FROM temp.nzedb n "
                                 "JOIN pre ON pre.name = n.name WHERE n.name > ? AND n.name <= ? "
                                 f"AND pre.pretime IS NOT n.pretime AND ({self._NZEDB_TIMES})", span)
                    corrected += conn.execute(
                        "UPDATE pre SET pretime=n.pretime, time_fixed=1, source=CASE WHEN pre.source IN "
                        "('dump','predatabase') THEN pre.source ELSE 'nzedb' END FROM temp.nzedb n "
                        "WHERE pre.name = n.name AND n.name > ? AND n.name <= ? "
                        f"AND pre.pretime IS NOT n.pretime AND ({self._NZEDB_TIMES})", span).rowcount
                    added += conn.execute(
                        "INSERT OR IGNORE INTO pre(name, section, grp, pretime, size, source, time_fixed) "
                        "SELECT name, section, grp, pretime, size, 'nzedb', 1 FROM temp.nzedb "
                        # A name cut off before its group ("...-FLAC-1998") may correct a known pre, never add one.
                        "WHERE name > ? AND name <= ? AND name NOT GLOB '*-19[0-9][0-9]' "
                        "AND name NOT GLOB '*-20[0-9][0-9]'", span).rowcount
                done, last = done + self.NZEDB_CHUNK, upto
                if progress:
                    progress(0.6 + 0.4 * min(done, total) / total, _("Comparing with the PreDB"))
            with self.db.tx():
                # The library keeps its own copy of the pre time; an exact one from srrdb stays.
                conn.execute(
                    "UPDATE releases SET pretime=p.pretime, pretime_source=p.source FROM pre p "
                    "WHERE p.name = releases.name AND releases.name IN (SELECT name FROM temp.nzedb_changed) "
                    "AND releases.pretime_source IN ('dump','predatabase','predbnet','ngp','olddump')")
        finally:
            for table in ("nzedb", "nzedb_changed"):
                conn.execute(f"DROP TABLE IF EXISTS temp.{table}")
        return read, added, corrected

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
                progress(done / total, _("Comparing the list's days with the PreDB"))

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
        estimates: list[tuple[int, str, int]] = []  # (mark, name, time) of the times that are only good to minutes
        count = 0

        def flush() -> None:
            if batch:
                with self.db.tx() as conn:
                    self.upsert(batch, "dump", twins=False)
                    # Only where the estimate is what got stored: an exact time already there stays unmarked.
                    conn.executemany("UPDATE pre SET time_fixed=? WHERE name=? AND pretime=?", estimates)
                batch.clear()
                estimates.clear()

        def on_chunk(offset: int) -> None:
            flush()
            if checkpoint:
                checkpoint(offset)

        def on_progress(done: int, total: int) -> None:
            if progress and total:
                progress(done / total, _("%(count)s music releases imported", count=count))

        # One transaction per batch: progress stays visible, and a stopped import keeps what it has.
        for row in dumps.iter_predb(path, sections, on_progress, start, on_chunk):
            # The list's own genre is a loose tag mix ("Tribalhouse/Electroacoustic"); the NFO genre wins anyway.
            genre = (genres.normalize(row.genre) if field_genres and row.genre and genres.is_plausible(row.genre)
                     else None)
            pretime = timefix.fix(row.pretime, row.filed_as)
            if row.filed_as.upper() == "MP3/FLAC" and timefix.FIRST <= pretime < timefix.LAST:
                estimates.append((timefix.ESTIMATE, row.name, pretime))
            batch.append((row.name, row.section, row.group, pretime, row.size, row.files,
                          int(row.nuked), row.reason, genre, f"dump:{row.id}"))
            count += 1
            if len(batch) >= 20000:
                flush()
        flush()
        self.merge_twin_steps(note=lambda done, top: progress and progress(
            1.0, _("matching names without brackets (%(done)s of %(total)s)", done=done, total=top)))
        self.clear_false_times()
        return count

    def clear_false_times(self) -> int:
        """Set pre times that cannot be true to 0 (unknown); returns how many.

        predataba.se has some 470: zero, a time in the future, or the day the album came out (a 1994
        album dated 1994, by a group that began in 2001). Other pre databases know no better: what
        they give is mostly the day they took the pre in, years after it. Old pres of other things
        filed as MP3 (games, tools) carry no year in their name and keep their time.
        """
        now = int(time.time())
        rows = self.db.query("SELECT id, name, grp, pretime FROM pre WHERE (pretime > 0 AND pretime < ?) OR pretime > ?",
                             (FIRST_YEARS_END, now + 86400))
        early = [r for r in rows if YEAR_0 < r["pretime"] < FIRST_YEARS_END and _YEAR_NAME.search(r["name"])]
        bad = [r["id"] for r in rows if not YEAR_0 < r["pretime"] <= now + 86400]
        starts = self._group_starts({_bare_group(r["grp"]) for r in early})
        bad += [r["id"] for r in early if r["pretime"] < max(MP3_SCENE, starts.get(_bare_group(r["grp"]), 0))]
        with self.db.tx() as conn:
            conn.executemany("UPDATE pre SET pretime=0 WHERE id=?", [(i,) for i in bad])
        return len(bad)

    def file_audiobooks(self) -> int:
        """Move the audiobooks among the music to their own section; returns how many."""
        moved = [(music_section(section, name), i) for i, name, section in self.db.connect().execute(
            "SELECT id, name, section FROM pre WHERE section NOT LIKE 'AUDIOBOOK%' "
            "AND (name LIKE '%book-%' OR name LIKE '%hoerbuch-%' OR section LIKE '%BOOK%')") if is_audiobook(name, section)]
        with self.db.tx() as conn:
            conn.executemany("UPDATE pre SET section=? WHERE id=?", moved)
        return len(moved)

    def _group_starts(self, groups: set[str]) -> dict[str, int]:
        """When each group began, less 18 months, going by its pres from 1999 on; under 20 of them say nothing."""
        times: dict[str, list[int]] = {}
        if groups:
            for grp, pretime in self.db.connect().execute("SELECT grp, pretime FROM pre WHERE pretime >= ?",
                                                          (FIRST_YEARS_END,)):
                if (bare := _bare_group(grp)) in groups:
                    times.setdefault(bare, []).append(pretime)
        # Past the first 2%: a few of those may be dated too early as well.
        return {g: sorted(t)[len(t) // 50] - 548 * 86400 for g, t in times.items() if len(t) >= 20}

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
                progress(done / total, _("%(found)s genres read from NFOs", found=found))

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
                progress(done / total, _("%(count)s files of music releases read", count=count))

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
                progress(0.9 * done / total, _("%(count)s nukes of music releases read", count=count))

        for row in dumps.iter_nukes(path, ids, on_progress):
            batch.append((row.id, row.predb_id, row.status, row.reason, row.network, row.ctime))
            count += 1
            if len(batch) >= 20000:
                flush()
        if batch:
            flush()
        if progress:
            progress(0.95, _("setting the nuke state of every pre from its history"))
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

    def similar_names(self, name: str) -> list[str]:
        """Pres with all the words of ``name``, whatever stands between them (needs the name index)."""
        from .browse import index_ready  # browse imports this module

        words = re.findall(r"[^\W_]+", name)
        if not words or not index_ready(self.db):
            return []
        query = " AND ".join(f'"{w}"' for w in words)
        return [r["name"] for r in self.db.query(
            "SELECT p.name FROM pre_fts JOIN pre p ON p.id = pre_fts.rowid WHERE pre_fts MATCH ? LIMIT 200", (query,))]

    def file_list(self, name: str) -> list[tuple[str, int]]:
        """The released files of a release as (name, size), or [] when files.sql does not know it."""
        return [(r["name"], r["size"]) for r in self.db.query(
            "SELECT f.name, f.size FROM pre p JOIN pre_file f ON f.predb_id = CAST(substr(p.ext_id, 6) AS INTEGER) "
            "WHERE p.name = ? AND p.ext_id LIKE 'dump:%'", (name,))]

    def _store_entries(self, entries: list[PreEntry], genre: str | None = None) -> None:
        self.upsert([(e.name, e.section, e.group, e.pretime, e.size, e.files, int(e.nuked), e.reason, genre,
                      e.ext_id) for e in entries], "predatabase", "search")

    def sync_latest(self, client: PreDatabase, section: str, since: int, progress: Progress | None = None,
                    keep: set[str] | None = None) -> int:
        """New pres of a section since ``since``. Their genres come later, from the NFOs.

        ``keep``: only pres that turn out to belong to one of these sections (see music_section)."""
        batch: list[PreEntry] = []
        count = 0

        def on_page(page: int, found: int) -> None:
            if progress:
                progress(0.0, _("%(section)s: page %(page)s", section=section, page=page + 1))

        for entry in client.latest(section, since, on_page=on_page):
            if keep and not in_sections(entry.section, keep):
                continue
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
                progress(min(1.0, page * 25 / max(1, total)), _("%(genre)s: page %(page)s",
                                                                genre=genre, page=page + 1))

        for entry in client.by_genre(genre, sections, since, on_page=on_page):
            batch.append(entry)
            if len(batch) >= 500:
                self._store_entries(batch, genre)
                count += len(batch)
                batch.clear()
        self._store_entries(batch, genre)
        return count + len(batch)

    NFO_FAILURES = 5  # failed answers in a row that end a run: the site is down

    def enrich_from_nfos(self, client: PreDatabase, sections: list[str], limit: int,
                         progress: Progress | None = None,
                         other_nfos: Callable[[str, int], Iterable[tuple[str, str]]] | None = None,
                         keep: Callable[[str, str, str], object] | None = None) -> int:
        """Read genres from predataba.se NFOs, newest first, at most ``limit`` per run.

        Rows with only a placeholder genre come first, because watch rules count them.
        When predataba.se has no NFO or one without a genre (some of its copies are cut
        short), ``other_nfos`` offers the NFO from further sources, tried in order.
        ``keep`` gets every NFO read here (name, text, where from).
        """
        clauses = " OR ".join("section=? OR section LIKE ?" for _ in sections) or "1"
        params: list = []
        for section in sections:
            params += [section.upper(), section.upper() + "-%"]
        rows = self.db.query(
            "SELECT name, ext_id, pretime FROM pre WHERE nfo_tried=0 AND ext_id GLOB '[0-9]*:*' "
            f"AND (genre_source IS NULL OR genre_source='search') AND ({clauses}) "
            "ORDER BY genre_source IS NULL, pretime DESC LIMIT ?", (*params, limit))
        found = failed = 0
        for index, row in enumerate(rows):
            try:
                text = client.nfo(row["ext_id"])
                failed = 0
            except PreDatabaseError as exc:  # no answer is not "no NFO": this pre is asked again next time
                failed += 1
                if failed < self.NFO_FAILURES:
                    continue
                log.warning("predataba.se gives no NFOs right now, the next run goes on: %s", exc)
                break
            if text and keep is not None:
                keep(row["name"], text, "predataba.se")
            hit = nfo.extract_genre(text) if text else None
            if hit is None and other_nfos is not None:
                hit = next((h for t, _ in other_nfos(row["name"], row["pretime"]) if (h := nfo.extract_genre(t))), None)
            if hit and self.set_genre(row["name"], hit.genre, "nfo"):
                found += 1
            self.db.execute("UPDATE pre SET nfo_tried=1 WHERE name=?", (row["name"],))
            if progress and index % 25 == 0:
                progress(index / max(1, len(rows)), _("reading NFO genres (%(index)s/%(rows)s)",
                                                      index=index, rows=len(rows)))
        return found

    def fresh_without_genre(self, sections: list[str], oldest: int, newest: int, limit: int) -> list:
        """Recent pres with a predataba.se id whose NFO genre is not read yet, newest first."""
        clauses = " OR ".join("section=? OR section LIKE ?" for _ in sections) or "1"
        params: list = []
        for section in sections:
            params += [section.upper(), section.upper() + "-%"]
        return self.db.query(
            "SELECT name, ext_id, pretime FROM pre WHERE nfo_tried=0 AND ext_id GLOB '[0-9]*:*' "
            f"AND (genre_source IS NULL OR genre_source='search') AND pretime BETWEEN ? AND ? AND ({clauses}) "
            "ORDER BY pretime DESC LIMIT ?", (oldest, newest, *params, limit))

    # -- reads -----------------------------------------------------------------
    def get(self, name: str) -> PreInfo | None:
        row = self.db.one("SELECT name, pretime, source, genre, genre_source FROM pre WHERE name=?", (name,))
        if row and row["pretime"]:
            return PreInfo(row["name"], row["pretime"], row["source"], row["genre"], row["genre_source"])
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
