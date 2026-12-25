"""One test per bug found in the audit of 0.8.0: each fails without its fix."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sceneshelf.core import SceneShelf
from sceneshelf.library import repair
from sceneshelf.scene import sfv, srr
from sceneshelf.settings import Env
from sceneshelf.sources.srrdb import SrrdbFile, SrrdbRelease
from sceneshelf.web.app import create_app
from tests.conftest import NAME, NFO_TEXT

MP3 = b"\xff\xfb\x90\x00" + bytes(range(256)) * 40
NFO = NFO_TEXT.encode("cp437")


class FakeSrrdb:
    """srrdb with one release, or none."""

    def __init__(self, files=None):
        self.files = files

    def details(self, name, refresh=False):
        if name != NAME or self.files is None:
            return None
        return SrrdbRelease(name, [SrrdbFile(n, len(d), sfv.crc32_bytes(d)) for n, d in self.files.items()], [])

    def download_file(self, name, filename):
        return self.files[filename]

    def download_srr(self, name):
        return srr.write([srr.StoredFile(n, d) for n, d in self.files.items() if not n.endswith(".mp3")], "test")

    def search(self, *terms):
        return []

    def downloads_today(self):
        return 0

    def limit_reached(self):
        return False


@pytest.fixture
def core(tmp_path):
    (tmp_path / "music").mkdir()
    (tmp_path / "inbox").mkdir()
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(tmp_path / "music")], "inbox_paths": [str(tmp_path / "inbox")],
                              "sort_template": "{release}", "sort_unknown_date": "{release}", "transfer_mode": "copy",
                              "predb_sources": [], "nfodbru_enabled": False, "m2v_enabled": False})
    core.nfo_copies = lambda *a, **k: []
    use_srrdb(core)
    return core


def use_srrdb(core, files=None):
    fake = FakeSrrdb(files)
    core.srrdb = lambda: fake


def put(folder: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    return folder


def files_in(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def release_id(core, location="library") -> int:
    return core.db.scalar("SELECT id FROM releases WHERE location=?", (location,))


@pytest.fixture
def web(core):
    with TestClient(create_app(core), raise_server_exceptions=False) as client:
        client.post("/setup", data={"username": "u", "password": "password-123"}, follow_redirects=False)
        yield client


# -- names in mixed case ---------------------------------------------------------------
def test_repairs_find_files_whatever_their_case(core, tmp_path):
    use_srrdb(core, {"01-Eiskalt.mp3": MP3, "00-Nordlicht.nfo": NFO, "CD1/00-Cover.m3u": b"x.mp3\r\n"})
    folder = put(tmp_path / "music" / NAME, {"01-Eiskalt.mp3": MP3, "00-NORDLICHT.nfo": bytes(len(NFO)), "cd1/keep.txt": b"a"})
    core.scan()
    result = core.check_release(release_id(core), apply_repairs=True)
    assert not result.to_repair
    # the damaged NFO is replaced under its own name, the missing file comes back in srrdb's spelling
    assert files_in(folder) == ["00-NORDLICHT.nfo", "01-Eiskalt.mp3", "cd1/00-Cover.m3u", "cd1/keep.txt"]
    assert (folder / "00-NORDLICHT.nfo").read_bytes() == NFO


def test_on_disk_keeps_the_given_spelling_for_what_is_not_there(tmp_path):
    put(tmp_path, {"CD1/A.nfo": b"x"})
    assert repair.on_disk(tmp_path, "cd1/a.NFO") == tmp_path / "CD1" / "A.nfo"
    assert repair.on_disk(tmp_path, "cd1/New.nfo") == tmp_path / "CD1" / "New.nfo"
    assert repair.on_disk(tmp_path, "CD2/New.nfo") == tmp_path / "CD2" / "New.nfo"


# -- damaged releases ------------------------------------------------------------------
GOOD = {"01-eiskalt.mp3": MP3, "00-nordlicht.nfo": NFO}


# -- inbox without a reference ----------------------------------------------------------
def test_a_download_without_reference_waits_for_your_ok(core, tmp_path, web):
    put(tmp_path / "inbox" / NAME, {"01-eiskalt.mp3": MP3})
    core.import_folder(tmp_path / "inbox" / NAME)
    assert not (tmp_path / "music" / NAME).exists()
    rid = release_id(core, "inbox")
    assert f"/release/{rid}/import" in web.get("/inbox").text
    core.jobs.start()
    web.post(f"/release/{rid}/import", follow_redirects=False)
    until(lambda: not core.jobs.running())
    assert (tmp_path / "music" / NAME / "01-eiskalt.mp3").exists()


def until(done, seconds=10):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end
        time.sleep(0.02)


# -- undo, repairs, findings --------------------------------------------------------------------
def test_a_hidden_finding_stays_hidden(core, tmp_path):
    use_srrdb(core, {**GOOD, "00-Cover.nfo": NFO + b"x"})
    core.srrdb().download_file = core.srrdb().download_srr = lambda *a: (_ for _ in ()).throw(FileNotFoundError())
    put(tmp_path / "music" / NAME, GOOD)
    core.scan()
    rid = release_id(core)
    core.check_release(rid)
    assert core.db.scalar("SELECT status FROM releases") == "attention"
    core.hide_finding(core.db.scalar("SELECT id FROM findings"))
    assert core.db.scalar("SELECT status FROM releases") == "unverified"
    core.check_release(rid)
    assert core.db.scalar("SELECT status FROM releases") == "unverified"
    assert [tuple(r) for r in core.db.query("SELECT filename, resolved FROM findings")] == [("00-Cover.nfo", 1)]


# -- settings and buttons -------------------------------------------------------------------------
def test_a_second_click_says_that_the_task_is_already_running(core, web, tmp_path):
    put(tmp_path / "music" / NAME, GOOD)
    core.scan()
    url = f"/release/{release_id(core)}/check"
    assert "Check started." in web.post(url).text
    assert "Already running" in web.post(url).text
