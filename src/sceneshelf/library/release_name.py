"""Find the release name behind a folder that was not named quite like it.

Downloads often lose or change brackets and separators: ``[0]-[0]-…`` for ``(0)-(0)-…``.
A name is only taken over when nothing but those differ and the audio files of the
folder are in that release's file list with the same names and sizes.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Callable

import httpx

from ..db import Database
from ..sources.srrdb import NEGATIVE_TTL, Srrdb, SrrdbUnavailable
from .scanner import AUDIO_EXTS


def plain(name: str) -> str:
    """Letters and digits only: what two spellings of one release have in common."""
    return "".join(c for c in name.lower() if c.isalnum())


def find(db: Database, srrdb: Srrdb, folder_name: str, local: dict[str, Path],
         similar: Callable[[str], list[str]] | None = None,
         file_list: Callable[[str], list[tuple[str, int]]] | None = None) -> str | None:
    """The release name of ``folder_name``, or None when there is none or more than one that fits.

    The PreDB and srrdb's search are free: nothing here counts against the daily download limit.
    """
    row = db.one("SELECT name, fetched_at FROM release_name WHERE folder=?", (folder_name,))
    if row and (row["name"] or time.time() - row["fetched_at"] < NEGATIVE_TTL):
        return row["name"]
    audio = {path.name.lower(): path.stat().st_size for key, path in local.items()
             if os.path.splitext(key)[1] in AUDIO_EXTS}
    if not audio:
        return None
    words = re.findall(r"[^\W_]+", folder_name)
    try:
        found = [r["release"] for r in srrdb.search(*words)]
    except (httpx.HTTPError, ValueError) as exc:
        raise SrrdbUnavailable(str(exc)) from exc
    candidates = {c for c in [*(similar(folder_name) if similar else []), *found]
                  if c != folder_name and plain(c) == plain(folder_name) and not re.search(r"[/\\]", c)}

    def fits(listed: list[tuple[str, int]]) -> bool:
        sizes = {n.lower().rsplit("/", 1)[-1]: size for n, size in listed}
        return all(sizes.get(n) == size for n, size in audio.items())

    on_srrdb, on_predb = {}, {}
    for candidate in sorted(candidates):
        if details := srrdb.details(candidate):
            if fits([(f.name, f.size) for f in details.files]):
                on_srrdb[details.name.lower()] = details.name
        elif file_list and fits(file_list(candidate)):
            on_predb[candidate.lower()] = candidate
    # srrdb's spelling wins; a PreDB may know the same release without its brackets too.
    sure = list(on_srrdb.values()) or [n for n in on_predb.values() if re.search(r"[()\[\]]", n)] or list(on_predb.values())
    name = sure[0] if len(sure) == 1 else None
    if name or not candidates:  # with candidates that do not fit yet, the files may still change
        db.execute("INSERT OR REPLACE INTO release_name(folder, name, fetched_at) VALUES(?,?,?)",
                   (folder_name, name, int(time.time())))
    return name
