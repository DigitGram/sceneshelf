"""Band information for the release page: MusicBrainz, Wikipedia and Deezer, all without an API key.

MusicBrainz finds the band (many bands share a name, so the genre of the release decides which one),
and gives its country, founding year, genres and links (Metal Archives, Bandcamp, Discogs …).
Wikipedia adds a short description when MusicBrainz links one, Deezer a band photo.
Results are cached in the database; pictures are stored once and served by SceneShelf itself,
so the browser never talks to these services.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Callable
from urllib.parse import quote

import httpx

from ..db import Database
from . import http

MB = "https://musicbrainz.org/ws/2"
TTL = 30 * 86400
MISS_TTL = 7 * 86400
MAX_PICTURE = 1024 * 1024  # band photos stay small: a few hundred KB each

# Link types we show, in this order, with the label used on the page.
LINK_SITES = [
    ("metal-archives.com", "Metal Archives"),
    ("bandcamp.com", "Bandcamp"),
    ("discogs.com", "Discogs"),
    ("last.fm", "Last.fm"),
    ("rateyourmusic.com", "RYM"),
    ("spotify.com", "Spotify"),
    ("youtube.com", "YouTube"),
    ("facebook.com", "Facebook"),
    ("instagram.com", "Instagram"),
    ("wikipedia.org", "Wikipedia"),
]


@dataclass(slots=True)
class Link:
    label: str
    url: str


@dataclass(slots=True)
class ArtistInfo:
    name: str
    mbid: str = ""
    country: str = ""
    area: str = ""  # usually the country: "Poland"
    origin: str = ""  # where the band was formed: "Kraków"
    formed: str = ""
    ended: str = ""
    kind: str = ""  # Group | Person
    genres: list[str] = field(default_factory=list)
    summary: str = ""
    picture: str = ""  # file name in the picture cache
    fans: int = 0
    links: list[Link] = field(default_factory=list)
    musicbrainz: str = ""

    @classmethod
    def load(cls, payload: dict) -> ArtistInfo:
        payload = dict(payload)
        payload["links"] = [Link(**link) for link in payload.get("links", [])]
        return cls(**payload)


def fold(text: str) -> str:
    """Compare names loosely: "Beyoncé" == "beyonce", "Wind_of_Eternity" == "Wind of Eternity"."""
    text = text.replace("_", " ").replace("ł", "l").replace("Ł", "L").replace("ø", "o").replace("Ø", "O")
    text = unicodedata.normalize("NFKD", text)
    return re.sub(r"[^0-9a-z]+", "", "".join(c for c in text if not unicodedata.combining(c)).casefold())


def _words(genre: str | None) -> set[str]:
    return {w for w in re.split(r"[^a-z]+", (genre or "").lower()) if len(w) > 2}


class ArtistLookup:
    def __init__(self, db: Database, save_picture: Callable[[str, bytes], None],
                 client: httpx.Client | None = None):
        self.db = db
        self.save_picture = save_picture  # SceneShelf's config folder; this module writes no files itself
        self._http = client or http.client(timeout=15.0)

    # -- cache ----------------------------------------------------------------
    @staticmethod
    def key(name: str, genre: str | None) -> str:
        return f"{fold(name)}|{'-'.join(sorted(_words(genre)))}"

    def cached(self, name: str, genre: str | None) -> tuple[bool, ArtistInfo | None]:
        row = self.db.one("SELECT payload, fetched_at FROM artist_info WHERE key=?", (self.key(name, genre),))
        if row is None:
            return False, None
        age = time.time() - row["fetched_at"]
        if row["payload"] is None:
            return age < MISS_TTL, None
        return age < TTL, ArtistInfo.load(json.loads(row["payload"]))

    def get(self, name: str, genre: str | None = None) -> ArtistInfo | None:
        fresh, info = self.cached(name, genre)
        if fresh:
            return info
        try:
            info = self.fetch(name, genre)
        except (httpx.HTTPError, ValueError, KeyError):
            return info  # keep showing what we had
        self.db.execute(
            "INSERT INTO artist_info(key, payload, fetched_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "payload=excluded.payload, fetched_at=excluded.fetched_at",
            (self.key(name, genre), json.dumps(asdict(info)) if info else None, int(time.time())))
        return info

    def _mb(self, path: str, params: dict) -> dict:
        """MusicBrainz answers 503 when it is busy or we were too quick: wait and try again."""
        for wait in (1.5, 3.0, 6.0, 0):
            response = self._http.get(f"{MB}/{path}", params=params, headers={"Accept": "application/json"})
            if response.status_code != 503:
                response.raise_for_status()
                return response.json()
            time.sleep(wait)
        response.raise_for_status()
        return {}

    # -- sources --------------------------------------------------------------
    def fetch(self, name: str, genre: str | None) -> ArtistInfo | None:
        found = self._musicbrainz(name, genre)
        if found is None:
            return None
        found.links = _sorted_links(found.links)
        self._deezer(found, name.replace("_", " "))
        return found

    def _musicbrainz(self, name: str, genre: str | None) -> ArtistInfo | None:
        wanted = fold(name)
        plain = name.replace("_", " ").replace('"', "")
        # name, sort name and aliases: Polish "Батюшка" is found as "Batushka"
        found = self._mb("artist", {"query": f'artist:"{plain}" OR alias:"{plain}"', "fmt": "json", "limit": 15})
        same = [a for a in found.get("artists", [])
                if fold(a.get("name", "")) == wanted or any(fold(x.get("name", "")) == wanted for x in a.get("aliases", []))]
        if not same:
            return None
        genre_words = _words(genre)

        def evidence(artist: dict) -> int:
            tags = " ".join(t.get("name", "") for t in artist.get("tags", []) + artist.get("genres", []))
            return len(genre_words & _words(tags + " " + artist.get("disambiguation", "")))

        same.sort(key=lambda a: (evidence(a), int(a.get("score", 0))), reverse=True)
        candidates = same[:3] if genre_words else same[:1]
        if not genre_words and len(same) > 1:
            return None  # no genre to tell bands of the same name apart
        for candidate in candidates:
            data = self._mb(f"artist/{candidate['id']}", {"inc": "url-rels+genres+tags", "fmt": "json"})
            if not genre_words or self._fits(data, genre_words):
                break
        else:
            return None  # none of them is the band of this genre: better nothing than the wrong band
        span = data.get("life-span") or {}
        genres = [g["name"] for g in sorted(data.get("genres", []), key=lambda g: -int(g.get("count", 0)))][:6]
        info = ArtistInfo(
            name=data.get("name", name), mbid=data["id"], country=data.get("country") or "",
            area=(data.get("area") or {}).get("name", ""), origin=(data.get("begin-area") or {}).get("name", ""),
            formed=(span.get("begin") or "")[:4], ended=(span.get("end") or "")[:4] if span.get("ended") else "",
            kind=data.get("type") or "", genres=[g.title() if g.islower() else g for g in genres],
            musicbrainz=f"https://musicbrainz.org/artist/{data['id']}")
        wikidata = ""
        for rel in data.get("relations", []):
            url = ((rel.get("url") or {}).get("resource") or "").strip()
            if not url.startswith("http"):
                continue
            if "wikidata.org" in url:
                wikidata = url.rstrip("/").rsplit("/", 1)[-1]
                continue
            label = next((label for host, label in LINK_SITES if host in url), "")
            if rel.get("type") == "official homepage":
                label = "Website"
            if label and not any(link.label == label for link in info.links):
                info.links.append(Link(label, url))
        if wikidata:
            self._wikipedia(info, wikidata)
        return info

    @staticmethod
    def _fits(data: dict, genre_words: set[str]) -> bool:
        """Does this MusicBrainz artist play the genre? Its genres, tags, description, or a Metal Archives page."""
        text = " ".join(g.get("name", "") for g in data.get("genres", []) + data.get("tags", []))
        if genre_words & _words(text + " " + data.get("disambiguation", "")):
            return True
        urls = " ".join(((r.get("url") or {}).get("resource") or "") for r in data.get("relations", []))
        return "metal" in genre_words and "metal-archives.com" in urls

    def _wikipedia(self, info: ArtistInfo, qid: str) -> None:
        try:
            entity = self._http.get(f"https://www.wikidata.org/wiki/Special:EntityData/{quote(qid)}.json").json()
            title = entity["entities"][qid]["sitelinks"]["enwiki"]["title"]
            page = self._http.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'))}")
            page.raise_for_status()
            summary = page.json()
        except (httpx.HTTPError, KeyError, ValueError):
            return
        info.summary = (summary.get("extract") or "").strip()
        link = ((summary.get("content_urls") or {}).get("desktop") or {}).get("page")
        if link and not any(l.label == "Wikipedia" for l in info.links):
            info.links.append(Link("Wikipedia", link))
        thumb = (summary.get("thumbnail") or summary.get("originalimage") or {}).get("source")  # ~320 px is plenty
        if thumb and not info.picture:
            info.picture = self._store_picture(info, thumb)

    def _deezer(self, info: ArtistInfo, searched: str) -> None:
        try:
            response = self._http.get("https://api.deezer.com/search/artist", params={"q": searched, "limit": 10})
            hits = response.json().get("data", [])
        except (httpx.HTTPError, ValueError):
            return
        names = {fold(info.name), fold(searched)}
        hit = next((h for h in hits if fold(h.get("name", "")) in names), None)
        if hit is None:
            return
        info.fans = int(hit.get("nb_fan") or 0)
        picture = hit.get("picture_big") or ""  # 500 px; xl (1000 px) costs four times the space
        if picture and "/artist//" not in picture and not info.picture:  # "/artist//" is Deezer's blank picture
            info.picture = self._store_picture(info, picture)
        if hit.get("link") and not any(l.label == "Deezer" for l in info.links):
            info.links.append(Link("Deezer", hit["link"]))

    def _store_picture(self, info: ArtistInfo, url: str) -> str:
        try:
            response = self._http.get(url)
            response.raise_for_status()
        except httpx.HTTPError:
            return ""
        data = response.content
        kind = response.headers.get("content-type", "")
        if len(data) > MAX_PICTURE or not kind.startswith("image/"):
            return ""
        ext = {"image/png": ".png", "image/webp": ".webp"}.get(kind.split(";")[0], ".jpg")
        name = f"{info.mbid or fold(info.name)}{ext}"
        self.save_picture(name, data)
        return name


def _sorted_links(links: list[Link]) -> list[Link]:
    order = {label: i for i, (_, label) in enumerate(LINK_SITES)}
    return sorted(links, key=lambda l: (l.label != "Website", order.get(l.label, 99)))


def search_links(name: str, genre: str | None) -> list[Link]:
    """Links that need no lookup, for when MusicBrainz does not know the band."""
    plain = name.replace("_", " ")
    links = [Link("Last.fm", f"https://www.last.fm/music/{quote(plain)}"),
             Link("Discogs", f"https://www.discogs.com/search/?q={quote(plain)}&type=artist"),
             Link("Bandcamp", f"https://bandcamp.com/search?q={quote(plain)}&item_type=b")]
    if "metal" in (genre or "").lower():
        links.insert(0, Link("Metal Archives",
                             f"https://www.metal-archives.com/search?searchString={quote(plain)}&type=band_name"))
    return links
