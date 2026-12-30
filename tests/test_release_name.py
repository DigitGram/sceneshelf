import pytest

from sceneshelf.core import SceneShelf
from sceneshelf.library import release_name
from sceneshelf.settings import Env

from .test_flows import FakeSrrdb, small_names, snapshot

REAL = "(0)-(0)-DK-EP-2017-GRP"
FOLDER = "[0]-[0]-DK-EP-2017-GRP"


class Knows(FakeSrrdb):
    """srrdb knows the release as ``REAL`` only; its search finds it by the words."""

    def __init__(self, files, release=REAL):
        super().__init__(files, small_names(files))
        self.release, self.searches = release, 0

    def details(self, name, refresh=False):
        return super().details(self.release) if name.lower() == self.release.lower() else None

    def search(self, *words):
        self.searches += 1
        return [{"release": self.release}, {"release": "(0)-(0)-Other-2017-GRP"}]


@pytest.fixture
def setup(release, tmp_path):
    folder = release.rename(release.parent / FOLDER)
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(folder.parent)], "inbox_paths": [str(tmp_path / "inbox")]})
    core.scan()
    fake = Knows(snapshot(folder))
    core.srrdb = lambda: fake
    return core, fake, folder, core.db.scalar("SELECT id FROM releases")


def test_a_misnamed_folder_is_checked_as_its_release_and_renamed_on_request(setup):
    core, fake, folder, release_id = setup
    result = core.check_release(release_id)
    assert result.status == "ok" and result.reference == "srrdb" and folder.is_dir()  # not renamed unasked
    found = core.db.one("SELECT filename, action FROM findings WHERE kind='wrong_name'")
    assert (found["filename"], found["action"]) == (REAL, "info")
    core.check_release(release_id)
    assert fake.searches == 1 and fake.downloads == 0

    assert core.rename_to_release_name(release_id) == REAL
    renamed = folder.parent / REAL
    assert renamed.is_dir() and not folder.exists()
    assert core.db.one("SELECT name, path FROM releases")["path"] == str(renamed)
    assert not core.db.one("SELECT 1 FROM findings WHERE kind='wrong_name'")
    assert core.undo(core.state_get("last_batch")) == [] and folder.is_dir()


@pytest.mark.parametrize("damage", ["track size", "other release"])
def test_no_name_is_offered_unless_the_audio_and_the_letters_fit(setup, damage):
    core, fake, folder, release_id = setup
    if damage == "track size":
        track = next(folder.glob("*.mp3"))
        track.write_bytes(track.read_bytes()[:-1])
    else:
        fake.release = "(0)-(0)-DK-EP-2018-GRP"
    core.check_release(release_id)
    assert not core.db.one("SELECT 1 FROM findings WHERE kind='wrong_name'")
    with pytest.raises(ValueError):
        core.rename_to_release_name(release_id)
    assert folder.is_dir()


def test_the_predb_finds_the_name_by_its_words(setup):
    core, fake, folder, release_id = setup
    core.pre.upsert([(REAL, "MP3", "GRP", 1500000000, 1000, 4, 0, None, None, "t:9")], "test")
    from sceneshelf.predb import browse
    browse.build_index(core.db)
    assert core.pre.similar_names(FOLDER) == [REAL]


def test_the_page_offers_the_rename(setup):
    from fastapi.testclient import TestClient

    from sceneshelf.web.app import create_app

    core, fake, folder, release_id = setup
    core.check_release(release_id)
    with TestClient(create_app(core)) as client:
        client.post("/setup", data={"username": "u", "password": "password-123",
                                    "password_repeat": "password-123"}, follow_redirects=False)
        assert f"/release/{release_id}/rename" in client.get(f"/release/{release_id}").text
        assert f"/release/{release_id}" in client.get("/library?status=names").text
        client.post(f"/release/{release_id}/rename", follow_redirects=False)
    assert (folder.parent / REAL).is_dir()


def test_plain():
    assert release_name.plain("[0]_(A)-b.c") == "0abc"
