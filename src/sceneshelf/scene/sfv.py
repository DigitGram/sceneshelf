"""SFV parsing and CRC32 hashing."""

from __future__ import annotations

import re
import zlib
from pathlib import Path

LINE = re.compile(r"^(?P<name>.+?)\s+(?P<crc>[0-9A-Fa-f]{8})\s*$")
CHUNK = 1024 * 1024


def parse(text: str) -> dict[str, str]:
    """Return ``{filename: CRC}`` in file order; comments (``;``) are ignored."""
    entries: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith(";"):
            continue
        match = LINE.match(line)
        if match:
            entries[match["name"].strip()] = match["crc"].upper()
    return entries


def parse_bytes(data: bytes) -> dict[str, str]:
    return parse(data.decode("utf-8", errors="replace"))


def crc32_bytes(data: bytes) -> str:
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08X}"


def crc32_file(path: Path) -> str:
    crc = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            crc = zlib.crc32(chunk, crc)
    return f"{crc & 0xFFFFFFFF:08X}"


def render(entries: dict[str, str], comment: str = "") -> bytes:
    lines = [f"; {comment}"] if comment else []
    lines += [f"{name} {crc.lower()}" for name, crc in entries.items()]
    return ("\r\n".join(lines) + "\r\n").encode()
