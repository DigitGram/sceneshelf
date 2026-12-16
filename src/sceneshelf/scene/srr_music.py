"""Which files a music SRR stores, and under which names.

A port of the selection in pyReScene's ``bin/pyrescene.py`` (MIT licence,
https://github.com/srrDB/pyrescene), so an SRR made by SceneShelf holds what
pyReScene would put into it.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path, PurePosixPath

from PIL import Image

from . import srs

IMAGE_ENDINGS = (".jpg", "jpeg", ".png", ".bmp", ".gif")
SKIPPED_NFOS = {"imdb.nfo", "tvmaze.nfo"}
SKIPPED_LOGS = {"rushchk.log", ".upchk.log", "ufxpcrc.log"}


def _strip_zeros(name: str) -> str:
    if name.startswith(("00-", "00_", "01-", "01_")):
        return name[3:]
    if name.startswith(("000-", "000_", "001-", "001_")):
        return name[4:]
    return name


def _named_like_the_release(path: str, good: list[str]) -> bool:
    base = path.rsplit("/", 1)[-1]
    group = path.rsplit(".", 1)[0].split("-")[-1]
    return any(name[:10].lower() == base[:10] or _strip_zeros(name)[:10].lower() == _strip_zeros(base)[:10]
               or name.lower().split("-")[-1] == group for name in good)


def _site_poster(path: Path) -> bool:
    """A 630x1200 picture: a movie poster some site script added."""
    try:
        with Image.open(path) as image:
            return image.size == (630, 1200)
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def _keep_image(full: str, path: Path, good: list[str]) -> bool:
    low = full.lower()
    if any(word in low for word in ("proof", "sample", "/cover", "/screenshots", "/compare")):
        return True
    base = low.rsplit("/", 1)[-1]
    # Personal and media player pictures: folder.jpg, AlbumArt_{...}.jpg, names with spaces.
    if (" " in base or low.rsplit(".", 1)[0].endswith("folder") or "albumartsmall" in base
            or base.startswith("albumart_{")):
        return False
    if base.startswith(("00", "01")):
        return True
    return path.stat().st_size > 100_000 and _named_like_the_release(full, good) and not _site_poster(path)


def keeps(folder_name: str, rel: str, path: Path, good: list[str]) -> bool:
    """Is ``rel`` (a file of the release ``folder_name``) stored in its SRR as it is?

    ``good`` are the names, without extension, of the release's .sfv, .nfo and .m3u files.
    """
    base = rel.rsplit("/", 1)[-1].lower()
    ext = PurePosixPath(base).suffix
    if ext == ".nfo":
        return base not in SKIPPED_NFOS and not (base == "no.nfo" and path.stat().st_size == 8)
    if ext in (".sfv", ".m3u", ".cue"):
        return True
    if ext == ".log":
        return base not in SKIPPED_LOGS and not base.startswith(".")
    if base.endswith(IMAGE_ENDINGS):
        return _keep_image(f"/{folder_name}/{rel}", path, good)
    # pyReScene also looks into the RAR; a "proof" RAR in a music release is a picture of the proof.
    return ext == ".rar" and "proof" in rel.lower()


def srs_names(tracks: list[str]) -> dict[str, str]:
    """{track: name of its SRS} for the tracks among ``tracks``: the track's path (``CD1/`` kept) with .srs for its extension,
    or appended to it when two tracks would end up with the same name."""
    tracks = [t for t in tracks if PurePosixPath(t).suffix.lower() in srs.EXTS]
    stems = Counter(t.rsplit(".", 1)[0].lower() for t in tracks)
    return {t: (t.rsplit(".", 1)[0] if stems[t.rsplit(".", 1)[0].lower()] == 1 else t) + ".srs" for t in tracks}
