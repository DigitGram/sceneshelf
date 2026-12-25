"""predataba.se client (API schema: https://predataba.se/api/documentation).

The API key goes into the ``x-api-key`` header and nowhere else. Without a key
the search ignores every filter and only returns the newest releases, so
SceneShelf syncs only with a key.

What the live API does (checked December 2026):

* ``page`` stops at 199; deeper results need the ``page_id`` cursor that each
  response carries as ``next_page_id``.
* Pages run newest first, but the items inside a page run oldest first.
* ``section:mp3`` also returns ``MP3-WEB``; ``genre:`` matches loosely
  (``genre:black`` finds as much as ``genre:black metal``), so it only narrows
  the candidates. The real genre comes from the NFO.
* ``size`` is in megabytes; ``status`` is 0 ok, 1 nuked, 2 deleted.
* ``/api/nfo/{id}/{hash}`` returns the raw NFO bytes.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Iterator

import httpx

from ..i18n import _
from ..scene import nfo as nfo_text
from ..scene.names import music_section
from ..predb import timefix
from . import http

BASE = "https://predataba.se/api"
MAX_PAGES_WITHOUT_KEY = 5


@dataclass(slots=True)
class PreEntry:
    name: str
    section: str
    group: str
    pretime: int
    size: int | None  # megabytes
    files: int | None
    nuked: bool
    reason: str | None
    has_nfo: bool
    ext_id: str  # "id:hash" for detail/NFO lookups


def _without_brackets(name: str) -> str:
    return re.sub(r"[()\[\]{}]", "", name).lower()


def _section_filters(sections: list[str]) -> list[str]:
    """Several sections find the pres of each. Audiobooks are filed under two names."""
    return [f"section:{name}" for s in sections
            for name in (("audiobook", "abook") if s.upper() == "AUDIOBOOK" else (s.lower(),))]


class PreDatabaseError(Exception):
    pass


class PreDatabase:
    def __init__(self, api_key: str = ""):
        headers = {"x-type": "scene"}
        if api_key:
            headers["x-api-key"] = api_key
        self._http = http.client(headers=headers)
        self.has_key = bool(api_key)

    @staticmethod
    def _entry(item: dict) -> PreEntry:
        status = int(item.get("status") or 0)
        return PreEntry(
            name=item["rlsname"],
            section=music_section(item.get("section") or "", item["rlsname"]),
            group=item.get("grp") or "",
            pretime=timefix.fix(int(item.get("ctime") or 0), item.get("section") or ""),
            size=item.get("size"),
            files=item.get("files"),
            nuked=status != 0,
            reason="deleted" if status == 2 else None,
            has_nfo=bool(item.get("has_nfo")),
            ext_id=f"{item['id']}:{item['hash']}",
        )

    def search(self, filters: list[str], page_id: str | None = None) -> tuple[list[PreEntry], str | None, int]:
        """One page of results: (entries, cursor for the next page, total found)."""
        params = {"query": json.dumps(filters)}
        if page_id:
            params["page_id"] = page_id
        response = self._http.get(f"{BASE}/search", params=params)
        if response.status_code in (401, 403):
            raise PreDatabaseError(_("predataba.se rejected the API key"))
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise PreDatabaseError(_("unexpected answer: %(data)s", data=str(data)[:120]))
        entries = [self._entry(i) for i in data.get("results") or []]
        return entries, data.get("next_page_id") or None, int(data.get("found") or 0)

    def walk(self, filters: list[str], since: int = 0, max_pages: int | None = None,
             on_page=None) -> Iterator[PreEntry]:
        """All results back to ``since`` (unix time), newest pages first."""
        limit = max_pages if self.has_key else MAX_PAGES_WITHOUT_KEY
        cursor: str | None = None
        page = 0
        while limit is None or page < limit:
            entries, cursor, found = self.search(filters, cursor)
            if on_page:
                on_page(page, found)
            if not entries:
                return
            # Items inside a page are oldest first, so look at the whole page before stopping.
            yield from (e for e in entries if not since or e.pretime >= since)
            if not cursor or min(e.pretime for e in entries) < since:
                return
            page += 1

    def latest(self, section: str, since: int, on_page=None) -> Iterator[PreEntry]:
        return self.walk(_section_filters([section]), since, on_page=on_page)

    def by_genre(self, genre: str, sections: list[str], since: int = 0, on_page=None) -> Iterator[PreEntry]:
        filters = [f"genre:{genre.lower()}"] + _section_filters(sections)
        return self.walk(filters, since, on_page=on_page)

    def lookup(self, name: str) -> PreEntry | None:
        """The pre of a release name. Other pre lists sometimes drop the brackets of a scene name
        (NGP.re lists ``Artist-Title_Live`` for ``Artist-Title_(Live)``), so a single match that
        differs only in brackets counts as well."""
        entries, _a, _b = self.search([name])
        low = name.lower()
        exact = next((e for e in entries if e.name.lower() == low), None)
        if exact:
            return exact
        bare = _without_brackets(name)
        loose = [e for e in entries if _without_brackets(e.name) == bare]
        return loose[0] if len(loose) == 1 else None

    def nfo(self, ext_id: str) -> str | None:
        data = self.nfo_bytes(ext_id)
        return nfo_text.decode(data) if data else None

    def nfo_bytes(self, ext_id: str) -> bytes | None:
        """The NFO file as it was released (exact bytes, so its CRC can be checked), or None when there is none.
        Raises PreDatabaseError when the site gives no proper answer."""
        rel_id, _unused, rel_hash = ext_id.partition(":")
        try:
            response = self._http.get(f"{BASE}/nfo/{rel_id}/{rel_hash}")
        except httpx.HTTPError as exc:
            raise PreDatabaseError(str(exc)) from exc
        if response.status_code in (401, 403, 429) or response.status_code >= 500:
            raise PreDatabaseError(f"HTTP {response.status_code}")
        return response.content if response.status_code == 200 and response.content else None

    def validate_key(self) -> tuple[bool, str]:
        """predataba.se answers filters only for a valid key, so test with one."""
        if not self.has_key:
            return False, _("no API key set")
        try:
            entries, _unused, found = self.search(["section:flac"])
        except (httpx.HTTPError, PreDatabaseError) as exc:
            return False, str(exc)
        # An ignored filter returns every section. A few oddly filed FLAC pres are no sign of that.
        if sum("FLAC" in e.section for e in entries) > len(entries) / 2:
            return True, _("key works (%(found)s FLAC releases)", found=found)
        return False, _("predataba.se ignored the filter; the key is not accepted")
