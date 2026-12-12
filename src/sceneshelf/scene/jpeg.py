"""Detect truncated or damaged JPEG covers without a reference copy."""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


@dataclass(slots=True)
class JpegCheck:
    status: str  # ok | truncated | zero_filled | corrupt | not_jpeg
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _zero_tail(data: bytes) -> int:
    return len(data) - len(data.rstrip(b"\x00"))


def check(data: bytes) -> JpegCheck:
    if not data.startswith(SOI):
        return JpegCheck("not_jpeg", "missing SOI marker")
    tail = _zero_tail(data)
    # Incomplete torrent pieces are often preallocated with zeros.
    if tail >= 512 or (tail and tail > len(data) // 20):
        return JpegCheck("zero_filled", f"{tail} trailing zero bytes")
    body = data.rstrip(b"\x00")
    # Some encoders append a few bytes after EOI; look for it near the end.
    if EOI not in body[-4096:]:
        return JpegCheck("truncated", "no end-of-image marker")
    # Pillow's default (LOAD_TRUNCATED_IMAGES = False) makes load() fail on
    # missing scan data; SceneShelf never changes that global.
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    except Exception as exc:  # Pillow raises OSError, SyntaxError, ValueError ...
        return JpegCheck("corrupt", str(exc)[:200])
    return JpegCheck("ok")
