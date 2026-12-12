"""Official release date (street date) of a music release, read from its NFO.

This is not the pre date: the pre date is when the release appeared in the
scene, the release date is when the album came out. NFOs write it in many ways::

    Street Date: 2019-08-19        Rel.date..: 05.22.2020       RELDATE... : Dec-04-2020
    Retail Date: 2004-00-00        Released Date: 31-Aug-2008   Street Date: 22 September 2013

Rip, RLS and pre dates are scene dates and are ignored. Day and month in
``05.12.2020`` can mean either order; the reading closer to the pre time wins,
because albums come out shortly before (or on) their scene release.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
MONTH_NAME = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"

# Strongest first: a street/retail date is always the official date.
KEYS = [
    ("street", re.compile(r"(?i)\b(?:str(?:eet)?\.?[\s._-]*date|retail[\s._-]*date|store[\s._-]*date)\b")),
    ("release", re.compile(r"(?i)(?<!scene )(?<!scene)\b(?:rel(?:ease)?d?\.?[\s._-]*date|date[\s._-]*released|"
                           r"released[\s._-]*on|release(?![\s._-]*(?:notes?|type|info|group|name|size|by)\b))\b")),
]
SCENE_KEY = re.compile(r"(?i)\b(?:rip|rls|pre|scene[\s._-]*release)\.?[\s._-]*date\b")

YMD = re.compile(r"\b(19[5-9]\d|20\d\d)[-./ ](\d{1,2})[-./ ](\d{1,2})\b")
XYY = re.compile(r"\b(\d{1,2})[-./ ](\d{1,2})[-./ ](19[5-9]\d|20\d\d)\b")
MDY_NAME = re.compile(rf"(?i)\b{MONTH_NAME}[-./ ]+(\d{{1,2}})(?:st|nd|rd|th)?[-., ]+(19[5-9]\d|20\d\d)\b")
DMY_NAME = re.compile(rf"(?i)\b(\d{{1,2}})(?:st|nd|rd|th)?[-./ ]+{MONTH_NAME}[-.,/ ]+(19[5-9]\d|20\d\d)\b")
MY_NAME = re.compile(rf"(?i)\b{MONTH_NAME}[-./ ]+(19[5-9]\d|20\d\d)\b")
MY_NUM = re.compile(r"\b(\d{1,2})[-./](19[5-9]\d|20\d\d)\b")
Y_ONLY = re.compile(r"\b(19[5-9]\d|20\d\d)\b")


@dataclass(frozen=True, slots=True)
class ReleaseDate:
    year: int
    month: int | None = None
    day: int | None = None

    def __str__(self) -> str:
        if self.month is None:
            return f"{self.year:04d}"
        if self.day is None:
            return f"{self.year:04d}-{self.month:02d}"
        return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"

    @classmethod
    def parse_stored(cls, value: str | None) -> "ReleaseDate | None":
        if not value:
            return None
        parts = [int(p) for p in value.split("-")]
        return cls(parts[0], *(parts[1:3]))


def _valid(year: int, month: int, day: int) -> ReleaseDate | None:
    """A date; ``00`` for month or day means "unknown" (``2009-00-00``)."""
    if not 1950 <= year <= datetime.now(timezone.utc).year + 1:
        return None
    if month == 0:
        return ReleaseDate(year)
    if not 1 <= month <= 12:
        return None
    if day == 0:
        return ReleaseDate(year, month)
    try:
        date(year, month, day)
    except ValueError:
        return None
    return ReleaseDate(year, month, day)


def _closest(candidates: list[ReleaseDate], near: int | None) -> ReleaseDate | None:
    candidates = list(dict.fromkeys(c for c in candidates if c))
    if len(candidates) <= 1:
        return candidates[0] if candidates else None
    if near is None:
        return None  # 05.06.2020 without a pre time: no way to tell
    target = datetime.fromtimestamp(near, timezone.utc).date()

    def distance(c: ReleaseDate) -> tuple[int, int]:
        days = (target - date(c.year, c.month or 1, c.day or 1)).days
        return (0 if days >= -7 else 1, abs(days))  # on or before the pre time first

    return min(candidates, key=distance)


def parse_value(text: str, near: int | None = None) -> ReleaseDate | None:
    """The first date in ``text`` (the part of a line after its key)."""
    if m := YMD.search(text):
        return _valid(int(m[1]), int(m[2]), int(m[3]))
    if m := MDY_NAME.search(text):
        return _valid(int(m[3]), MONTHS[m[1][:3].lower()], int(m[2]))
    if m := DMY_NAME.search(text):
        return _valid(int(m[3]), MONTHS[m[2][:3].lower()], int(m[1]))
    if m := XYY.search(text):
        a, b, year = int(m[1]), int(m[2]), int(m[3])
        if a == 0 and b == 0:
            return _valid(year, 0, 0)
        return _closest([_valid(year, b, a), _valid(year, a, b)], near)  # day-month or month-day
    if m := MY_NAME.search(text):
        return _valid(int(m[2]), MONTHS[m[1][:3].lower()], 0)
    if m := MY_NUM.search(text):
        return _valid(int(m[2]), int(m[1]), 0)
    if m := Y_ONLY.search(text):
        return _valid(int(m[1]), 0, 0)
    return None


def from_nfo(text: str, near: int | None = None) -> ReleaseDate | None:
    """The official release date in an NFO, or None."""
    best: tuple[int, ReleaseDate] | None = None
    for line in text.splitlines():
        if SCENE_KEY.search(line) and not KEYS[0][1].search(line):
            # "Rip date" lines are scene dates. A line can hold two fields, so only
            # skip it when no street date sits on it as well.
            line = SCENE_KEY.split(line)[0]
        for rank, (_name, pattern) in enumerate(KEYS):
            m = pattern.search(line)
            if not m:
                continue
            found = parse_value(line[m.end():m.end() + 40], near)
            if found and (best is None or rank < best[0] or (rank == best[0] and _more_precise(found, best[1]))):
                best = (rank, found)
            break
    return best[1] if best else None


def _more_precise(a: ReleaseDate, b: ReleaseDate) -> bool:
    return (a.month is not None) + (a.day is not None) > (b.month is not None) + (b.day is not None)


def from_tag(value: str) -> ReleaseDate | None:
    """An ID3/Vorbis date tag: "2016", "2016-05" or "2016-05-20"."""
    m = re.match(r"^\s*(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?", value or "")
    if not m:
        return None
    return _valid(int(m[1]), int(m[2] or 0), int(m[3] or 0))
