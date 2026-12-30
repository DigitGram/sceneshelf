"""Regression tests for the bugs found in the audit of 0.8.0."""

import io
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageFile

from sceneshelf import jobs as jobs_mod
from sceneshelf.core import SceneShelf
from sceneshelf.integrations import torrent, usenet
from sceneshelf.jobs import JobRunner
from sceneshelf.library import organize, release_info, repair, scanner
from sceneshelf.library.safefs import SafeFS, SafetyError
from sceneshelf.predb.missing import MissingReport, Rule, find_missing, refresh_wanted
from sceneshelf.predb.store import PreStore
from sceneshelf.scene import sfv, srr
from sceneshelf.scheduler import Scheduler
from sceneshelf.settings import Env, Settings, valid_timezone
from sceneshelf.sources import predatabase
from sceneshelf.sources.srrdb import Srrdb, SrrdbFile, SrrdbRelease, SrrdbUnavailable
from sceneshelf.web.app import create_app
from tests.conftest import NAME, NFO_TEXT

MP3 = b"\xff\xfb\x90\x00" + bytes(range(256)) * 40
NFO = NFO_TEXT.encode("cp437")
OTHER = "Beyonce-Dangerously_In_Love-WEB-2019-GRP"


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
        client.post("/setup", data={"username": "u", "password": "password-123", "password_repeat": "password-123"},
                    follow_redirects=False)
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
    with pytest.raises(SafetyError):
        repair.on_disk(tmp_path, "/etc/passwd")


# -- damaged releases ------------------------------------------------------------------
GOOD = {"01-eiskalt.mp3": MP3, "00-nordlicht.nfo": NFO}


def damaged_library(core, tmp_path) -> Path:
    use_srrdb(core, GOOD)
    folder = put(tmp_path / "music" / NAME, {**GOOD, "01-eiskalt.mp3": MP3[:-1] + b"!"})
    core.scan()
    core.db.execute("INSERT INTO wanted(name, state, updated_at) VALUES(?, 'done', 1)", (NAME,))
    core.check_release(release_id(core))
    return folder


def test_damage_puts_a_release_back_on_the_wanted_list(core, tmp_path):
    damaged_library(core, tmp_path)
    assert core.db.scalar("SELECT state FROM wanted") == "wanted"
    core.db.execute("INSERT INTO rules(name, genre, match_mode, sections, exclude, include_nuked, skip_dupes, auto_grab, "
                    "enabled) VALUES('r', 'Pop', 'contains', 'MP3', '', 0, 1, 'off', 1)")

    class Job:
        progress = staticmethod(lambda *a: None)
    core.refresh_missing(Job)
    assert core.db.scalar("SELECT state FROM wanted") == "wanted"  # the damaged copy does not count as arrived


def test_a_good_download_replaces_a_damaged_copy_and_undo_brings_it_back(core, tmp_path):
    folder = damaged_library(core, tmp_path)
    core.import_folder(put(tmp_path / "inbox" / NAME, GOOD))
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3
    assert core.db.scalar("SELECT status FROM releases WHERE location='library'") == "ok"
    assert core.db.scalar("SELECT state FROM wanted") == "done"
    assert core.undo(core.state_get("last_batch")) == []
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3[:-1] + b"!"
    assert core.db.scalar("SELECT status FROM releases WHERE location='library'") == "new"  # no longer "ok"


@pytest.mark.parametrize("download", ["damaged", "unknown"])
def test_a_download_that_does_not_check_out_replaces_nothing(core, tmp_path, download):
    folder = damaged_library(core, tmp_path)
    if download == "unknown":  # srrdb gone and no SFV: nothing proves the download
        use_srrdb(core)
    core.settings_store.save({"inbox_require_complete": False})
    core.import_folder(put(tmp_path / "inbox" / NAME, {**GOOD, "01-eiskalt.mp3": MP3[:-1] + b"?"}), approved=True)
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3[:-1] + b"!"
    assert not list((tmp_path / "music").glob(".sceneshelf-trash/*/*"))
    assert core.db.scalar("SELECT state FROM wanted") == "wanted"


def crc_line(name: str, data: bytes) -> bytes:
    return f"{name} {sfv.crc32_bytes(data)}\r\n".encode()


ZEROS = bytes(len(MP3))
TRACKS = {"01-eiskalt.mp3": MP3, "02-frost.mp3": MP3[::-1]}
SFV = {"00-nordlicht.sfv": b"".join(crc_line(n, d) for n, d in TRACKS.items())}


def discs(*wanted: int) -> dict[str, bytes]:
    return {f"CD{n}/{name}": data for n in wanted for name, data in
            (("01-a.mp3", MP3 + bytes([n])), (f"00-cd{n}.sfv", crc_line("01-a.mp3", MP3 + bytes([n]))))}


def test_a_download_with_only_the_right_sizes_replaces_nothing(core, tmp_path):
    folder = put(tmp_path / "music" / NAME, {**TRACKS, **SFV, "01-eiskalt.mp3": MP3[:-1] + b"!"})
    core.pre.file_list = lambda name: [(n, len(d)) for n, d in {**TRACKS, **SFV}.items()]
    core.settings_store.save({"srr_store": "off"})
    core.scan()
    core.check_release(release_id(core))
    # a stalled torrent with pre-allocated files: everything has its size, and nothing but zeros in it
    core.import_folder(put(tmp_path / "inbox" / NAME, {n: bytes(len(d)) for n, d in {**TRACKS, **SFV}.items()}))
    assert (folder / "02-frost.mp3").read_bytes() == TRACKS["02-frost.mp3"]
    assert core.db.scalar("SELECT state FROM wanted") == "wanted"
    core.import_folder(put(tmp_path / "inbox" / NAME, {**TRACKS, **SFV}))
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3  # the finished download does replace it


def test_a_download_with_only_the_right_sizes_waits_for_your_ok(core, tmp_path, web):
    core.pre.file_list = lambda name: [(n, len(d)) for n, d in {**TRACKS, **SFV}.items()]
    folder = put(tmp_path / "inbox" / NAME, {n: bytes(len(d)) for n, d in {**TRACKS, **SFV}.items()})
    core.import_folder(folder)
    assert not (tmp_path / "music" / NAME).exists()
    button = f"/release/{release_id(core, 'inbox')}/import"
    assert button in web.get("/inbox").text
    core.check_release(release_id(core, "inbox"))
    assert button in web.get("/inbox").text


def test_a_disc_without_its_sfv_waits_for_your_ok(core, tmp_path):
    core.import_folder(put(tmp_path / "inbox" / NAME, {**discs(1), "CD2/01-a.mp3": ZEROS}))
    assert not (tmp_path / "music" / NAME).exists()
    assert not list((tmp_path / "config").rglob("*.sceneshelf.srr"))  # nor is it taken for the whole release later
    core.import_folder(put(tmp_path / "inbox" / NAME, discs(2)))
    assert (tmp_path / "music" / NAME / "CD2/01-a.mp3").exists()
    assert list((tmp_path / "config").rglob("*.sceneshelf.srr"))


def test_a_damaged_copy_nobody_has_checked_yet_is_replaced_too(core, tmp_path, monkeypatch):
    folder = damaged_library(core, tmp_path)
    real = organize.Mover.transfer

    def full(*args):
        raise organize.TransferError("disk full")
    monkeypatch.setattr(organize.Mover, "transfer", full)
    core.import_folder(put(tmp_path / "inbox" / NAME, GOOD))  # puts the old copy back, as a new entry
    monkeypatch.setattr(organize.Mover, "transfer", real)
    core.import_folder(tmp_path / "inbox" / NAME)
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3


def test_an_unreadable_library_copy_does_not_stop_the_import(core, tmp_path):
    use_srrdb(core, GOOD)
    folder = put(tmp_path / "music" / NAME, {"00-nordlicht.nfo": NFO, "02-frost.mp3": MP3})
    (folder / "01-eiskalt.mp3").symlink_to(tmp_path / "gone.mp3")
    core.scan()
    assert core.import_folder(put(tmp_path / "inbox" / NAME, GOOD)) == "already in the library"


def test_a_library_copy_with_more_tracks_stays_and_a_backup_folder_does_not_count(core, tmp_path):
    folder = damaged_library(core, tmp_path)
    put(folder, {"Healthcheck_Backup/01-old.mp3": MP3, "02-bonus.mp3": MP3})
    assert "tracks this download lacks" in core.import_folder(put(tmp_path / "inbox" / NAME, GOOD))
    (folder / "02-bonus.mp3").unlink()
    core.import_folder(tmp_path / "inbox" / NAME)
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3


@pytest.mark.parametrize("tracks_known_missing", [False, True])
def test_half_a_release_replaces_nothing(core, tmp_path, tracks_known_missing):
    """Without srrdb the download's own SFVs are the reference, and a disc that has not started has none."""
    old = {**discs(1, 2), "CD1/01-a.mp3": MP3 + b"?"}
    if tracks_known_missing:
        del old["CD2/01-a.mp3"]
    folder = put(tmp_path / "music" / NAME, old)
    core.scan()
    core.check_release(release_id(core))
    core.import_folder(put(tmp_path / "inbox" / NAME, discs(1)))
    assert files_in(folder) == sorted(old)
    assert core.db.scalar("SELECT state FROM wanted") == "wanted"
    core.import_folder(put(tmp_path / "inbox" / NAME, discs(2)))  # the second disc arrives
    assert (folder / "CD1/01-a.mp3").read_bytes() == MP3 + b"\x01"
    assert core.db.scalar("SELECT state FROM wanted") == "done"


def test_a_replacement_is_compared_by_crc_even_when_that_is_switched_off(core, tmp_path):
    folder = damaged_library(core, tmp_path)
    core.settings_store.save({"verify_audio": False})
    core.import_folder(put(tmp_path / "inbox" / NAME, {**GOOD, "01-eiskalt.mp3": ZEROS}))
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3[:-1] + b"!"


def test_an_unfinished_replacement_can_be_imported_later(core, tmp_path):
    folder = damaged_library(core, tmp_path)
    core.import_folder(put(tmp_path / "inbox" / NAME, {**GOOD, "01-eiskalt.mp3": MP3[:100]}))
    put(tmp_path / "inbox" / NAME, GOOD)

    class Job:
        progress = staticmethod(lambda *a: None)
    core.import_inbox(Job)
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3


def http_error(status: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(str(status), request=httpx.Request("POST", "http://c"), response=httpx.Response(status))


class SlowClient:
    """A torrent client that queues its moves. ``run`` carries them out, overwriting what is there."""

    def __init__(self, folder: Path):
        self.folder, self.queue = folder, []

    def find(self, folder):
        found = str(self.folder) == str(folder)
        return torrent.Torrent("1", self.folder.name, str(self.folder.parent), 1.0) if found else None

    def seeds(self, folder):
        return self.find(folder) is not None

    def move(self, found, new_save_path):
        self.queue.append(Path(new_save_path) / found.name)

    def run(self):
        for target in self.queue:
            target.mkdir(parents=True, exist_ok=True)
            for path in list(self.folder.iterdir()):
                path.replace(target / path.name)
            self.folder.rmdir()
            self.folder = target
        self.queue = []


def test_the_old_copy_stays_in_the_trash_while_the_client_may_still_move(core, tmp_path, monkeypatch):
    folder = damaged_library(core, tmp_path)
    client = SlowClient(put(tmp_path / "inbox" / NAME, GOOD))
    core.torrent_client = lambda: client
    core.settings_store.save({"transfer_mode": "client"})
    monkeypatch.setattr(organize.Mover, "CLIENT_START", 0)
    monkeypatch.setattr(organize.Mover, "poll", 0)
    core.db.execute("UPDATE wanted SET renew=1")
    message = core.import_folder(client.folder)
    assert "the old copy is in the trash folder" in message
    assert core.db.scalar("SELECT renew FROM wanted") == 0  # the copy that arrives later ends the search
    assert core.db.scalar("SELECT COUNT(*) FROM events WHERE level='error' AND message LIKE 'the old copy is%'") == 1
    batch = core.state_get("last_batch")
    assert any("may still move" in problem for problem in core.undo(batch))  # nor does Undo put it in the way
    assert not folder.exists()
    client.run()
    kept = list((tmp_path / "music").glob(".sceneshelf-trash/**/01-eiskalt.mp3"))
    assert [p.read_bytes() for p in kept] == [MP3[:-1] + b"!"]
    assert any("still there" in problem for problem in core.undo(batch))  # the client now moves it back
    client.run()
    assert core.undo(batch) == []
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3[:-1] + b"!"


@pytest.mark.parametrize("end", ["removed", "hours later"])
def test_the_old_copy_comes_back_when_the_client_will_not_move_any_more(core, tmp_path, monkeypatch, end):
    folder = damaged_library(core, tmp_path)
    client = SlowClient(put(tmp_path / "inbox" / NAME, GOOD))
    core.torrent_client = lambda: client
    core.settings_store.save({"transfer_mode": "client"})
    monkeypatch.setattr(organize.Mover, "CLIENT_START", 0)
    monkeypatch.setattr(organize.Mover, "poll", 0)
    core.import_folder(client.folder)
    assert core.undo(core.state_get("last_batch")) and not folder.exists()
    if end == "removed":
        client.folder = tmp_path / "gone"
    else:
        core.db.execute("UPDATE journal SET created_at=created_at-?", (organize.Mover.CLIENT_FINISH + 60,))
    core.undo(core.state_get("last_batch"))
    assert (folder / "01-eiskalt.mp3").exists()


@pytest.mark.parametrize("error, unclear", [(httpx.ReadTimeout("slow"), True), (httpx.ConnectError("refused"), False),
                                            (http_error(504), True), (http_error(403), False),
                                            (torrent.MoveUnclear("no answer"), True), (RuntimeError("no such torrent"), False)])
def test_a_move_without_an_answer_counts_as_under_way(core, tmp_path, error, unclear):
    folder = damaged_library(core, tmp_path)
    client = SlowClient(put(tmp_path / "inbox" / NAME, GOOD))

    def move(*args):
        raise error
    client.move = move
    core.torrent_client = lambda: client
    core.settings_store.save({"transfer_mode": "client"})
    core.import_folder(client.folder)
    assert folder.exists() is not unclear


def test_the_damaged_copy_stays_when_the_new_one_cannot_be_moved_in(core, tmp_path, monkeypatch):
    folder = damaged_library(core, tmp_path)

    def full(*args):
        raise organize.TransferError("disk full")
    monkeypatch.setattr(organize.Mover, "transfer", full)
    core.import_folder(put(tmp_path / "inbox" / NAME, GOOD))
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3[:-1] + b"!"
    assert core.db.scalar("SELECT COUNT(*) FROM releases WHERE location='library'") == 1
    assert core.db.scalar("SELECT state FROM wanted") == "wanted"


def test_a_damaged_copy_that_still_seeds_stays(core, tmp_path):
    folder = damaged_library(core, tmp_path)
    core._still_seeding = lambda f: f == folder
    core.import_folder(put(tmp_path / "inbox" / NAME, GOOD))
    assert (folder / "01-eiskalt.mp3").read_bytes() == MP3[:-1] + b"!"


def test_a_new_copy_you_ask_for_replaces_an_intact_one(core, web, tmp_path):
    use_srrdb(core, GOOD)
    folder = put(tmp_path / "music" / NAME, {**GOOD, "note.txt": b"only in the old copy"})
    core.scan()
    core.check_release(release_id(core))
    core.db.execute("INSERT INTO wanted(name, state, updated_at) VALUES(?, 'done', 1)", (NAME,))  # fetched once before
    page = f"/release/{release_id(core)}"
    assert "Add to the wanted list" in web.get(page).text
    web.post(page + "/wanted")
    assert "Add to the wanted list" not in web.get(page).text

    refresh_wanted(core.db, MissingReport(Rule(1, "r", "Pop", "contains", ["MP3"], None, None, [], False, True, "off", True)))
    assert core.db.scalar("SELECT state FROM wanted") == "wanted"  # having a copy does not end the search

    core.import_folder(put(tmp_path / "inbox" / NAME, {**GOOD, "01-eiskalt.mp3": MP3[:-1] + b"?"}))
    assert (folder / "note.txt").exists()  # a damaged download replaces nothing
    put(tmp_path / "inbox" / NAME, GOOD)
    core.import_folder(tmp_path / "inbox" / NAME)
    assert (folder / "01-eiskalt.mp3").exists() and not (folder / "note.txt").exists()
    assert tuple(core.db.one("SELECT state, renew FROM wanted")) == ("done", 0)
    core.undo(core.state_get("last_batch"))
    assert (folder / "note.txt").exists()


def test_a_download_you_did_not_ask_for_never_replaces_an_intact_copy(core, web, tmp_path):
    use_srrdb(core, GOOD)
    folder = put(tmp_path / "music" / NAME, {**GOOD, "note.txt": b"only in the old copy"})
    core.scan()
    web.post(f"/release/{release_id(core)}/wanted")
    web.post("/wanted/ignore", data={"name": NAME})  # changed your mind
    core.import_folder(put(tmp_path / "inbox" / NAME, GOOD))
    assert (folder / "note.txt").exists()


def test_asking_for_a_new_copy_searches_the_indexers_at_once(core, web, tmp_path, monkeypatch):
    put(tmp_path / "music" / NAME, GOOD)
    core.scan()
    core.settings_store.save({"usenet_client": "sabnzbd", "newznab": [{"name": "i", "url": "http://i.invalid", "api_key": "",
                                                                       "categories": "3000"}]})
    web.post(f"/release/{release_id(core)}/wanted")
    assert core.db.scalar("SELECT COUNT(*) FROM jobs WHERE kind='grab'") == 1


# -- messages with several results --------------------------------------------------------
def rows(page: str) -> list[tuple[str, str]]:
    """(mark, text) of each row in the message on top of a page."""
    return [(mark, re.sub(r"<[^>]+>", " ", body).strip()) for mark, body in
            re.findall(r'<li class="(yes|no|neutral)">(.*?)</li>', page, re.S)]


def test_checking_the_folders_shows_one_row_each(core, web, tmp_path):
    core.settings_store.save({"library_paths": [str(tmp_path / "music"), "/not/mounted"]})
    page = web.post("/settings?test=folders", data={}).text
    assert '<div class="flash error">Settings saved. Folders:' in page  # a missing folder is no good news
    found = rows(page)
    assert [mark for mark, _text in found] == ["yes", "no", "yes", "yes"]
    assert "/not/mounted" in found[1][1] and "mounted into the container" in found[1][1]


def test_one_broken_indexer_does_not_hide_the_others(core, web, monkeypatch):
    def search(self, text):
        if self.name == "bad":
            raise ValueError("key refused")
        return ["hit"]
    monkeypatch.setattr(usenet.Newznab, "search", search)
    core.settings_store.save({"newznab": [{"name": n, "url": "http://i.invalid", "api_key": "", "categories": "3000"}
                                          for n in ("bad", "good")]})
    for service, answer in (("indexers", "1 result"), ("usenet", "answers")):
        bad, good = rows(web.post(f"/settings?test={service}", data={}).text)
        assert bad[0] == "no" and "key refused" in bad[1]
        assert good[0] == "yes" and answer in good[1]


def test_an_undo_with_many_problems_lists_the_first_ones(core, web, monkeypatch):
    monkeypatch.setattr(core, "undo", lambda batch: [f"/music/{'x' * 300}{n}: <gone>" for n in range(9)])
    page = web.post("/sorting/undo/b").text  # nine long paths would not fit into the session cookie
    assert "Undone with problems:" in page and len(rows(page)) == 6 and "and 4 more" in page
    assert "<gone>" not in page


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


def test_import_anyway_shows_up_for_a_held_download_with_a_damaged_nfo(core, tmp_path, web):
    core.import_folder(put(tmp_path / "inbox" / NAME, {"01-eiskalt.mp3": MP3, "00-nordlicht.nfo": bytes(500)}))
    rid = release_id(core, "inbox")
    assert core.db.scalar("SELECT status FROM releases WHERE id=?", (rid,)) == "attention"
    assert f"/release/{rid}/import" in web.get("/inbox").text


def test_a_folder_without_a_release_name_says_why_it_stays(core, tmp_path, web):
    core.import_folder(put(tmp_path / "inbox" / "2019 - Album", {"01-eiskalt.mp3": MP3}))
    page = web.get("/inbox").text
    assert "not a scene release name" in page and f"/release/{release_id(core, 'inbox')}/import" not in page
    assert core.db.scalar("SELECT COUNT(*) FROM events WHERE level='warn'") == 0


def test_an_old_inbox_page_does_not_touch_a_library_release(core, tmp_path, web):
    use_srrdb(core, GOOD)
    put(tmp_path / "music" / NAME, GOOD)
    core.scan()
    core.check_release(release_id(core))
    assert "in the library already" in web.post(f"/release/{release_id(core)}/import").text
    assert core.db.scalar("SELECT status FROM releases") == "ok"


def test_watching_switched_off_and_on_again_finds_the_folders_anew(core, tmp_path, monkeypatch):
    import watchfiles
    folder = put(tmp_path / "inbox" / NAME, GOOD)
    core.settings_store.save({"inbox_watch": True, "inbox_settle_seconds": 3600})
    scheduler = Scheduler(core)

    def changes(*args, **kwargs):
        core.settings_store.save({"inbox_watch": False})
        scheduler._flush_inbox()
        core.settings_store.save({"inbox_watch": True})
        yield set()
        raise AssertionError("the watcher did not start over")
    monkeypatch.setattr(watchfiles, "watch", changes)
    scheduler._watch_inbox()
    assert not scheduler._pending
    monkeypatch.setattr(watchfiles, "watch", lambda *a, **k: iter(()))
    scheduler._watch_inbox()
    assert list(scheduler._pending) == [folder]


def test_a_long_message_fits_into_the_cookie(core, web, monkeypatch):
    monkeypatch.setattr(core, "undo", lambda batch: ["ä" * 300 for _n in range(9)])
    answer = web.post("/sorting/undo/b", follow_redirects=False)
    assert len(answer.headers["set-cookie"]) < 4096
    assert len(rows(web.get("/sorting").text)) == 6
    monkeypatch.setattr(core, "undo", lambda batch: (_ for _ in ()).throw(SafetyError("ä" * 2000)))
    assert len(web.post("/sorting/undo/b", follow_redirects=False).headers["set-cookie"]) < 4096


def until(done, seconds=10):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end
        time.sleep(0.02)


# -- jobs and threads --------------------------------------------------------------------
def test_a_locked_database_does_not_end_a_worker(db, monkeypatch):
    import sqlite3
    monkeypatch.setattr(jobs_mod.time, "sleep", lambda s: None)
    runner = JobRunner(db)
    real, broken = db.execute, threading.Event()
    broken.set()

    def execute(sql, params=()):
        if broken.is_set() and sql.startswith("UPDATE jobs"):
            raise sqlite3.OperationalError("database is locked")
        return real(sql, params)
    monkeypatch.setattr(db, "execute", execute)
    ran = []
    runner.start()
    runner.submit("a", "first", lambda job: job.progress(1.0, "x") or ran.append(1))
    until(lambda: not runner.running())
    broken.clear()
    runner.submit("a", "second", lambda job: ran.append(2))
    until(lambda: not runner.running())
    assert ran == [1, 2]
    assert db.scalar("SELECT state FROM jobs WHERE title='second'") == "done"


def test_the_twin_search_never_holds_the_database_for_long(db, monkeypatch):
    store = PreStore(db)
    monkeypatch.setattr(PreStore, "TWIN_CHUNK", 2)
    store.upsert([(f"Artist-Song_{i}-WEB-2020-GRP", "MP3", "GRP", 1_600_000_000 + i, 0, 0, 0, None, None, None)
                  for i in range(5)], "ngp")
    steps = []
    store.merge_twin_steps(note=lambda done, top: steps.append((done, db.connect().in_transaction)))
    assert steps == [(2, False), (4, False), (5, False)]


def test_the_inbox_watcher_survives_a_vanished_share(core, monkeypatch):
    from sceneshelf import scheduler as sched
    calls = []

    class Enough(BaseException):
        pass

    def inbox():
        calls.append(1)
        if len(calls) == 3:
            raise Enough
        raise OSError("share is gone")
    scheduler = Scheduler(core)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(scheduler, "_watch_inbox", inbox)
    with pytest.raises(Enough):
        scheduler._watch_loop()


# -- watch rules ---------------------------------------------------------------------------
RULE = {"name": "r", "genre": "Pop", "match_mode": "contains", "sections": "MP3"}


@pytest.mark.parametrize("bad", [{"exclude": "re:("}, {"genre": "(", "match_mode": "regex"}, {"date_from": "2023-02-30"}])
def test_a_broken_rule_is_refused_and_a_stored_one_breaks_no_page(core, web, bad):
    web.post("/rules", data=RULE | bad)
    assert core.rules() == []
    row = {"exclude": "", "date_from": None} | RULE | bad
    core.db.execute("INSERT INTO rules(name, genre, match_mode, sections, date_from, exclude, include_nuked, skip_dupes, "
                    "auto_grab, enabled) VALUES(:name, :genre, :match_mode, :sections, :date_from, :exclude, 0, 1, 'off', 1)",
                    row)
    for page in ("/", "/missing", "/missing/1", "/missing/1/export.txt"):
        assert web.get(page).status_code == 200


def test_rule_numbers_are_kept_until_the_rule_changes(core, monkeypatch):
    from sceneshelf import core as core_mod
    monkeypatch.setattr(core_mod, "KEPT_FROM", 0)
    counted = []
    monkeypatch.setattr(core_mod, "find_missing", lambda db, rule: counted.append(rule.genre) or find_missing(db, rule))
    rule = Rule(1, "r", "Pop", "contains", ["MP3"], None, None, [], False, True, "off", True)
    assert core.rule_numbers(rule) == core.rule_numbers(rule)
    rule.genre = "Rock"
    core.rule_numbers(rule)
    assert counted == ["Pop", "Rock"]


def test_export_of_a_rule_with_any_name(core, web):
    web.post("/rules", data=RULE | {"name": 'Чёрный "Rock"'})
    answer = web.get("/missing/1/export.csv")
    assert answer.status_code == 200 and "filename*=UTF-8''" in answer.headers["content-disposition"]


# -- sources -------------------------------------------------------------------------------
def srrdb_with(db, handler, **account) -> Srrdb:
    client = Srrdb(db, **account)
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    return client


@pytest.mark.parametrize("answer", [httpx.Response(429), httpx.Response(403, text="no"), httpx.Response(200, text="<html>")])
def test_an_srrdb_error_is_not_remembered_as_unknown_release(db, answer):
    with pytest.raises(SrrdbUnavailable):
        srrdb_with(db, lambda request: answer).details(NAME)
    assert db.scalar("SELECT COUNT(*) FROM srrdb_cache") == 0


@pytest.mark.parametrize("answer", [httpx.Response(200, text="[]"), httpx.Response(404, text="gone")])
def test_an_unknown_release_is_remembered(db, answer):
    assert srrdb_with(db, lambda request: answer).details(NAME) is None
    assert db.scalar("SELECT found FROM srrdb_cache") == 0


def test_an_unreachable_srrdb_login_is_an_outage(db):
    def down(request):
        raise httpx.ConnectTimeout("no answer")
    with pytest.raises(SrrdbUnavailable):
        srrdb_with(db, down, username="u", password="p").download_srr(NAME)


def test_an_outage_marks_no_nfo_as_read(db):
    store = PreStore(db)
    store.upsert([(f"Artist-Song_{i}-WEB-2020-GRP", "MP3", "GRP", 1_600_000_000 + i, 0, 0, 0, None, None, f"{i + 1}:abc")
                  for i in range(8)], "predatabase")
    asked = []
    client = predatabase.PreDatabase()
    client._http = httpx.Client(transport=httpx.MockTransport(lambda r: asked.append(1) or httpx.Response(503)))
    assert store.enrich_from_nfos(client, ["MP3"], 100) == 0
    assert len(asked) == store.NFO_FAILURES
    assert db.scalar("SELECT COUNT(*) FROM pre WHERE nfo_tried=1") == 0
    client._http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    store.enrich_from_nfos(client, ["MP3"], 100)
    assert db.scalar("SELECT COUNT(*) FROM pre WHERE nfo_tried=1") == 8


def test_arrived_downloads_count_for_the_daily_limit(core):
    now = int(time.time())
    core.db.connect().executemany("INSERT INTO wanted(name, state, last_try, updated_at) VALUES(?,?,?,?)", [
        ("a", "grabbed", now, now), ("b", "done", now, now), ("c", "done", now - 3 * 86400, now), ("d", "wanted", now, now)])
    assert core.grabs_today() == 2


# -- library scan ----------------------------------------------------------------------------
def test_moved_releases_leave_the_index_and_lost_ones_wait_for_your_ok(core, web, tmp_path, monkeypatch):
    monkeypatch.setattr(scanner, "GONE_LIMIT_ABS", 1)
    music = tmp_path / "music"
    names = [f"Artist-Album_{i}-WEB-2020-GRP" for i in range(6)]
    for name in names:
        put(music / name, {"01-a.mp3": MP3})
    core.scan()
    (music / "Pop").mkdir()
    for name in names[:3]:  # sorted by hand
        os.rename(music / name, music / "Pop" / name)
    core.scan()
    assert core.db.scalar("SELECT COUNT(*) FROM releases") == 6 and core.stats()["held"] == 0
    (tmp_path / "away").mkdir()
    for name in names[3:]:
        os.rename(music / name, tmp_path / "away" / name)
    core.scan()
    assert core.db.scalar("SELECT COUNT(*) FROM releases") == 6 and core.stats()["held"] == 3
    assert "/actions/drop-gone" in web.get("/").text
    core.jobs.start()
    web.post("/actions/drop-gone")
    until(lambda: not core.jobs.running())
    assert core.db.scalar("SELECT COUNT(*) FROM releases") == 3 and core.stats()["held"] == 0


# -- undo, repairs, findings --------------------------------------------------------------------
def test_undo_goes_on_when_the_torrent_client_is_down(db, tmp_path):
    class Down:
        def find(self, folder):
            raise httpx.ConnectError("refused")
    put(tmp_path / "music" / "new" / NAME, {"01-a.mp3": MP3})
    for op, src, dst in (("move", tmp_path / "music" / NAME, tmp_path / "music" / "new" / NAME),
                         ("client", tmp_path / "inbox" / OTHER, tmp_path / "music" / OTHER)):
        db.execute("INSERT INTO journal(batch, op, src, dst, created_at) VALUES('b',?,?,?,1)", (op, str(src), str(dst)))
    problems = organize.Mover(db, SafeFS([str(tmp_path / "music")], [str(tmp_path / "inbox")]), Down()).undo("b")
    assert len(problems) == 1 and OTHER in problems[0]
    assert (tmp_path / "music" / NAME / "01-a.mp3").exists()


def test_repair_all_goes_on_after_an_unreadable_release(core, tmp_path, monkeypatch):
    use_srrdb(core, GOOD)
    for name in (NAME, OTHER):
        put(tmp_path / "music" / name, {"01-eiskalt.mp3": MP3})
    core.scan()
    for row in core.db.query("SELECT id FROM releases"):
        core.db.execute("INSERT INTO findings(release_id, filename, kind, action, detail) VALUES(?,'x.nfo','missing','replace','')",
                        (row["id"],))
    seen, real = [], core.check_release

    def check(rid, **kwargs):
        seen.append(rid)
        if len(seen) == 1:
            raise PermissionError("denied")
        return real(rid, **kwargs)
    monkeypatch.setattr(core, "check_release", check)

    class Job:
        progress = staticmethod(lambda *a: None)
    core.repair_all(Job)
    assert len(seen) == 2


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


def test_a_large_video_is_not_read_into_memory(core, tmp_path, monkeypatch):
    use_srrdb(core)
    folder = put(tmp_path / "music" / NAME, {"01-eiskalt.mp3": MP3, "clip.mkv": b"x"})
    read = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: read.append(self.name) or real(self))
    core.checker().check(folder)
    assert not {"clip.mkv", "01-eiskalt.mp3"} & set(read)


# -- settings and buttons -------------------------------------------------------------------------
def test_a_wrong_time_zone_is_refused_and_a_stored_one_becomes_utc(core, web):
    web.post("/settings", data={"has_timezone": "1", "timezone": "Europe/Berln"})
    assert core.settings.timezone == Settings().timezone
    core.settings_store.save({"timezone": "Europe/Berln"})
    assert core.settings.timezone == "UTC"
    assert web.get("/predb").status_code == 200
    assert [valid_timezone(z) for z in ("Europe/Berlin", "", "Europe", "../x")] == ["Europe/Berlin", "UTC", "UTC", "UTC"]


def test_only_switching_pre_list_genres_off_clears_them_and_in_the_background(core, web):
    core.pre.upsert([(NAME, "MP3", "GRP", 1_600_000_000, 0, 0, 0, None, "Pop", None)], "dump")
    genre = "SELECT genre FROM pre"
    core.settings_store.save({"genre_from_pre_field": True})
    web.post("/settings", data={"has_genre_from_pre_field": "1", "genre_from_pre_field": "1"})
    assert core.jobs.running() == []
    web.post("/settings", data={"has_genre_from_pre_field": "1"})
    assert core.jobs.running() == ["genre-policy"] and core.db.scalar(genre) == "Pop"
    core.jobs.start()
    until(lambda: not core.jobs.running())
    assert core.db.scalar(genre) is None


def test_a_second_click_says_that_the_task_is_already_running(core, web, tmp_path):
    put(tmp_path / "music" / NAME, GOOD)
    core.scan()
    url = f"/release/{release_id(core)}/check"
    assert "Check started." in web.post(url).text
    assert "Already running" in web.post(url).text


# -- torrent clients ---------------------------------------------------------------------------------
def qbittorrent(torrents) -> torrent.QBittorrent:
    client = torrent.QBittorrent("http://qb")
    client.asked = 0

    def handler(request):
        client.asked += 1
        return httpx.Response(200, json=torrents)
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def test_a_renamed_torrent_is_found_by_its_folder():
    client = qbittorrent([{"hash": "h", "name": "My name", "save_path": "/data/inbox/", "content_path": f"/data/inbox/{NAME}"}])
    assert client.find(f"/data/inbox/{NAME}").id == "h"


def test_a_torrent_without_its_own_folder_is_not_moved(db, tmp_path):
    """The client would spread its files over the genre folder."""
    src = put(tmp_path / "inbox" / NAME, {"01-a.mp3": MP3})
    client = qbittorrent([{"hash": "h", "name": NAME, "save_path": str(src), "content_path": str(src)}])
    client.move = lambda *a: pytest.fail("moved")
    mover = organize.Mover(db, SafeFS([str(tmp_path / "music")], [str(tmp_path / "inbox")]), client)
    with pytest.raises(organize.TransferError):
        mover.transfer(organize.Plan(None, NAME, src, tmp_path / "music" / "Pop" / NAME), "client", "b", True)


def test_the_torrent_list_is_fetched_once_for_many_releases():
    client = qbittorrent([{"hash": "h", "name": NAME, "save_path": "/data"}])
    assert [client.seeds(f"/data/{n}") for n in (NAME, OTHER, "x")] == [True, False, False]
    assert client.asked == 1
    client.move(torrent.Torrent("h", NAME, "/data", 1.0), "/elsewhere")
    client.seeds(f"/data/{NAME}")
    assert client.asked == 3  # the list, the move, and the list again: the kept one is old now


# -- backups ------------------------------------------------------------------------------------------
def test_the_backup_list_does_not_read_whole_backups(core, monkeypatch):
    core.create_backup("manual")
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("read the whole file"))
    assert [b["kind"] == "Unreadable" for b in core.backups()] == [False]


# -- covers -------------------------------------------------------------------------------------------
def with_cover(core) -> tuple[int, Path]:
    folder = put(Path(core.settings.library_paths[0]) / NAME, {"01-a.mp3": MP3})
    Image.effect_noise((400, 400), 90).save(folder / "00-front.jpg")
    core.scan()
    return core.db.scalar("SELECT id FROM releases"), folder / "00-front.jpg"


def kept_preview(core) -> Path:
    return next(core.env.thumb_dir.glob("*.jpg"))


def test_a_cover_being_sent_stays_whole_when_it_is_made_again(core):
    """The browser got an empty cover, and kept it for a day."""
    release_id, cover = with_cover(core)
    before = core.cover_thumb(release_id)
    with kept_preview(core).open("rb") as sending:
        Image.new("RGB", (400, 400)).save(cover)
        os.utime(cover, (time.time() + 60,) * 2)
        assert core.cover_thumb(release_id) != before
        assert sending.read() == before


def test_browsers_opening_the_cover_grid_at_once_all_get_covers(core, monkeypatch):
    release_id, _cover = with_cover(core)
    everyone, make = threading.Barrier(8), release_info.thumbnail
    monkeypatch.setattr(release_info, "thumbnail", lambda data: (everyone.wait(10), make(data))[1])
    with ThreadPoolExecutor(8) as browsers:
        covers = list(browsers.map(lambda _: core.cover_thumb(release_id), range(8)))
    assert len(set(covers)) == 1 and covers[0].endswith(b"\xff\xd9")


def test_a_cut_cover_gets_a_preview_without_loosening_the_check(monkeypatch):
    """Pillow's "load cut pictures" switch counts for the whole program: other previews and the check too."""
    out = io.BytesIO()
    Image.effect_noise((400, 400), 90).save(out, "JPEG")
    cut, load, switch = out.getvalue()[:-9000], Image.Image.convert, []
    monkeypatch.setattr(Image.Image, "convert", lambda *a: (switch.append(ImageFile.LOAD_TRUNCATED_IMAGES), load(*a))[1])
    assert release_info.thumbnail(cut)
    assert switch == [False]


def test_a_new_cover_with_an_old_date_gets_a_new_preview(core):
    """Unpackers keep the dates from the archive, so a new cover can look older than its preview."""
    release_id, cover = with_cover(core)
    os.utime(cover, (1_000_000_000,) * 2)
    before = core.cover_thumb(release_id)
    Image.new("RGB", (400, 400)).save(cover)
    os.utime(cover, (1_000_000_000,) * 2)  # both from the same archive
    after = core.cover_thumb(release_id)
    assert after != before and core.cover_thumb(release_id) == after


def test_an_empty_preview_left_by_a_crash_is_made_again(core):
    release_id, _cover = with_cover(core)
    core.cover_thumb(release_id)
    kept_preview(core).write_bytes(b"")
    assert core.cover_thumb(release_id)


def test_a_preview_is_made_only_once(core, monkeypatch):
    release_id, _cover = with_cover(core)
    core.cover_thumb(release_id)
    kept = kept_preview(core)
    rounded = kept.stat().st_mtime_ns // 1000 * 1000  # some file systems store less than nanoseconds
    os.utime(kept, ns=(rounded, rounded))
    monkeypatch.setattr(release_info, "thumbnail", lambda data: pytest.fail("made again"))
    assert core.cover_thumb(release_id)


def test_covers_show_even_when_no_preview_can_be_kept(core):
    release_id, _cover = with_cover(core)
    core.env.thumb_dir.parent.mkdir(parents=True, exist_ok=True)
    core.env.thumb_dir.write_text("a file where the folder should be")
    assert core.cover_thumb(release_id).startswith(b"\xff\xd8")


def test_the_browser_loads_a_repaired_cover_at_once(web, core):
    """Previews may stay in the browser for a day, so their address has to change with every check."""
    release_id, _cover = with_cover(core)
    core.db.execute("UPDATE releases SET checked_at=1234567890")
    assert f"/release/{release_id}/thumb?v=1234567890" in web.get("/library?view=covers").text


# -- undoing a repair ---------------------------------------------------------------------------------
def test_an_undone_repair_shows_as_damaged_again(core, tmp_path):
    use_srrdb(core, {"01-eiskalt.mp3": MP3, "CD1/00-nordlicht.nfo": NFO})
    folder = put(tmp_path / "music" / NAME, {"01-eiskalt.mp3": MP3, "CD1/00-nordlicht.nfo": NFO[:-40]})
    core.settings.auto_repair = True  # must not repair it again at once
    core.scan()
    core.check_release(release_id(core))
    assert core.db.scalar("SELECT status FROM releases") == "repaired"
    core.db.execute("UPDATE releases SET checked_at=1")
    assert core.undo(core.db.scalar("SELECT batch FROM journal WHERE op='replace'")) == []
    assert core.db.scalar("SELECT status FROM releases") == "new"
    core.jobs.start()
    until(lambda: not core.jobs.running())
    row = core.db.one("SELECT status, checked_at FROM releases")
    assert row["status"] == "attention" and row["checked_at"] > 1  # a new address for the cover, too
    assert core.repair_waiting() == [release_id(core)]
    assert (folder / "CD1/00-nordlicht.nfo").read_bytes() == NFO[:-40]


def test_undoing_an_srr_update_does_not_start_a_check(core, tmp_path):
    """The check would only write the same SRR again."""
    folder = put(tmp_path / "music" / NAME, {"01-eiskalt.mp3": MP3, f"{NAME}.srr": b"old"})
    core.scan()
    repair.replace_file(core.db, core.fs(), folder, f"{NAME}.srr", b"new", core.env.backup_dir, "b")
    assert core.undo("b") == []
    assert (folder / f"{NAME}.srr").read_bytes() == b"old" and not core.jobs.running()


# -- SRR files ----------------------------------------------------------------------------------------
def own_srr(core, tmp_path) -> Path:
    put(tmp_path / "music" / NAME, {"01-a.mp3": MP3, "00-a.sfv": sfv.render({"01-a.mp3": sfv.crc32_bytes(MP3)})})
    core.scan()
    core.check_release(release_id(core))
    return core.srr_file(NAME, own=True)


@pytest.mark.parametrize("left", [0, 20])
def test_an_srr_cut_off_by_a_crash_is_made_again(core, tmp_path, left):
    path = own_srr(core, tmp_path)
    whole = path.read_bytes()
    path.write_bytes(whole[:left])
    core.check_release(release_id(core))
    assert srr.read_file(path).stored and path.read_bytes() == whole


def test_a_full_disk_leaves_the_old_srr_alone(core, tmp_path, monkeypatch):
    path = own_srr(core, tmp_path)
    whole = path.read_bytes()
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        core.write_own(path, b"half", private=False)
    assert path.read_bytes() == whole


def test_srr_files_stay_readable_for_others(core, tmp_path):
    """The SRR folder may be a shared one on the NAS."""
    old = os.umask(0o022)
    try:
        assert own_srr(core, tmp_path).stat().st_mode & 0o777 == 0o644
    finally:
        os.umask(old)


def test_a_cut_off_srr_is_never_uploaded(core, web, tmp_path):
    core.settings_store.save({"srrdb_uploads": True})
    path = own_srr(core, tmp_path)
    core.db.execute("INSERT INTO srrdb_cache(name, found, fetched_at) VALUES(?, 0, 1)", (NAME,))
    path.write_bytes(path.read_bytes()[:20])
    client = core.srrdb()
    client.upload_srr = lambda name, data: pytest.fail("uploaded")
    page = web.post(f"/release/{release_id(core)}/upload")
    assert "Not uploaded" in page.text
