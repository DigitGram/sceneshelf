"""nfodb.ru: a free MP3 NFO archive with a genre for every release (2001 to July 2022).

It needs no account, which makes it the genre source for people without a
predataba.se key. The site no longer grows, so each genre is read once and
then kept. Two limits to keep in mind:

* the date is the day the NFO was added, close to but not the exact pre time;
* some names lack the group at the end.

Requests are paced to one every two seconds, as the site's robots.txt asks.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

import httpx

from . import http

BASE = "https://nfodb.ru"
# The archive stopped growing in July 2022: newer releases are not worth a search there.
LAST_ADDED = int(datetime(2022, 8, 1, tzinfo=timezone.utc).timestamp())
PER_PAGE = 60

_ROW = re.compile(
    r"<b>(\d\d)\.(\d\d)\.(\d{4})</b></td>\s*<td[^>]*><a href='nfo-(\d+)-[^']*'[^>]*>(.*?)</a></td>\s*"
    r"<td[^>]*><a href='index\.php\?genreid=(\d+)'>([^<]*)</a>", re.S)
_OPTION = re.compile(r'<option value="(\d+)">([^<]+)</option>')
_TAG = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class Entry:
    site_id: int
    name: str
    day: date
    genre: str

    @property
    def timestamp(self) -> int:
        return int(datetime(self.day.year, self.day.month, self.day.day, tzinfo=timezone.utc).timestamp())


def parse_rows(page: str) -> list[Entry]:
    entries = []
    for dd, mm, yyyy, site_id, name, _gid, genre in _ROW.findall(page):
        name = html.unescape(_TAG.sub("", name)).strip()  # search hits come with <font> highlighting
        try:
            day = date(int(yyyy), int(mm), int(dd))
        except ValueError:
            continue
        if name:
            entries.append(Entry(int(site_id), name, day, html.unescape(genre).strip()))
    return entries


def best_match(entries: list[Entry], name: str) -> Entry | None:
    """nfodb.ru's entry for a scene name: the same name (its case often differs), else the name without the group."""
    wanted = name.lower()
    exact = next((e for e in entries if e.name.lower() == wanted), None)
    if exact or "-" not in wanted:
        return exact
    base = wanted.rsplit("-", 1)[0]
    return next((e for e in entries if e.name.lower() == base), None)


class NfodbRu:
    def __init__(self) -> None:
        self._http = http.client()

    def _get(self, path: str, **params) -> str:
        response = self._http.get(f"{BASE}/{path}", params=params or None)
        response.raise_for_status()
        return response.text

    def genres(self) -> dict[str, int]:
        """Genre name to the site's genre id (about 160 ID3-style genres)."""
        page = self._get("index.php", act="search")
        start = page.find('name="genreid"')
        block = page[start:page.find("</select>", start)] if start >= 0 else ""
        return {html.unescape(name).strip(): int(gid) for gid, name in _OPTION.findall(block) if gid != "0"}

    def genre_page(self, genre_id: int, page: int) -> list[Entry]:
        """One page of a genre, newest first; an empty list after the last page."""
        if page <= 1:
            return parse_rows(self._get("", genreid=genre_id))
        return parse_rows(self._get(f"genreid-{genre_id}-page-{page}-offset-{(page - 1) * PER_PAGE}.html"))

    def search(self, text: str) -> list[Entry]:
        try:
            return parse_rows(self._get("", frelease=text, fyear="", do_search="Search"))
        except httpx.HTTPError:
            return []

    def find(self, name: str) -> Entry | None:
        """The entry of a scene release, also when nfodb.ru lists it without the group.

        The search runs on the name without its group, which finds both spellings;
        a name that matches exactly wins over one that only lacks the group.
        """
        base = name.rsplit("-", 1)[0] if "-" in name else name
        return best_match(self.search(base), name)

    def nfo(self, site_id: int) -> bytes | None:
        """The raw NFO. nfodb.ru sets no daily limit, unlike srrdb."""
        try:
            response = self._http.get(f"{BASE}/get_nfo-{site_id}.php")
        except httpx.HTTPError:
            return None
        return response.content if response.status_code == 200 and response.content else None
