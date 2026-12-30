"""Which releases of a watch rule are not in the library?"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..db import Database, any_of
from ..i18n import _
from ..scene import genres, names


@dataclass(slots=True)
class Rule:
    id: int
    name: str
    genre: str
    match_mode: str
    sections: list[str]
    date_from: str | None
    date_to: str | None
    exclude: list[str]
    include_nuked: bool
    skip_dupes: bool
    auto_grab: str
    enabled: bool

    @property
    def genres(self) -> list[str]:
        """A rule may name several genres, split by commas; a regular expression stays whole."""
        return [self.genre] if self.match_mode == "regex" else genres.split(self.genre)

    def problem(self) -> str:
        """Why this rule cannot be compared, or an empty string."""
        try:
            for pattern in [e[3:] for e in self.exclude if e.startswith("re:")] + self.genres * (self.match_mode == "regex"):
                re.compile(pattern)
        except re.error as exc:
            return _("“%(pattern)s” is not a valid regular expression: %(exc)s", pattern=pattern, exc=exc)
        try:
            _epoch(self.date_from), _epoch(self.date_to)
        except ValueError:
            return _("a date is not valid; write it like 2023-06-30")
        return ""

    @classmethod
    def from_row(cls, row) -> "Rule":
        return cls(row["id"], row["name"], row["genre"], row["match_mode"],
                   [s.strip().upper() for s in row["sections"].split(",") if s.strip()],
                   row["date_from"], row["date_to"],
                   [e.strip() for e in row["exclude"].split(",") if e.strip()],
                   bool(row["include_nuked"]), bool(row["skip_dupes"]), row["auto_grab"], bool(row["enabled"]))


@dataclass(slots=True)
class MissingItem:
    name: str
    pretime: int
    genre: str
    group: str
    section: str
    nuked: bool


@dataclass(slots=True)
class MissingReport:
    rule: Rule
    missing: list[MissingItem] = field(default_factory=list)
    total: int = 0
    owned: int = 0
    unknown_genre: int = 0
    by_month: dict[str, list[int]] = field(default_factory=dict)  # "YYYY-MM" -> [total, owned]
    problem: str = ""  # the rule cannot be compared; see Rule.problem()

    @property
    def coverage(self) -> float:
        return self.owned / self.total if self.total else 1.0


def _epoch(day: str | None, end: bool = False) -> int | None:
    if not day:
        return None
    moment = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(moment.timestamp()) + (86399 if end else 0)


def owned_sets(db: Database) -> tuple[set[str], set[str]]:
    rows = db.query("SELECT name FROM releases WHERE origin IS NULL")  # a P2P copy does not replace the scene
    exact = {r["name"].lower() for r in rows}
    albums = {names.parse(r["name"]).album_key for r in rows}
    return exact, albums


def find_missing(db: Database, rule: Rule) -> MissingReport:
    report = MissingReport(rule, problem=rule.problem())
    if report.problem:
        return report
    clauses = ["pretime > 0"]
    params: list = []
    if rule.sections:
        # "MP3" also covers sub-sections such as "MP3-WEB".
        clauses.append("(" + " OR ".join("section=? OR section LIKE ?" for _s in rule.sections) + ")")
        for section in rule.sections:
            params += [section, section + "-%"]
    if (start := _epoch(rule.date_from)) is not None:
        clauses.append("pretime >= ?")
        params.append(start)
    if (end := _epoch(rule.date_to, end=True)) is not None:
        clauses.append("pretime <= ?")
        params.append(end)
    if not rule.include_nuked:
        clauses.append("nuked = 0")
    where = " AND ".join(clauses)
    report.unknown_genre = int(db.scalar(f"SELECT COUNT(*) FROM pre WHERE {where} AND genre IS NULL", params) or 0)

    genre_clause = ""
    genre_params: list = []
    if rule.match_mode == "contains":
        spellings = [sorted(words) for words in genres.word_sets(rule.genre)]
        if spellings:
            genre_clause = " AND " + any_of("(" + " AND ".join("genre LIKE ?" for _w in words) + ")"
                                            for words in spellings)
            genre_params = [f"%{w}%" for words in spellings for w in words]
    # Read row by row: a common genre has hundreds of thousands of pres.
    rows = db.execute(f"SELECT name, pretime, genre, grp, section, nuked FROM pre WHERE {where} AND genre IS NOT NULL"
                      f"{genre_clause} ORDER BY pretime", params + genre_params)

    excludes = [re.compile(e[3:], re.I) if e.startswith("re:") else e.lower() for e in rule.exclude]
    exact, albums = owned_sets(db)
    ignored = {r["name"].lower() for r in db.query("SELECT name FROM wanted WHERE state='ignored'")}
    months: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for row in rows:
        if not genres.matches(row["genre"], rule.genre, rule.match_mode):
            continue
        name = row["name"]
        low = name.lower()
        if any((e.search(name) if isinstance(e, re.Pattern) else e in low) for e in excludes):
            continue
        month = datetime.fromtimestamp(row["pretime"], timezone.utc).strftime("%Y-%m")
        months[month][0] += 1
        report.total += 1
        have = low in exact or (rule.skip_dupes and names.parse(name).album_key in albums)
        if have or low in ignored:
            months[month][1] += 1
            report.owned += 1
            continue
        report.missing.append(MissingItem(name, row["pretime"], row["genre"], row["grp"] or "",
                                          row["section"] or "", bool(row["nuked"])))
    report.by_month = dict(sorted(months.items()))
    return report


def refresh_wanted(db: Database, report: MissingReport) -> tuple[int, int]:
    """Add new missing releases to the wanted list; close the ones now owned."""
    now = int(time.time())
    added = 0
    for item in report.missing:
        cur = db.execute("INSERT OR IGNORE INTO wanted(name, rule_id, state, updated_at) VALUES(?,?,?,?)",
                         (item.name, report.rule.id, "wanted", now))
        added += cur.rowcount
    exact, _albums = owned_sets(db)
    # A release whose every library copy has damaged audio is still wanted, and one you want a new copy of.
    exact -= {r["name"].lower() for r in db.query(
        "SELECT name FROM wanted WHERE renew=1 UNION "
        "SELECT name FROM releases WHERE location='library' GROUP BY lower(name) HAVING MIN(id IN "
        "(SELECT release_id FROM findings WHERE action='redownload' AND resolved=0))")}
    done = 0
    for row in db.query("SELECT id, name FROM wanted WHERE state NOT IN ('done','ignored')"):
        if row["name"].lower() in exact:
            db.execute("UPDATE wanted SET state='done', updated_at=? WHERE id=?", (now, row["id"]))
            done += 1
    return added, done


def export_text(report: MissingReport) -> str:
    return "\n".join(item.name for item in report.missing) + "\n"


def export_csv(report: MissingReport) -> str:
    lines = ["date;time;section;genre;release;group"]
    for item in report.missing:
        moment = datetime.fromtimestamp(item.pretime, timezone.utc)
        lines.append(f"{moment:%Y-%m-%d};{moment:%H:%M:%S};{item.section};{item.genre};{item.name};{item.group}")
    return "\n".join(lines) + "\n"
