"""Genre and release date of a release on disk: NFO first, then the tags."""

from __future__ import annotations

from pathlib import Path

from ..i18n import N_
from ..scene import dates, genres, names, nfo
from .scanner import AUDIO_EXTS, foreign_dirs


def genre_from_folder(folder: Path, aliases: dict[str, str] | None = None) -> tuple[str, str] | None:
    """Return ``(genre, source)`` with source ``nfo`` or ``id3``."""
    nfos = sorted(p for p in folder.iterdir() if p.suffix.lower() == ".nfo" and p.is_file())
    for path in nfos:
        hit = nfo.extract_genre_bytes(path.read_bytes())
        if hit:
            return genres.normalize(hit.raw, aliases), "nfo"
    tag = _id3_genre(folder)
    if tag:
        return genres.normalize(tag, aliases), "id3"
    return None


def _id3_genre(folder: Path) -> str | None:
    try:
        import mutagen
    except ImportError:  # pragma: no cover
        return None
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in AUDIO_EXTS:
            continue
        try:
            audio = mutagen.File(path, easy=True)
        except Exception:
            continue
        values = (audio or {}).get("genre") if audio else None
        if values:
            value = str(values[0]).strip()
            if genres.is_plausible(value):
                return value
        break  # one track is enough
    return None


def release_date_from_folder(folder: Path, pretime: int | None = None) -> tuple[str, str] | None:
    """The official release date as ``("2016-05-20", source)``; source is nfo, tag or name.

    May be less precise ("2016-05", "2016") when that is all there is.
    """
    best: tuple[dates.ReleaseDate, str] | None = None
    for path in sorted(p for p in folder.iterdir() if p.suffix.lower() == ".nfo" and p.is_file()):
        found = dates.from_nfo(nfo.decode(path.read_bytes()), pretime)
        if found:
            best = (found, "nfo")
            break
    if best is None or best[0].day is None:
        tagged = _tag_date(folder)
        if tagged and (best is None or _precision(tagged) > _precision(best[0])):
            best = (tagged, "tag")
    if best is None:
        year = names.parse(folder.name).year
        if year:
            best = (dates.ReleaseDate(year), "name")
    return (str(best[0]), best[1]) if best else None


def _precision(value: dates.ReleaseDate) -> int:
    return (value.month is not None) + (value.day is not None)


def _tag_date(folder: Path) -> dates.ReleaseDate | None:
    try:
        import mutagen
    except ImportError:  # pragma: no cover
        return None
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in AUDIO_EXTS:
            continue
        try:
            audio = mutagen.File(path, easy=True)
        except Exception:
            return None
        if not audio:
            return None
        for key in ("releasedate", "originaldate", "date"):
            values = audio.get(key) if key in getattr(audio, "keys", lambda: [])() else None
            if values:
                found = dates.from_tag(str(values[0]))
                if found:
                    return found
        return None
    return None


COVER_EXTS = {".jpg", ".jpeg", ".png"}


def cover_file(folder: Path) -> Path | None:
    """The release's cover picture: a scene "00-…" JPG first, else the largest picture in the folder."""
    try:
        pictures = [p for p in folder.iterdir() if p.suffix.lower() in COVER_EXTS and p.is_file()]
    except OSError:
        return None
    if not pictures:
        return None
    named = [p for p in pictures if any(w in p.name.lower() for w in ("front", "cover", "folder"))]
    scene = [p for p in pictures if p.name.startswith("00")]
    return max(named or scene or pictures, key=lambda p: p.stat().st_size)


THUMB_SIZE = 300  # px; about 15 KB a cover, so even 10,000 covers stay near 150 MB


def thumbnail(picture: Path, size: int = THUMB_SIZE) -> bytes | None:
    """A small JPEG of a cover for the library grid, or None for a picture Pillow cannot read."""
    import io

    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True  # a cut-off scene JPG still gives a usable preview
    try:
        with Image.open(picture) as image:
            image.draft("RGB", (size * 2, size * 2))  # JPEG: decode at reduced scale, much faster
            image = image.convert("RGB")
            image.thumbnail((size, size), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.save(out, "JPEG", quality=78, optimize=True, progressive=True)
            return out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = False


FILE_KINDS = {".nfo": N_("Info"), ".sfv": N_("Checksums"), ".m3u": N_("Playlist"), ".m3u8": N_("Playlist"),
              ".jpg": N_("Picture"), ".jpeg": N_("Picture"), ".png": N_("Picture"), ".srr": "SRR",
              ".cue": N_("Cue sheet"), ".log": N_("Rip log")}


def file_list(folder: Path) -> list[dict]:
    """Every file of a release folder, subfolders (CD1, CD2) included; hidden files and folders
    that are no part of the release (an old script's backup folder) are left out."""
    out = []
    skip = set(foreign_dirs(folder))
    for path in sorted(folder.rglob("*"), key=lambda p: str(p).lower()):
        rel = path.relative_to(folder)
        if any(part.startswith(".") for part in rel.parts) or rel.parts[0] in skip or not path.is_file():
            continue
        ext = path.suffix.lower()
        out.append({"name": rel.as_posix(), "size": path.stat().st_size,
                    "kind": "Audio" if ext in AUDIO_EXTS else FILE_KINDS.get(ext, "Other")})
    return out


def title_from_filename(stem: str, artist: str | None = None, group: str | None = None) -> str:
    """"03-nordlicht-eiskalt_und_still-grp" -> "Eiskalt und still"."""
    parts = [p for p in stem.split("-") if p]
    if parts and parts[0].isdigit():
        parts = parts[1:]
    if artist and len(parts) > 1 and parts[0].lower() == artist.lower():
        parts = parts[1:]
    if group and len(parts) > 1 and parts[-1].lower() == group.lower():
        parts = parts[:-1]
    text = " - ".join(parts).replace("_", " ").strip() or stem
    return text[:1].upper() + text[1:]


def tracklist(folder: Path, artist: str | None = None, group: str | None = None) -> list[dict]:
    """The audio files with number, title, length and bitrate from their tags (empty values when unreadable)."""
    try:
        import mutagen
    except ImportError:  # pragma: no cover
        mutagen = None
    tracks = []
    skip = set(foreign_dirs(folder))  # old copies in a backup folder are no tracks of the release
    for path in sorted(p for p in folder.rglob("*") if p.suffix.lower() in AUDIO_EXTS and p.is_file()
                       and p.relative_to(folder).parts[0] not in skip):
        entry = {"file": path.relative_to(folder).as_posix(), "size": path.stat().st_size,
                 "number": "", "title": "", "artist": "", "length": 0, "bitrate": 0}
        try:
            audio = mutagen.File(path, easy=True) if mutagen else None
        except Exception:
            audio = None
        if audio is not None:
            info = getattr(audio, "info", None)
            entry["length"] = int(getattr(info, "length", 0) or 0)
            entry["bitrate"] = int((getattr(info, "bitrate", 0) or 0) / 1000)
            tags = audio.tags or {}
            pick = lambda key: str((tags.get(key) or [""])[0]).strip()
            entry["number"] = pick("tracknumber").split("/")[0]
            entry["title"] = pick("title")
            entry["artist"] = pick("artist")
        if not entry["title"]:
            entry["title"] = title_from_filename(path.stem, artist, group)
        if not entry["number"]:
            entry["number"] = path.name.split("-")[0] if path.name[:2].isdigit() else ""
        tracks.append(entry)
    return tracks
