import struct
import zlib

from sceneshelf.core import SceneShelf
from sceneshelf.library.health import HealthChecker
from sceneshelf.scene import srr, srr_music, srs
from sceneshelf.settings import Env

from .test_flows import FakeSrrdb, small_names, snapshot


def _flac(path, comment: bytes, frames: bytes = b"\xff\xf8" + bytes(range(256)) * 4, id3v1: bytes = b"") -> bytes:
    """Not playable, but laid out like a FLAC: marker, STREAMINFO, a last metadata block, frames."""
    data = (b"fLaC" + b"\x00\x00\x00\x22" + bytes(34) + b"\x84" + len(comment).to_bytes(3, "big") + comment
            + frames + id3v1)
    path.write_bytes(data)
    return data


def test_flac_srs_has_pyrescene_layout_and_restores_the_tags(tmp_path):
    track = tmp_path / "01-artist-song-grp.flac"
    original = _flac(track, b"TITLE=Song", id3v1=b"TAG" + bytes(125))
    data = srs.create(track, with_fingerprint=False)
    assert data.startswith(b"fLaCs") and b"\xff\xf8" + bytes(range(8)) in data  # signature, not the frames
    assert len(data) < len(original)
    info = srs.read(data)
    assert (info.name, info.size, info.crc32) == (track.name, len(original), zlib.crc32(original))
    _flac(track, b"TITLE=Song, edited by a player", id3v1=b"TAG" + bytes(125))
    assert srs.matches(info, track)
    assert b"".join(srs.rebuild(info, track)) == original
    _flac(track, b"TITLE=Song", frames=b"\xff\xf8" + bytes(1024))
    assert not srs.matches(info, track)


def test_fingerprint_block_of_a_flac_srs_is_read_back(tmp_path, monkeypatch):
    track = tmp_path / "a.flac"
    _flac(track, b"x")
    monkeypatch.setattr(srs, "fingerprint", lambda path: (42, b"AQAA"))
    data = srs.create(track)
    assert b"u" + (12).to_bytes(3, "big") + struct.pack("<LL", 42, 4) + b"AQAA" in data
    info = srs.read(data)
    assert (info.duration, info.fingerprint) == (42, b"AQAA")


def test_srs_names_keep_the_disc_folder_and_tell_twins_apart():
    assert srr_music.srs_names(["CD1/01.mp3", "CD2/01.mp3", "a.flac", "a.mp3", "cover.jpg"]) == {
        "CD1/01.mp3": "CD1/01.srs", "CD2/01.mp3": "CD2/01.srs", "a.flac": "a.flac.srs", "a.mp3": "a.mp3.srs"}


def test_srr_stores_what_pyrescene_stores(db, tmp_path):
    folder = tmp_path / "Artist-Album-WEB-2020-GRP"
    (folder / "CD1").mkdir(parents=True)
    kept = ["00-artist-album.nfo", "00-artist-album.sfv", "00-artist-album.m3u", "00-artist-album.jpg",
            "CD1/01-artist-song.cue", "Proof/x.png", "rip.log"]
    left = ["folder.jpg", "AlbumArtSmall.jpg", "my picture.jpg", "small.jpg", "notes.txt", "file_id.diz",
            "imdb.nfo", "rushchk.log", "00-other-release.m3u"]
    for name in kept + left:
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_bytes(b"x")
    (folder / "CD1/01-artist-song.flac").write_bytes(b"")
    _flac(folder / "CD1/01-artist-song.flac", b"x")
    listed = [(n.rsplit("/", 1)[-1], 1) for n in [*kept, "01-artist-song.flac"]]
    stored = srr.read(HealthChecker(db, None, tmp_path / "srr", file_list=lambda name: listed).build_srr(folder))
    assert sorted(i.name for i in stored.stored) == sorted([*kept, "CD1/01-artist-song.srs"])
    without_list = srr.read(HealthChecker(db, None, tmp_path / "srr").build_srr(folder))
    assert "00-other-release.m3u" in [i.name for i in without_list.stored]  # as pyReScene would


def test_put_adds_a_file_and_leaves_every_other_block_alone():
    old = srr.write([srr.StoredFile("a.nfo", b"nfo"), srr.StoredFile("a.sfv", b"old")], "pyReScene 0.7")
    rar_block = struct.pack("<HBHH", 0x7171, 0x71, 0, 11) + b"disc"
    new = srr.put(old + rar_block, srr.StoredFile("A.sfv", b"newer"))
    assert new.endswith(rar_block) and srr.read(new).app_name == "pyReScene 0.7"
    assert [(i.name, i.data) for i in srr.read(new).stored] == [("a.nfo", b"nfo"), ("A.sfv", b"newer")]


def _cache(tmp_path, release, files, without):
    srr_dir = tmp_path / "srr"
    srr_dir.mkdir()
    old = FakeSrrdb(files, [n for n in small_names(files) if n not in without])
    (srr_dir / f"{release.name}.srr").write_bytes(old.download_srr(release.name))
    return srr_dir


def test_one_missing_file_is_fetched_alone_and_put_into_the_kept_srr(db, release, tmp_path):
    files = snapshot(release)
    jpg = next(n for n in files if n.endswith(".jpg"))
    srr_dir = _cache(tmp_path, release, files, {jpg})
    (release / jpg).unlink()
    fake = FakeSrrdb(files, small_names(files))
    result = HealthChecker(db, fake, srr_dir).check(release)
    assert fake.single == [jpg] and fake.downloads == 1
    assert next(f for f in result.findings if f.filename == jpg).data == files[jpg]
    assert result.srr_path == srr_dir / f"{release.name}.srr"
    assert sorted(i.name for i in srr.read(result.srr_data).stored) == sorted(small_names(files))


def test_two_missing_files_reload_the_srr_once(db, release, tmp_path):
    files = snapshot(release)
    gone = {n for n in files if n.endswith((".jpg", ".nfo"))}
    srr_dir = _cache(tmp_path, release, files, gone)
    for name in gone:
        (release / name).unlink()
    fake = FakeSrrdb(files, small_names(files))
    result = HealthChecker(db, fake, srr_dir).check(release)
    assert fake.downloads == 1 and not fake.single
    assert {f.filename for f in result.to_repair} == gone
    assert sorted(i.name for i in srr.read(result.srr_data).stored) == sorted(small_names(files))


def test_a_file_you_have_completes_the_kept_srr_without_a_download(db, release, tmp_path):
    files = snapshot(release)
    jpg = next(n for n in files if n.endswith(".jpg"))
    fake = FakeSrrdb(files, small_names(files))
    result = HealthChecker(db, fake, _cache(tmp_path, release, files, {jpg})).check(release)
    assert fake.downloads == 0 and srr.read(result.srr_data).get(jpg).data == files[jpg]


def test_check_then_repair_downloads_the_file_only_once(release, tmp_path):
    files = snapshot(release)
    jpg = next(n for n in files if n.endswith(".jpg"))
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(release.parent)], "inbox_paths": [str(tmp_path / "inbox")]})
    core.scan()
    (release / jpg).unlink()
    fake = FakeSrrdb(files, small_names(files))
    core.srrdb = lambda: fake
    release_id = core.db.scalar("SELECT id FROM releases")
    core.check_release(release_id, apply_repairs=False)
    core.check_release(release_id, apply_repairs=True)
    assert fake.downloads == 1 and (release / jpg).read_bytes() == files[jpg]


def test_the_srr_inside_the_release_is_updated_with_a_backup(release, tmp_path):
    files = snapshot(release)
    jpg = next(n for n in files if n.endswith(".jpg"))
    in_folder = release / f"{release.name}.srr"
    in_folder.write_bytes(FakeSrrdb(files, [n for n in small_names(files) if n != jpg]).download_srr(release.name))
    before = in_folder.read_bytes()
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(release.parent)], "inbox_paths": [str(tmp_path / "inbox")],
                              "srr_store": "release"})
    core.scan()
    core.srrdb = lambda: FakeSrrdb(files, small_names(files))
    core.check_release(core.db.scalar("SELECT id FROM releases"), apply_repairs=False)
    assert srr.read(in_folder.read_bytes()).get(jpg).data == files[jpg]
    assert [p.read_bytes() for p in core.env.backup_dir.rglob("*.srr")] == [before]
