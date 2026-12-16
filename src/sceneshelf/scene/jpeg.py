"""Detect truncated or damaged JPEG covers without a reference copy."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass

from PIL import Image

from ..i18n import _

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
SOS = b"\xff\xda"
# A torrent piece that never arrived is a block of zeros. Inside a file it is a whole piece, 16 KiB
# at the least; flat picture areas can give zero runs of a few KiB, but not that many.
_ZERO_BLOCK = re.compile(rb"\x00{16384,}")
GREY = ((128, 128), (128, 128), (128, 128))


@dataclass(slots=True)
class JpegCheck:
    status: str  # ok | truncated | zero_filled | grey_filled | corrupt | not_jpeg
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _zero_tail(data: bytes) -> int:
    return len(data) - len(data.rstrip(b"\x00"))


def check(data: bytes) -> JpegCheck:
    if not data.startswith(SOI):
        return JpegCheck("not_jpeg", _("missing SOI marker"))
    tail = _zero_tail(data)
    # Incomplete torrent pieces are often preallocated with zeros.
    if tail >= 512 or (tail and tail > len(data) // 20):
        return JpegCheck("zero_filled", _("%(tail)s trailing zero bytes", tail=tail))
    body = data.rstrip(b"\x00")
    # Some encoders append a few bytes after EOI; look for it near the end.
    if EOI not in body[-4096:]:
        return JpegCheck("truncated", _("no end-of-image marker"))
    # Pillow's default (LOAD_TRUNCATED_IMAGES = False) makes load() fail on
    # missing scan data; SceneShelf never changes that global.
    scan = body.find(SOS)
    if scan >= 0 and (block := max((len(m.group()) for m in _ZERO_BLOCK.finditer(body, scan)), default=0)):
        return JpegCheck("zero_filled", _("%(block)s zero bytes inside the picture", block=block))
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            grey = _grey_rows(image)
    except Exception as exc:  # Pillow raises OSError, SyntaxError, ValueError ...
        return JpegCheck("corrupt", str(exc)[:200])
    if grey:
        return JpegCheck("grey_filled", _("the bottom %(grey)s pixel rows are plain grey: the picture data ends early",
                                          grey=grey))
    return JpegCheck("ok")


def _grey_rows(image: Image.Image) -> int:
    """How many rows at the bottom are the flat grey a decoder paints where the picture data ran out.

    A file cut off and then given an end marker (or missing a piece in the middle) still loads,
    but everything after the break is RGB 128/128/128. The grey starts at a block boundary
    (8 pixel rows) and covers at least one block row; a picture that is grey all over is left alone.
    """
    rgb = image if image.mode == "RGB" else image.convert("RGB")
    width, height = rgb.size
    if height < 16 or rgb.crop((0, height - 8, width, height)).getextrema() != GREY:
        return 0
    low, high = 8, height  # the bottom `low` rows are grey; find the most
    while low < high:
        mid = (low + high + 1) // 2
        if rgb.crop((0, height - mid, width, height)).getextrema() == GREY:
            low = mid
        else:
            high = mid - 1
    start = height - low
    return low if start and start % 8 == 0 else 0
