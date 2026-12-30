"""Requests: an album you want, fetched as soon as it shows up.

A request names an artist and, if known, the album title. Without a title it
means the artist's next album: the first one that comes out after the request,
or in the two weeks before it.

Sources are the scene (the pre shows up in the PreDB and Usenet fetches it),
P2P (Soulseek through slskd) or both, whichever comes first.

A request can also name one exact scene release. Then only that name counts:
Usenet searches for it, Soulseek takes only a folder of exactly that name
(with its NFO and SFV), and the download goes through the inbox like any
scene release, so it is checked before it reaches the library. A P2P copy goes
into its own folder, ``P2P/<artist>/<artist> - <title> (<year>)``, and with
"keep scene" it moves to the trash folder once the scene release is in the
library. Nothing is ever deleted.

This module only decides; ``core`` does the downloads and file operations.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from .i18n import N_, _
from .db import Database
from .library.scanner import P2P_DIR
from .predb import browse
from .scene import names
from .sources.artistinfo import fold

GRACE = 14 * 86400  # "the next album" also covers one that came out shortly before the request
SEARCH_EVERY = 6 * 3600  # Soulseek and Usenet are asked at most this often per request
SOURCES = {"both": N_("Scene or P2P"), "scene": N_("Scene only"), "p2p": N_("P2P only")}  # both: whichever comes first
FORMATS = ("MP3", "FLAC")
OPEN = ("waiting", "scene-found", "scene-grabbed", "p2p-loading", "choose", "p2p", "inbox")


@dataclass(slots=True)
class AlbumRequest:
    id: int
    artist: str
    title: str | None
    source: str
    format: str
    keep_scene: bool
    state: str
    note: str | None
    found_title: str | None
    tracks: int | None
    released: str | None
    scene_name: str | None
    p2p_user: str | None
    p2p_folder: str | None
    p2p_files: list[str]
    p2p_path: str | None
    searched_at: int | None
    created_at: int
    exact_name: str | None = None

    @classmethod
    def from_row(cls, row) -> "AlbumRequest":
        return cls(row["id"], row["artist"], row["title"], row["source"], row["format"], bool(row["keep_scene"]),
                   row["state"], row["note"], row["found_title"], row["tracks"], row["released"], row["scene_name"],
                   row["p2p_user"], row["p2p_folder"], json.loads(row["p2p_files"] or "[]"), row["p2p_path"],
                   row["searched_at"], row["created_at"], row["exact_name"])

    @property
    def album(self) -> str | None:
        """The title, given or learned."""
        return self.title or self.found_title

    @property
    def wants_scene(self) -> bool:
        return self.source in ("scene", "both")

    @property
    def wants_p2p(self) -> bool:
        return self.source in ("p2p", "both")

    @property
    def since(self) -> int:
        return self.created_at - GRACE


def load(db: Database, request_id: int) -> AlbumRequest | None:
    row = db.one("SELECT * FROM requests WHERE id=?", (request_id,))
    return AlbumRequest.from_row(row) if row else None


def open_requests(db: Database) -> list[AlbumRequest]:
    marks = ",".join("?" * len(OPEN))
    return [AlbumRequest.from_row(r) for r in db.query(f"SELECT * FROM requests WHERE state IN ({marks}) ORDER BY id",
                                                       OPEN)]


def update(db: Database, request_id: int, **values) -> None:
    values["updated_at"] = int(time.time())
    if "p2p_files" in values and not isinstance(values["p2p_files"], str):
        values["p2p_files"] = json.dumps(values["p2p_files"])
    columns = ", ".join(f"{k}=?" for k in values)
    db.execute(f"UPDATE requests SET {columns} WHERE id=?", (*values.values(), request_id))


# -- matching ---------------------------------------------------------------------
def ascii_words(text: str) -> list[str]:
    """The words of a name as the scene and Soulseek spell them: "Beyoncé" -> ["Beyonce"]."""
    folded = text.replace("ł", "l").replace("Ł", "L").replace("ø", "o").replace("Ø", "O")
    folded = "".join(c for c in unicodedata.normalize("NFKD", folded) if not unicodedata.combining(c))
    return [w for w in re.split(r"[^0-9A-Za-z]+", folded) if w]


def same_artist(wanted: str, found: str) -> bool:
    return bool(found) and fold(wanted) == fold(found)


def same_title(wanted: str, found: str) -> bool:
    """ "Dangerously in Love" matches "Dangerously_In_Love" and "Dangerously in Love (Deluxe)", either way round."""
    w, f = fold(wanted), fold(found)
    return bool(w and f) and (w == f or (len(w) >= 4 and f.startswith(w)) or (len(f) >= 8 and w.startswith(f)))


def is_flac(name: str, section: str | None = None) -> bool:
    """Some PreDBs file FLAC releases under MP3: the name tells."""
    upper = f"-{name.upper()}-"
    return "-FLAC-" in upper or "-WEBFLAC-" in upper or (section or "").upper().startswith("FLAC")


def scene_fits(req: AlbumRequest, name: str, pretime: int | None, section: str | None = None) -> bool:
    """Is this pre the album the request asks for?"""
    parsed = names.parse(name)
    if not same_artist(req.artist, parsed.artist) or is_flac(name, section) != (req.format == "FLAC"):
        return False
    if req.album:
        return same_title(req.album, parsed.title)
    # the next album: no singles, nothing older than the request
    return bool(pretime) and pretime >= req.since and "SINGLE" not in parsed.tags


PRE_RETAIL = {"PROMO", "ADVANCE", "BOOTLEG"}  # taken only when nothing else is there


def find_scene(db: Database, req: AlbumRequest) -> dict | None:
    """The pre of the requested album: not nuked before nuked, retail before promo, then the first one."""
    words = ascii_words(req.artist)
    if not words:
        return None
    where, params = ["(p.section=? OR p.section LIKE ? OR p.section=? OR p.section LIKE ?)"], \
        ["MP3", "MP3-%", "FLAC", "FLAC-%"]  # the format is checked on the name too
    if not req.album:
        where.append("p.pretime >= ?")
        params.append(req.since)
    if browse.index_ready(db):
        sql = ("SELECT p.name, p.pretime, p.section, p.nuked FROM pre p JOIN pre_fts ON pre_fts.rowid = p.id "
               "WHERE pre_fts MATCH ? AND " + " AND ".join(where))
        params = [browse.fts_query(" ".join(words)), *params]
    else:  # a scene name starts with the artist: "Beyonce-Dangerously_In_Love-WEB-2019-GRP"
        sql = "SELECT p.name, p.pretime, p.section, p.nuked FROM pre p WHERE p.name LIKE ? AND " + " AND ".join(where)
        params = ["_".join(words) + "-%", *params]
    hits = [dict(r) for r in db.query(sql, params) if scene_fits(req, r["name"], r["pretime"], r["section"])]
    hits.sort(key=lambda r: (r["nuked"], bool(set(names.parse(r["name"]).tags) & PRE_RETAIL), r["pretime"] or 0))
    return hits[0] if hits else None


def library_scene(db: Database, req: AlbumRequest) -> dict | None:
    """The scene release of the request, once it is in the library (never a P2P copy)."""
    if req.exact_name:
        row = db.one("SELECT id, name, path, pretime FROM releases WHERE location='library' AND origin IS NULL "
                     "AND name=? COLLATE NOCASE", (req.exact_name,))
        return dict(row) if row else None
    words = ascii_words(req.artist)
    if not words:
        return None
    rows = db.query("SELECT id, name, path, pretime FROM releases WHERE location='library' AND origin IS NULL "
                    "AND name LIKE ?", ("%".join(words) + "%",))
    for row in rows:
        if req.scene_name and row["name"].lower() == req.scene_name.lower():
            return dict(row)
    for row in rows:
        if scene_fits(req, row["name"], row["pretime"]) and names.is_music_name(row["name"]):
            return dict(row)
    return None


def pick_itunes(results: list[dict], artist: str, title: str | None, since: int) -> dict | None:
    """The album in Apple's search results: the titled one, or the first one out since ``since``."""
    day = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d")
    found = []
    for hit in results:
        if hit.get("wrapperType", "collection") != "collection" or not same_artist(artist, hit.get("artistName", "")):
            continue
        name = hit.get("collectionName", "")
        if name.endswith(" - Single"):
            continue
        name = re.sub(r" - EP$|\s*\((Remaster(ed)?|Deluxe[^)]*)\)$", "", name).strip()
        album = {"title": name, "tracks": int(hit.get("trackCount") or 0) or None,
                 "released": (hit.get("releaseDate") or "")[:10] or None}
        if title:
            if same_title(title, name):
                return album
        elif album["released"] and album["released"] >= day:
            found.append(album)
    return min(found, key=lambda a: a["released"]) if found else None


def pick_folder(candidates: list, artist: str, title: str, fmt: str, tracks: int | None) -> tuple[object | None, int]:
    """The Soulseek folder to fetch without asking, and how many folders looked like the album at all.

    Sure means: artist and title in the folder path, only files of the wanted
    format, the track count Apple gives (at least three without one), no
    locked files, and for MP3 no track below 192 kbps.
    """
    ext = ".flac" if fmt == "FLAC" else ".mp3"
    fa, ft = fold(artist), fold(title)
    sure, plausible = [], 0
    for cand in candidates:
        path = fold(cand.folder)
        if not fa or not ft or fa not in path or ft not in path:
            continue
        plausible += 1
        files = cand.files
        if not files or not all(str(f.get("filename", "")).lower().endswith(ext) for f in files):
            continue
        if (tracks and len(files) != tracks) or (not tracks and len(files) < 3):
            continue
        if any(f.get("isLocked") for f in files):
            continue
        rates = [int(f["bitRate"]) for f in files if f.get("bitRate")]
        if ext == ".mp3" and rates and min(rates) < 192:
            continue
        sure.append((cand.free_slot, min(rates) if rates else 0, cand.score, cand))
    if not sure:
        return None, plausible
    sure.sort(key=lambda t: t[:3], reverse=True)
    return sure[0][3], plausible


def exact_release_name(text: str) -> str:
    """A scene release name as typed or pasted, or ValueError: "Beyonce-Dangerously_In_Love-WEB-2019-GRP"."""
    name = text.strip().strip("/\\")
    if not name:
        return ""
    if any(c.isspace() for c in name) or "/" in name or "\\" in name:
        raise ValueError(_("a scene release name has no spaces or slashes, such as Michael_Jackson-Thriller_40-WEB-2022-GRP"))
    if not names.is_music_name(name):
        raise ValueError(_("%(name)s does not look like a scene release name (artist, title, year and group)",
                           name=name))
    return name


def pick_exact(candidates: list, name: str) -> tuple[object | None, int]:
    """The Soulseek folder named exactly like the release, and how many folders had that name at all.

    It must hold music and no locked files. A user with a free slot comes first, then the fuller folder.
    """
    wanted = name.lower()
    same = [c for c in candidates if PureWindowsPath(c.folder).name.lower() == wanted]
    usable = [c for c in same if c.audio and not any(f.get("isLocked") for f in c.files)]
    usable.sort(key=lambda c: (c.free_slot, len(c.files)), reverse=True)
    return (usable[0] if usable else None), len(same)


def transfer_state(transfers: list[dict], wanted: list[str]) -> tuple[str, float]:
    """"done", "failed", "running" or "gone" (slskd forgot them), and how far along."""
    mine = [t for t in transfers if t.get("filename") in set(wanted)]
    if not mine:
        return "gone", 0.0
    states = [str(t.get("state", "")) for t in mine]
    total = sum(int(t.get("size") or 0) for t in mine) or 1
    progress = sum(int(t.get("bytesTransferred") or 0) for t in mine) / total
    if all(s.startswith("Completed") for s in states):
        return ("done", 1.0) if all("Succeeded" in s for s in states) else ("failed", progress)
    return "running", progress


def local_folder(inbox_roots: list[str], remote_folder: str, remote_files: list[str]) -> Path | None:
    """Where slskd put a finished download: ``<downloads>/<last folder of the remote path>``.

    slskd's download folder has to be one of the inbox folders (or inside one).
    """
    base = PureWindowsPath(remote_folder).name
    wanted = [PureWindowsPath(f).name for f in remote_files]
    for root in inbox_roots:
        top = Path(root)
        places = [top / base] + [p / base for p in sorted(top.iterdir()) if p.is_dir()] if top.is_dir() else []
        for place in places:
            if place.is_dir() and not place.is_symlink() and all((place / n).is_file() for n in wanted):
                return place
    return None


def p2p_target(root: Path, artist: str, title: str, year: int | None) -> Path:
    from .library.organize import safe_part
    artist_dir = safe_part(artist)
    album = f"{artist_dir} - {safe_part(title)}" + (f" ({year})" if year else "")
    return root / P2P_DIR / artist_dir / album
