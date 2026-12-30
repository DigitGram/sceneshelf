"""Read and write SRR files (the ReScene container srrdb.com serves).

An SRR is a sequence of RAR-style blocks::

    HEAD_CRC(2) HEAD_TYPE(1) HEAD_FLAGS(2) HEAD_SIZE(2) [ADD_SIZE(4) if flags & 0x8000]

Music releases are not packed, so their SRRs hold an SRR header block and one
"stored file" block per small file (.sfv, .nfo, .m3u, .jpg, and .srs track
signatures). RAR blocks, if present, are skipped: SceneShelf only needs the
stored files.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass
from pathlib import Path

from ..i18n import _

SRR_HEADER = 0x69
SRR_STORED_FILE = 0x6A
LONG_BLOCK = 0x8000
APP_NAME_PRESENT = 0x0001


class SrrError(ValueError):
    pass


@dataclass(slots=True)
class StoredFile:
    name: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(slots=True)
class Srr:
    app_name: str
    stored: list[StoredFile]
    path: Path | None = None  # where read_file() found it

    def get(self, name: str) -> StoredFile | None:
        low = name.lower()
        for item in self.stored:
            if item.name.lower() == low or item.name.lower().rsplit("/", 1)[-1] == low:
                return item
        return None

    def by_extension(self, ext: str) -> list[StoredFile]:
        return [s for s in self.stored if s.name.lower().endswith(ext.lower())]


def read(data: bytes) -> Srr:
    stream = io.BytesIO(data)
    app_name = ""
    stored: list[StoredFile] = []
    first = True
    while True:
        head = stream.read(7)
        if not head:
            break
        if len(head) < 7:
            raise SrrError(_("truncated block header"))
        _crc, kind, flags, size = struct.unpack("<HBHH", head)
        if first and kind != SRR_HEADER:
            raise SrrError(_("not an SRR file"))
        first = False
        if size < 7:
            raise SrrError(_("invalid block size"))
        rest = stream.read(size - 7)
        if len(rest) < size - 7:
            raise SrrError(_("truncated block"))
        if kind == SRR_HEADER:
            if flags & APP_NAME_PRESENT and len(rest) >= 2:
                (length,) = struct.unpack_from("<H", rest)
                app_name = rest[2 : 2 + length].decode("utf-8", errors="replace")
        elif kind == SRR_STORED_FILE:
            (add_size, length) = struct.unpack_from("<IH", rest)
            name = rest[6 : 6 + length].decode("utf-8", errors="replace")
            payload = stream.read(add_size)
            if len(payload) < add_size:
                raise SrrError(_("truncated stored file %(name)s", name=name))
            stored.append(StoredFile(name.replace("\\", "/"), payload))
        # OSO hashes, padding, RAR volume markers and RAR headers carry no data
        # we need. RAR file headers keep ADD_SIZE but the packed data is
        # stripped from SRRs, so only the header is skipped.
    if first:  # an empty file
        raise SrrError(_("not an SRR file"))
    return Srr(app_name, stored)


def read_file(path: Path) -> Srr:
    container = read(path.read_bytes())
    container.path = path
    return container


def _stored_block(item: StoredFile) -> bytes:
    encoded = item.name.replace("\\", "/").encode()
    size = 7 + 4 + 2 + len(encoded)
    return (struct.pack("<HBHH", 0x6A6A, SRR_STORED_FILE, LONG_BLOCK, size)
            + struct.pack("<IH", len(item.data), len(encoded)) + encoded + item.data)


def put(data: bytes, item: StoredFile) -> bytes:
    """The SRR ``data`` with ``item`` stored in it (replacing a stored file of that name).

    Every other block stays byte for byte, so srrdb's SRR keeps all it had.
    """
    read(data)  # refuse anything that is not a whole SRR
    low = item.name.lower()
    out, pos, insert_at = bytearray(), 0, None
    while pos < len(data):
        _crc, kind, _flags, size = struct.unpack_from("<HBHH", data, pos)
        end = pos + size
        if kind == SRR_STORED_FILE:
            add_size, length = struct.unpack_from("<IH", data, pos + 7)
            end += add_size
            if data[pos + 13:pos + 13 + length].decode("utf-8", "replace").replace("\\", "/").lower() == low:
                insert_at = len(out)  # the new one takes its place
                pos = end
                continue
        out += data[pos:end]
        if kind in (SRR_HEADER, SRR_STORED_FILE):
            insert_at = len(out)
        pos = end
    out[insert_at:insert_at] = _stored_block(item)
    return bytes(out)


def write(stored: list[StoredFile], app_name: str) -> bytes:
    out = io.BytesIO()
    name = app_name.encode()
    out.write(struct.pack("<HBHH", 0x6969, SRR_HEADER, APP_NAME_PRESENT, 7 + 2 + len(name)))
    out.write(struct.pack("<H", len(name)) + name)
    for item in stored:
        out.write(_stored_block(item))
    return out.getvalue()
