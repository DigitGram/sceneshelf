"""Create a throw-away test setup in ./dev: a messy library, an inbox, fake pre data.

    python scripts/dev_seed.py            # then: SCENESHELF_CONFIG=dev/config python -m sceneshelf

Log in with DEV_USER / DEV_PASSWORD below.

All release names are invented, so nothing here exists on srrdb.
"""

from __future__ import annotations

import io
import random
import shutil
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sceneshelf.db import Database  # noqa: E402
from sceneshelf.predb.store import PreStore  # noqa: E402
from sceneshelf.scene import sfv  # noqa: E402

DEV = ROOT / "dev"
DEV_USER, DEV_PASSWORD = "dev", "dev-password-123"  # test account of the throw-away dev setup
GENRES = ["Black Metal", "Atmospheric Black Metal", "Raw Black Metal", "Black/Death Metal", "Death Metal",
          "Doom Metal", "Melodic Black Metal", "Thrash Metal", "Depressive Black Metal", "Techno", "Pop"]
WORDS = ["Frost", "Grab", "Nebel", "Wald", "Nacht", "Eis", "Asche", "Sturm", "Schatten", "Dunkel", "Mond", "Kalt",
         "Tod", "Wolf", "Rabe", "Fels", "Hain", "Moor", "Gruft", "Stern"]


def cover(text: str, seed: int) -> bytes:
    rng = random.Random(seed)
    img = Image.new("RGB", (500, 500), (rng.randint(0, 40), rng.randint(0, 40), rng.randint(20, 70)))
    draw = ImageDraw.Draw(img)
    for _ in range(300):
        x, y = rng.randint(0, 499), rng.randint(0, 499)
        draw.point((x, y), fill=(200, 200, 220))
    draw.text((20, 460), text[:40], fill=(230, 230, 240))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def nfo(artist: str, title: str, genre: str, group: str, tracks: list[str]) -> bytes:
    lines = [
        "           ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄",
        f"           █      {group:^20}      █",
        "           ▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
        "",
        f"   ░ Artist ....: {artist}",
        f"   ░ Title .....: {title}",
        f"   ░ Genre .....: {genre:<28} Year ....: 2023",
        "   ░ Source ....: WEB                          Bitrate .: 320kbps",
        "",
    ] + [f"     {i:02d}. {t.replace('_', ' ').title():<40} 0{random.randint(3, 8)}:{random.randint(10, 59)}"
         for i, t in enumerate(tracks, 1)] + ["", "        greetings to all friends of good music", ""]
    return "\r\n".join(lines).encode("cp437", errors="replace")


def make_release(base: Path, name: str, genre: str, seed: int) -> Path:
    rng = random.Random(seed)
    head, _, group = name.rpartition("-")
    artist = head.split("-")[0].replace("_", " ")
    title = head.split("-")[1].replace("_", " ")
    folder = base / name
    folder.mkdir(parents=True)
    low = name.lower()
    tracks = [f"{i:02d}-{artist.lower().replace(' ', '_')}-{rng.choice(WORDS).lower()}_{rng.choice(WORDS).lower()}-{group.lower()}.mp3"
              for i in range(1, rng.randint(4, 8))]
    entries = {}
    for track in tracks:
        data = b"ID3\x03\x00\x00\x00\x00\x00\x00" + rng.randbytes(rng.randint(30_000, 90_000))
        (folder / track).write_bytes(data)
        entries[track] = sfv.crc32_bytes(data)
    (folder / f"00-{low}.nfo").write_bytes(nfo(artist, title, genre, group, [t[3:-4] for t in tracks]))
    (folder / f"00-{low}.jpg").write_bytes(cover(name, seed))
    (folder / f"00-{low}.m3u").write_bytes(("\r\n".join(tracks) + "\r\n").encode())
    (folder / f"00-{low}.sfv").write_bytes(sfv.render(entries, "SceneShelf test data"))
    return folder


def main() -> None:
    if DEV.exists():
        shutil.rmtree(DEV)
    music = DEV / "data" / "music" / "Unsorted"
    inbox = DEV / "data" / "downloads"
    inbox.mkdir(parents=True)
    rng = random.Random(7)
    names = []
    for i in range(14):
        artist = f"{rng.choice(WORDS)}{rng.choice(WORDS).lower()}"
        title = f"{rng.choice(WORDS)}_{rng.choice(['der', 'im', 'aus'])}_{rng.choice(WORDS)}"
        names.append((f"{artist}-{title}-WEB-2023-{rng.choice(['DGN', 'FWYH', 'BERC', 'SDR'])}", rng.choice(GENRES[:9])))
    folders = [make_release(music, n, g, i) for i, (n, g) in enumerate(names[:11])]
    for i, (n, g) in enumerate(names[11:]):
        make_release(inbox, n, g, 100 + i)

    # Damage some of them in the ways real downloads get damaged.
    nfo_file = next(folders[1].glob("*.nfo"))
    nfo_file.write_bytes(nfo_file.read_bytes()[:260])                                  # cut NFO
    jpg = next(folders[2].glob("*.jpg"))
    jpg.write_bytes(jpg.read_bytes()[: jpg.stat().st_size // 2])                       # cut cover
    track = sorted(folders[3].glob("*.mp3"))[1]
    data = bytearray(track.read_bytes()); data[4000:8000] = b"\x00" * 4000
    track.write_bytes(bytes(data))                                                     # broken audio
    next(folders[4].glob("*.sfv")).unlink()                                            # no SFV
    (folders[5] / "Thumbs.db").write_bytes(b"junk")                                    # stray file

    # Fake pre database: our releases plus a few hundred "missing" ones from 2014-2023.
    config = DEV / "config"
    db = Database(config / "sceneshelf.db")
    store = PreStore(db)
    now = int(time.time())
    rows = []
    for i, (n, g) in enumerate(names):
        rows.append((n, "MP3", n.rsplit("-", 1)[1], 1686225600 + i * 7200, 60, 9, 0, None, g, None))
    for i in range(900):
        artist = f"{rng.choice(WORDS)}{rng.choice(WORDS).lower()}"
        title = f"{rng.choice(WORDS)}_{rng.choice(WORDS)}"
        year = rng.randint(2014, 2023)
        when = int(time.mktime((year, rng.randint(1, 12), rng.randint(1, 28), 12, 0, 0, 0, 0, 0)))
        genre = rng.choice(GENRES)
        name = f"{artist}-{title}-{rng.choice(['WEB', 'CD', 'EP-WEB'])}-{year}-{rng.choice(['DGN', 'FWYH', 'BERC', 'SDR', 'GRAVEWISH'])}"
        rows.append((name, "MP3", name.rsplit("-", 1)[1], min(when, now), 50, 8, int(rng.random() < .03), None,
                     genre if rng.random() > .12 else None, None))
    store.upsert(rows, "dev")
    db.execute("UPDATE pre SET genre_source='nfo' WHERE genre IS NOT NULL")
    from sceneshelf.settings import SettingsStore
    from sceneshelf.web.auth import hash_password
    SettingsStore(db).save({
        "library_paths": [str(DEV / "data" / "music")], "inbox_paths": [str(inbox)], "inbox_settle_seconds": 20,
        "auth_username": DEV_USER, "auth_password_hash": hash_password(DEV_PASSWORD),
    })
    print(f"dev setup in {DEV}: {len(folders)} library releases, 3 in the inbox, {len(rows)} pre entries")


if __name__ == "__main__":
    main()
