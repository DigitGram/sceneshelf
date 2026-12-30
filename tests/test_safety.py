"""SceneShelf must never lose files in your library. These tests try hard to make it.

Two kinds of checks:

* a code guard: no module except ``library/safefs.py`` may contain a call that
  deletes, moves or overwrites files, and ``safefs.py`` itself deletes nothing
  but its own empty hardlink probe;
* attempts to destroy data through every path that changes files, each followed
  by a check that every byte is still there.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
from pathlib import Path

import pytest

from sceneshelf.core import SceneShelf
from sceneshelf.library import organize, scanner
from sceneshelf.library.safefs import TRASH_DIR, SafeFS, SafetyError
from sceneshelf.settings import Env
from sceneshelf.web.app import folder_problem

SRC = Path(__file__).resolve().parents[1] / "src" / "sceneshelf"

FORBIDDEN = {
    "shutil.rmtree": r"rmtree",
    "os.remove": r"os\.remove\b",
    "os.unlink / Path.unlink": r"\.unlink\(",
    "rmdir": r"rmdir\(",
    "os.removedirs": r"removedirs",
    "shutil.move": r"shutil\.move",
    # Only SafeFS renames: "self.fs.rename(" or "fs.rename(" or "self.fs().rename(", nothing that merely ends in "fs".
    "rename": r"(?<![\w.()\[\]])(?!(?:self\.)?fs(?:\(\))?\.rename\()[\w.()\[\]]*\.rename\(",
    # os.replace, and Path.replace(target): one argument that is no string (str.replace has two,
    # datetime.replace takes keywords).
    "os.replace / Path.replace": r"os\.replace\(|\.replace\((?!\s*[rbf]?['\"])(?:[^(),=]|\([^()]*\))+\)",
    "truncate": r"\.truncate\(",
    "open for writing": r"open\([^)]*['\"](?:[wax]|r[bt]*\+)[bt+]*['\"]|mode\s*=\s*['\"](?:[wax]|r[bt]*\+)",
    "os.renames": r"os\.renames\(",
    "os.open": r"os\.open\(",
    "copy": r"shutil\.copy|copyfile|copytree",
    "link": r"os\.link\(|os\.symlink\(|\.symlink_to\(|\.hardlink_to\(",
}
# Torrent client calls that delete data.
FORBIDDEN_API = r"torrents/delete|torrent-remove|deleteFiles|delete-local-data|removeTorrent|delete_files"
# The only writes outside SafeFS, each into SceneShelf's own folders (the SRR cache): a new
# one fails this test until it is checked and added here.
WRITES_ALLOWED = {
    ("core.py", "replace_own_file(target, lambda handle: handle.write(data))"),  # covers and artist pictures in /config
    ("core.py", "replace_own_file(self.env.db_backup_dir / name, lambda handle: handle.write(data))"),  # daily backups
    ("core.py", "size = replace_own_file(target, write)"),  # PreDB backups
    ("core.py", "target.write_bytes(result.srr_data)"),  # the SRR folder, never inside a library
    ("core.py", "kept.write_bytes(data)"),  # single files from srrdb, beside the SRRs
    ("web/app.py", "target.write_bytes(checker.build_srr(Path(row[\"path\"])))"),  # the same SRR folder
}


def _sources():
    for path in sorted(SRC.rglob("*.py")):
        yield path.relative_to(SRC).as_posix(), path.read_text()


def test_only_safefs_touches_files():
    offenders = []
    for rel, text in _sources():
        if rel == "library/safefs.py":
            continue
        for label, pattern in FORBIDDEN.items():
            for match in re.finditer(pattern, text):
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{rel}:{line}: {label}")
        for number, line in enumerate(text.splitlines(), 1):
            if re.search(r"write_bytes|write_text|replace_own_file\(", line) and (rel, line.strip()) not in WRITES_ALLOWED:
                offenders.append(f"{rel}:{number}: writes a file")
    assert offenders == [], "file operations outside safefs.py:\n" + "\n".join(offenders)


def test_the_guard_catches_what_it_should():
    def caught(code: str) -> bool:
        return any(re.search(p, code) for p in FORBIDDEN.values())
    for bad in ("os.link(a, b)", "shutil.copy2(a, b)", "shutil.copyfile(a, b)", "x = os.open(p, flags)",
                "open(p, 'w+')", "open(p, \"r+b\")", "open(p, mode='a')", "path.replace(other / name)",
                "notsafefs.rename(a, b)", "Path(a).rename(b)", "p.symlink_to(q)", "open(p, 'xb')",
                "open(p, 'rb+')", "p.open('rb+')", "os.renames(a, b)"):
        assert caught(bad), bad
    for fine in ("self.fs.rename(a, b)", "fs.rename(a, b)", "self.fs().rename(a, b)", "s.replace('a', 'b')",
                 "d.replace(tzinfo=timezone.utc)", "open(p, 'rb')", "open(p)", "name.replace(\"/\", \"-\")",
                 "v.replace(\"(\", \"\")", "datetime.strptime(d, f).replace(hour=12, tzinfo=tz)"):
        assert not caught(fine), fine


def test_safefs_itself_deletes_nothing():
    text = (SRC / "library" / "safefs.py").read_text()
    for pattern in (r"rmtree", r"os\.remove\b", r"os\.unlink", r"shutil\.move", r"removedirs", r"\.truncate\("):
        assert not re.search(pattern, text), pattern
    # The single unlink removes the empty probe file created a moment earlier.
    assert len(re.findall(r"\.unlink\(", text)) == 1
    assert "path.name.startswith(PROBE_PREFIX)" in text
    # rmdir only ever removes empty folders.
    assert len(re.findall(r"\.rmdir\(", text)) == 1


def test_no_client_call_deletes_torrent_data():
    for rel, text in _sources():
        assert not re.search(FORBIDDEN_API, text), rel


# -- helpers -------------------------------------------------------------------------

def make_release(parent: Path, name: str, tracks: int = 3) -> Path:
    folder = parent / name
    folder.mkdir(parents=True)
    for n in range(1, tracks + 1):
        (folder / f"{n:02d}-track.mp3").write_bytes(os.urandom(2048) + name.encode())
    (folder / f"00-{name.lower()}.nfo").write_bytes(b"Genre: Hard Rock\r\n")
    (folder / f"00-{name.lower()}.sfv").write_bytes(b"; sfv\r\n")
    return folder


def fingerprint(root: Path) -> dict[str, int]:
    """Content hash -> count for every file below root, trash included."""
    out: dict[str, int] = {}
    for path in root.rglob("*"):
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            out[digest] = out.get(digest, 0) + 1
    return out


def assert_nothing_lost(before: dict[str, int], root: Path) -> None:
    after = fingerprint(root)
    lost = [h for h in before if h not in after]
    assert lost == [], f"{len(lost)} file contents disappeared"


@pytest.fixture
def lib(tmp_path):
    data = tmp_path / "data"
    music, downloads = data / "music", data / "downloads"
    for i in range(6):
        make_release(music / "Hard Rock" / "2016" / f"{i + 1:02d}", f"Artist{i}-Album{i}-WEB-2016-GRP")
    downloads.mkdir(parents=True)
    return music, downloads


def core_for(tmp_path, music: Path, downloads: Path) -> SceneShelf:
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(music)], "inbox_paths": [str(downloads)],
                              "sort_template": "{genre}/{year}/{release}"})
    return core


# -- SafeFS --------------------------------------------------------------------------

def test_trash_moves_instead_of_deleting(lib):
    music, downloads = lib
    fs = SafeFS([str(music)], [str(downloads)])
    before = fingerprint(music)
    release = next(music.rglob("Artist0-*"))
    moved = fs.to_trash(release)
    assert not release.exists() and moved.is_dir() and TRASH_DIR in moved.parts
    assert_nothing_lost(before, music)


def test_refuses_paths_outside_and_the_roots_themselves(lib, tmp_path):
    music, downloads = lib
    fs = SafeFS([str(music)], [str(downloads)])
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    for bad in (music, downloads, outside, Path("/")):
        with pytest.raises(SafetyError):
            fs.to_trash(bad)
    with pytest.raises(SafetyError):
        fs.rename(next(music.rglob("Artist1-*")), outside / "x")
    with pytest.raises(SafetyError):  # nothing inside the trash is touched again
        fs.to_trash(fs.to_trash(next(music.rglob("Artist2-*"))))


def test_rename_never_overwrites_or_nests(lib):
    music, downloads = lib
    fs = SafeFS([str(music)], [str(downloads)])
    a, b = next(music.rglob("Artist0-*")), next(music.rglob("Artist1-*"))
    before = fingerprint(music)
    with pytest.raises(SafetyError):
        fs.rename(a, b)  # target exists
    with pytest.raises(SafetyError):
        fs.rename(a.parent.parent, a / "inside")  # into itself
    assert_nothing_lost(before, music)


def test_rename_across_volumes_refuses_instead_of_copy_and_delete(lib, monkeypatch):
    music, downloads = lib
    fs = SafeFS([str(music)], [str(downloads)])
    src = next(music.rglob("Artist0-*"))

    def exdev(*_args):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    from sceneshelf.library import safefs
    monkeypatch.setattr(safefs, "rename_noreplace", exdev)
    with pytest.raises(SafetyError):
        fs.rename(src, music / "Other" / src.name)
    assert src.is_dir() and len(list(src.iterdir())) == 5


def test_the_kernel_refuses_to_replace_a_target_that_appears_late(tmp_path, monkeypatch):
    from sceneshelf.library import safefs
    src, dst = tmp_path / "a.flac", tmp_path / "b.flac"
    src.write_bytes(b"new")
    dst.write_bytes(b"theirs")  # created by another program after any check
    with pytest.raises(FileExistsError):
        safefs.rename_noreplace(src, dst)
    assert dst.read_bytes() == b"theirs" and src.read_bytes() == b"new"
    monkeypatch.setattr(safefs, "_libc", False)  # a file system without renameat2
    with pytest.raises(FileExistsError):
        safefs.rename_noreplace(src, dst)
    safefs.rename_noreplace(src, tmp_path / "c.flac")
    assert (tmp_path / "c.flac").read_bytes() == b"new" and not src.exists()


def test_empty_folder_cleanup_stops_below_the_library(tmp_path):
    music = tmp_path / "music"
    deep = music / "a" / "b"
    deep.mkdir(parents=True)
    SafeFS([str(music)], []).remove_empty_dirs(deep)
    assert music.is_dir() and not (music / "a").exists()


def test_repair_refuses_audio_and_path_tricks_and_keeps_a_backup(lib, tmp_path):
    music, downloads = lib
    fs = SafeFS([str(music)], [str(downloads)])
    release = next(music.rglob("Artist0-*"))
    for relname in ("01-track.mp3", "../../outside.nfo", "/etc/passwd"):
        with pytest.raises(SafetyError):
            fs.replace_small_file(release, relname, b"x", tmp_path / "backups")
    nfo = next(release.glob("*.nfo"))
    old = nfo.read_bytes()
    target, backup = fs.replace_small_file(release, nfo.name, b"fixed", tmp_path / "backups")
    assert target.read_bytes() == b"fixed" and backup.read_bytes() == old


def test_repair_leaves_the_seeding_hardlink_alone(tmp_path):
    music, downloads = tmp_path / "music", tmp_path / "downloads"
    seed = make_release(downloads, "Artist-Album-WEB-2016-GRP")
    fs = SafeFS([str(music)], [str(downloads)])
    fs.link_tree(seed, music / seed.name)
    nfo = next((music / seed.name).glob("*.nfo"))
    seeding = (seed / nfo.name).read_bytes()
    fs.replace_small_file(music / seed.name, nfo.name, b"fixed", tmp_path / "backups")
    assert (seed / nfo.name).read_bytes() == seeding


# -- scanner -------------------------------------------------------------------------

def test_unmounted_library_drops_nothing(lib, tmp_path, db):
    music, _ = lib
    scanner.sync(db, [str(music)])
    count = db.scalar("SELECT COUNT(*) FROM releases")
    hidden = tmp_path / "unmounted"
    music.rename(hidden)  # the share is gone
    music.mkdir()  # an empty mount point is left
    result = scanner.sync(db, [str(music)])
    assert result["unavailable"] == [str(music)]
    assert db.scalar("SELECT COUNT(*) FROM releases") == count


def test_a_new_empty_library_is_usable_but_a_vanished_one_is_not(tmp_path, db):
    music = tmp_path / "music"
    music.mkdir()
    assert scanner.root_available(str(music), db)  # first start: nothing there yet, nothing known
    assert not scanner.root_available(str(tmp_path / "nowhere"), db)  # missing folder
    make_release(music / "Hard Rock", "Band-Record-WEB-2017-GRP")
    scanner.sync(db, [str(music)])
    (music / "Hard Rock").rename(tmp_path / "away")  # the share is unmounted: empty, but releases were there
    assert not scanner.root_available(str(music), db)


def test_mass_disappearance_is_held(lib, tmp_path, db):
    music, _ = lib
    for i in range(40):
        make_release(music / "Punk Rock", f"Band{i}-Record{i}-WEB-2017-GRP")
    scanner.sync(db, [str(music)])
    (music / "Punk Rock").rename(tmp_path / "moved-away")
    result = scanner.sync(db, [str(music)])
    assert result["held"] == 40 and result["gone"] == 0


def test_stray_audio_never_turns_a_genre_folder_into_a_release(lib, db):
    music, _ = lib
    year = music / "Hard Rock" / "2016"
    (year / "stray.mp3").write_bytes(b"x")
    found = {p.path.name for p in scanner.walk(music)}
    assert "2016" not in found and len(found) == 6


def test_disc_folders_belong_to_their_release(tmp_path):
    music = tmp_path / "music"
    release = music / "Artist-Album-2CD-FLAC-2016-GRP"
    for disc in ("CD1", "CD2"):
        make_release(release, disc)
    (release / "00-artist-album.nfo").write_bytes(b"nfo")
    found = [p.path for p in scanner.walk(music)]
    assert found == [release]


# -- sorting -------------------------------------------------------------------------

def test_sorting_keeps_folders_without_a_scene_name(tmp_path, lib):
    music, downloads = lib
    odd = make_release(music / "My Rips", "Some Band - Live in Oslo (2019)")
    core = core_for(tmp_path, music, downloads)
    core.scan()
    plans = {p.name: p for p in core.plan()}
    assert not plans[odd.name].changes


def test_template_cannot_escape_the_library(tmp_path):
    plan = organize.plan_for(tmp_path / "music", tmp_path / "music" / "A-B-WEB-2016-GRP", "../../{release}",
                             "_U/{release}", "Hard Rock", 1460000000, "UTC", "_U", "-")
    assert not plan.changes


def test_nothing_moves_while_the_library_is_unmounted(tmp_path, lib):
    music, downloads = lib
    core = core_for(tmp_path, music, downloads)
    core.scan()
    plans = core.plan()
    hidden = tmp_path / "unmounted"
    music.rename(hidden)
    music.mkdir()
    assert "nothing moved" in core.apply_plans(plans)
    assert core.refresh_missing(job=None).startswith("skipped")


def test_full_sort_and_undo_round_trip_loses_nothing(tmp_path, lib):
    music, downloads = lib
    seed = make_release(downloads, "Newband-Debut-WEB-2018-GRP")
    core = core_for(tmp_path, music, downloads)
    core.scan()
    before_lib, before_dl = fingerprint(music), fingerprint(downloads)
    plans = [p for p in core.plan() if p.changes]
    assert plans
    core.apply_plans(plans)
    core.apply_plans(core.plan(location="inbox"), from_inbox=True)
    assert_nothing_lost(before_lib, music)
    assert_nothing_lost(before_dl, downloads)
    for row in core.db.query("SELECT DISTINCT batch FROM journal"):
        core.undo(row["batch"])
    assert_nothing_lost(before_lib, music)
    assert_nothing_lost(before_dl, downloads)
    assert seed.is_dir()


# -- settings ------------------------------------------------------------------------

@pytest.mark.parametrize("library, inbox, bad", [
    (["/data/music"], ["/data/downloads"], False),
    (["/data"], ["/data/downloads"], True),
    (["/data/music"], ["/data/music/incoming"], True),
    (["/"], [], True),
    (["/config"], [], True),
    (["music"], [], True),
    ([], [], True),
])
def test_dangerous_folder_settings_are_refused(library, inbox, bad):
    assert bool(folder_problem(library, inbox, Path("/config"))) == bad


# -- MP3 tags restored from an SRS -----------------------------------------------------

def _tagged_mp3(path: Path, title: str) -> bytes:
    frames = b"\xff\xfb\x90\x64" + bytes(413)
    body = frames * 50
    tag = title.encode()
    id3 = b"ID3\x03\x00\x00" + bytes([0, 0, 0, 11 + len(tag)]) + b"TIT2" + (len(tag) + 1).to_bytes(4, "big") \
        + b"\x00\x00" + b"\x00" + tag
    v1 = b"TAG" + tag.ljust(125, b"\x00")
    data = id3 + body + v1
    path.write_bytes(data)
    return data


def test_srs_round_trip_and_pyrescene_layout(tmp_path):
    from sceneshelf.scene import srr_music, srs
    track = tmp_path / "01-artist-song-grp.mp3"
    original = _tagged_mp3(track, "Song")
    data = srs.create_mp3(track)
    assert b"SRSF" in data and b"SRST" in data and data.startswith(b"ID3") and data.endswith(original[-128:])
    info = srs.read(data)
    assert info.name == track.name and info.size == len(original)
    assert b"".join(srs.rebuild(info, track)) == original
    assert srr_music.srs_names([track.name]) == {track.name: "01-artist-song-grp.srs"}


def test_changed_tags_are_restored_bit_exact_and_undoable(tmp_path):
    from sceneshelf.db import Database
    from sceneshelf.library import repair
    from sceneshelf.scene import srs
    lib = tmp_path / "lib"
    folder = lib / "Artist-Album-WEB-2020-GRP"
    folder.mkdir(parents=True)
    track = folder / "01-artist-song-grp.mp3"
    original = _tagged_mp3(track, "Song")
    srs_data = srs.create_mp3(track)
    _tagged_mp3(track, "Song (edited by a player, longer)")  # a player rewrote the tags
    assert srs.matches(srs.read(srs_data), track)
    db = Database(tmp_path / "t.db")
    fs = SafeFS([str(lib)], [])
    repair.restore_tags(db, fs, folder, track.name, srs_data, "b1")
    assert track.read_bytes() == original
    trashed = list((lib / TRASH_DIR).rglob(track.name))
    assert len(trashed) == 1 and b"edited by a player" in trashed[0].read_bytes()
    # undo puts the changed file back; the restored one is kept in the trash too
    problems = organize.Mover(db, fs).undo("b1")
    assert problems == [] and b"edited by a player" in track.read_bytes()
    assert len(list((lib / TRASH_DIR).rglob(track.name))) == 1


def test_restore_refuses_when_the_audio_differs(tmp_path):
    from sceneshelf.scene import srs
    lib = tmp_path / "lib"
    folder = lib / "Artist-Album-WEB-2020-GRP"
    folder.mkdir(parents=True)
    track = folder / "01-a.mp3"
    _tagged_mp3(track, "Song")
    info = srs.read(srs.create_mp3(track))
    damaged = bytearray(track.read_bytes())
    damaged[400] ^= 0xFF  # one flipped byte inside the audio
    track.write_bytes(bytes(damaged))
    fs = SafeFS([str(lib)], [])
    with pytest.raises(SafetyError):
        fs.restore_track(folder, track.name, srs.rebuild(info, track), info.size, info.crc32)
    assert track.read_bytes() == bytes(damaged)  # untouched
    assert not list(folder.glob(".*sceneshelf-tmp"))  # the failed rebuild went to the trash, not left lying around


def test_check_finds_changed_tags_through_the_own_srr(tmp_path):
    from sceneshelf.db import Database
    from sceneshelf.library.health import HealthChecker
    from sceneshelf.scene import sfv
    folder = tmp_path / "lib" / "Artist-Album-WEB-2020-GRP"
    folder.mkdir(parents=True)
    track = folder / "01-artist-song-grp.mp3"
    _tagged_mp3(track, "Song")
    (folder / "00-artist-album-web-2020-grp.sfv").write_text(f"01-artist-song-grp.mp3 {sfv.crc32_file(track)}\r\n")
    (folder / "00-artist-album-web-2020-grp.nfo").write_bytes(b"Artist - Album\r\n")
    checker = HealthChecker(Database(tmp_path / "t.db"), None, tmp_path / "srr")
    checker.own_srr_path(folder.name).parent.mkdir(parents=True, exist_ok=True)
    checker.own_srr_path(folder.name).write_bytes(checker.build_srr(folder))
    assert checker.check(folder).status in ("ok", "unverified")
    _tagged_mp3(track, "Song [retagged]")
    result = checker.check(folder)
    retag = [f for f in result.findings if f.action == "retag"]
    assert [f.filename for f in retag] == ["01-artist-song-grp.mp3"] and result.to_repair == retag


def _fake_fpcalc(tmp_path, monkeypatch, fail_on_file=False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "fpcalc"
    script.write_text("#!/bin/sh\n"
                      + ('[ "$5" = "-" ] || exit 1\n' if fail_on_file else "")
                      + "echo DURATION=187\necho FINGERPRINT=AQADtEmUaFKS\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


@pytest.mark.parametrize("fail_on_file", [False, True])
def test_srs_carries_the_chromaprint_fingerprint(tmp_path, monkeypatch, fail_on_file):
    from sceneshelf.scene import srs
    _fake_fpcalc(tmp_path, monkeypatch, fail_on_file)
    track = tmp_path / "01-a.mp3"
    original = _tagged_mp3(track, "Song")
    data = srs.create_mp3(track)
    assert b"SRSP" in data
    info = srs.read(data)
    assert (info.duration, info.fingerprint) == (187, b"AQADtEmUaFKS")
    assert b"".join(srs.rebuild(info, track)) == original  # the fingerprint never ends up in the track


def test_srs_without_fpcalc_has_no_fingerprint(tmp_path, monkeypatch):
    from sceneshelf.scene import srs
    monkeypatch.setenv("PATH", str(tmp_path))
    track = tmp_path / "01-a.mp3"
    _tagged_mp3(track, "Song")
    info = srs.read(srs.create_mp3(track))
    assert b"SRSP" not in srs.create_mp3(track) and info.fingerprint == b""


def test_a_crash_while_hardlinking_leaves_no_half_release(tmp_path):
    lib, inbox = tmp_path / "music", tmp_path / "downloads"
    src = make_release(inbox, "Band-Record-WEB-2017-GRP")
    dst = lib / "Hard Rock" / "2017" / "01" / src.name
    fs = SafeFS([str(lib)], [str(inbox)])
    # what a crash in the middle leaves behind: a hidden, unfinished folder
    stage = fs.staging(dst)
    stage.mkdir(parents=True)
    os.link(next(src.glob("*.mp3")), stage / "01-half.mp3")
    assert [r.path.name for r in scanner.walk(lib)] == []  # never seen as a release
    fs.link_tree(src, dst)  # the import runs again
    assert sorted(p.name for p in dst.iterdir()) == sorted(p.name for p in src.iterdir())
    assert not stage.exists() and list((lib / TRASH_DIR).rglob("01-half.mp3"))
    for p in src.iterdir():  # every source file is linked into the release, nothing was copied or lost
        assert p.stat().st_ino == (dst / p.name).stat().st_ino


def test_secrets_are_for_sceneshelfs_user_only(tmp_path):
    import stat
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"api_key": "k" * 32})
    mode = lambda p: stat.S_IMODE(p.stat().st_mode)
    assert mode(core.env.db_path) == 0o600 and mode(core.env.db_backup_dir) == 0o700
    core.create_backup()
    (backup,) = core.env.db_backup_dir.glob("sceneshelf-manual-*.zip")
    assert mode(backup) == 0o600 and not list(core.env.db_backup_dir.glob("*.part"))


def test_download_folders_inside_each_other_are_refused():
    assert "contain each other" in folder_problem(["/data/music"], ["/data/dl", "/data/dl/music"], Path("/config"))
    assert folder_problem(["/data/music"], ["/data/dl", "/data/slsk"], Path("/config")) is None


def test_symlinks_in_a_download_never_pull_other_files_into_the_library(tmp_path):
    music, downloads, elsewhere = tmp_path / "music", tmp_path / "dl", tmp_path / "dl" / "private"
    for f in (music, elsewhere):
        f.mkdir(parents=True)
    (elsewhere / "secret.txt").write_text("not music")
    release = downloads / "Artist-Album-WEB-2026-GRP"
    release.mkdir()
    (release / "01-track.flac").write_bytes(b"audio")
    (release / "link.txt").symlink_to(elsewhere / "secret.txt")
    (release / "folder").symlink_to(elsewhere, target_is_directory=True)
    fs = SafeFS([str(music)], [str(downloads)])
    for make, name in ((fs.link_tree, "a"), (fs.copy_tree, "b")):
        dst = music / name / release.name
        make(release, dst)
        assert sorted(p.name for p in dst.rglob("*")) == ["01-track.flac"]
    assert (elsewhere / "secret.txt").read_text() == "not music" and (release / "link.txt").is_symlink()


def test_checking_everything_on_an_unmounted_library_changes_nothing(lib, tmp_path):
    from sceneshelf.core import SceneShelf
    from sceneshelf.jobs import Job
    from sceneshelf.settings import Env
    music, downloads = lib
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(music)], "inbox_paths": [str(downloads)]})
    core.scan()
    before = [tuple(r) for r in core.db.query("SELECT id, path, status, checked_at FROM releases ORDER BY id")]
    assert before
    music.rename(tmp_path / "unmounted")  # the share is gone
    music.mkdir()  # an empty mount point is left
    job = Job(0, "check", "Check", lambda job: None, core.db)
    assert core.check_all(job).startswith("skipped")
    assert [tuple(r) for r in core.db.query("SELECT id, path, status, checked_at FROM releases ORDER BY id")] == before
