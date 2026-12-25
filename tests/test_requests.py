import time
from pathlib import Path

from sceneshelf import album_requests as reqs
from sceneshelf.core import SceneShelf
from sceneshelf.integrations.slskd import Candidate
from sceneshelf.predb import browse
from sceneshelf.predb.missing import owned_sets
from sceneshelf.settings import Env

FOLDER = "Music\\Beyonce\\2019 - Dangerously in Love"
FILES = [f"{FOLDER}\\0{i} - Dangerously in Love {'I' * i}.mp3" for i in range(1, 7)]


def candidate(files=FILES, folder=FOLDER, user="frost", rate=320, free=True):
    return Candidate(user, folder, [{"filename": f, "size": 1000, "bitRate": rate} for f in files], 5.0, free)


def test_names_and_titles_match_loosely():
    assert reqs.ascii_words("Beyoncé") == ["Beyonce"] and reqs.ascii_words("Michał") == ["Michal"]
    assert reqs.same_artist("Beyoncé", "Beyonce") and not reqs.same_artist("Beyoncé", "Beyonces")
    assert reqs.same_title("Dangerously in Love", "Dangerously_In_Love") and reqs.same_title("Dangerously in Love", "Dangerously in Love (Deluxe)")
    assert not reqs.same_title("Dangerously in Love", "Cowboy Carter")
    assert reqs.same_title("Vol. 3: The Subliminal Verses (Special Edition)", "Vol_3_The_Subliminal_Verses")
    assert not reqs.same_title("IV (Live)", "IV")  # too short to match from that side
    assert reqs.is_flac("Beyonce-Lemonade-CD-FLAC-2008-SCORN", "MP3")  # filed under MP3 by the PreDB
    assert reqs.is_flac("X-Y-WEB-2020-GRP", "FLAC") and not reqs.is_flac("Beyonce-Lemonade-2008-GRAVEWISH", "MP3-WEB")


def test_the_next_album_skips_singles_and_older_albums():
    req = reqs.AlbumRequest(1, "Beyoncé", None, "both", "MP3", True, "waiting", None, None, None, None, None,
                            None, None, [], None, None, created_at=1_800_000_000)
    assert not reqs.scene_fits(req, "Beyonce-Cowboy_Carter-WEB-2015-GRP", 1_400_000_000)
    assert not reqs.scene_fits(req, "Beyonce-Halo-SINGLE-WEB-2027-GRP", 1_800_100_000)
    assert reqs.scene_fits(req, "Beyonce-New_Album-WEB-2027-GRP", 1_800_100_000)
    assert reqs.scene_fits(req, "Beyonce-Just_Before-WEB-2027-GRP", 1_800_000_000 - 3 * 86400)  # two weeks of grace
    itunes = [{"wrapperType": "collection", "artistName": "Beyoncé", "collectionName": "Dangerously in Love",
               "trackCount": 6, "releaseDate": "2019-09-02T07:00:00Z"},
              {"wrapperType": "collection", "artistName": "Beyoncé", "collectionName": "Halo - Single",
               "trackCount": 1, "releaseDate": "2027-02-01T07:00:00Z"},
              {"wrapperType": "collection", "artistName": "Beyoncé", "collectionName": "New Album",
               "trackCount": 8, "releaseDate": "2027-03-01T07:00:00Z"},
              {"wrapperType": "collection", "artistName": "Beyoncé Tribute Band", "collectionName": "Covers",
               "trackCount": 8, "releaseDate": "2027-01-01T07:00:00Z"}]
    assert reqs.pick_itunes(itunes, "Beyonce", None, req.since) == \
        {"title": "New Album", "tracks": 8, "released": "2027-03-01"}
    assert reqs.pick_itunes(itunes, "Beyonce", "Dangerously in Love", req.since)["tracks"] == 6


def test_a_soulseek_folder_is_taken_only_when_everything_fits():
    good = candidate()
    assert reqs.pick_folder([good], "Beyoncé", "Dangerously in Love", "MP3", 6) == (good, 1)
    assert reqs.pick_folder([candidate(FILES[:5])], "Beyoncé", "Dangerously in Love", "MP3", 6) == (None, 1)  # a track short
    assert reqs.pick_folder([candidate(rate=128)], "Beyoncé", "Dangerously in Love", "MP3", 6)[0] is None
    assert reqs.pick_folder([good], "Beyoncé", "Dangerously in Love", "FLAC", 6)[0] is None
    other = candidate(folder="Music\\Beyonce\\2015 - Cowboy Carter")
    assert reqs.pick_folder([other], "Beyoncé", "Dangerously in Love", "MP3", 6) == (None, 0)
    busy = candidate(free=False, user="busy")
    assert reqs.pick_folder([busy, good], "Beyoncé", "Dangerously in Love", "MP3", 6)[0] is good  # a free slot first


def test_other_formats_are_listed_but_never_taken():
    from sceneshelf.integrations.slskd import Slskd
    from sceneshelf.scene import names
    ogg = [f.replace(".mp3", ".ogg") for f in FILES]
    wma = [f.replace(".mp3", ".wma").replace("2019 - ", "") for f in FILES]
    responses = [{"username": "a", "files": [{"filename": f, "size": 1} for f in FILES + [FOLDER + "\\bonus.ogg"]]},
                 {"username": "b", "files": [{"filename": f, "size": 1} for f in ogg + [FOLDER + "\\cover.jpg"]]},
                 {"username": "c", "files": [{"filename": f, "size": 1} for f in wma]}]
    ranked = Slskd._rank(responses, names.ReleaseName(raw="", artist="Beyonce", title="Dangerously in Love"), 6)
    assert [(c.username, c.formats, c.other_format) for c in ranked] == [
        ("b", ["OGG"], True), ("c", ["WMA"], True), ("a", ["MP3", "OGG"], True)]  # the jpg is no audio
    assert reqs.pick_folder(ranked, "Beyoncé", "Dangerously in Love", "MP3", 6) == (None, 3)  # all three to choose from


def test_transfer_states():
    def t(state, done=1000):
        return [{"filename": f, "state": state, "size": 1000, "bytesTransferred": done} for f in FILES]
    assert reqs.transfer_state(t("Completed, Succeeded"), FILES) == ("done", 1.0)
    assert reqs.transfer_state(t("InProgress", 500), FILES) == ("running", 0.5)
    assert reqs.transfer_state(t("Completed, Errored", 10), FILES)[0] == "failed"
    assert reqs.transfer_state([], FILES) == ("gone", 0.0)


class FakeSlskd:
    def __init__(self, found):
        self.found, self.downloads, self.state, self.searched = found, [], "InProgress", []

    def find(self, artist, title, files_expected=None, wait=25.0):
        return self.found

    def find_release(self, name, wait=25.0):
        self.searched.append(name)
        return self.found

    def download(self, cand):
        self.downloads.append(cand)

    def transfers(self, username):
        files = [f["filename"] for c in self.downloads for f in c.files] or FILES
        return [{"filename": f, "state": self.state, "size": 1000, "bytesTransferred": 1000} for f in files]


def make_core(tmp_path, release):
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    (tmp_path / "inbox").mkdir()
    core.settings_store.save({"library_paths": [str(release.parent)], "inbox_paths": [str(tmp_path / "inbox")]})
    core.scan()
    return core


def test_p2p_first_then_the_scene_release_replaces_it(tmp_path, release, monkeypatch):
    core = make_core(tmp_path, release)
    slskd = FakeSlskd([candidate()])
    monkeypatch.setattr(core, "slskd", lambda: slskd)
    monkeypatch.setattr(core, "_itunes_album", lambda req: {"title": "Dangerously in Love", "tracks": 6,
                                                            "released": "2019-09-02"})
    rid = core.add_request("Beyoncé", "Dangerously in Love", "both", "MP3", True)
    try:
        core.add_request("beyonce", "dangerously in love")
        raise AssertionError("a second request for the same album was accepted")
    except ValueError:
        pass

    core.check_requests()
    req = reqs.load(core.db, rid)
    assert req.state == "p2p-loading" and slskd.downloads == [slskd.found[0]] and req.tracks == 6
    core.check_requests()
    assert reqs.load(core.db, rid).note == "downloading from frost: 100%"

    # slskd is done: the folder sits in its download folder, an inbox folder
    slskd.state = "Completed, Succeeded"
    got = tmp_path / "inbox" / "2019 - Dangerously in Love"
    got.mkdir()
    for f in FILES:
        (got / f.rsplit("\\", 1)[1]).write_bytes(b"ID3" + f.encode())
    core.check_requests()
    req = reqs.load(core.db, rid)
    p2p = release.parent / "P2P" / "Beyoncé" / "Beyoncé - Dangerously in Love (2019)"
    assert req.state == "p2p" and req.p2p_path == str(p2p) and len(list(p2p.iterdir())) == 6
    row = core.db.one("SELECT * FROM releases WHERE path=?", (str(p2p),))
    assert (row["origin"], row["status"]) == ("p2p", "p2p")

    # a scan and a check leave the P2P copy alone, and it does not count as owning the scene release
    core.scan()
    core.check_release(row["id"])
    row = core.db.one("SELECT * FROM releases WHERE path=?", (str(p2p),))
    assert (row["origin"], row["status"]) == ("p2p", "p2p")
    assert core.db.scalar("SELECT COUNT(*) FROM findings WHERE release_id=?", (row["id"],)) == 0
    assert "beyonce - dangerously in love (2019)" not in owned_sets(core.db)[0]

    # the scene release arrives: the request is done and the P2P copy goes to the trash folder
    scene = release.parent / "Beyonce-Dangerously_In_Love-WEB-2019-GRP"
    scene.mkdir()
    (scene / "01-beyonce-dangerously_in_love_i.mp3").write_bytes(b"ID3scene")
    core.scan()
    core.check_requests(network=False)
    req = reqs.load(core.db, rid)
    assert req.state == "done" and "trash folder" in req.note and not p2p.exists()
    trashed = list((release.parent / ".sceneshelf-trash").rglob("Beyoncé - Dangerously in Love (2019)"))
    assert len(trashed) == 1 and len(list(trashed[0].iterdir())) == 6  # nothing lost
    assert core.db.scalar("SELECT op FROM journal ORDER BY id DESC LIMIT 1") == "trash"
    assert not (release.parent / "P2P").exists()  # the empty artist folders are gone too


def test_the_next_album_comes_from_the_scene(tmp_path, release, monkeypatch):
    core = make_core(tmp_path, release)
    rid = core.add_request("Nordlicht", "", "scene")
    now = int(time.time())
    core.pre.upsert([("Nordlicht-Neues_Licht-PROMO-WEB-2026-EARLY", "MP3", "EARLY", now + 5, 1, 1, 0, None, None, None),
                     ("Nordlicht-Altes_Album-WEB-2019-GRP", "MP3", "GRP", now - 400 * 86400, 1, 1, 0, None, None, None),
                     ("Nordlicht-Lied-SINGLE-WEB-2026-GRP", "MP3", "GRP", now + 10, 1, 1, 0, None, None, None),
                     ("Nordlicht-Neues_Licht-FLAC-2026-GRP", "FLAC", "GRP", now + 20, 1, 1, 0, None, None, None),
                     ("Nordlicht-Neues_Licht-CD-FLAC-2026-OTHER", "MP3", "OTHER", now + 25, 1, 1, 0, None, None, None),
                     ("Nordlicht-Neues_Licht-WEB-2026-GRP", "MP3", "GRP", now + 30, 1, 1, 0, None, None, None)],
                    "test")
    sent = []
    monkeypatch.setattr("sceneshelf.core.usenet.make_downloader", lambda s: object())
    monkeypatch.setattr("sceneshelf.core.usenet.make_indexers", lambda s: [object()])
    monkeypatch.setattr(core, "send_to_usenet", lambda name: sent.append(name) or "test")
    core.check_requests()
    req = reqs.load(core.db, rid)
    assert (req.state, req.scene_name, req.found_title) == \
        ("scene-grabbed", "Nordlicht-Neues_Licht-WEB-2026-GRP", "Neues Licht")
    assert sent == ["Nordlicht-Neues_Licht-WEB-2026-GRP"]
    assert core.db.scalar("SELECT state FROM wanted WHERE name=?", (req.scene_name,)) == "wanted"
    # the same answer through the full-text index
    browse.build_index(core.db)
    assert reqs.find_scene(core.db, req)["name"] == "Nordlicht-Neues_Licht-WEB-2026-GRP"


def test_without_a_sure_folder_you_choose(tmp_path, release, monkeypatch):
    core = make_core(tmp_path, release)
    slskd = FakeSlskd([candidate(FILES[:4])])
    monkeypatch.setattr(core, "slskd", lambda: slskd)
    monkeypatch.setattr(core, "_itunes_album", lambda req: {"title": "Dangerously in Love", "tracks": 6,
                                                            "released": "2019-09-02"})
    rid = core.add_request("Beyoncé", "Dangerously in Love", "p2p")
    core.check_requests()
    req = reqs.load(core.db, rid)
    assert req.state == "choose" and "choose one" in req.note and slskd.downloads == []
    assert Path(release).exists()


EXACT = "Beyonce-Dangerously_In_Love-WEB-2019-GRP"


def scene_folder(name=EXACT, user="frost", locked=False, music=True):
    folder = f"Music\\Scene\\{name}"
    files = [f"{folder}\\00-beyonce-dangerously_in_love-web-2019-grp.nfo", f"{folder}\\00-beyonce-dangerously_in_love-web-2019-grp.sfv"]
    files += [f"{folder}\\0{i}-beyonce-dangerously_in_love_{i}.mp3" for i in range(1, 3)] if music else []
    return Candidate(user, folder, [{"filename": f, "size": 1000, "isLocked": locked} for f in files], 1.0, True)


def test_a_request_can_name_one_exact_release(tmp_path, release, monkeypatch):
    core = make_core(tmp_path, release)
    for bad in ("Beyonce Dangerously in Love", "Beyonce", "Music/Beyonce-Dangerously_In_Love-WEB-2019-GRP"):
        try:
            core.add_request("", "", exact=bad)
            raise AssertionError(f"{bad} was taken as a release name")
        except ValueError:
            pass
    try:
        core.add_request("", "", exact=release.name)
        raise AssertionError("a release already in the library was requested")
    except ValueError as exc:
        assert "already in your library" in str(exc)

    rid = core.add_request("ignored", "ignored", "both", "FLAC", True, f" {EXACT} ")
    req = reqs.load(core.db, rid)
    assert (req.exact_name, req.artist, req.title, req.format, req.keep_scene) == \
        (EXACT, "Beyonce", "Dangerously In Love", "MP3", False)
    try:
        core.add_request("", "", exact=EXACT.lower())
        raise AssertionError("the same release was requested twice")
    except ValueError:
        pass
    core.add_request("Beyoncé", "Dangerously in Love", "scene")  # asking for the album loosely is a request of its own

    # Usenet looks for the name though the PreDB does not know it, and has nothing yet
    sent = []
    monkeypatch.setattr("sceneshelf.core.usenet.make_downloader", lambda s: object())
    monkeypatch.setattr("sceneshelf.core.usenet.make_indexers", lambda s: [object()])
    monkeypatch.setattr(core, "send_to_usenet", lambda name: sent.append(name))
    # Soulseek: only the folder of exactly that name with music and no locked files, with its NFO and SFV
    wanted = scene_folder()
    slskd = FakeSlskd([scene_folder(EXACT + "_INT", "a"), scene_folder(EXACT, "b", locked=True),
                       scene_folder(EXACT, "c", music=False), wanted, candidate()])
    monkeypatch.setattr(core, "slskd", lambda: slskd)
    monkeypatch.setattr(core, "_itunes_album", lambda req: None)
    core.check_requests()
    req = reqs.load(core.db, rid)
    assert EXACT in sent and slskd.searched == [EXACT]
    assert req.state == "p2p-loading" and slskd.downloads == [wanted]
    assert any(f.endswith(".nfo") for f in req.p2p_files) and any(f.endswith(".sfv") for f in req.p2p_files)

    # done: it waits in the inbox for the import, never as a P2P copy
    slskd.state = "Completed, Succeeded"
    got = tmp_path / "inbox" / EXACT
    got.mkdir()
    for f in wanted.files:
        (got / f["filename"].rsplit("\\", 1)[1]).write_bytes(b"x")
    core.check_requests()
    req = reqs.load(core.db, rid)
    assert req.state == "inbox" and req.p2p_path is None and got.is_dir()
    assert not (release.parent / "P2P").exists()

    # another release of the album does not end it, the very one does
    for name in ("Beyonce-Dangerously_In_Love-CD-2019-OTHER", EXACT):
        (release.parent / name).mkdir()
        (release.parent / name / "01-beyonce-dangerously_in_love.mp3").write_bytes(b"ID3")
        core.scan()
        core.check_requests(network=False)
        assert (reqs.load(core.db, rid).state == "done") == (name == EXACT)


def test_finding_an_exact_release_on_soulseek():
    from sceneshelf.integrations.slskd import Slskd
    responses = [{"username": "u", "files": [{"filename": f["filename"], "size": 1} for f in scene_folder().files]},
                 {"username": "v", "files": [{"filename": "Music\\Scene\\Covers\\cover.jpg", "size": 1}]},
                 {"username": "w", "files": [{"filename": f, "size": 1} for f in FILES]}]
    client = Slskd("http://slskd", "key")
    client._search = lambda text, wait: responses
    found = client.find_release(EXACT)
    assert [c.username for c in found] == ["u", "w"]  # a folder without music is no release
    assert len(found[0].files) == 4 and found[0].formats == ["MP3"] and not found[0].other_format
    assert reqs.pick_exact(found, EXACT.upper()) == (found[0], 1)
