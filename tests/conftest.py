import io
import zlib
from pathlib import Path

import pytest
from PIL import Image

from sceneshelf.db import Database
from sceneshelf.scene import sfv

NAME = "Nordlicht-Frostgrab-WEB-2023-GRP"


def make_jpeg(size=(64, 64), color=(30, 30, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


NFO_TEXT = (
    "        GRP PRESENTS\r\n\r\n"
    "  Artist....: Nordlicht\r\n"
    "  Title.....: Frostgrab\r\n"
    "  Genre.....: Atmospheric Black Metal          Year: 2023\r\n"
    "  Tracks....: 2\r\n\r\n"
    "  01. Eiskalt                      05:12\r\n"
    "  02. Grabesnacht                  06:40\r\n"
    "\r\n  greets to all friends\r\n"
)


@pytest.fixture
def db(tmp_path) -> Database:
    return Database(tmp_path / "test.db")


@pytest.fixture
def release(tmp_path) -> Path:
    """A small but complete fake release folder."""
    folder = tmp_path / "library" / NAME
    folder.mkdir(parents=True)
    tracks = {
        "01-nordlicht-eiskalt-grp.mp3": b"ID3" + bytes(range(256)) * 40,
        "02-nordlicht-grabesnacht-grp.mp3": b"ID3" + bytes(reversed(range(256))) * 50,
    }
    for name, data in tracks.items():
        (folder / name).write_bytes(data)
    base = "00-nordlicht-frostgrab-web-2023-grp"
    (folder / f"{base}.nfo").write_bytes(NFO_TEXT.encode("cp437"))
    (folder / f"{base}.jpg").write_bytes(make_jpeg())
    (folder / f"{base}.m3u").write_bytes(("\r\n".join(tracks) + "\r\n").encode())
    entries = {name: sfv.crc32_bytes(data) for name, data in tracks.items()}
    (folder / f"{base}.sfv").write_bytes(sfv.render(entries, "made by test"))
    return folder


def mysql_compress(data: bytes) -> bytes:
    import struct
    return struct.pack("<I", len(data)) + zlib.compress(data)
