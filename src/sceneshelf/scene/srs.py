"""MP3 SRS files: the tags of a track, so a retagged file can be restored bit for bit.

The format is the one pyReScene's ReSample writes for music (MIT licence,
https://github.com/srrDB/pyrescene) and srrdb.com stores inside music SRRs.
An MP3 SRS is the track itself with its audio data swapped for two small blocks::

    [ID3v2 ...]  SRSF(file name, size, CRC32)  SRST(audio length, first 256 bytes)  [APE] [Lyrics3] [ID3v1]

Every tag block is kept byte for byte. To restore a track, the audio data of the
local file goes back where the SRS blocks are; the result must match the CRC32
in the SRSF block, otherwise nothing is written.

After the SRST block comes an SRSP block with the track's acoustic fingerprint,
made by Chromaprint's ``fpcalc`` exactly as pyReScene calls it. Restoring tags
does not need it; when ``fpcalc`` is missing the block is left out, as pyReScene
does too.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import BinaryIO

from ..i18n import _

SIG_SIZE = 256
APP_NAME = "SceneShelf ReSample"
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<L")
_U64 = struct.Struct("<Q")
_BIG_FILE = 0x4
_BIG_TRACK_NUMBER = 0x8
_FILE_FLAGS = 0x1 | 0x2  # pyReScene's defaults: SIMPLE_BLOCK_FIX | ATTACHMENTS_REMOVED


class SrsError(ValueError):
    pass


@dataclass(slots=True)
class Block:
    kind: str  # ID3, TAG, LYRICS200, LYRICS, APE1000, APE2000, MP3, or SRSF/SRST/SRSP in an SRS
    start: int
    size: int


@dataclass(slots=True)
class Srs:
    name: str
    size: int
    crc32: int
    data_length: int
    signature: bytes
    app_name: str = ""
    duration: int | None = None  # seconds, from the SRSP block
    fingerprint: bytes = b""  # Chromaprint, as fpcalc prints it
    # The SRS in order, with ``None`` where the audio data goes back.
    parts: list[bytes | None] = field(default_factory=list, repr=False)


def _id3_size(raw: bytes) -> int:
    value = 0
    for byte in raw[:4]:
        value = value * 128 + (byte & 0x7F)
    return value


def layout(stream: BinaryIO) -> list[Block]:
    """The blocks of an MP3 (or MP3 SRS) file in file order."""
    stream.seek(0, os.SEEK_END)
    length = stream.tell()
    blocks: list[Block] = []
    begin = 0
    while True:  # one or more ID3v2 tags at the start
        stream.seek(begin)
        head = stream.read(10)
        if len(head) < 10 or head[:3] != b"ID3":
            break
        size = 10 + _id3_size(head[6:10])
        blocks.append(Block("ID3", begin, size))
        begin += size
    end = length
    if length >= 128:
        stream.seek(length - 128)
        if stream.read(3) == b"TAG":
            blocks.append(Block("TAG", length - 128, 128))
            end = length - 128
    if end >= 15:
        stream.seek(end - 15)
        footer = stream.read(15)
        if footer[6:] == b"LYRICS200" and footer[:6].isdigit():
            size = int(footer[:6]) + 15
            blocks.append(Block("LYRICS200", end - size, size))
            end -= size
    if end >= 9:
        stream.seek(end - 9)
        if stream.read(9) == b"LYRICSEND":
            stream.seek(max(0, end - 5100))
            chunk = stream.read(end - max(0, end - 5100))
            index = chunk.find(b"LYRICSBEGIN")
            if index == -1:
                raise SrsError(_("Lyrics3 tag without its start"))
            start = end - len(chunk) + index
            blocks.append(Block("LYRICS", start, end - start))
            end = start
    if end >= 32:
        stream.seek(end - 32)
        if stream.read(8) == b"APETAGEX":
            version, size = _U32.unpack(stream.read(4))[0], _U32.unpack(stream.read(4))[0]
            start = end - size - (32 if version == 2000 else 0)
            blocks.append(Block(f"APE{version}", start, end - start))
            end = start
    if end < begin:
        raise SrsError(_("tags overlap; not a usable MP3"))
    stream.seek(begin)
    marker = stream.read(4)
    if marker[:3] == b"SRS":
        pos = begin
        while pos < end:
            stream.seek(pos)
            raw = stream.read(8)
            if len(raw) < 8:
                raise SrsError(_("truncated SRS block"))
            size = _U32.unpack(raw[4:])[0]
            if size < 8 or pos + size > end:
                raise SrsError(_("broken SRS block"))
            blocks.append(Block(raw[:4].decode("ascii", "replace"), pos, size))
            pos += size
    else:
        if len(marker) < 2 or (_U16.unpack(marker[1::-1])[0] & 0xFFE0) != 0xFFE0:
            # pyReScene finds a later ID3v2 tag here; SceneShelf leaves such files alone.
            raise SrsError(_("audio does not start with an MP3 frame"))
        blocks.append(Block("MP3", begin, end - begin))
    blocks.sort(key=lambda b: b.start)
    return blocks


def _read(stream: BinaryIO, block: Block, offset: int = 0, size: int | None = None) -> bytes:
    stream.seek(block.start + offset)
    return stream.read(block.size - offset if size is None else size)


def _file_block(name: str, size: int, crc32: int) -> bytes:
    app, fname = APP_NAME.encode(), os.path.basename(name).encode("utf-8")
    body = (_U16.pack(_FILE_FLAGS) + _U16.pack(len(app)) + app + _U16.pack(len(fname)) + fname
            + _U64.pack(size) + _U32.pack(crc32 & 0xFFFFFFFF))
    return b"SRSF" + _U32.pack(8 + len(body)) + body


def _track_block(data_length: int, signature: bytes) -> bytes:
    big = data_length >= 2**32
    body = (_U16.pack(_BIG_FILE if big else 0) + _U16.pack(1)
            + (_U64 if big else _U32).pack(data_length) + _U64.pack(0)
            + _U16.pack(len(signature)) + signature)
    return b"SRST" + _U32.pack(8 + len(body)) + body


FPCALC_SECONDS = 120  # pyReScene fingerprints the first two minutes


def _run_fpcalc(args: list[str], data: bytes | None = None) -> tuple[int, bytes] | None:
    try:
        done = subprocess.run(args, input=data, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    duration, fp = None, b""
    for line in done.stdout.splitlines():
        if line.startswith(b"DURATION="):
            try:
                duration = int(float(line[9:]))
            except ValueError:
                return None
        elif line.startswith(b"FINGERPRINT="):
            fp = line[12:].strip()
    return (duration, fp) if duration is not None and fp else None


def fingerprint(path: str | os.PathLike) -> tuple[int, bytes] | None:
    """(duration, Chromaprint fingerprint) via fpcalc, or None when fpcalc is missing or fails.

    Like pyReScene, a track whose tags confuse the decoder is tried again with its
    bare audio data, here piped to fpcalc so no temporary file is needed.
    """
    exe = shutil.which("fpcalc")
    if exe is None:
        return None
    found = _run_fpcalc([exe, "-length", str(FPCALC_SECONDS), os.fspath(path)])
    if found is None:
        try:
            with open(path, "rb") as stream:
                audio = next(b for b in layout(stream) if b.kind == "MP3")
                data = _read(stream, audio)
        except (OSError, SrsError, StopIteration):
            return None
        found = _run_fpcalc([exe, "-length", str(FPCALC_SECONDS), "-format", "mp3", "-"], data)
    return found


def has_fpcalc() -> bool:
    return shutil.which("fpcalc") is not None


def _print_block(duration: int, fp: bytes) -> bytes:
    return b"SRSP" + _U32.pack(16 + len(fp)) + _U32.pack(duration) + _U32.pack(len(fp)) + fp


def create_mp3(path: str | os.PathLike, with_fingerprint: bool = True) -> bytes:
    """The SRS of one MP3 track (all its tags, plus size, CRC32, an audio signature
    and, when fpcalc is installed, its acoustic fingerprint)."""
    printed = fingerprint(path) if with_fingerprint else None
    with open(path, "rb") as stream:
        blocks = layout(stream)
        audio = next((b for b in blocks if b.kind == "MP3"), None)
        if audio is None:
            raise SrsError(_("no audio data"))
        crc = 0
        stream.seek(0)
        while chunk := stream.read(1 << 20):
            crc = zlib.crc32(chunk, crc)
        size = stream.tell()
        out = bytearray()
        for block in blocks:
            if block.kind == "MP3":
                out += _file_block(os.fspath(path), size, crc)
                out += _track_block(block.size, _read(stream, block, 0, min(SIG_SIZE, block.size)))
                if printed:
                    out += _print_block(*printed)
            else:
                out += _read(stream, block)
    return bytes(out)


def read(data: bytes) -> Srs:
    """Parse an MP3 SRS."""
    import io

    stream = io.BytesIO(data)
    blocks = layout(stream)
    info: Srs | None = None
    parts: list[bytes | None] = []
    for block in blocks:
        raw = _read(stream, block)
        if block.kind == "SRSF":
            body = raw[8:]
            app_len = _U16.unpack_from(body, 2)[0]
            name_len = _U16.unpack_from(body, 4 + app_len)[0]
            offset = 6 + app_len + name_len
            info = Srs(name=body[6 + app_len:offset].decode("utf-8", "replace"),
                       size=_U64.unpack_from(body, offset)[0], crc32=_U32.unpack_from(body, offset + 8)[0],
                       data_length=0, signature=b"", app_name=body[4:4 + app_len].decode("utf-8", "replace"))
            parts.append(None)
        elif block.kind == "SRST":
            if info is None:
                raise SrsError(_("track block before the file block"))
            body = raw[8:]
            flags = _U16.unpack_from(body, 0)[0]
            pos = 4 + (2 if flags & _BIG_TRACK_NUMBER else 0)
            if flags & _BIG_FILE:
                info.data_length = _U64.unpack_from(body, pos)[0]
                pos += 8
            else:
                info.data_length = _U32.unpack_from(body, pos)[0]
                pos += 4
            pos += 8  # match offset: always 0 for music
            sig_len = _U16.unpack_from(body, pos)[0]
            info.signature = body[pos + 2:pos + 2 + sig_len]
        elif block.kind == "SRSP":
            if info is not None and len(raw) >= 16:
                info.duration = _U32.unpack_from(raw, 8)[0]
                fp_len = _U32.unpack_from(raw, 12)[0]
                info.fingerprint = raw[16:16 + fp_len]
        elif block.kind.startswith("SRS"):
            raise SrsError(_("unknown SRS block %(kind)s", kind=block.kind))
        else:
            parts.append(raw)
    if info is None or not info.data_length:
        raise SrsError(_("not an MP3 SRS"))
    info.parts = parts
    return info


def audio_block(path: str | os.PathLike) -> Block:
    with open(path, "rb") as stream:
        return next(b for b in layout(stream) if b.kind == "MP3")


def matches(info: Srs, path: str | os.PathLike) -> bool:
    """True when the local track has exactly the audio the SRS was made from (tags aside)."""
    try:
        with open(path, "rb") as stream:
            audio = next(b for b in layout(stream) if b.kind == "MP3")
            if audio.size != info.data_length:
                return False
            return _read(stream, audio, 0, len(info.signature)) == info.signature
    except (OSError, SrsError, StopIteration):
        return False


def rebuild(info: Srs, path: str | os.PathLike) -> Iterator[bytes]:
    """The original track: the SRS tags around the audio data of ``path``."""
    with open(path, "rb") as stream:
        audio = next(b for b in layout(stream) if b.kind == "MP3")
        if audio.size != info.data_length:
            raise SrsError(_("audio length differs from the SRS"))
        for part in info.parts:
            if part is not None:
                yield part
                continue
            stream.seek(audio.start)
            left = audio.size
            while left:
                chunk = stream.read(min(1 << 20, left))
                if not chunk:
                    raise SrsError(_("audio ended early"))
                left -= len(chunk)
                yield chunk


def srs_name(track: str, taken: set[str]) -> str:
    """The SRS file name pyReScene picks: ``01-track.srs``, or ``01-track.mp3.srs`` on a clash."""
    base = os.path.splitext(os.path.basename(track))[0] + ".srs"
    return base if base.lower() not in taken else os.path.basename(track) + ".srs"
