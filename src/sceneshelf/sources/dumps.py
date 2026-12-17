"""Stream MySQL dumps (predataba.se ``predb.sql[.gz]`` and ``nfosdb.sql.gz``).

The files are huge (the NFO pack is ~14 GB compressed), so nothing is loaded
into memory: the dump is read in chunks and complete rows are picked out with a
compiled regular expression, which runs at C speed.

* ``predb``: ``(id, section, rlsname, grp, status, reason, network, ctime, size, files, genre)``
* ``nfosdb``: ``(id, predbid, filename, data)`` where ``data`` is a hex blob in
  MySQL ``COMPRESS()`` format: 4-byte little-endian length + zlib stream.

Older pre lists only fill gaps ("oldpre"): MySQL dumps of other pre databases, whose
columns are read from their ``CREATE TABLE`` (such as ``name, timestamp, section, ...``),
and day lists as CSV, one ``date;name;section;...`` per line.

nZEDb's daily lists ("nzedb") come as one ZIP of gzip CSV files, one per day, with the time its
IRC bot saw each pre. They add missing pres and give exact times.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import re
import logging
import struct
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from ..predb import timefix
from ..scene.names import in_sections, music_section

log = logging.getLogger(__name__)
CHUNK = 8 * 1024 * 1024
MAX_TAIL = 64 * 1024 * 1024
ProgressFn = Callable[[int, int], None]

_STR = rb"'((?:[^'\\]|\\.)*)'"
_OPT_STR = rb"(NULL|'(?:[^'\\]|\\.)*')"
_NUM = rb"(-?\d+(?:\.\d+)?)"
_OPT_NUM = rb"(NULL|-?\d+(?:\.\d+)?)"
PREDB_ROW = re.compile(
    rb"\((\d+)," + _STR + rb"," + _STR + rb"," + _STR + rb"," + _NUM + rb"," + _OPT_STR + rb","
    + _OPT_STR + rb"," + _NUM + rb"," + _OPT_NUM + rb"," + _OPT_NUM + rb"," + _OPT_STR + rb"\)",
    re.S,
)
NFOSDB_ROW = re.compile(rb"\((\d+),(\d+)," + _OPT_STR + rb",0x([0-9A-Fa-f]*)\)", re.S)
# nfodb.sql (the newer NFO set) keeps each NFO as base64 text instead of a compressed blob.
NFODB_ROW = re.compile(rb"\((\d+),(\d+)," + _OPT_STR + rb",'([A-Za-z0-9+/=\\n\\r]*)'\)", re.S)
_ESCAPES = {b"0": b"\x00", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"Z": b"\x1a", b"b": b"\x08"}
_ESCAPE_RE = re.compile(rb"\\(.)", re.S)


def open_dump(path: Path) -> tuple[BinaryIO, int]:
    """Open a dump, gzip or plain. Returns the stream and the on-disk size."""
    size = path.stat().st_size
    raw = path.open("rb")
    magic = raw.read(2)
    raw.seek(0)
    if magic == b"\x1f\x8b":
        return gzip.GzipFile(fileobj=raw), size  # type: ignore[return-value]
    return raw, size


def _position(stream: BinaryIO) -> int:
    inner = getattr(stream, "fileobj", None)
    return (inner or stream).tell()


def unescape(raw: bytes | None) -> str | None:
    """MySQL string literal (with or without quotes, or ``NULL``) to text."""
    if raw is None or raw == b"NULL":
        return None
    if raw[:1] == b"'" and raw[-1:] == b"'":
        raw = raw[1:-1]
    if b"\\" in raw:
        raw = _ESCAPE_RE.sub(lambda m: _ESCAPES.get(m.group(1), m.group(1)), raw)
    return raw.decode("utf-8", errors="replace")


def _opt_int(raw: bytes) -> int | None:
    return None if raw == b"NULL" else int(float(raw))


def iter_rows(stream: BinaryIO, pattern: re.Pattern, progress: ProgressFn | None = None,
              total: int = 0, start: int = 0, on_chunk: Callable[[int], None] | None = None) -> Iterator[re.Match]:
    """Yield regex matches of complete rows, chunk by chunk.

    A row cut by a chunk boundary does not match yet (its closing parenthesis
    is missing), so the unmatched tail is carried over to the next chunk.

    ``start`` skips that many (uncompressed) bytes without parsing them, to pick
    up an import where it stopped. After each chunk ``on_chunk`` gets the offset
    up to which every row has been yielded: a safe place to start again.
    """
    consumed = 0
    while consumed < start:
        skipped = stream.read(min(CHUNK, start - consumed))
        if not skipped:
            return
        consumed += len(skipped)
        if progress:
            progress(_position(stream), total)
    tail = b""
    while True:
        chunk = stream.read(CHUNK)
        if progress:
            progress(_position(stream), total)
        if not chunk:
            return
        base = consumed - len(tail)
        consumed += len(chunk)
        buf = tail + chunk
        last = 0
        for match in pattern.finditer(buf):
            last = match.end()
            yield match
        tail = buf[last:] if last else buf[-MAX_TAIL:]
        if on_chunk:
            on_chunk(base + len(buf) - len(tail))


def mysql_uncompress(blob: bytes) -> bytes:
    if len(blob) < 5:
        return b""
    (length,) = struct.unpack_from("<I", blob)
    return zlib.decompress(blob[4:])[:length]


@dataclass(slots=True)
class PreRow:
    id: int
    section: str
    filed_as: str  # predataba.se's own section
    name: str
    group: str
    nuked: bool
    reason: str | None
    pretime: int
    size: int | None
    files: int | None
    genre: str | None


def iter_predb(path: Path, sections: set[str], progress: ProgressFn | None = None, start: int = 0,
               on_chunk: Callable[[int], None] | None = None) -> Iterator[PreRow]:
    wanted = {s.upper() for s in sections}
    stream, total = open_dump(path)
    with stream:
        for m in iter_rows(stream, PREDB_ROW, progress, total, start, on_chunk):
            filed_as = unescape(m.group(2)) or ""
            section = music_section(filed_as, unescape(m.group(3)) or "")
            if not in_sections(section, wanted):
                continue
            yield PreRow(
                id=int(m.group(1)),
                section=section,
                filed_as=filed_as,
                name=unescape(m.group(3)) or "",
                group=unescape(m.group(4)) or "",
                nuked=float(m.group(5)) != 0,
                reason=unescape(m.group(6)),
                pretime=int(float(m.group(8))),
                size=_opt_int(m.group(9)),
                files=_opt_int(m.group(10)),
                genre=unescape(m.group(11)),
            )


def iter_nfos(path: Path, wanted: Callable[[int], bool], progress: ProgressFn | None = None, start: int = 0,
              on_chunk: Callable[[int], None] | None = None) -> Iterator[tuple[int, str, bytes]]:
    """Yield ``(predb id, filename, nfo bytes)`` for ids where ``wanted(id)``.

    Reads both NFO packs: ``nfosdb.sql`` (compressed blobs) and ``nfodb.sql`` (base64).
    """
    base64_rows = nfo_format(path) == "nfodb"
    stream, total = open_dump(path)
    with stream:
        for m in iter_rows(stream, NFODB_ROW if base64_rows else NFOSDB_ROW, progress, total, start, on_chunk):
            predb_id = int(m.group(2))
            if not wanted(predb_id):
                continue
            try:
                if base64_rows:
                    data = base64.b64decode(m.group(4).replace(b"\\n", b"").replace(b"\\r", b""))
                else:
                    data = mysql_uncompress(bytes.fromhex(m.group(4).decode()))
            except (zlib.error, ValueError, binascii.Error):
                continue
            yield predb_id, unescape(m.group(3)) or "", data


FILES_ROW = re.compile(rb"\((\d+),(\d+)," + _STR + rb",(\d+)\)", re.S)


def iter_files(path: Path, wanted: Callable[[int], bool], progress: ProgressFn | None = None, start: int = 0,
               on_chunk: Callable[[int], None] | None = None) -> Iterator[tuple[int, str, int]]:
    """Yield ``(predb id, file name, size in bytes)`` from files.sql for ids where ``wanted(id)``."""
    stream, total = open_dump(path)
    with stream:
        for m in iter_rows(stream, FILES_ROW, progress, total, start, on_chunk):
            predb_id = int(m.group(2))
            if wanted(predb_id):
                yield predb_id, unescape(m.group(3)) or "", int(m.group(4))


NUKE_ROW = re.compile(rb"\((\d+),(\d+)," + _STR + rb"," + _OPT_STR + rb"," + _OPT_NUM + rb",(-?\d+)\)", re.S)


@dataclass(slots=True)
class NukeRow:
    id: int
    predb_id: int
    status: int  # 1 nuke, 0 unnuke, 3 modnuke, 2 delpre, 4 undelpre
    reason: str
    network: str | None
    ctime: int | None


def iter_nukes(path: Path, wanted: Callable[[int], bool], progress: ProgressFn | None = None) -> Iterator[NukeRow]:
    """Yield the rows of nukehistory.sql for predb ids where ``wanted(id)``.

    The meaning of ``status`` is not documented; it follows from the data: 1 comes with
    nuke reasons ("bad.audio_get.rerip"), 0 follows a 1 and lifts it ("get.dirfix"), 3
    replaces a reason, 2 comes with "p2p" or "spam" (the pre was deleted), 4 with "real".
    """
    stream, total = open_dump(path)
    with stream:
        for m in iter_rows(stream, NUKE_ROW, progress, total, 0, None):
            predb_id = int(m.group(2))
            if wanted(predb_id):
                yield NukeRow(int(m.group(1)), predb_id, int(m.group(6)), unescape(m.group(3)) or "",
                              unescape(m.group(4)) if m.group(4) != b"NULL" else None, _opt_int(m.group(5)))


KINDS = {"predb": "predb", "nfosdb": "nfo", "nfodb": "nfo", "files": "files", "nukehistory": "nukes"}


def dump_kind(path: Path) -> str | None:
    """What a dump file is: "predb", "nfo", "files", "nukes", "oldpre", "nzedb" or None (not used)."""
    if path.suffix.lower() == ".zip":
        return zip_kind(path)
    stream, _ = open_dump(path)
    with stream:
        head = stream.read(256 * 1024)
    return _kind_in(head)


def sniff_kind(head: bytes) -> str | None:
    """The kind of a dump from its first bytes (plain or gzip), before it is saved anywhere."""
    if head[:2] == b"\x1f\x8b":
        try:
            head = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(head, 256 * 1024)
        except zlib.error:
            return None
    return _kind_in(head)


def _kind_in(head: bytes) -> str | None:
    if _DAY_LINE.search(head[:64 * 1024]):
        return "oldpre"
    table = _table_in(head)
    if table and _old_columns(head, table):
        return "oldpre"
    return KINDS.get(table or "")


# -- nZEDb's daily lists ----------------------------------------------------------------
NZEDB_FILE = re.compile(r"(?:^|/)(\d+)_predb_dump\.csv\.gz$")
# Only what its bot saw on the pre channel carries the pre time; its other sources (such as
# "srrdb") give the day nZEDb got the release.
NZEDB_PRE = b"'#pre@corrupt'"
NZEDB_DAY_MAX = 64 * 1024 * 1024  # a day's list is well under a megabyte


def _nzedb_files(archive: zipfile.ZipFile) -> list[str]:
    found = [(int(m.group(1)), name) for name in archive.namelist() if (m := NZEDB_FILE.search(name))]
    return [name for _, name in sorted(found)]


def zip_kind(source: Path | BinaryIO) -> str | None:
    """"nzedb" for a ZIP that holds nZEDb's daily lists, such as GitHub's download of them."""
    try:
        with zipfile.ZipFile(source) as archive:
            return "nzedb" if _nzedb_files(archive) else None
    except (OSError, zipfile.BadZipFile):
        return None


def iter_nzedb(path: Path, sections: set[str], progress: ProgressFn | None = None) -> Iterator[OldPre]:
    """The pres of nZEDb's daily lists in the wanted sections, oldest list first, times in UTC."""
    wanted = {s.upper() for s in sections}
    with zipfile.ZipFile(path) as archive:
        names = _nzedb_files(archive)
        for done, member in enumerate(names, 1):
            try:
                with archive.open(member) as packed, gzip.GzipFile(fileobj=packed) as day:
                    data = day.read(NZEDB_DAY_MAX)
            except (OSError, EOFError, zlib.error, zipfile.BadZipFile) as exc:
                log.warning("%s: %s is damaged and left out: %s", path.name, member, exc)
                continue
            for line in data.split(b"\r\n"):
                fields = line.split(b"\t\t")
                if len(fields) < 10 or fields[9] != NZEDB_PRE:
                    continue
                name = unescape(fields[0]) or ""
                cleaned = clean_name(name)
                if not cleaned or cleaned[0] != name or "-" not in name:
                    continue
                category = "" if fields[7] == b"\\N" else unescape(fields[7]) or ""
                section = music_section(category, name)
                pretime = timefix.nzedb_utc(unescape(fields[8]) or "")
                if pretime and in_sections(section, wanted):
                    size = (unescape(fields[2]) or "").upper()
                    yield OldPre(name, section, _group(name), pretime, True,
                                 size=_number(size[:-2]) if size.endswith("MB") else None)
            if progress:
                progress(done, len(names))


# -- older pre lists -------------------------------------------------------------------
_FIELD = rb"(NULL|'(?:[^'\\]|\\.)*'|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)"
_DAY_LINE = re.compile(rb"^(\d{4}-\d{2}-\d{2});([^;\r\n]+);([A-Za-z][^;\r\n]*)(?:;[^\r\n]*)?\r?\n", re.M)
NAME_COLUMNS = ("name", "rlsname", "release", "releasename", "dirname", "title")
TIME_COLUMNS = ("timestamp", "pretime", "unixtime", "time", "ctime", "pred", "date", "datetime", "added")
SECTION_COLUMNS = ("section", "type", "category", "cat")


def _old_columns(head: bytes, table: str) -> list[str] | None:
    """The columns of another pre database's table, if it has a name and a time (not predataba.se's)."""
    m = re.search(rb"CREATE TABLE `?" + re.escape(table.encode()) + rb"`?\s*\((.*?)\n\)", head, re.S)
    if not m:
        return None
    columns = [c.decode().lower() for c in re.findall(rb"^\s*`(\w+)`", m.group(1), re.M)]
    if "rlsname" in columns and "ctime" in columns:
        return None  # predataba.se's own pre list
    if any(c in columns for c in NAME_COLUMNS) and any(c in columns for c in TIME_COLUMNS):
        return columns
    return None


@dataclass(slots=True)
class OldPre:
    name: str
    section: str
    group: str | None
    pretime: int
    exact: bool  # False: only the day is known (noon UTC stands for it)
    size: float | None = None
    files: int | None = None
    nuked: bool = False
    reason: str | None = None
    genre: str | None = None


_IRC_CODES = re.compile(r"[\x00-\x1f\x7f]")
_BLANK = re.compile(r"\s")
_CUT = re.compile(r"-(?:19|20)\d\d$")


def clean_name(raw: str) -> tuple[str, str | None] | None:
    """A pre bot's name as the scene name and the genre it may carry, or None if it is no scene name.

    nZEDb's list keeps a few IRC leftovers: colour codes, and a genre after " ]-[" in some channels.
    """
    name = _IRC_CODES.sub("", raw).strip()
    genre = None
    if " ]-[" in name:
        name, genre = (part.strip() for part in name.split(" ]-[", 1))
    if not name or _BLANK.search(name):
        return None
    return name, genre or None


def _group(name: str) -> str | None:
    return name.rsplit("-", 1)[1] if "-" in name else None


def _noon(day: str) -> int | None:
    try:
        moment = datetime.strptime(day, "%Y-%m-%d").replace(hour=12, tzinfo=timezone.utc)
    except ValueError:
        return None  # "0000-00-00"
    return int(moment.timestamp()) if moment.year >= 1980 else None  # 1970-01-01: no date


def _time(raw: str | None) -> tuple[int, bool] | None:
    if not raw:
        return None
    if raw.isdigit():
        return (int(raw), True) if int(raw) >= 315532800 else None  # before 1980: no time
    try:
        moment = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return int(moment.timestamp()), True
    except ValueError:
        noon = _noon(raw[:10])
        return (noon, False) if noon else None


def _first(row: dict, names: tuple[str, ...]) -> str | None:
    return next((row[c] for c in names if row.get(c) not in (None, "")), None)


def _number(raw: str | None) -> float | None:
    try:
        value = float(raw) if raw else 0
    except ValueError:
        return None
    return value if value > 0 else None


def is_day_list(path: Path) -> bool:
    stream, _ = open_dump(path)
    with stream:
        return bool(_DAY_LINE.search(stream.read(64 * 1024)))


NAME_YEAR = re.compile(r"-((?:19|20)\d\d)-[^-]*$")


def name_year(name: str) -> int | None:
    """The year a scene name carries before its group ("...-WEB-2014-GRP"), if any."""
    m = NAME_YEAR.search(name)
    return int(m.group(1)) if m else None


def iter_old_pres(path: Path, sections: set[str], progress: ProgressFn | None = None, start: int = 0,
                  on_chunk: Callable[[int], None] | None = None) -> Iterator[OldPre]:
    """The pres of another pre database's dump or of a day list, in the wanted sections."""
    wanted = {s.upper() for s in sections}
    stream, total = open_dump(path)
    with stream:
        head = stream.read(256 * 1024)
        stream.seek(0)
        table = _table_in(head)
        columns = _old_columns(head, table) if table and not _DAY_LINE.search(head[:64 * 1024]) else None
        if columns is None:
            for m in iter_rows(stream, _DAY_LINE, progress, total, start, on_chunk):
                cleaned = clean_name(unescape(m.group(2)) or "")
                section = music_section(unescape(m.group(3)) or "", cleaned[0] if cleaned else "")
                noon = _noon(m.group(1).decode())
                # nZEDb's list cuts some names before the group ("...-CD-FLAC-1998"): no scene name.
                if cleaned and noon and in_sections(section, wanted) and not _CUT.search(cleaned[0]):
                    yield OldPre(cleaned[0], section, _group(cleaned[0]), noon, False, genre=cleaned[1])
            return
        row_re = re.compile(rb"\(" + rb",".join([_FIELD] * len(columns)) + rb"\)", re.S)
        for m in iter_rows(stream, row_re, progress, total, start, on_chunk):
            row = dict(zip(columns, (unescape(v) for v in m.groups())))
            cleaned = clean_name(_first(row, NAME_COLUMNS) or "")
            section = music_section(_first(row, SECTION_COLUMNS) or "", cleaned[0] if cleaned else "")
            when = _time(_first(row, TIME_COLUMNS))
            if not cleaned or not when or not in_sections(section, wanted):
                continue
            name = cleaned[0]
            nuke = (row.get("nuked") or row.get("nuke") or row.get("status") or "").lower()
            yield OldPre(name, section, row.get("grp") or row.get("group") or _group(name), when[0], when[1],
                         size=_number(row.get("size")), files=int(_number(row.get("files")) or 0) or None,
                         nuked=nuke not in ("", "0", "no", "unnuked"), reason=row.get("reason") or None,
                         genre=row.get("genre") or cleaned[1])


def nfo_format(path: Path) -> str:
    return "nfodb" if _table_name(path) == "nfodb" else "nfosdb"


def _table_name(path: Path) -> str | None:
    stream, _ = open_dump(path)
    with stream:
        head = stream.read(256 * 1024)
    return _table_in(head)


def _table_in(head: bytes) -> str | None:
    m = re.search(rb"CREATE TABLE `?(\w+)`?", head) or re.search(rb"INSERT INTO `?(\w+)`?", head)
    return m.group(1).decode() if m else None


class IdSet:
    """Compact set of non-negative ints (a bitmap; 15M ids need under 2 MB)."""

    def __init__(self) -> None:
        self._bits = bytearray()

    def add(self, value: int) -> None:
        byte = value >> 3
        if byte >= len(self._bits):
            self._bits.extend(b"\x00" * (byte - len(self._bits) + 1 + 65536))
        self._bits[byte] |= 1 << (value & 7)

    def __contains__(self, value: int) -> bool:
        byte = value >> 3
        return byte < len(self._bits) and bool(self._bits[byte] & (1 << (value & 7)))

    def __call__(self, value: int) -> bool:
        return value in self
