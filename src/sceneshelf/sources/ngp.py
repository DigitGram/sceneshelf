"""NGP.re: exact pre times of new releases and single lookups, with a free API key.

Its rules ask not to crawl the whole database, so SceneShelf only follows new pres and
looks up single releases. 60 requests a minute and 10,000 a day per key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterator
from urllib.parse import quote

import httpx

from ..i18n import _
from ..scene import genres
from ..scene.names import music_section
from . import http

API = "https://ngp.re/api/v1"
SITE = "https://ngp.re"
MAX_PAGES = 100  # 10,000 pres per section and run: following, not crawling
# NGP.re's names for the video sections; music is one group, AUDIO.
VIDEO = {"MVID": "MViD", "MDVDR": "MDVDR", "MBLURAY": "MBLURAY"}


class NgpError(Exception):
    pass


@dataclass(slots=True)
class Entry:
    id: int
    name: str
    section: str
    group: str
    pretime: int
    size: float | None  # megabytes
    files: int | None
    genre: str | None
    has_nfo: bool
    nuke: str | None  # the reason, or None

    @property
    def ext_id(self) -> str:
        return f"ngp:{self.id}"


def clean_genre(value: str | None) -> str | None:
    """NGP.re writes ID3 genres with a slash for the space: "Black/Metal", "Rock/Roll"."""
    if not value or "/" not in value:
        return value or None
    for candidate in (value.replace("/", " "), value.replace("/", " & ")):
        if name := genres.id3_name(candidate):
            return name
    return value


def parse(item: dict) -> Entry:
    nuke = item.get("nuke")
    return Entry(
        id=int(item["id"]),
        name=item["name"],
        section=music_section(item.get("section") or "", item["name"]),
        group=item.get("group") or "",
        pretime=int(item.get("time") or 0),
        size=item.get("size_mb"),
        files=item.get("files"),
        genre=clean_genre(item.get("genre")),
        has_nfo=bool(item.get("nfo")),
        nuke=(nuke.get("reason") or "nuked") if isinstance(nuke, dict) else None,
    )


def queries(sections: list[str]) -> list[str]:
    """The section parameters that cover the sections SceneShelf keeps."""
    wanted = {s.upper().split("-", 1)[0] for s in sections}
    out = ["AUDIO"] if wanted & {"MP3", "FLAC", "CHARTS", "AUDIOBOOK"} else []
    video = [VIDEO[s] for s in sorted(wanted & set(VIDEO))]
    return out + ([",".join(video)] if video else [])


class Ngp:
    def __init__(self, api_key: str = "", client: httpx.Client | None = None):
        self.has_key = bool(api_key)
        self._http = client or http.client(headers={"Authorization": f"Bearer {api_key}"})

    def _get(self, path: str, **params) -> dict | None:
        response = self._http.get(API + path, params=params)
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            try:
                error = response.json().get("error") or {}
            except ValueError:
                error = {}
            raise NgpError(f"{response.status_code} {error.get('code', '')}: {error.get('message', '')}".strip())
        return response.json()

    def check(self) -> str:
        """Raises NgpError for a missing or wrong key; otherwise what is left of today's requests."""
        if not self.has_key:
            raise NgpError(_("no key is set"))
        limits = ((self._get("") or {}).get("data") or {}).get("limits") or {}
        left, per_day = limits.get("remaining_today"), limits.get("per_day")
        if isinstance(left, int) and isinstance(per_day, int):
            return _("the key works, %(left)s of %(per_day)s requests left today.", left=left, per_day=per_day)
        return _("the key works.")

    def release(self, name: str) -> Entry | None:
        data = self._get(f"/releases/{quote(name, safe='')}")
        item = (data or {}).get("data")
        if isinstance(item, list):
            item = item[0] if item else None
        return parse(item) if item and item.get("name", "").lower() == name.lower() else None

    def latest(self, section: str, since: int, on_page: Callable[[int], None] | None = None) -> Iterator[Entry]:
        """Pres of a section, newest first, down to ``since``."""
        cursor = None
        for page in range(MAX_PAGES):
            if on_page:
                on_page(page)
            params = {"section": section, "sort": "time", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = self._get("/releases", **params) or {}
            entries = [parse(item) for item in data.get("data") or []]
            yield from (e for e in entries if e.pretime >= since)
            cursor = (data.get("meta") or {}).get("next_cursor")
            if not cursor or not entries or min(e.pretime for e in entries) < since:
                return
