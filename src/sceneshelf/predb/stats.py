"""Statistics of the pre database for a year, a month or any range of days.

A year takes a few seconds. The whole PreDB takes most of a minute, so the page
asks for the numbers in the background and keeps them for a while (see ``Cache``).
"""

from __future__ import annotations

import calendar
import math
import re
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as NotReady
from dataclasses import astuple, dataclass, field, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import i18n
from ..db import Database
from ..i18n import _
from ..scene import genres
from .browse import OWNED_JOIN, Filters, where
from .store import _APPROX

FIRST_YEAR = 1996  # the first MP3 groups; an earlier date in a dump is a wrong one
TOP = 10
BUCKET = 1800  # seconds; every time zone's hours start on a half hour or a full one
NUKED = "(p.nuked != 0 AND p.reason IS NOT 'deleted')"  # a delpre is no nuke
_INTERNAL = re.compile(r"_int$", re.I)
_DUPE = re.compile(r"^(self)?dupe\b.*", re.S)


@dataclass(frozen=True)
class Period:
    kind: str  # year | month | range | all
    start: date
    end: date  # the last day, never in the future

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def step(self) -> str:
        """What one column of the chart covers."""
        return "day" if self.days <= 92 else "month" if self.days <= 3 * 366 else "year"

    def year_before(self) -> "Period | None":
        """The same days one year earlier, to compare with; None for ranges longer than a year."""
        if self.days > 366:
            return None
        return Period(self.kind, _year_back(self.start), _year_back(self.end))

    @property
    def label(self) -> str:
        if self.kind == "year":
            return str(self.start.year)
        if self.kind == "month":
            return i18n.month_year(self.start)
        if self.kind == "all":
            return _("The whole PreDB")
        return f"{i18n.short_day(self.start)} – {i18n.short_day(self.end)}" if self.days > 1 else i18n.short_day(self.start)

    def beside(self, today: date) -> tuple[str | None, str | None]:
        """The query for the year or month before and after this one, as far as there are any."""
        if self.kind == "year":
            return (f"year={self.start.year - 1}" if self.start.year > FIRST_YEAR else None,
                    f"year={self.start.year + 1}" if self.start.year < today.year else None)
        if self.kind == "month":
            before, after = self.start - timedelta(days=1), self.start + timedelta(days=31)
            return (f"month={before:%Y-%m}" if before.year >= FIRST_YEAR else None,
                    f"month={after:%Y-%m}" if after.replace(day=1) <= today else None)
        return None, None


def _year_back(day: date) -> date:
    last = calendar.monthrange(day.year, day.month)[1]
    before = calendar.monthrange(day.year - 1, day.month)[1]
    return date(day.year - 1, day.month, before if day.day == last else min(day.day, before))


def _day(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if len(value) == 10 else None
    except ValueError:
        return None


def period(year: str, month: str, date_from: str, date_to: str, today: date) -> Period:
    """The chosen period: a range of days wins over a month, a month over a year. Nothing: this year."""
    first = date(FIRST_YEAR, 1, 1)
    start, end = _day(date_from), _day(date_to)
    kind = "range"
    if not start and not end:
        if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
            y, m = map(int, month.split("-"))
            if FIRST_YEAR <= y <= today.year:
                kind, start, end = "month", date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        elif year == "all":
            kind, start, end = "all", first, today
        if not start:
            y = int(year) if re.fullmatch(r"\d{4}", year) and FIRST_YEAR <= int(year) <= today.year else today.year
            kind, start, end = "year", date(y, 1, 1), date(y, 12, 31)
    start, end = max(start or first, first), min(end or today, today)
    if start > end:
        start, end = max(end, first), min(start, today)
    return Period(kind, min(start, end), end)


@dataclass
class Column:
    start: date
    end: date
    count: int = 0
    before: int | None = None  # the same column one year earlier


@dataclass
class Entry:
    name: str
    count: int
    total: int = 0

    @property
    def rate(self) -> float:
        return 100 * self.count / self.total if self.total else 0.0


@dataclass
class Format:
    name: str  # MP3, FLAC ...
    count: int = 0
    size: int = 0  # megabytes, of the releases whose size is known
    sized: int = 0

    @property
    def average(self) -> int | None:
        return round(self.size / self.sized) if self.sized else None


@dataclass
class Stats:
    period: Period
    total: int = 0
    nuked: int = 0
    deleted: int = 0
    owned: int = 0
    before: int | None = None  # releases in the same days one year earlier
    nuked_before: int | None = None
    columns: list[Column] = field(default_factory=list)
    weekdays: list[float] = field(default_factory=list)  # the average Monday ... Sunday
    hours: list[int] = field(default_factory=list)  # only pres with an exact time
    best_day: date | None = None
    best_count: int = 0
    group_count: int = 0
    groups: list[Entry] = field(default_factory=list)
    nuked_groups: list[Entry] = field(default_factory=list)
    reasons: list[Entry] = field(default_factory=list)
    genres: list[Entry] = field(default_factory=list)
    with_genre: int = 0
    artists: list[Entry] = field(default_factory=list)
    formats: list[Format] = field(default_factory=list)

    @property
    def per_day(self) -> float:
        return self.total / self.period.days

    @property
    def change(self) -> float | None:
        """Percent more or fewer releases than one year earlier."""
        return 100 * (self.total - self.before) / self.before if self.before else None

    @property
    def size(self) -> int:
        return sum(f.size for f in self.formats)

    @property
    def sized(self) -> int:
        return sum(f.sized for f in self.formats)

    @property
    def scale(self) -> int:
        """The top of the chart's axis: the next round number above the highest column."""
        return round_up(max((max(c.count, c.before or 0) for c in self.columns), default=0))


def round_up(value: float) -> int:
    """A round number at or above the value, for the top of an axis."""
    value = math.ceil(value)
    if value <= 4:
        return 4
    unit = 10 ** (len(str(value)) - 1)
    return next(int(unit * step) for step in (1, 1.2, 1.6, 2, 3, 4, 5, 6, 8, 10) if unit * step >= value
                and float(unit * step).is_integer())


def _columns(p: Period) -> list[Column]:
    out, day = [], p.start
    while day <= p.end:
        if p.step == "day":
            last = day
        elif p.step == "month":
            last = date(day.year, day.month, calendar.monthrange(day.year, day.month)[1])
        else:
            last = date(day.year, 12, 31)
        out.append(Column(day, min(last, p.end)))
        day = last + timedelta(days=1)
    return out


def reason_kind(reason: str) -> str:
    """What a nuke reason is about: "bad.encoding_rule.3.1" and "bad.encoding_..." are one kind."""
    kind = re.split(r"[_\s]", reason.strip().lower(), maxsplit=1)[0].strip(".")
    return _DUPE.sub(lambda m: f"{m.group(1) or ''}dupe", kind)


def collect(db: Database, f: Filters, p: Period, tz_name: str) -> Stats:
    """Everything the page shows, for the releases of the period that the filters let through."""
    tz = ZoneInfo(tz_name)
    stats = Stats(p)

    def source(of: Period) -> tuple[str, list]:
        # Authors and topics would mix with artists and genres: audiobooks only count when asked for.
        chosen = replace(f, section=f.section or "MUSIC", date_from=of.start.isoformat(), date_to=of.end.isoformat())
        _join, clauses, params, _used = where(db, chosen, tz)
        # A long range reads most of the table: in its own order that is twice as fast as by time.
        return f"FROM pre p {'NOT INDEXED' if of.days > 3 * 366 else ''} WHERE {' AND '.join(clauses)}", params

    def per_day(of: Period, hours: list[int] | None = None) -> Counter:
        days: Counter = Counter()
        text, values = source(of)
        for bucket, count, unsure in db.connect().execute(
                f"SELECT p.pretime / {BUCKET}, COUNT(*), SUM(p.source IN {_APPROX}) {text} GROUP BY 1", values):
            moment = datetime.fromtimestamp(bucket * BUCKET, tz)
            days[moment.date()] += count
            if hours is not None:
                hours[moment.hour] += count - unsure
        return days

    sql, params = source(p)
    stats.hours = [0] * 24
    days = per_day(p, stats.hours)
    stats.total = sum(days.values())
    stats.columns = _columns(p)
    before = p.year_before()
    if before and before.start.year >= FIRST_YEAR:
        earlier = per_day(before)
        stats.before = sum(earlier.values())
        text, values = source(before)
        stats.nuked_before = db.scalar(f"SELECT SUM({NUKED}) {text}", tuple(values)) or 0
        if p.kind == "year":
            by_month = Counter()
            for day, count in earlier.items():
                by_month[day.month] += count
            for column in stats.columns:
                if p.step == "month":
                    column.before = by_month[column.start.month]
    if not stats.total:
        return stats

    if days:
        stats.best_day, stats.best_count = max(days.items(), key=lambda item: (item[1], item[0]))
    at = 0
    for day in sorted(days):
        while at < len(stats.columns) - 1 and day > stats.columns[at].end:
            at += 1
        stats.columns[at].count += days[day]
    weekdays = [0] * 7
    for day, count in days.items():
        weekdays[day.weekday()] += count
    how_many = [0] * 7
    for offset in range(p.days):
        how_many[(p.start.weekday() + offset) % 7] += 1
    stats.weekdays = [n / d if d else 0 for n, d in zip(weekdays, how_many)]

    groups: dict[str, list] = {}  # key -> [spellings, releases, nuked]
    formats: dict[str, Format] = {}
    for group, section, count, nuked, deleted, size, sized in db.connect().execute(
            f"SELECT p.grp, p.section, COUNT(*), SUM({NUKED}), SUM(p.nuked != 0 AND p.reason IS 'deleted'), "
            f"SUM(p.size), COUNT(p.size) {sql} GROUP BY 1, 2", params):
        stats.nuked += nuked
        stats.deleted += deleted
        kind = formats.setdefault((section or "?").split("-", 1)[0], Format((section or "?").split("-", 1)[0]))
        kind.count, kind.size, kind.sized = kind.count + count, kind.size + (size or 0), kind.sized + sized
        if group:
            name = _INTERNAL.sub("", group)  # internal releases count for their group
            entry = groups.setdefault(name.casefold(), [Counter(), 0, 0])
            entry[0][name] += count
            entry[1] += count
            entry[2] += nuked
    stats.formats = sorted(formats.values(), key=lambda kind: -kind.count)
    stats.group_count = len(groups)
    named = [(spellings.most_common(1)[0][0], count, nuked) for spellings, count, nuked in groups.values()]
    stats.groups = [Entry(name, count, stats.total)
                    for name, count, _nuked in sorted(named, key=lambda g: (-g[1], g[0].casefold()))[:TOP]]
    stats.nuked_groups = [Entry(name, nuked, count)
                          for name, count, nuked in sorted(named, key=lambda g: (-g[2], g[1]))[:TOP] if nuked]

    counts = [(row[0], row[1]) for row in db.connect().execute(
        f"SELECT p.genre, COUNT(*) {sql} AND p.genre IS NOT NULL GROUP BY 1", params)]
    stats.with_genre = sum(row[1] for row in counts)
    stats.genres = [Entry(genre, count, stats.with_genre)
                    for genre, count in genres.choices(counts, tidy=stats.total >= 20000)[:TOP]]

    reasons: Counter = Counter()
    for reason, count in db.connect().execute(
            f"SELECT p.reason, COUNT(*) {sql} AND {NUKED} AND p.reason IS NOT NULL GROUP BY 1", params):
        if kind := reason_kind(reason):
            reasons[kind] += count
    stats.reasons = [Entry(kind, count, stats.nuked) for kind, count in reasons.most_common(TOP)]

    # The artist is what a release name starts with. One letter is a torn-off name such as "D-Nox".
    artist = "rtrim(substr(p.name, 1, instr(p.name, '-') - 1), '_')"
    for name, count in db.connect().execute(
            f"SELECT {artist} AS artist, COUNT(*) n {sql} GROUP BY artist COLLATE NOCASE "
            "HAVING length(artist) > 1 AND upper(artist) NOT IN ('VA', 'OST') ORDER BY n DESC, artist LIMIT ?",
            (*params, TOP)):
        clean = name.replace("_", " ")
        stats.artists.append(Entry(clean.title() if clean.islower() else clean, count, stats.total))
    stats.owned = db.scalar(f"SELECT COUNT(DISTINCT p.id) {OWNED_JOIN} {sql.split(' WHERE ', 1)[1]}", tuple(params)) or 0
    return stats


class Cache:
    """Counts in the background, two periods at a time, and keeps the results for a while."""

    def __init__(self, keep: int = 600, keep_long: int = 6 * 3600, limit: int = 40):
        self.keep, self.keep_long, self.limit = keep, keep_long, limit
        self._lock = threading.Lock()
        self._found: dict[tuple, tuple[float, Future]] = {}  # key -> (asked at, result)
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="predb-stats")

    def get(self, db: Database, f: Filters, p: Period, tz_name: str, wait: float = 20) -> Stats | None:
        """The statistics, or None while they are still being counted (ask again then)."""
        key = (astuple(f), p, tz_name)
        keep = self.keep_long if p.days > 3 * 366 else self.keep
        with self._lock:
            known = self._found.get(key)
            if known and known[1].done() and (known[1].exception() or time.monotonic() - known[0] > keep):
                known = None
            if known is None:
                for old in list(self._found)[:max(0, len(self._found) + 1 - self.limit)]:
                    if self._found[old][1].done():
                        del self._found[old]
                known = (time.monotonic(), self._pool.submit(collect, db, f, p, tz_name))
                self._found[key] = known
        try:
            return known[1].result(timeout=wait)
        except NotReady:
            if known[1].done():
                raise
            return None
