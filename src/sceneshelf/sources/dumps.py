"""Stream MySQL dumps (predataba.se ``predb.sql[.gz]`` and ``nfosdb.sql.gz``).

The files are huge (the NFO pack is ~14 GB compressed), so nothing is loaded
into memory: the dump is read in chunks and complete rows are picked out with a
compiled regular expression, which runs at C speed.

* ``predb``: ``(id, section, rlsname, grp, status, reason, network, ctime, size, files, genre)``
* ``nfosdb``: ``(id, predbid, filename, data)`` where ``data`` is a hex blob in
  MySQL ``COMPRESS()`` format: 4-byte little-endian length + zlib stream.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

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
    wanted = {s.upper().encode() for s in sections}
    stream, total = open_dump(path)
    with stream:
        for m in iter_rows(stream, PREDB_ROW, progress, total, start, on_chunk):
            # "MP3" also keeps sub-sections such as "MP3-WEB".
            if m.group(2).upper().split(b"-", 1)[0] not in wanted and m.group(2).upper() not in wanted:
                continue
            yield PreRow(
                id=int(m.group(1)),
                section=m.group(2).decode().upper(),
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
    """What a predataba.se dump file is, from its table: "predb", "nfo", "files", "nukes" or None (not used)."""
    return KINDS.get(_table_name(path) or "")


def sniff_kind(head: bytes) -> str | None:
    """The kind of a dump from its first bytes (plain or gzip), before it is saved anywhere."""
    if head[:2] == b"\x1f\x8b":
        try:
            head = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(head, 256 * 1024)
        except zlib.error:
            return None
    return KINDS.get(_table_in(head) or "")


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
