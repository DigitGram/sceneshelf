"""Repairs: replace damaged small files, restore changed MP3 tags; always with a way back.

All file work happens in ``SafeFS``: the replacement gets its own inode, so a
seeding hardlinked download stays untouched, and the old file is kept as a
verified backup first.
"""

from __future__ import annotations

import time
from pathlib import Path

from ..db import Database
from ..i18n import _
from ..scene import srs
from .safefs import SafeFS, SafetyError


def is_inside(path: Path, roots: list[str]) -> bool:
    return SafeFS([], roots).root_of(path) is not None


def on_disk(folder: Path, relname: str) -> Path:
    """The path of a release's file with the spelling it has on disk: references often differ in case.
    Parts that are not there keep the spelling of ``relname``."""
    if Path(relname).is_absolute():
        raise SafetyError(_("not a file name inside the release: %(relname)s", relname=relname))
    path = folder
    for part in Path(relname).parts:
        exact = path / part
        if not exact.exists() and path.is_dir():
            exact = next((p for p in path.iterdir() if p.name.lower() == part.lower()), exact)
        path = exact
    return path


def replace_file(db: Database, fs: SafeFS, folder: Path, relname: str, data: bytes, backup_root: Path,
                 batch: str) -> Path:
    relname = str(on_disk(folder, relname).relative_to(folder))
    target, backup = fs.replace_small_file(folder, relname, data, backup_root)
    db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
               (batch, "replace", str(backup or ""), str(target), str(backup) if backup else None, int(time.time())))
    return target


def move_aside(fs: SafeFS, folder: Path, relname: str) -> Path:
    """Move a file that does not belong to the release into the trash folder."""
    return fs.to_trash(on_disk(folder, relname))


def restore_tags(db: Database, fs: SafeFS, folder: Path, relname: str, srs_data: bytes, batch: str) -> Path:
    """Give an MP3 its original tags back from its SRS; the changed file goes to the trash."""
    info = srs.read(srs_data)
    target = on_disk(folder, relname)
    relname = str(target.relative_to(folder))
    target, old = fs.restore_track(folder, relname, srs.rebuild(info, target), info.size, info.crc32)
    db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
               (batch, "retag", str(old), str(target), str(old), int(time.time())))
    return target
