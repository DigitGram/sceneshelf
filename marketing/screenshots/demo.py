"""Fill a demo setup for the README screenshots. Every artist, release and group in it is invented.

Runs inside the SceneShelf image; run_demo.sh calls it with /demo as an empty folder that holds audio/*.mp3.
"""

import colorsys
import json
import math
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.path[:0] = ["/w/src", "/w/scripts"]
from dev_seed import nfo  # noqa: E402
from sceneshelf.core import SceneShelf  # noqa: E402
from sceneshelf.scene import sfv  # noqa: E402
from sceneshelf.settings import Env  # noqa: E402
from sceneshelf.web.auth import hash_password  # noqa: E402

DEMO = Path("/demo")
FONT = "/usr/share/fonts/truetype/lato/Lato-Black.ttf"
GROUPS = ["DEMO", "SAMPLE", "MOCKUP"]
FIRST = ["Velvet", "Copper", "Paper", "Glass", "Silver", "Midnight", "Hollow", "Crimson", "Northern", "Static", "Amber",
         "Distant", "Electric", "Quiet", "Broken", "Golden"]
SECOND = ["Harbour", "Lanterns", "Comets", "Avenue", "Orchard", "Engines", "Meridian", "Foxes", "Cathedral", "Signals",
          "Parade", "Horizon", "Tigers", "Gardens", "Machines", "Rivers"]
TITLES = ["Last Train Home", "Ashes and Neon", "Borrowed Light", "The Long Way Down", "Salt on the Wire", "Paper Crowns",
          "Echoes of June", "Under Red Skies", "No Maps", "Cold Coffee", "Runaway Weather", "Second Sun", "Tidewater",
          "Static Hearts", "Half a Mile of Rain", "Black Lake", "Letters to Nowhere", "Wild Geometry", "Slow Fire",
          "Everything After"]
WORDS = ["Falling", "Morning", "Engine", "Silence", "Harbor", "Lightning", "Dust", "Mirror", "Highway", "Shadow", "River",
         "Thunder", "Winter", "Velvet", "Stranger", "Gravity", "Ember", "Letters"]
TRACKS = ["Falling Slowly North", "Morning Engine", "Silence on Line Two", "Harbor Lights", "Lightning Season", "Dust",
          "The Mirror Lies", "Highway Hymn", "Shadow Boxer", "River Without Water", "Thunder Next Door", "Winter Coat",
          "Velvet Rope", "Dear Stranger", "Gravity Wins", "Ember", "Seven Letters", "Carry the Fire", "Homebound"]
GENRES = ["Hard Rock", "Melodic Hard Rock", "Blues Rock", "Pop", "House", "Techno", "Punk Rock", "Indie Rock", "Ambient"]
NOW = datetime.now(timezone.utc).replace(minute=7, second=0, microsecond=0)
rng = random.Random(23)


def colour(hue: float, sat: float, light: float) -> tuple[int, int, int]:
    return tuple(int(255 * c) for c in colorsys.hls_to_rgb(hue % 1, light, sat))


def cover(artist: str, title: str, seed: int) -> Image.Image:
    """An abstract cover: a two-colour gradient, one of four motifs, and the names."""
    r, n = random.Random(seed), 600
    hue, second = r.random(), r.choice([.08, .33, .5, .62])
    top, bottom = colour(hue, .65, .16), colour(hue + second, .6, .42)
    ramp = Image.linear_gradient("L").resize((n, n)).rotate(r.choice([0, 0, 180]))
    image = Image.composite(Image.new("RGB", (n, n), bottom), Image.new("RGB", (n, n), top), ramp)
    draw = ImageDraw.Draw(image, "RGBA")
    bright = colour(hue + second, .85, .68)
    motif = seed % 4
    if motif == 0:  # a sun over ridges
        x, size = r.randint(150, 450), r.randint(90, 150)
        draw.ellipse((x - size, 200 - size, x + size, 200 + size), fill=bright + (235,))
        for step in range(4):
            base, phase = 300 + step * 60, r.random() * 9
            line = [(px, base + 34 * math.sin(px / (60 + 14 * step) + phase) + 14 * math.sin(px / 23 + phase))
                    for px in range(0, n + 10, 10)]
            draw.polygon([(0, n), *line, (n, n)], fill=colour(hue, .5, .24 - step * .05) + (255,))
    elif motif == 1:  # rings
        x, y = r.randint(120, 480), r.randint(120, 360)
        for size in range(40, 560, 38):
            draw.ellipse((x - size, y - size, x + size, y + size), outline=bright + (max(40, 230 - size // 2),), width=9)
    elif motif == 2:  # diagonal bars
        for i in range(9):
            x = -200 + i * 95 + r.randint(-12, 12)
            draw.polygon([(x, n), (x + 46, n), (x + 346, 0), (x + 300, 0)], fill=bright + (r.randint(50, 210),))
    else:  # soft lights
        for _ in range(16):
            x, y, size = r.randint(0, n), r.randint(0, 430), r.randint(20, 100)
            draw.ellipse((x - size, y - size, x + size, y + size), fill=colour(hue + r.random() * .25, .8, .65) + (95,))
        image = image.filter(ImageFilter.GaussianBlur(5))
        draw = ImageDraw.Draw(image, "RGBA")
    for text, size, y in ((artist.upper(), 50, 468), (title, 33, 530)):
        font = ImageFont.truetype(FONT, size)
        while font.getlength(text) > 530:
            font = ImageFont.truetype(FONT, font.size - 2)
        draw.text((37, y + 3), text, font=font, fill=(0, 0, 0, 130))
        draw.text((35, y), text, font=font, fill=(255, 255, 255, 240))
    return image


def main() -> None:
    audio = sorted((DEMO / "audio").glob("*.mp3"))
    crcs = {path: sfv.crc32_file(path) for path in audio}
    music, inbox, config = DEMO / "data" / "music", DEMO / "data" / "downloads", DEMO / "config"
    inbox.mkdir(parents=True, exist_ok=True)
    core = SceneShelf(Env(config_dir=config))
    db = core.db
    bands = [f"{a} {b}" for a in FIRST for b in SECOND]
    rng.shuffle(bands)

    def release(i: int, base: Path, genre: str, when: datetime) -> str:
        artist, title, group = bands[i], TITLES[i % len(TITLES)], GROUPS[i % 3]
        name = "-".join(p.replace(" ", "_") for p in (artist, title, "WEB", str(when.year), group))
        folder = base / name if i > 43 else base / genre / f"{when:%Y}" / f"{when:%m}" / name
        folder.mkdir(parents=True)
        tag, listed = name.lower(), {}
        tracks = [f"{t:02d}-{w}-{group}.mp3".lower().replace(" ", "_")
                  for t, w in enumerate(rng.sample(TRACKS, rng.randint(8, 11)), 1)]
        for track in tracks:
            source = rng.choice(audio)
            os.link(source, folder / track)
            listed[track] = crcs[source]
        (folder / f"00-{tag}.nfo").write_bytes(nfo(artist, title, genre, group, [t[3:-4].split("-")[1] for t in tracks])
                                               .replace(b": 2023", f": {when.year}".encode()))
        cover(artist, title, i).save(folder / f"00-{tag}.jpg", quality=90)
        (folder / f"00-{tag}.m3u").write_bytes("".join(f"{t}\r\n" for t in tracks).encode())
        (folder / f"00-{tag}.sfv").write_bytes(sfv.render(listed, "invented demo data"))
        files = [{"name": p.name, "size": p.stat().st_size, "crc": listed.get(p.name) or sfv.crc32_file(p)}
                 for p in sorted(folder.iterdir())]
        # What srrdb would answer, so that nothing has to ask it about releases that do not exist.
        db.execute("INSERT INTO srrdb_cache(name, found, payload, fetched_at) VALUES(?,1,?,?)",
                   (name, json.dumps({"name": name, "files": files}), int(time.time())))
        pres.append((name, "MP3", group, int(when.timestamp()), 90, len(files), 0, None, genre, None))
        return str(folder)

    pres: list[tuple] = []
    start = datetime(NOW.year - 1, 1, 9, 14, 7, tzinfo=timezone.utc)
    folders = []
    for i in range(48):
        genre = GENRES[i % 2] if i % 3 else GENRES[2 + i // 3 % 7]
        folders.append(Path(release(i, music, genre, start + timedelta(days=i * 14.6, hours=i % 9))))
    for i in range(48, 51):
        release(i, inbox, GENRES[i % 2], NOW - timedelta(hours=(51 - i) * 5))

    # Three damaged releases, as downloads really get damaged. The good small files are at hand for a repair.
    broken = folders[-2]
    keep = config / "srr" / "files" / broken.name
    keep.mkdir(parents=True)
    for ext in ("nfo", "jpg"):
        path = next(broken.glob(f"*.{ext}"))
        data = path.read_bytes()
        (keep / path.name).write_bytes(data)
        path.write_bytes(data[:len(data) * 6 // 10])
    sorted(broken.glob("0[4]-*.mp3"))[0].unlink()
    next(folders[20].glob("*.nfo")).unlink()
    next(folders[31].glob("*.m3u")).unlink()

    # The pre database: a few releases a day, more in the last weeks, some of them nuked.
    for day in range(0, 730):
        for _ in range(rng.randint(28, 45) if day < 21 else rng.randint(0, 5)):
            when = NOW - timedelta(days=day, minutes=rng.randint(0, 1300))
            if when.day == NOW.day and when > NOW:
                continue
            artist, title, group = rng.choice(bands[60:]), " ".join(rng.sample(WORDS, 2)), rng.choice(GROUPS)
            section, kind = rng.choice([("MP3", "WEB"), ("MP3", "WEB"), ("FLAC", "WEB-FLAC"), ("MP3", "SINGLE-WEB")])
            name = "-".join(p.replace(" ", "_") for p in (artist, title, kind, str(when.year), group))
            hard_rock = day >= 21 and rng.random() < .025
            nuked = rng.random() < .04
            genre = GENRES[0] if hard_rock else rng.choice(GENRES[2:])
            pres.append((name, section, group, int(when.timestamp()), rng.randint(20, 140), rng.randint(5, 17),
                         int(nuked), "dupe.of.an.earlier.release" if nuked else None, genre, None))
    core.pre.upsert(pres, "import")
    db.execute("UPDATE pre SET genre_source='nfo'")
    db.execute("INSERT INTO rules(name, genre, match_mode, sections, date_from, exclude, include_nuked, skip_dupes, "
               "auto_grab, enabled) VALUES('Hard Rock on MP3','Hard Rock','contains','MP3',?,'',0,1,'off',1)",
               (f"{NOW.year - 1}-01-01",))
    core.settings_store.save({
        "library_paths": ["/data/music"], "inbox_paths": ["/data/downloads"], "language": "en", "srrdb_recheck": False,
        "m2v_enabled": False, "nfodbru_enabled": False, "artist_info": False, "discover": False, "predb_sources": ["local"],
        "backup_daily": False, "backup_predb_weekly": False, "auth_username": "demo",
        "auth_password_hash": hash_password("demo-password-123")})
    core.scan()
    job = SimpleNamespace(progress=lambda *a: None)
    core.check_all(job)
    core.refresh_missing(job)
    for timer in ("check", "missing", "housekeeping"):  # no job may show up in a picture
        core.state_set(f"last_run.{timer}", int(time.time()))
    for row in db.query("SELECT id FROM releases"):
        core.cover_thumb(row["id"])
    print(f"{len(folders)} releases in the library, 3 in the inbox, {len(pres)} pres")


main()
