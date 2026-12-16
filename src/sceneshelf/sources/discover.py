"""Data for the Discover page: what comes out soon, what the scene just released, what is popular.

* Coming soon: MusicBrainz release groups with a first release date in the next months (about
  15 requests once a day). MusicBrainz rarely tags upcoming albums, so the genre also comes from the
  local PreDB: what the scene's NFOs call the artist's earlier releases.
* New in the scene: the latest pres from the local PreDB that are not in the library (no request).
* Popular now: Deezer's album chart for the genre (one request, kept for 12 hours).

Covers come from the Cover Art Archive, Deezer or Apple's iTunes search. SceneShelf fetches them itself and keeps small
previews in the database, so the browser never contacts these sites and nothing grows on disk.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Callable

import httpx

from ..i18n import _
from ..db import Database
from ..scene import genres, names
from . import http
from .artistinfo import fold

MB = "https://musicbrainz.org/ws/2"
DEEZER = "https://api.deezer.com"
ITUNES = "https://itunes.apple.com/search"  # no key; Apple allows about 20 requests a minute
UPCOMING_DAYS = 120
UPCOMING_MAX = 3000  # at most about 35 requests: under a minute at MusicBrainz's pace
MB_SEARCH_MAX = 500  # MusicBrainz returns no more hits than this for one search
CHART_TTL = 12 * 3600
COVER_TTL = 30 * 86400
COVER_MISS_TTL = 7 * 86400
MAX_COVER = 2 * 1024 * 1024

# Deezer's genre ids. Ours map by family, a few by the genre itself.
DEEZER_BY_FAMILY = {"Metal": (464, "Heavy Metal"), "Rock": (152, "Rock"), "Punk": (152, "Rock"),
                    "Electronic": (106, "Electro"), "Hip-Hop": (116, "Rap/Hip Hop"), "Pop": (132, "Pop"),
                    "Jazz & Blues": (129, "Jazz"), "Soul & Funk": (169, "Soul & Funk"),
                    "Folk & Country": (466, "Folk"), "Classical": (98, "Classical"), "Reggae": (144, "Reggae"),
                    "Soundtrack": (173, "Film & Games")}
DEEZER_BY_GENRE = {"Dance": (113, "Dance"), "House": (113, "Dance"), "Hardstyle": (113, "Dance"),
                   "Blues": (153, "Blues"), "Country": (84, "Country"), "Alternative": (85, "Alternative"),
                   "R&B": (165, "R&B")}


@dataclass(slots=True)
class Item:
    artist: str
    title: str
    date: str = ""  # YYYY-MM-DD, or YYYY-MM / YYYY when MusicBrainz knows no more
    genre: str = ""  # main genre (ID3 list)
    kind: str = ""  # Album, EP, WEB, CD …
    link: str = ""
    mbid: str = ""
    cover: str = ""  # direct cover URL when the source has one
    name: str = ""  # scene release name (PreDB items)
    yours: bool = False  # the artist is in the library

    @property
    def key(self) -> str:
        return cover_key(self.artist, self.title)


def cover_key(artist: str, title: str) -> str:
    return hashlib.sha1(f"{fold(artist)}|{fold(title)}".encode()).hexdigest()[:20]


def deezer_genre(genre: str | None) -> tuple[int, str] | None:
    if not genre:
        return None
    return DEEZER_BY_GENRE.get(genre) or DEEZER_BY_FAMILY.get(genres.family(genre))


class Discover:
    def __init__(self, db: Database, thumbnail: Callable[[bytes], bytes | None], client: httpx.Client | None = None):
        self.db = db
        self.thumbnail = thumbnail
        self.skipped = 0  # time windows a busy MusicBrainz did not answer in the last refresh
        self._http = client or http.client(timeout=20.0)

    # -- cache ----------------------------------------------------------------
    def _cached(self, key: str, ttl: int) -> tuple[bool, list | None]:
        row = self.db.one("SELECT payload, fetched_at FROM discover_cache WHERE key=?", (key,))
        if row is None:
            return False, None
        return time.time() - row["fetched_at"] < ttl, json.loads(row["payload"])

    def _store(self, key: str, payload: list) -> None:
        self.db.execute("INSERT INTO discover_cache(key, payload, fetched_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE "
                        "SET payload=excluded.payload, fetched_at=excluded.fetched_at",
                        (key, json.dumps(payload), int(time.time())))

    # -- coming soon ------------------------------------------------------------
    def upcoming(self) -> list[Item]:
        _unused, payload = self._cached("upcoming", 10**9)
        return [Item(**p) for p in payload or []]

    def upcoming_age(self) -> int | None:
        fetched = self.db.scalar("SELECT fetched_at FROM discover_cache WHERE key='upcoming'")
        return int(time.time() - fetched) if fetched else None

    def refresh_upcoming(self, progress: Callable[[int, int], None] | None = None) -> int:
        """Every album and EP with a release date in the next months.

        MusicBrainz returns at most 500 hits per search, so the months are split into windows small
        enough for that. A busy MusicBrainz skips a window; the next day's run fills the gap.
        """
        today = date.today()
        windows = [(today + timedelta(days=1), today + timedelta(days=UPCOMING_DAYS), 0)]
        found: dict[str, Item] = {}
        fetched_before = self.upcoming()
        done = failed = 0
        while windows and len(found) < UPCOMING_MAX:
            first, last, tries = windows.pop(0)
            query = (f"firstreleasedate:[{first.isoformat()} TO {last.isoformat()}] "
                     "AND primarytype:(album OR ep) AND status:official")
            try:
                data = self._mb("release-group", {"query": query, "fmt": "json", "limit": 100})
                total = int(data.get("count") or 0)
                if total > MB_SEARCH_MAX and last > first:
                    middle = first + (last - first) // 2
                    windows[:0] = [(first, middle, 0), (middle + timedelta(days=1), last, 0)]
                    continue
                pages = [data]
                for offset in range(100, min(total, MB_SEARCH_MAX), 100):
                    pages.append(self._mb("release-group", {"query": query, "fmt": "json", "limit": 100,
                                                            "offset": offset}))
            except httpx.HTTPError:
                if tries < 2:  # once more at the end, when MusicBrainz may be less busy
                    windows.append((first, last, tries + 1))
                else:
                    failed += 1
                continue
            new = [item for page in pages for group in page.get("release-groups", [])
                   if (item := self._add(found, group))]
            self._genres_from_predb(new)
            done += 1
            if new:  # save as we go: the page fills up while a busy MusicBrainz takes its time
                self._save(found, merge=fetched_before)
            if progress:
                progress(len(found), len(found) + 100 * len(windows))
        if failed and not done:
            raise RuntimeError(_("MusicBrainz did not answer; trying again tomorrow"))
        self._save(found, merge=fetched_before if failed else None)
        self.skipped = failed
        return len(found)

    def _save(self, found: dict[str, Item], merge: list[Item] | None = None) -> None:
        items = dict(found)
        for old in merge or []:  # yesterday's list still covers the windows not looked up yet
            items.setdefault(old.mbid, old)
        today = date.today().isoformat()
        rows = sorted((i for i in items.values() if i.date > today), key=lambda i: (i.date, i.artist.lower()))
        self._store("upcoming", [asdict(i) for i in rows])

    @staticmethod
    def _add(found: dict[str, Item], group: dict) -> Item | None:
        credit = group.get("artist-credit") or []
        artist = "".join(c.get("name", "") + c.get("joinphrase", "") for c in credit).strip()
        if not artist or artist.lower() == "various artists" or group["id"] in found:
            return None
        tags = ", ".join(t["name"] for t in sorted(group.get("tags", []), key=lambda t: -int(t.get("count", 0))))
        main = genres.main(tags) if tags else None
        found[group["id"]] = Item(
            artist=artist, title=group.get("title", ""), date=group.get("first-release-date", ""),
            genre=main if main and main != "Other" else "", kind=group.get("primary-type", ""),
            mbid=group["id"], link=f"https://musicbrainz.org/release-group/{group['id']}")
        return found[group["id"]]

    def _genres_from_predb(self, items: list[Item]) -> None:
        """What the scene's NFOs call an artist's earlier releases: far more often known than MusicBrainz tags."""
        for item in items:
            if item.genre:
                continue
            prefix = item.artist.replace(" ", "_")
            # a range on the NOCASE name index: every "Artist_Name-..." pre, found in a millisecond
            rows = self.db.query("SELECT genre FROM pre WHERE name >= ? AND name < ? AND genre IS NOT NULL LIMIT 20",
                                 (prefix + "-", prefix + "."))
            counts = Counter(g for g in (genres.main(r["genre"]) for r in rows) if g and g != "Other")
            if counts:
                item.genre = counts.most_common(1)[0][0]

    def _mb(self, path: str, params: dict) -> dict:
        for wait in (2.0, 4.0, 8.0, 0):  # 503: MusicBrainz is busy, try again a little later
            response = self._http.get(f"{MB}/{path}", params=params, headers={"Accept": "application/json"})
            if response.status_code != 503:
                response.raise_for_status()
                return response.json()
            time.sleep(wait)
        response.raise_for_status()
        return {}

    # -- popular now --------------------------------------------------------------
    def chart(self, genre_id: int) -> list[Item]:
        key = f"chart:{genre_id}"
        fresh, payload = self._cached(key, CHART_TTL)
        if not fresh:
            try:
                data = self._http.get(f"{DEEZER}/chart/{genre_id}/albums", params={"limit": 30}).json()
                payload = [asdict(Item(artist=a["artist"]["name"], title=a["title"], link=a.get("link", ""),
                                       cover=a.get("cover_medium", ""))) for a in data.get("data", [])]
                self._store(key, payload)
            except (httpx.HTTPError, ValueError, KeyError):
                pass  # keep what we had
        return [Item(**p) for p in payload or []]

    # -- covers -------------------------------------------------------------------
    def cover(self, artist: str, title: str, mbid: str = "", url: str = "",
              later: Callable[[str, str], None] | None = None) -> bytes | None:
        """A small JPEG of the album cover, cached in the database (misses too, for a week).

        For an album that neither the Cover Art Archive nor Deezer has, ``later`` queues a look at Apple's
        iTunes search. That runs in the background, since Apple allows only about 20 requests a minute.
        """
        key = cover_key(artist, title)
        row = self.db.one("SELECT data, fetched_at FROM discover_cover WHERE key=?", (key,))
        if row is not None:
            ttl = COVER_TTL if row["data"] else COVER_MISS_TTL
            if time.time() - row["fetched_at"] < ttl:
                return row["data"]
        data = None
        for candidate in self._cover_urls(artist, title, mbid, url):
            data = self._download(candidate)
            if data:
                break
        if data is None and later:
            later(artist, title)  # its answer is stored by itunes_cover()
            return None
        self._store_cover(key, data)
        return data

    def _store_cover(self, key: str, data: bytes | None) -> None:
        self.db.execute("INSERT INTO discover_cover(key, data, fetched_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE "
                        "SET data=excluded.data, fetched_at=excluded.fetched_at", (key, data, int(time.time())))

    def itunes_cover(self, artist: str, title: str) -> bool:
        """Look the album up in Apple's iTunes search and keep its cover. Small labels publish there too."""
        try:
            response = self._http.get(ITUNES, params={"term": f"{artist} {title}", "entity": "album", "limit": 10})
            results = response.json().get("results", []) if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            results = None
        if results is None:
            return False  # try again another day; nothing is stored
        wanted_artist, wanted_title = fold(artist), fold(title)
        data = None
        for hit in results:
            name = fold(re.sub(r" - (Single|EP)$|\s*\((Remaster(ed)?|Deluxe[^)]*)\)$", "", hit.get("collectionName", "")))
            if fold(hit.get("artistName", "")) == wanted_artist and name and \
                    (name.startswith(wanted_title[:12]) or wanted_title.startswith(name[:12])):
                artwork = (hit.get("artworkUrl100") or "").replace("100x100bb", "300x300bb")
                data = self._download(artwork) if artwork.startswith("https://") else None
                break
        self._store_cover(cover_key(artist, title), data)
        return data is not None

    def _cover_urls(self, artist: str, title: str, mbid: str, url: str):
        if url:
            yield url
        if mbid:
            yield f"https://coverartarchive.org/release-group/{mbid}/front-250"
        try:
            hits = self._http.get(f"{DEEZER}/search/album",
                                  params={"q": f'artist:"{artist}" album:"{title}"', "limit": 5}).json().get("data", [])
        except (httpx.HTTPError, ValueError):
            return
        wanted_artist, wanted_title = fold(artist), fold(title)
        for hit in hits:
            if fold(hit.get("artist", {}).get("name", "")) == wanted_artist and \
                    fold(hit.get("title", "")).startswith(wanted_title[:12]) and hit.get("cover_medium"):
                yield hit["cover_medium"]
                return

    def _download(self, url: str) -> bytes | None:
        try:
            response = self._http.get(url)
            if response.status_code != 200 or not response.headers.get("content-type", "").startswith("image/"):
                return None
            if len(response.content) > MAX_COVER:
                return None
            return self.thumbnail(response.content)
        except httpx.HTTPError:
            return None


# -- new in the scene (local PreDB, no request) ---------------------------------------
_TYPE_TAIL = re.compile(r"([-_ ](%s))+$" % "|".join(sorted(names.TYPES)), re.I)


def new_in_scene(db: Database, wanted: list[str], days: int = 30, limit: int = 40) -> list[Item]:
    """Recent pres in these main genres that the library does not have. Empty ``wanted`` means any genre.

    "Recent" counts back from the newest pre in the PreDB, so a PreDB that was not synced for a while
    still shows its last month instead of nothing.
    """
    now = int(time.time())
    newest = db.scalar("SELECT MAX(pretime) FROM pre WHERE pretime < ? AND genre IS NOT NULL AND "
                       "(section LIKE 'MP3%' OR section LIKE 'FLAC%')", (now + 86400,)) or now
    since = min(now, newest) - days * 86400
    clauses = ["pretime > ?", "pretime < ?", "genre IS NOT NULL", "nuked = 0", "(section LIKE 'MP3%' OR section LIKE 'FLAC%')",
               "name NOT IN (SELECT name FROM releases)"]
    params: list = [since, now + 86400]  # a few dumps carry pre times far in the future
    if wanted:
        clauses.append("(" + " OR ".join("genre LIKE ?" for _ in wanted) + ")")
        params += [f"%{g}%" for g in wanted]
    rows = db.query(f"SELECT name, section, pretime, genre FROM pre WHERE {' AND '.join(clauses)} "
                    f"ORDER BY pretime DESC LIMIT ?", (*params, limit * 3))
    items: list[Item] = []
    seen: set[str] = set()
    for row in rows:
        rel = names.parse(row["name"])
        if not rel.artist or not rel.title:
            continue
        title = re.sub(r"-(16|24)BIT\b.*$", "", rel.title, flags=re.I)  # FLAC names: "Album-16BIT-WEB"
        title = _TYPE_TAIL.sub("", title)  # "Clarity-EP" is the same album as "Clarity"
        album = fold(rel.artist) + "|" + fold(title)
        if album in seen:  # the same album as WEB, CD and FLAC: show it once
            continue
        seen.add(album)
        main = genres.main(row["genre"]) or ""
        if wanted and main not in wanted and not any(g.lower() in row["genre"].lower() for g in wanted):
            continue
        items.append(Item(artist=" ".join(rel.artist.replace("_", " ").split()), title=" ".join(title.replace("_", " ").split()),
                          date=time.strftime("%Y-%m-%d", time.gmtime(row["pretime"])), genre=main,
                          kind=rel.source or (row["section"] or ""), name=row["name"]))
        if len(items) >= limit:
            break
    return items


@dataclass(slots=True)
class Shelf:
    """One row of the page."""
    key: str
    title: str
    hint: str
    items: list[Item] = field(default_factory=list)
    empty: str = ""
