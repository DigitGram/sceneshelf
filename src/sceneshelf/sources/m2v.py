"""m2v.ru: a free pre list with day pages per section and the NFO on every release page.

It needs no account, which makes it the way to keep a PreDB current without a
predataba.se key, and a way to find releases a dump lacks. What to keep in mind
(checked December 2026):

* a day page shows the date only, never the time, and its day does not end at
  midnight UTC (in 2015 about seven hours later, in 2024 about half an hour), so
  its pres only get an approximate time;
* the names are the scene names, with the brackets that some other lists drop;
* the NFO on a release page is the release's own, so its genre counts like one
  read from any other NFO.

robots.txt allows all of it except the search. Requests are paced to one every
three seconds.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Callable, Iterator

import httpx

from ..scene.names import music_section
from . import http

BASE = "https://m2v.ru"
SECTION = "mp3-flac"
MAX_PAGES = 60  # a busy music day has about 15 pages of 50; this only stops a runaway loop

_ROW = re.compile(
    r'<td class="rname"><a href="/r/(\d+)" title="([^"]+)">.*?</td>\s*'
    r'<td class="rgrp">(?:<a[^>]*>([^<]*)</a>)?\s*</td>\s*'
    r'<td class="rsize">([^<]*)</td>\s*<td class="rfiles">([^<]*)</td>\s*<td class="rdate">(\d{4}-\d\d-\d\d)</td>',
    re.S)
_NFO = re.compile(r'<pre class="nfo">(.*?)</pre>', re.S)
_UNITS = {"B": 1 / 1024 ** 2, "KB": 1 / 1024, "MB": 1, "GB": 1024, "TB": 1024 ** 2}
_FLAC = re.compile(r"(?:^|[-_.])FLAC(?:[-_.]|$)", re.I)


@dataclass(frozen=True)
class Entry:
    site_id: int
    name: str
    group: str
    size_mb: int | None
    files: int | None
    day: date

    @property
    def section(self) -> str:
        return music_section("FLAC" if _FLAC.search(self.name) else "MP3", self.name)

    @property
    def timestamp(self) -> int:
        """Noon UTC of the listed day: m2v's days are shifted, the middle of the day is the safest guess."""
        return int(datetime(self.day.year, self.day.month, self.day.day, 12, tzinfo=timezone.utc).timestamp())


def _size(text: str) -> int | None:
    match = re.fullmatch(r"\s*([\d.,]+)\s*([KMGT]?B)\s*", text, re.I)
    if not match:
        return None
    number = float(match.group(1).replace(".", "").replace(",", "."))
    return max(1, round(number * _UNITS[match.group(2).upper()])) if number > 0 else None


def parse_day(page: str) -> list[Entry]:
    entries = []
    for site_id, name, group, size, files, day in _ROW.findall(page):
        try:
            when = date.fromisoformat(day)
        except ValueError:
            continue
        name = html.unescape(name).strip()
        if name:
            entries.append(Entry(int(site_id), name, html.unescape(group or "").strip(), _size(size),
                                 int(files) if files.strip().isdigit() and int(files) else None, when))
    return entries


def parse_nfo(page: str) -> str | None:
    match = _NFO.search(page)
    return html.unescape(match.group(1)) if match else None


class M2v:
    def __init__(self, client: httpx.Client | None = None) -> None:
        self._http = client or http.client()  # follows redirects: /r/ID leads to /r/ID/name

    def _get(self, path: str, **params) -> str:
        response = self._http.get(f"{BASE}{path}", params=params or None)
        response.raise_for_status()
        return response.text

    def day(self, when: date, on_page: Callable[[int], None] | None = None) -> Iterator[Entry]:
        """Every music release m2v.ru lists for a day, page by page."""
        for page in range(1, MAX_PAGES + 1):
            params = {"date": when.isoformat()}
            if page > 1:
                params["page"] = str(page)
            text = self._get(f"/s/{SECTION}", **params)
            entries = parse_day(text)
            if on_page:
                on_page(page)
            yield from entries
            if not entries or f"page={page + 1}" not in text:
                return

    def nfo(self, site_id: int) -> str | None:
        try:
            return parse_nfo(self._get(f"/r/{site_id}"))
        except httpx.HTTPError:
            return None
