"""Find release folders and keep the ``releases`` table in step with the disk."""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from ..db import Database
from ..scene import names

log = logging.getLogger(__name__)

AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".m4a", ".wav", ".ape", ".wv", ".aac", ".opus", ".mp2", ".wma", ".dsf"}
MARKER_EXTS = AUDIO_EXTS | {".sfv"}
P2P_DIR = "P2P"  # top folder of a library for P2P copies (album_requests.P2P_DIR)
# NAS housekeeping folders that are never releases.
SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", ".@__thumb", "lost+found", ".Trash-1000", "@Recycle"}


@dataclass(slots=True)
class FoundRelease:
    path: Path
    files: int
    size: int


# Sub-folders that belong to the release around them.
DISC_RE = re.compile(r"^(cd|disc|disk|dvd|vinyl|side|part)[\s._-]*[0-9a-z]{1,3}$", re.IGNORECASE)
EXTRA_DIRS = {"sample", "samples", "proof", "proofs", "cover", "covers", "artwork", "scans", "scan",
              "bonus", "extra", "extras", "booklet"}
# Scan results that would drop more than this many releases at once are held back.
GONE_LIMIT_ABS, GONE_LIMIT_SHARE = 25, 0.2


def _subdirs(entries: list[os.DirEntry]) -> list[os.DirEntry]:
    return [e for e in entries if e.is_dir(follow_symlinks=False) and e.name not in SKIP_DIRS
            and not e.name.startswith(".")]


def _foreign(subdirs: list[os.DirEntry]) -> list[os.DirEntry]:
    """Sub-folders that are neither discs (CD1, Disc 2 ...) nor extras (Sample, Proof ...)."""
    return [d for d in subdirs if not DISC_RE.match(d.name) and d.name.lower() not in EXTRA_DIRS]


def foreign_dirs(folder: Path) -> list[str]:
    """Names of the sub-folders of a release that are no part of it, such as an old script's backup folder."""
    try:
        with os.scandir(folder) as entries:
            return sorted((d.name for d in _foreign(_subdirs(list(entries)))), key=str.lower)
    except OSError:
        return []


def _holds_release(path: str, depth: int = 3) -> bool:
    """True when a release-named folder sits in ``path`` or up to ``depth`` levels below it."""
    try:
        with os.scandir(path) as entries:
            subdirs = _subdirs(list(entries))
    except OSError:
        return True  # unreadable: better not to call its parent a release
    for d in subdirs:
        if names.is_music_name(d.name) or (depth > 1 and _holds_release(d.path, depth - 1)):
            return True
    return False


def _has_marker(path: str) -> bool:
    try:
        return any(e.is_file() and os.path.splitext(e.name)[1].lower() in MARKER_EXTS for e in os.scandir(path))
    except OSError:
        return False


def _classify(folder: Path, entries: list[os.DirEntry]) -> str:
    """"release", or "folder" to look inside.

    A folder with sub-folders other than discs (CD1, Disc 2 ...) or extras
    (Sample, Proof ...) is a release only when it carries a scene release name,
    has its music right in it, and no release hides anywhere below the extra
    folders (an old script's "Healthcheck_Backup", say). Anything else is a
    plain folder, even with stray audio files in it: moving it would move
    everything below it.
    """
    subdirs = _subdirs(entries)
    foreign = _foreign(subdirs)
    if foreign:
        has_music = any(e.is_file() and os.path.splitext(e.name)[1].lower() in MARKER_EXTS for e in entries)
        if has_music and names.is_music_name(folder.name) and not any(
                names.is_music_name(d.name) or _holds_release(d.path) for d in foreign):
            return "release"
        if has_music:
            log.warning("%s has audio files and sub-folders; treated as a plain folder, not a release", folder)
        return "folder"
    if any(e.is_file() and os.path.splitext(e.name)[1].lower() in MARKER_EXTS for e in entries):
        return "release"
    if any(DISC_RE.match(d.name) and _has_marker(d.path) for d in subdirs):
        return "release"
    return "folder"


def measure(folder: Path) -> tuple[int, int]:
    """Files and bytes of the release itself; folders that are no part of it are not counted."""
    count, size = 0, 0
    skip = set(foreign_dirs(folder))
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")
                   and not (root == str(folder) and d in skip)]
        for name in files:
            try:
                size += os.lstat(os.path.join(root, name)).st_size
                count += 1
            except OSError:
                pass
    return count, size


def walk(root: Path, max_depth: int = 8) -> Iterator[FoundRelease]:
    """Yield release folders below ``root``; never descends into a release."""
    stack = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        if folder != root and _classify(folder, entries) == "release":
            files, size = measure(folder)
            yield FoundRelease(folder, files, size)
            continue
        if depth >= max_depth:
            continue
        for entry in sorted(_subdirs(entries), key=lambda e: e.name, reverse=True):
            stack.append((Path(entry.path), depth + 1))


def root_available(root: str, db: Database | None = None) -> bool:
    """False for a missing folder, and for an empty one that used to hold releases.

    An unmounted share looks exactly like an empty folder. A new, still empty
    library is fine, though: SceneShelf knows no releases in it yet.
    """
    try:
        with os.scandir(root) as entries:
            if any(not e.name.startswith(".") and e.name not in SKIP_DIRS for e in entries):
                return True
    except OSError:
        return False
    if db is None:
        return False
    prefix = str(Path(root)) + os.sep
    return db.one("SELECT 1 FROM releases WHERE location='library' AND substr(path, 1, ?) = ? LIMIT 1",
                  (len(prefix), prefix)) is None


def sync(db: Database, roots: list[str], location: str = "library", drop_gone: bool = False) -> dict:
    """Index releases below ``roots``.

    Releases are only dropped from the index when their folder is really gone:
    a missing or empty root (an unmounted share) drops nothing, and neither does
    a scan that would drop many releases at once, unless ``drop_gone`` says they are really gone.
    A release found at another place in the same scan has only moved.
    """
    now = int(time.time())
    seen: set[str] = set()
    known = {row["path"] for row in db.query("SELECT path FROM releases")}
    new = 0
    unavailable: list[str] = []
    guarded = location == "library"  # an empty download folder is normal, an empty library is not
    for root in roots:
        if not (root_available(root, db) if guarded else Path(root).is_dir()):
            unavailable.append(root)
            continue
        for found in walk(Path(root)):
            key = str(found.path)
            seen.add(key)
            parsed = names.parse(found.path.name)
            new += key not in known
            # The P2P folder of the library holds copies from Soulseek, never scene releases.
            origin = "p2p" if location == "library" and found.path.relative_to(root).parts[0] == P2P_DIR else None
            db.execute(
                "INSERT INTO releases(name, path, location, artist, title, grp, year, files, size, seen_at, origin, "
                "status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET files=excluded.files, "
                "size=excluded.size, seen_at=excluded.seen_at, location=excluded.location, "
                "origin=COALESCE(releases.origin, excluded.origin)",
                (found.path.name, key, location, parsed.artist, parsed.title, parsed.group, parsed.year,
                 found.files, found.size, now, origin, "p2p" if origin else "new"),
            )
    gone, held = 0, 0
    found_names = {Path(path).name.lower() for path in seen}
    for root in roots:
        if root in unavailable:
            continue
        prefix = str(Path(root)) + os.sep
        rows = [r for r in db.query("SELECT id, path FROM releases WHERE location=?", (location,))
                if r["path"].startswith(prefix)]
        missing = [r for r in rows if r["path"] not in seen]
        lost = [r for r in missing if Path(r["path"]).name.lower() not in found_names]
        if guarded and not drop_gone and len(lost) > max(GONE_LIMIT_ABS, GONE_LIMIT_SHARE * len(rows)):
            log.warning("%s: %d of %d releases seem gone; keeping them in the index", root, len(lost), len(rows))
            held += len(lost)
            missing = [r for r in missing if r not in lost]
        for row in missing:
            db.execute("DELETE FROM releases WHERE id=?", (row["id"],))
            gone += 1
    return {"seen": len(seen), "new": new, "gone": gone, "held": held, "unavailable": unavailable}
