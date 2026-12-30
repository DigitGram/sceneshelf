"""Smoke test: every page renders with real data behind it."""
import re
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from sceneshelf.core import SceneShelf
from sceneshelf.settings import Env
from sceneshelf.web.app import create_app

from .conftest import NAME


@pytest.fixture
def client(tmp_path, release):
    env = Env(config_dir=tmp_path / "config")
    core = SceneShelf(env)
    core.settings_store.save({"library_paths": [str(release.parent)], "inbox_paths": [str(tmp_path / "inbox")]})
    (tmp_path / "inbox").mkdir()
    core.scan()
    core.pre.upsert([(NAME, "MP3", "GRP", 1686225600, 1000, 4, 0, None, "Black Metal", "t:1"),
                     ("Other-Missing_Album-WEB-2023-GRP", "MP3", "GRP", 1688000000, 1000, 4, 0, None,
                      "Black Metal", "t:2")], "test")
    core.db.execute("INSERT INTO rules(name, genre, date_from) VALUES('BM', 'Black Metal', '2023-01-01')")
    app = create_app(core)
    with TestClient(app) as c:
        assert c.post("/setup", data={"username": "u", "password": "password-123",
                      "password_repeat": "password-123"},
                      follow_redirects=False).status_code == 303
        c.core = core
        yield c


PAGES = ["/", "/library", "/library?status=repairable", "/library?status=upload", "/release/1", "/inbox", "/sorting", "/missing", "/missing/1", "/missing/1?month=2023-06",
         "/missing/1/export.txt", "/missing/1/export.csv", "/soulseek?name=x", "/predb", "/predb/sources", "/predb/nfo/1", "/release/1/nfo", "/predb?month=2020-10&genre=black", "/predb?q=nordlicht&genre=black&section=MP3&from=2020-01-01&to=2030-01-01&nuked=no&have=no", "/activity", "/settings", "/settings/library", "/settings/sorting", "/settings/health", "/settings/predb", "/settings/clients", "/settings/indexers", "/settings/general",
         "/api/v1/status", "/api/v1/health", f"/api/v1/release/{NAME}"]


@pytest.mark.parametrize("path", PAGES)
def test_page_renders(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text[:500]


@pytest.mark.parametrize("path", [p for p in PAGES if "api/" not in p and "/export" not in p])
def test_page_renders_in_german(client, path):
    client.core.settings_store.save({"language": "de"})
    try:
        r = client.get(path)
    finally:
        client.core.settings_store.save({"language": "en"})
    assert r.status_code == 200, r.text[:500]
    assert "%(" not in r.text.split('id="texts"')[0]
    if "<html" in r.text:
        assert '<html lang="de"' in r.text and "Einstellungen" in r.text


def test_missing_lists_the_gap(client):
    assert "Other-Missing_Album" in client.get("/missing/1/export.txt").text
    assert NAME not in client.get("/missing/1/export.txt").text


def test_login_required(tmp_path):
    core = SceneShelf(Env(config_dir=tmp_path / "c2"))
    core.settings_store.save({"auth_username": "u", "auth_password_hash": "x"})
    with TestClient(create_app(core)) as c:
        r = c.get("/library", follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"]
        assert c.get("/api/v1/status").status_code == 401


def test_the_page_poll_counts_nothing_and_disk_use_is_kept(client, monkeypatch):
    core = client.core
    first = core.disk_use()
    (core.srr_dir() / "New-Release.srr").write_bytes(b"x")
    assert core.disk_use() == first
    assert "stats" in client.get("/api/v1/status").json()
    monkeypatch.setattr(core, "stats", lambda: pytest.fail("the page poll must not count"))
    assert client.get("/api/v1/status?stats=false").json()["jobs"] is not None
    assert "stats" not in client.get("/api/v1/status?stats=false").json()


def test_upload_offers_only_the_own_srr_of_an_intact_release(client):
    core = client.core
    core.settings_store.save({"srrdb_uploads": True, "srrdb_username": "someone"})
    core.db.execute("INSERT INTO srrdb_cache(name, found, payload, fetched_at) VALUES(?,0,NULL,?)",
                    (NAME, int(__import__("time").time())))
    core.db.execute("UPDATE releases SET status='unverified'")
    assert "Share the SRR on srrdb" not in client.get("/release/1").text  # no verified SRR, nothing to share
    own = core.env.srr_dir / f"{NAME}.sceneshelf.srr"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_bytes(b"SRR")
    assert "Share the SRR on srrdb" in client.get("/release/1").text
    assert "For srrdb" in client.get("/library").text
    assert NAME in client.get("/library?status=upload").text
    core.db.execute("UPDATE releases SET status='attention'")
    assert "Share the SRR on srrdb" not in client.get("/release/1").text  # never share a damaged release


def test_indexer_editor_keeps_stored_keys(client):
    core = client.core
    core.settings_store.save({"newznab": [{"name": "Hydra", "url": "http://nzbhydra2:5076", "api_key": "secret-key",
                                           "categories": "3000"}]})
    page = client.get("/settings/indexers").text
    assert "secret-key" not in page and "stored; leave empty to keep it" in page
    rows = [{"name": "Hydra", "url": "http://nzbhydra2:5076", "api_key": "", "categories": "3010"},
            {"name": "", "url": "http://prowlarr:9696/1", "api_key": "pk", "categories": ""}]
    client.post("/settings", data={"has_newznab": "1", "newznab": __import__("json").dumps(rows)})
    saved = core.settings.newznab
    assert saved[0]["api_key"] == "secret-key" and saved[0]["categories"] == "3010"
    assert saved[1] == {"name": "http://prowlarr:9696/1", "url": "http://prowlarr:9696/1", "api_key": "pk",
                        "categories": "3000"}


def test_a_changed_indexer_address_keeps_its_key(client):
    core = client.core
    old = {"name": "Hydra", "url": "http://hydra:5076", "api_key": "secret-key", "categories": "3000"}
    core.settings_store.save({"newznab": [old]})
    assert 'data-was="http://hydra:5076"' in client.get("/settings/indexers").text
    row = {**old, "url": "https://hydra:5076", "api_key": "", "was": old["url"]}
    for _again in range(2):  # the browser may send the same form once more, with the old address
        client.post("/settings", data={"has_newznab": "1", "newznab": __import__("json").dumps([row])})
        assert core.settings.newznab == [{**old, "url": "https://hydra:5076"}]


def test_duplicates_are_shown_and_one_copy_can_go_to_the_trash(client, release):
    import shutil
    core = client.core
    second = release.parent / "2026" / release.name
    shutil.copytree(release, second)
    next(second.glob("*.nfo")).unlink()  # the worse copy
    core.scan()
    core.db.execute("UPDATE releases SET status='attention' WHERE path=?", (str(second),))
    good = core.db.one("SELECT id FROM releases WHERE path=?", (str(release),))["id"]
    bad = core.db.one("SELECT id FROM releases WHERE path=?", (str(second),))["id"]

    assert "duplicates" in client.get("/library").text
    assert client.get("/library?status=duplicates").text.count(NAME) >= 2
    page = client.get(f"/release/{bad}").text
    assert "in your library 2 times" in page and "Move this copy to the trash" in page
    assert "Move this copy to the trash" not in client.get(f"/release/{good}").text  # that one is kept
    assert "Duplicates" in client.get("/").text

    client.post(f"/release/{bad}/trash")
    assert not second.exists() and release.is_dir()
    assert core.db.one("SELECT id FROM releases WHERE id=?", (bad,)) is None
    trashed = list((release.parent / ".sceneshelf-trash").rglob(release.name))
    assert trashed and (trashed[0] / next(release.glob("*.mp3")).name).is_file()

    # the last copy is never trashed
    r = client.post(f"/release/{good}/trash", follow_redirects=True)
    assert release.is_dir() and "only copy" in r.text

    batch = core.db.one("SELECT batch FROM journal WHERE op='trash'")["batch"]
    assert core.undo(batch) == []
    assert second.is_dir()
    assert not any((release.parent / ".sceneshelf-trash").iterdir())  # no empty folders left behind


def test_release_page_shows_tracks_cover_and_band(client, monkeypatch):
    from sceneshelf.sources.artistinfo import ArtistInfo, Link
    page = client.get("/release/1").text
    assert "Eiskalt" in page or "eiskalt" in page.lower()  # tracklist from the file names
    assert 'class="cover"' in page and "/release/1/cover" in page
    assert client.get("/release/1/cover").headers["content-type"] == "image/jpeg"
    info = ArtistInfo(name="Nordlicht", country="DE", area="Germany", origin="Berlin", formed="2010",
                      genres=["Black Metal"], summary="A band.", links=[Link("Metal Archives", "https://x.invalid")])
    monkeypatch.setattr(type(client.core.artist_lookup()), "get", lambda self, name, genre=None: info)
    card = client.get("/release/1/artist").text
    assert "Berlin, Germany" in card and "since 2010" in card and "Metal Archives" in card
    monkeypatch.setattr(type(client.core.artist_lookup()), "get", lambda self, name, genre=None: None)
    assert "These searches may help" in client.get("/release/1/artist").text
    assert client.get("/artist-picture/..%2Fsceneshelf.db").status_code == 404


def test_artist_lookup_picks_the_band_of_the_genre(db):
    import httpx
    from sceneshelf.sources.artistinfo import ArtistLookup
    search = {"artists": [
        {"id": "a", "name": "Batushka", "score": 100, "tags": [{"name": "pop"}]},
        {"id": "b", "name": "Батюшка", "score": 90, "aliases": [{"name": "Batushka"}], "tags": [{"name": "black metal"}]}]}
    details = {"a": {"id": "a", "name": "Batushka", "genres": [{"name": "pop", "count": 1}]},
               "b": {"id": "b", "name": "Батюшка", "country": "PL", "area": {"name": "Poland"},
                     "genres": [{"name": "black metal", "count": 3}], "life-span": {"begin": "2015"},
                     "relations": [{"type": "other databases", "url": {"resource": "https://www.metal-archives.com/bands/x"}}]}}

    def handler(request):
        if request.url.host == "musicbrainz.org":
            if request.url.path.endswith("/artist"):
                return httpx.Response(200, json=search)
            return httpx.Response(200, json=details[request.url.path.rsplit("/", 1)[-1]])
        return httpx.Response(200, json={"data": []})

    saved = {}
    look = ArtistLookup(db, lambda name, data: saved.update({name: data}), httpx.Client(transport=httpx.MockTransport(handler)))
    info = look.get("Batushka", "Black Metal")
    assert info.mbid == "b" and info.area == "Poland" and info.formed == "2015"
    assert [l.label for l in info.links] == ["Metal Archives"]
    assert look.get("Batushka", "Black Metal").mbid == "b"  # from the cache now
    assert look.get("Batushka", "Techno") is None  # neither band plays techno


def test_nfo_view_prefers_a_copy_with_a_genre(client, monkeypatch):
    core = client.core
    monkeypatch.setattr(core, "_predatabase_nfo", lambda name, ext_id: iter([("cut short", "predataba.se")]))
    monkeypatch.setattr(core, "other_nfos", lambda name, pretime=None, ext_id=None: iter(
        [("  GENRE       : Hip-Hop\r\n", "predb.net")]))
    assert core.find_nfo("Other-Missing_Album-WEB-2023-GRP")[1] == "predb.net"
    monkeypatch.setattr(core, "other_nfos", lambda name, pretime=None, ext_id=None: iter([]))
    assert core.find_nfo("Other-Missing_Album-WEB-2023-GRP") == ("cut short", "predataba.se")


def test_genre_less_nfos_are_read_again_once(client):
    core = client.core
    core.db.execute("UPDATE pre SET nfo_tried=1, genre=NULL, genre_source=NULL WHERE name=?", (NAME,))
    core.db.execute("UPDATE pre SET nfo_tried=1, genre_source='nfo' WHERE name!=?", (NAME,))
    core.retry_nfo_genres()
    assert core.db.scalar("SELECT nfo_tried FROM pre WHERE name=?", (NAME,)) == 0
    assert core.db.scalar("SELECT nfo_tried FROM pre WHERE name!=?", (NAME,)) == 1  # has its NFO genre
    core.db.execute("UPDATE pre SET nfo_tried=1")
    core.retry_nfo_genres()  # only once
    assert core.db.scalar("SELECT nfo_tried FROM pre WHERE name=?", (NAME,)) == 1


def test_exact_genre_is_kept_searchable_and_folders_use_the_main_genre(client):
    core = client.core
    core.db.execute("UPDATE releases SET genre='x', genre_exact='super duper evil Black Metal', genre_source='nfo' WHERE id=1")
    core.sync_main_genres()
    row = core.db.one("SELECT genre, genre_exact FROM releases WHERE id=1")
    assert (row["genre"], row["genre_exact"]) == ("Black Metal", "super duper evil Black Metal")
    page = client.get("/release/1").text
    assert "Exact genre" in page and "super duper evil Black Metal" in page
    assert "Nordlicht" in client.get("/library?q=duper evil").text
    assert "Nordlicht" in client.get("/library?genre=Black Metal").text
    plan = core.plan([1], template="{genre}/{genre_full}/{release}")[0]
    assert "/Black Metal/super duper evil Black Metal/" in str(plan.dst)
    core.db.execute("UPDATE releases SET genre_exact='Black Metal' WHERE id=1")
    core.sync_main_genres()
    assert "Exact genre" not in client.get("/release/1").text  # only shown when it differs


def test_release_page_lists_every_file(client):
    page = client.get("/release/1").text
    assert 'class="data files"' in page and ".<wbr>nfo" in page and ".<wbr>sfv" in page


def test_cover_grid_with_small_cached_previews(client):
    page = client.get("/library?view=covers")
    assert 'class="cover-grid"' in page.text and "/release/1/thumb" in page.text
    assert 'class="cover-grid"' in client.get("/library").text  # the choice is remembered
    thumb = client.get("/release/1/thumb")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    cached = list(client.core.env.thumb_dir.glob("*.jpg"))
    assert len(cached) == 1 and cached[0].stat().st_size < 30_000
    client.get("/release/1/thumb")
    assert len(list(client.core.env.thumb_dir.glob("*.jpg"))) == 1  # reused, not made again
    assert 'class="data"' in client.get("/library?view=table").text


def test_discover_page_shows_upcoming_scene_and_wanted(client):
    import json
    core = client.core
    artist = core.db.scalar("SELECT artist FROM releases WHERE id=1").replace("_", " ")
    core.db.execute("UPDATE releases SET genre='Black Metal'")
    upcoming = [
        {"artist": artist, "title": "Next Winter", "date": "2027-02-05", "genre": "Black Metal", "kind": "Album",
         "link": "https://musicbrainz.org/release-group/x", "mbid": "", "cover": "", "name": "", "yours": False},
        {"artist": "Somebody Else", "title": "Far Away", "date": "2027-03", "genre": "Black Metal", "kind": "EP",
         "link": "https://musicbrainz.org/release-group/y", "mbid": "", "cover": "", "name": "", "yours": False},
        {"artist": "Club Act", "title": "Beats", "date": "2027-01-10", "genre": "House", "kind": "Album",
         "link": "", "mbid": "", "cover": "", "name": "", "yours": False}]
    core.db.execute("INSERT INTO discover_cache(key, payload, fetched_at) VALUES('upcoming', ?, 1)", (json.dumps(upcoming),))
    page = client.get("/discover").text
    yours, rest = page.split("Coming soon from your artists")[1].split("New in the scene")
    assert "Next Winter" in yours and "Feb 5" in yours
    assert "Missing Album" in rest and "Far Away" in rest and "Mar 2027" in rest
    assert "Beats" not in page  # house is not one of this library's genres
    assert 'href="/discover?genre=Black%20Metal"' in page
    assert "Beats" in client.get("/discover?genre=House").text
    client.post("/wanted/add", data={"name": "Other-Missing_Album-WEB-2023-GRP"})
    assert core.db.scalar("SELECT state FROM wanted WHERE name='Other-Missing_Album-WEB-2023-GRP'") == "wanted"
    # covers are fetched only from the sources SceneShelf knows, never from an address in the URL
    assert client.get("/discover/cover?a=x&t=y&u=http://169.254.169.254/latest").status_code == 404
    assert client.get("/discover/cover?a=x&t=y&m=../../etc").status_code == 404
    core.settings_store.save({"discover": False})
    assert "turned off" in client.get("/discover").text


def test_upcoming_releases_split_into_windows_musicbrainz_can_answer(db):
    import datetime
    import httpx
    from sceneshelf.sources.discover import Discover
    db.execute("INSERT INTO pre(name, section, pretime, genre, source) VALUES"
               "('Frost_Band-Old_Album-WEB-2020-GRP', 'MP3', 1, 'Atmospheric Black Metal', 't')")
    asked = []

    def handler(request):
        query = request.url.params["query"]
        first, last = query.split("[")[1].split("]")[0].split(" TO ")
        days = (datetime.date.fromisoformat(last) - datetime.date.fromisoformat(first)).days
        asked.append(days)
        if days > 20:
            return httpx.Response(200, json={"count": 900, "release-groups": []})
        groups = [{"id": f"g-{first}", "title": "Cold", "first-release-date": first, "primary-type": "Album",
                   "artist-credit": [{"name": "Frost Band"}]},
                  {"id": f"v-{first}", "title": "Sampler", "first-release-date": first,
                   "artist-credit": [{"name": "Various Artists"}]}]
        return httpx.Response(200, json={"count": 2, "release-groups": groups})

    source = Discover(db, lambda data: data, httpx.Client(transport=httpx.MockTransport(handler)))
    count = source.refresh_upcoming()
    items = source.upcoming()
    assert count == len(items) == sum(1 for days in asked if days <= 20) > 4  # one album per window
    assert {i.artist for i in items} == {"Frost Band"}  # no "Various Artists"
    assert items[0].genre == "Black Metal"  # from the scene's NFO of the band's earlier album
    assert [i.date for i in items] == sorted(i.date for i in items)


def test_a_busy_musicbrainz_keeps_yesterdays_entries(db, monkeypatch):
    import datetime
    import json
    import httpx
    from sceneshelf.sources import discover as disc
    monkeypatch.setattr(disc.time, "sleep", lambda seconds: None)
    later = (datetime.date.today() + datetime.timedelta(days=100)).isoformat()
    kept = {"artist": "Old Band", "title": "Still Coming", "date": later, "genre": "Doom Metal", "kind": "Album",
            "link": "", "mbid": "old", "cover": "", "name": "", "yours": False}
    db.execute("INSERT INTO discover_cache(key, payload, fetched_at) VALUES('upcoming', ?, 1)", (json.dumps([kept]),))

    def handler(request):
        first = request.url.params["query"].split("[")[1].split(" TO ")[0]
        days = (datetime.date.fromisoformat(first) - datetime.date.today()).days
        if days > 60:
            return httpx.Response(503)  # MusicBrainz is busy for the later months
        if request.url.params["query"].split(" TO ")[1].split("]")[0] > later[:7]:
            return httpx.Response(200, json={"count": 900, "release-groups": []})
        return httpx.Response(200, json={"count": 1, "release-groups": [
            {"id": f"n-{first}", "title": "New", "first-release-date": first, "artist-credit": [{"name": "New Band"}]}]})

    source = disc.Discover(db, lambda data: data, httpx.Client(transport=httpx.MockTransport(handler)))
    source.refresh_upcoming()
    titles = {i.title for i in source.upcoming()}
    assert source.skipped and "New" in titles and "Still Coming" in titles


def test_missing_covers_come_from_itunes_in_the_background(db):
    import httpx
    from sceneshelf.sources.discover import Discover
    from .conftest import make_jpeg
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == "api.deezer.com":
            return httpx.Response(200, json={"data": []})
        if request.url.host == "itunes.apple.com" and request.url.path == "/search":
            return httpx.Response(200, json={"results": [
                {"artistName": "Other Band", "collectionName": "Pay Back", "artworkUrl100": "https://img/x/100x100bb.jpg"},
                {"artistName": "Biopsy", "collectionName": "Pay Back - Single",
                 "artworkUrl100": "https://is1-ssl.mzstatic.com/a/100x100bb.jpg"}]})
        if request.url.path == "/a/300x300bb.jpg":
            return httpx.Response(200, content=make_jpeg(), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    source = Discover(db, lambda data: b"thumb:" + data[:4], httpx.Client(transport=httpx.MockTransport(handler)))
    queued = []
    later = lambda artist, title: queued.append((artist, title))
    # a page view never waits for Apple's slow pace: the cover is queued, nothing is stored yet
    assert source.cover("Biopsy", "Payback", later=later) is None
    assert queued == [("Biopsy", "Payback")] and "itunes.apple.com" not in seen
    assert db.scalar("SELECT COUNT(*) FROM discover_cover") == 0
    # the background job finds it ("Pay Back - Single" is the same album), and the page then gets it from the database
    assert source.itunes_cover("Biopsy", "Payback")
    assert source.cover("Biopsy", "Payback", later=later).startswith(b"thumb:") and len(queued) == 1


def test_new_in_scene_shows_each_album_once_with_a_clean_title(db):
    import time
    from sceneshelf.sources.discover import new_in_scene
    now = int(time.time())
    rows = [("Gwot_Lik-Blood_Sweat_Tears_and_Magic-16BIT-WEB-FLAC-2026-ENTiTLED", "FLAC", now - 60),
            ("Gwot_Lik-Blood_Sweat_Tears_and_Magic-24BIT-WEB-FLAC-2026-ENTiTLED", "FLAC", now - 50),
            ("Gwot_Lik-Blood_Sweat_Tears_and_Magic-WEB-2026-ENTiTLED", "MP3", now - 40),
            ("Eye_of_Solitude__Marche_Funebre-Collapse__Darkness-SPLIT_EP-16BIT-WEB-FLAC-2018-MOONBLOOD", "FLAC", now - 30),
            ("Club_Act-Beats-WEB-2026-GRP", "MP3", now - 20),
            ("Future_Band-Glitch-WEB-2038-GRP", "MP3", now + 10 * 365 * 86400)]  # a broken pre time
    for name, section, pretime in rows:
        genre = "House" if name.startswith("Club") else "Black Metal"
        db.execute("INSERT INTO pre(name, section, pretime, genre, source) VALUES(?,?,?,?, 't')", (name, section, pretime, genre))
    items = new_in_scene(db, ["Black Metal"])
    assert [(i.artist, i.title) for i in items] == [("Eye of Solitude Marche Funebre", "Collapse Darkness"),
                                                    ("Gwot Lik", "Blood Sweat Tears and Magic")]


def test_foreign_folders_are_listed_and_go_to_the_trash_on_request(client, release, monkeypatch):
    core = client.core

    real = core.srrdb()
    monkeypatch.setattr(real, "details", lambda name: None)  # no network in tests: srrdb does not know it
    monkeypatch.setattr(core, "srrdb", lambda: real)
    backup = release / "Healthcheck_Backup" / "2021-03-04-101500"
    backup.mkdir(parents=True)
    (backup / "01-old.mp3").write_bytes(b"ID3 old" * 100)
    core.scan()
    rid = core.db.one("SELECT id FROM releases")["id"]
    core.check_release(rid)
    assert core.stats()["foreign"] == 1
    assert "Foreign folders" in client.get("/").text
    page = client.get("/library?status=foreign").text
    assert "Healthcheck_Backup/" in page and "Move all to the trash folder" in page
    finding = core.db.one("SELECT id FROM findings WHERE kind='foreign_folder'")["id"]
    assert "To trash" in client.get(f"/release/{rid}").text

    client.post(f"/finding/{finding}/trash")
    assert not (release / "Healthcheck_Backup").exists() and next(release.glob("*.mp3")).is_file()
    assert core.stats()["foreign"] == 0
    batch = core.db.one("SELECT batch FROM journal WHERE op='trash'")["batch"]
    assert core.undo(batch) == []
    assert (backup / "01-old.mp3").is_file()

    # all at once, as the job does it; a disc folder is never touched
    (release / "CD1").mkdir()
    core.check_release(rid)

    class Job:
        def raise_if_cancelled(self): pass
        def progress(self, *a): pass
    assert core.trash_all_foreign(Job()).startswith("1 folder moved")
    assert not (release / "Healthcheck_Backup").exists() and (release / "CD1").is_dir()


def test_backup_and_restore_bring_back_settings_and_library_but_not_the_predb(client, release):
    import io
    import json
    import sqlite3
    import zipfile
    from sceneshelf import backup
    core = client.core
    secret = core.state_get("session_secret")
    core.settings_store.save({"timezone": "Europe/Vienna"})
    assert "Back up now" in client.get("/settings/backup").text
    client.post("/backups/create")
    stored = core.backups()
    assert len(stored) == 1 and stored[0]["kind"] == "Made by hand" and stored[0]["releases"] == 1
    data = client.get(f"/backups/{stored[0]['name']}").content
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        info = json.loads(zf.read("manifest.json"))
        assert "pre" not in info["tables"] and info["tables"]["releases"] == 1
        mem = sqlite3.connect(":memory:")
        mem.deserialize(zf.read("sceneshelf.db"))
        assert mem.execute("SELECT name FROM releases").fetchone()[0] == NAME
        assert not mem.execute("SELECT 1 FROM settings WHERE key='_state.session_secret'").fetchone()

    # things change after the backup
    core.db.execute("DELETE FROM releases")
    core.settings_store.save({"timezone": "UTC"})
    pre_rows = core.db.scalar("SELECT COUNT(*) FROM pre")
    core.state_set("session_secret", secret)

    r = client.post("/backups/upload", files={"file": ("b.zip", data, "application/zip")}, follow_redirects=True)
    assert "Restored the backup" in r.text
    assert core.db.one("SELECT name FROM releases")["name"] == NAME
    assert core.settings.timezone == "Europe/Vienna"
    assert core.db.scalar("SELECT COUNT(*) FROM pre") == pre_rows  # the PreDB is not touched
    assert core.state_get("session_secret") == secret  # still logged in
    kinds = {b["kind"] for b in core.backups()}
    assert kinds == {"Made by hand", "Before a restore"}  # the state before can be brought back

    # nothing but a SceneShelf backup is accepted, and nothing from a newer version
    r = client.post("/backups/upload", files={"file": ("x.zip", b"not a zip", "application/zip")}, follow_redirects=True)
    assert "not a SceneShelf backup" in r.text
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zf, zipfile.ZipFile(out, "w") as new:
        new.writestr("manifest.json", json.dumps({**info, "schema": 999}))
        new.writestr("sceneshelf.db", zf.read("sceneshelf.db"))
    try:
        core.restore_backup(out.getvalue())
        raise AssertionError("a newer backup was restored")
    except backup.BackupError as exc:
        assert "newer SceneShelf" in str(exc)
    assert client.get("/backups/..%2Fsceneshelf.db").status_code == 404


def test_daily_backups_keep_one_file_per_weekday(client):
    core = client.core
    first = core.create_backup("daily")
    second = core.create_backup("daily")
    assert first.split(":")[0] == second.split(":")[0]
    assert [b["kind"] for b in core.backups()] == ["Daily"]


def test_nuke_history_and_release_tags_are_shown(client, release):
    core = client.core
    core.db.execute("UPDATE pre SET ext_id='dump:77' WHERE name=?", (NAME,))
    core.db.execute("INSERT INTO pre_nuke(id, predb_id, status, reason, network, ctime) VALUES"
                    "(1, 77, 1, 'bad.tags', 'LocalNet', 1686300000), (2, 77, 0, 'get.dirfix', 'LocalNet', 1686400000)")
    core.pre.upsert([("Other-Album-PROPER-WEB-2023-GRP", "MP3", "GRP", 1686225700, 1, 1, 1, "dupe", "Black Metal", None)],
                    "test")
    rid = core.db.one("SELECT id FROM releases")["id"]
    page = client.get(f"/release/{rid}").text
    assert "Nuke history" in page and "get.dirfix" in page and "LocalNet" in page and "unnuked" in page
    listing = client.get("/predb").text
    assert "unnuked" in listing and "nuked: dupe" in listing and "PROPER" in listing


def test_uploaded_dumps_are_recognised_saved_once_and_imported(client):
    import gzip
    core = client.core
    core.db.execute("UPDATE pre SET ext_id='dump:77' WHERE name=?", (NAME,))
    nukes = gzip.compress(b"-- MySQL dump\nCREATE TABLE `nukehistory` (`id` int);\nINSERT INTO `nukehistory` VALUES "
                          b"(1,77,'bad.tags','LocalNet',100,1);\n")
    assert "Upload a dump" in client.get("/predb/sources").text
    r = client.post("/predb/upload", files={"file": ("nukehistory.sql.gz", nukes)}, follow_redirects=True)
    assert "recognised as the nuke history" in r.text
    saved = core.env.config_dir / "dumps" / "nukehistory.sql.gz"
    assert saved.read_bytes() == nukes
    assert core.db.one("SELECT kind, state FROM jobs ORDER BY id DESC LIMIT 1")[:] == ("nuke-import", "queued")
    assert core.pre.import_nuke_dump(saved) == (1, 1)  # what the queued job does

    # the same name again: the file that is there stays as it is
    r = client.post("/predb/upload", files={"file": ("nukehistory.sql.gz", gzip.compress(b"CREATE TABLE `predb` (x);"))},
                    follow_redirects=True)
    assert "already in the dumps folder" in r.text and saved.read_bytes() == nukes
    # nothing SceneShelf reads, and no dump at all: nothing is saved
    r = client.post("/predb/upload", files={"file": ("tracer.sql", b"CREATE TABLE `tracer` (`id` int);")},
                    follow_redirects=True)
    assert "holds nothing SceneShelf uses" in r.text
    r = client.post("/predb/upload", files={"file": ("../evil.sh", b"rm -rf /")}, follow_redirects=True)
    assert "is not a dump" in r.text
    assert sorted(p.name for p in saved.parent.iterdir()) == ["nukehistory.sql.gz"]
    # an older day list fills gaps
    r = client.post("/predb/upload", files={"file": ("nzedb.csv", b"2014-03-02;Day_Only-Album-WEB-2014-GRP;MP3;;\n")},
                    follow_redirects=True)
    assert "recognised as the older pre list" in r.text
    assert core.db.one("SELECT kind, title FROM jobs ORDER BY id DESC LIMIT 1")[:] == ("oldpre-import",
                                                                                     "Fill gaps from nzedb.csv")
    assert "Add missing pres" in client.get("/predb/sources").text

    class Job:
        def progress(self, *a): pass
    core.pre.GAP_MIN = 1
    assert "1 music pres read, 1 of them were missing" in core.import_old_pres(saved.parent / "nzedb.csv", Job())
    page = client.get("/predb", params={"from": "2014-03-02", "to": "2014-03-02"}).text
    assert "From an older day list" in page
    (saved.parent / "nzedb.csv").unlink()
    # the page's own upload gets an empty answer and shows the message after its reload
    r = client.post("/predb/upload", files={"file": ("x.sql", b"CREATE TABLE `tracer` (x);")}, headers={"X-Upload": "1"})
    assert r.status_code == 204


def test_the_zip_of_nzedb_lists_is_recognised_and_imported(client, tmp_path):
    import zipfile

    from .test_flows import nzedb_zip
    core = client.core
    data = nzedb_zip(tmp_path / "x.zip", [("Listed-Album-WEB-2015-GRP", "2015-03-01 07:00:00",
                                           "#pre@corrupt")]).read_bytes()
    r = client.post("/predb/upload", files={"file": ("nZEDbPre_Dumps-master.zip", data)}, follow_redirects=True)
    assert "recognised as the nZEDb lists" in r.text
    assert core.db.one("SELECT kind, state FROM jobs ORDER BY id DESC LIMIT 1")[:] == ("nzedb-import", "queued")
    assert "5. Add pres and exact times" in client.get("/predb/sources").text

    class Job:
        def progress(self, *a): pass
    saved = core.env.config_dir / "dumps" / "nZEDbPre_Dumps-master.zip"
    assert "1 music pres read, 1 added, 0 pre times corrected" in core.import_nzedb(saved, Job())
    # any other ZIP is left alone
    with zipfile.ZipFile(tmp_path / "other.zip", "w") as other:
        other.writestr("a.txt", "a")
    r = client.post("/predb/upload", files={"file": ("other.zip", (tmp_path / "other.zip").read_bytes())},
                    follow_redirects=True)
    assert "holds nothing SceneShelf uses" in r.text and not (saved.parent / "other.zip").exists()


def test_saving_an_upload_never_overwrites(tmp_path):
    import io
    from sceneshelf.library.safefs import save_new_file
    target = tmp_path / "predb.sql"
    assert save_new_file(io.BytesIO(b"first"), target) == 5
    try:
        save_new_file(io.BytesIO(b"second"), target)
        raise AssertionError("an existing file was overwritten")
    except FileExistsError:
        pass
    assert target.read_bytes() == b"first" and [p.name for p in tmp_path.iterdir()] == ["predb.sql"]


def test_requests_can_be_added_and_removed(client):
    assert "No open requests" in client.get("/requests").text
    r = client.post("/requests", data={"artist": "Mgła", "title": "", "source": "both", "format": "MP3",
                                       "keep_scene": "1"}, headers={"referer": "http://testserver/discover"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("/discover")  # back where you pressed it
    page = client.get("/requests").text
    assert "Mgła" in page and "the next album" in page and "scene replaces P2P" in page
    r = client.post("/requests", data={"artist": "mgla"}, follow_redirects=True)
    assert "already requested" in r.text
    rid = client.core.db.scalar("SELECT id FROM requests")
    client.post(f"/requests/{rid}/delete")
    assert client.core.db.scalar("SELECT COUNT(*) FROM requests") == 0
    # one exact release: no artist needed, the name shows in the list
    r = client.post("/requests", data={"artist": "", "exact": "Mgla Age of Excuse"}, follow_redirects=True)
    assert "no spaces" in r.text and client.core.db.scalar("SELECT COUNT(*) FROM requests") == 0
    r = client.post("/requests", data={"artist": "", "exact": "Mgla-Age_Of_Excuse-WEB-2019-GRP"}, follow_redirects=True)
    assert "Request added: Mgla-Age_Of_Excuse-WEB-2019-GRP" in r.text and "exact name" in r.text
    client.core.check_requests(network=True)  # no Usenet, no Soulseek: it waits on the wanted list
    assert "pre is out" not in client.get("/requests").text
    r = client.post("/requests", data={"artist": ""}, follow_redirects=True)
    assert "needs an artist or a scene release name" in r.text


def test_parts_loaded_into_a_page_leave_its_message(client):
    client.post("/requests", data={"artist": "Mgła"}, headers={"referer": "http://testserver/discover"}, follow_redirects=False)
    rid = client.core.db.scalar("SELECT id FROM releases")
    client.get(f"/release/{rid}/nfo")  # a part, as a page loads it after itself
    assert "Request added" in client.get("/requests").text


def test_predb_backup_keeps_two_and_a_restore_only_adds(client):
    import zipfile
    from sceneshelf import backup
    core = client.core
    core.db.execute("UPDATE pre SET ext_id='dump:77' WHERE name=?", (NAME,))
    core.db.execute("INSERT INTO pre_nuke(id, predb_id, status, reason, network, ctime) VALUES(1, 77, 1, 'bad', 'N', 5)")
    core.db.execute("INSERT INTO pre_file(predb_id, name, size) VALUES(77, '01-track.mp3', 1234)")
    core.state_set("predatabase_latest.MP3", 1700000000)
    page = client.get("/settings/backup").text
    assert "PreDB backups" in page and "No PreDB backups yet" in page
    r = client.post("/predb-backups/create", follow_redirects=True)
    assert "PreDB backup started" in r.text  # a job; tests run it by hand
    first = core.create_predb_backup()
    assert first.startswith("predb-backup-1.zip: 2 pres")
    with zipfile.ZipFile(core.env.db_backup_dir / "predb-backup-1.zip") as zf:
        info = backup.predb_manifest(zf)
    assert info["tables"] == {"pre": 2, "pre_nuke": 1, "pre_file": 1}
    assert info["state"] == {"predatabase_latest.MP3": "1700000000"}
    assert "session_secret" not in str(info)  # install state stays out
    os_time = (core.env.db_backup_dir / "predb-backup-1.zip").stat().st_mtime
    import os
    os.utime(core.env.db_backup_dir / "predb-backup-1.zip", (os_time - 100, os_time - 100))
    assert core.create_predb_backup().startswith("predb-backup-2.zip")
    os.utime(core.env.db_backup_dir / "predb-backup-2.zip", (os_time - 50, os_time - 50))
    assert core.create_predb_backup().startswith("predb-backup-1.zip")  # the older slot is replaced
    assert sorted(b["name"] for b in core.predb_backups()) == ["predb-backup-1.zip", "predb-backup-2.zip"]
    assert not list(core.env.db_backup_dir.glob("*.part"))

    # Things go wrong after the backup: a pre is lost, a genre gone, a cursor reset; a new pre arrives.
    core.db.execute("DELETE FROM pre WHERE name='Other-Missing_Album-WEB-2023-GRP'")
    core.db.execute("UPDATE pre SET genre=NULL, genre_source=NULL WHERE name=?", (NAME,))
    core.db.execute("DELETE FROM pre_file")
    core.db.execute("DELETE FROM settings WHERE key='_state.predatabase_latest.MP3'")
    core.pre.upsert([("New-Pre-WEB-2026-GRP", "MP3", "GRP", 1790000000, 1, 1, 0, None, None, None)], "test")
    page = client.get("/settings/backup").text
    assert "predb-backup-1.zip" in page and "Restore the PreDB from" in page
    r = client.post("/predb-backups/predb-backup-1.zip/restore", follow_redirects=True)
    assert "Restoring the PreDB from predb-backup-1.zip" in r.text
    message = core.restore_predb_backup(core.env.db_backup_dir / "predb-backup-1.zip")
    assert message.startswith("1 pres, 0 nuke entries and 1 file list entries added")
    assert core.db.scalar("SELECT COUNT(*) FROM pre") == 3  # the new pre stays
    assert core.db.one("SELECT genre FROM pre WHERE name=?", (NAME,))["genre"] == "Black Metal"
    assert core.state_get("predatabase_latest.MP3") == 1700000000
    assert core.state_get("files.releases") == 1

    # Upload: only a PreDB backup is kept, under a name of its own.
    data = (core.env.db_backup_dir / "predb-backup-2.zip").read_bytes()
    r = client.post("/predb-backups/upload", files={"file": ("x.zip", b"not a zip")}, follow_redirects=True)
    assert "not a SceneShelf PreDB backup" in r.text
    r = client.post("/predb-backups/upload", files={"file": ("mine.zip", data)}, follow_redirects=True)
    assert "Saved as predb-upload-" in r.text
    assert {b["kind"] for b in core.predb_backups()} == {"Backup", "Uploaded"}
    assert client.get("/predb-backups/..%2Fsceneshelf.db").status_code == 404


def test_predb_page_names_releases_without_a_genre_and_starts_a_gap_check(client):
    core = client.core
    core.pre.upsert([("Nameless-Genre-WEB-2023-GRP", "MP3", "GRP", 1687000000, 1, 1, 0, None, None, None)], "test")
    def text(params):
        return client.get("/predb", params=params).text.replace("<wbr>", "")
    page = text({"genre": "Black Metal, House", "from": "2023-01-01", "to": "2023-12-31"})
    assert "Other-Missing_Album-WEB-2023-GRP" in page and "1 release that matches the other filters has no genre" in page
    page = text({"no_genre": "1"})
    assert "Nameless-Genre-WEB-2023-GRP" in page and "Other-Missing_Album" not in page
    page = client.get("/predb/sources").text
    assert "m2v.ru" in page and "Look for gaps" in page
    r = client.post("/predb/m2v-check", data={"date_from": "2015-03-11", "date_to": "2015-03-10"},
                    follow_redirects=True)
    assert "Comparing 2 days with m2v.ru" in r.text
    assert core.db.one("SELECT title, args FROM jobs WHERE kind='m2v-check'")["title"] == \
        "Compare 2015-03-10 to 2015-03-11 with m2v.ru"


def test_shaky_predbnet_times_are_marked(client):
    core = client.core
    core.pre.upsert([("Shaky-Time-WEB-2016-GRP", "MP3", "GRP", 1459463400, 1, 1, 0, None, None, None),
                     ("Exact-Time-WEB-2025-GRP", "MP3", "GRP", 1735700000, 1, 1, 0, None, None, None)], "predbnet")
    page = client.get("/predb", params={"from": "2016-03-31", "to": "2016-03-31"}).text
    assert "From predb.net, whose times of these years can be off by a few hours" in page
    page = client.get("/predb", params={"from": "2025-01-01", "to": "2025-01-01"}).text
    assert "Exact-Time" in page.replace("<wbr>", "") and "can be off by a few hours" not in page
    core.pre.upsert([("Unsure-Time-WEB-2016-GRP", "MP3", "GRP", 1461891600, 1, 1, 0, None, None, None)], "dump")
    page = client.get("/predb", params={"from": "2016-04-29", "to": "2016-04-29"}).text
    assert "The sources disagree by a few hours on the pre times of these days" in page


def test_ngp_card_and_key_check(client, monkeypatch):
    core = client.core
    assert "Free with an NGP.re account" in client.get("/predb/sources").text
    assert "NGP.re" in client.get("/settings/predb").text
    core.settings_store.save({"ngp_key": "test"})
    core.state_set("ngp.synced_to", 1797000000)
    page = client.get("/predb/sources").text
    assert "Follow NGP.re now" in page and "Pre data from" in page
    monkeypatch.setattr(core, "ngp", lambda: type("K", (), {"check": lambda self: "the key works."})())
    r = client.post("/settings?test=ngp", follow_redirects=True)
    assert "NGP.re: the key works." in r.text


def test_settings_keys_info_panel_and_client_fields(client):
    core = client.core
    page = client.get("/settings/predb").text
    assert 'formaction="/settings?test=ngp"' in page  # Test key sends what is typed
    assert 'form="clear-ngp_key"' not in page  # nothing stored, nothing to remove
    core.settings_store.save({"ngp_key": "test"})
    page = client.get("/settings/predb").text
    assert "Key stored" in page and 'id="clear-ngp_key"' in page and "Remove the stored NGP.re key?" in page
    r = client.post("/settings/clear/ngp_key", follow_redirects=True)
    assert "The NGP.re key is removed." in r.text and core.settings.ngp_key == ""
    assert client.post("/settings/clear/api_key").status_code == 400
    page = client.get("/settings/health").text
    # A long explanation sits in the side panel behind an i, the field keeps a one-line hint.
    assert 'data-info="g-auto_repair"' in page and "What gets repaired" in page and 'id="info-panel"' in page
    assert "Off: repairs wait for your OK. On: they run right after a check." in page
    page = client.get("/settings/library").text
    assert 'class="form-group adv" id="g-transfer_mode"' in page and 'class="form-group" id="g-inbox_paths"' in page
    assert "data-adv-toggle" in page
    page = client.get("/settings/clients").text
    assert 'data-when="f-usenet_client" data-is="sabnzbd"' in page and 'data-is="qbittorrent transmission deluge rtorrent"' in page and 'data-is="deluge"' in page



def test_the_chosen_colours_reach_every_page(client):
    page = client.get("/").text
    assert '<html lang="en" data-mode="system" data-accent="violet">' in page
    r = client.post("/settings", data={"has_theme_mode": "1", "theme_mode": "light",
                                               "has_theme_accent": "1", "theme_accent": "green"}, follow_redirects=True)
    assert r.status_code == 200 and client.core.settings.theme_accent == "green"
    assert '<html lang="en" data-mode="light" data-accent="green" data-light>' in client.get("/library").text
    client.core.settings_store.save({"theme_mode": "neon", "theme_accent": "<x>"})  # never written into the page
    assert '<html lang="en" data-mode="system" data-accent="violet">' in client.get("/").text
    assert 'id="f-theme_accent"' in client.get("/settings/general").text


def test_no_login_from_the_lan_only_for_clients_it_can_be_sure_of(client):
    client.core.settings_store.save({"auth_disabled_for_local": True})
    client.cookies.clear()
    from fastapi.testclient import TestClient
    from sceneshelf.web.app import create_app
    lan = TestClient(create_app(client.core), client=("192.168.1.20", 50000))
    assert lan.get("/library", follow_redirects=False).status_code == 200
    assert lan.get("/api/v1/status").status_code == 200  # the running tasks in the sidebar
    # A forwarded request from an unknown proxy: the real client is unknown, so a login is needed.
    for header in ({"X-Forwarded-For": "127.0.0.1"}, {"X-Real-IP": "10.0.0.2"}, {"Forwarded": "for=127.0.0.1"}):
        r = lan.get("/library", headers=header, follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"], header
    outside = TestClient(create_app(client.core), client=("93.184.216.34", 50000))
    assert outside.get("/library", follow_redirects=False).status_code == 303
    assert outside.get("/api/v1/status").status_code == 401


def test_forms_from_other_sites_are_refused(client):
    data = {"has_discover": "1"}
    r = client.post("/settings", data=data, headers={"Origin": "http://evil.example"}, follow_redirects=False)
    assert r.status_code == 403 and "another site" in r.text
    assert client.post("/settings", data=data, headers={"Origin": "null"}, follow_redirects=False).status_code == 403
    assert client.post("/settings", data=data, headers={"Referer": "http://evil.example/x"}, follow_redirects=False).status_code == 403
    assert client.post("/settings", data=data, headers={"Origin": "http://testserver"}, follow_redirects=False).status_code == 303
    # behind a proxy that hands the page's host on as X-Forwarded-Host
    assert client.post("/settings", data=data, headers={"Origin": "https://shelf.lan", "X-Forwarded-Host": "shelf.lan"},
                       follow_redirects=False).status_code == 303
    # autobrr with the API key is no browser form
    key = client.core.settings.api_key
    r = client.post(f"/api/v1/autobrr/check?apikey={key}", json={"release": NAME}, headers={"Origin": "http://autobrr.lan"})
    assert "another site" not in r.text
    # the first-run setup cannot be sent from another site either
    assert client.post("/setup", data={"username": "a", "password": "password-123",
                       "password_repeat": "password-123"},
                       headers={"Origin": "http://evil.example"}).status_code == 403


def test_redirects_stay_on_this_server(client):
    client.cookies.clear()
    r = client.post("/login", data={"username": "u", "password": "password-123", "next": "//evil.example/x"}, follow_redirects=False)
    assert r.headers["location"] == "/"
    r = client.post("/login", data={"username": "u", "password": "password-123", "next": "/library?x=1"}, follow_redirects=False)
    assert r.headers["location"] == "/library?x=1"

def test_autobrr_waits_for_the_genre(client, monkeypatch):
    core = client.core
    core.db.execute("DELETE FROM rules")
    core.db.execute("INSERT INTO rules(name, genre) VALUES('BM', 'Black Metal')")
    name = "Fresh_Band-New_Album-WEB-2026-GRP"
    core.pre.upsert([(name, "MP3", "GRP", 1797400000, None, None, 0, None, None, None)], "ngp", "search")
    nfo_text = {"text": None}
    monkeypatch.setattr(core, "find_nfo", lambda *a, **k: (nfo_text["text"], "predatabase"))
    ask = lambda unknown: client.post(f"/api/v1/autobrr/check?unknown={unknown}", json={"release": name})
    assert ask("wait").status_code == 425  # no NFO yet: ask again later
    assert ask("accept").status_code == 200 and ask("reject").status_code == 403
    nfo_text["text"] = "Genre ..........: Black Metal\n"
    r = ask("wait")
    assert r.status_code == 200 and r.json()["genre"] == "Black Metal"
    assert core.pre.get(name).genre == "Black Metal"  # kept: the next tracker's announce needs no lookup
    nfo_text["text"] = None
    assert ask("wait").status_code == 200
    other = "Other_Band-Schlager-WEB-2026-GRP"
    core.pre.upsert([(other, "MP3", "GRP", 1797400000, None, None, 0, None, "Pop", None)], "ngp", "search")
    # NGP's tag genre is only a guess: it never refuses, the NFO decides
    assert client.post("/api/v1/autobrr/check?unknown=wait", json={"release": other}).status_code == 425
    guess = "Guess_Band-Dark-WEB-2026-GRP"
    core.pre.upsert([(guess, "MP3", "GRP", 1797400000, None, None, 0, None, "Black Metal", None)], "ngp", "search")
    assert client.post("/api/v1/autobrr/check?unknown=reject", json={"release": guess}).status_code == 200
    core.pre.set_genre(other, "Pop", "nfo")  # now the NFO says so
    assert client.post("/api/v1/autobrr/check?unknown=wait", json={"release": other}).status_code == 403
    assert client.post("/api/v1/autobrr/check", json=["not", "an", "object"]).status_code == 400  # no 500
    core.db.execute("INSERT INTO releases(name, path, location, seen_at) VALUES(?,?,?,1)", (name, "/data/dl/x", "inbox"))
    assert client.post("/api/v1/autobrr/check", json={"release": name}).status_code == 403  # on its way in

    import sceneshelf.web.app as webapp
    import time as _time
    monkeypatch.setattr(webapp, "AUTOBRR_LOOKUP_SECONDS", 0.2)
    monkeypatch.setattr(core, "find_nfo", lambda *a, **k: (_time.sleep(1), (None, None))[1])
    slow = "Slow_Band-Late-WEB-2026-GRP"
    start = _time.monotonic()
    assert client.post("/api/v1/autobrr/check?unknown=wait", json={"release": slow}).status_code == 425
    assert _time.monotonic() - start < 0.9


def test_keys_in_addresses_never_reach_messages(client):
    from sceneshelf.sources.http import redact
    url = "https://indexer.example/api?t=search&q=x&apikey=SECRET1&cat=3000"
    assert redact(f"Client error '401 Unauthorized' for url '{url}'") == \
        "Client error '401 Unauthorized' for url 'https://indexer.example/api?t=search&q=x&apikey=•••&cat=3000'"
    assert "SECRET2" not in redact("https://nzb.example/getnzb/1.nzb?i=7&r=SECRET2")
    assert redact("the release Key=Value-WEB-2023 is fine") == "the release Key=Value-WEB-2023 is fine"
    client.core.event("error", "usenet", f"search failed: {url}")
    assert "SECRET1" not in client.get("/activity").text
    assert "SECRET1" not in client.core.db.scalar("SELECT group_concat(message) FROM events")


def test_same_site_check_and_redaction_cover_proxies_and_other_key_shapes(client):
    from sceneshelf.__main__ import RedactingFormatter
    from sceneshelf.sources.http import redact
    import logging
    data = {"has_discover": "1"}
    ok = lambda headers: client.post("/settings", data=data, headers=headers, follow_redirects=False).status_code == 303
    assert ok({"Origin": "https://testserver", "Host": "testserver:443"})  # a default port on one side only
    assert ok({"Origin": "https://shelf.lan:8443", "Host": "sceneshelf:7979", "X-Forwarded-Host": "shelf.lan"})
    assert ok({"Origin": "https://shelf.lan", "Host": "sceneshelf:7979", "Forwarded": 'for=10.0.0.2;host="shelf.lan";proto=https'})
    assert not ok({"Origin": "https://evil.example", "Host": "sceneshelf:7979", "X-Forwarded-Host": "shelf.lan"})
    assert client.get("/api/v1/health?apikey=%C3%BC").status_code == 200  # a key that is no ASCII is no 500
    for secret in ["http://user:SECRET3@rtorrent/RPC2", "http://nzbget:6789/admin:SECRET4/jsonrpc",
                   "https://x/getnzb?id=1%26apikey%3DSECRET5%26t=get"]:
        assert "SECRET" not in redact(secret), secret
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed for https://i/api?apikey=SECRET6", None, None)
    assert "SECRET6" not in RedactingFormatter("%(message)s").format(record)


def test_a_new_password_needs_the_current_one_and_ends_other_logins(client):
    from fastapi.testclient import TestClient
    from sceneshelf.web.app import create_app
    other = TestClient(create_app(client.core))
    assert other.post("/login", data={"username": "u", "password": "password-123"}, follow_redirects=False).status_code == 303
    assert other.get("/library", follow_redirects=False).status_code == 200
    form = {"has_discover": "1", "new_password": "a-new-password", "password_repeat": "a-new-password"}
    assert "enter the current one" in client.post("/settings", data=form, follow_redirects=True).text
    assert "at least 8" in client.post("/settings", data={**form, "new_password": "short", "current_password": "password-123"},
                                       follow_redirects=True).text
    client.post("/settings", data={**form, "current_password": "password-123"})
    assert client.get("/library", follow_redirects=False).status_code == 200  # this browser stays in
    assert other.get("/library", follow_redirects=False).status_code == 303  # the other one has to log in again
    assert client.post("/settings", data={"has_auth_epoch": "1", "auth_epoch": "0"}).status_code in (200, 303)
    assert client.core.settings.auth_epoch == 1  # never set from a form


def test_uploads_are_limited_while_they_arrive_and_zip_bombs_refused(client, tmp_path):
    import io
    import zipfile
    from sceneshelf import backup as backups

    def chunks():  # no Content-Length: the body comes in pieces
        for _ in range(20):
            yield b"x" * (1024 * 1024)
    r = client.post("/settings", content=chunks(), headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(backups.MANIFEST, b" " * (20 * 1024 ** 2))  # 20 MB of spaces pack into a few KB
    try:
        backups.manifest(bomb.getvalue())
    except backups.BackupError as exc:
        assert "unpack" in str(exc)
    else:
        raise AssertionError("an oversized member must be refused")


def test_sceneshelf_works_behind_a_proxy_at_a_path(tmp_path, release):
    from fastapi.testclient import TestClient
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    from sceneshelf.web.app import create_app
    core = SceneShelf(Env(config_dir=tmp_path / "config", base_url="/shelf"))
    c = TestClient(create_app(core), root_path="/shelf")
    r = c.get("/shelf/library", follow_redirects=False)
    assert r.headers["location"] == "/shelf/setup"
    r = c.post("/shelf/setup", data={"username": "u", "password": "password-123", "password_repeat": "password-123"}, follow_redirects=False)
    assert r.headers["location"] == "/shelf/settings/library"
    assert c.get("/shelf/library", follow_redirects=False).status_code == 200
    c.cookies.clear()
    r = c.get("/shelf/library", follow_redirects=False)
    assert r.headers["location"] == "/shelf/login?next=/library"
    r = c.post("/shelf/login", data={"username": "u", "password": "password-123", "next": "/library"}, follow_redirects=False)
    assert r.headers["location"] == "/shelf/library"
    assert c.get("/shelf/api/v1/health").status_code == 200
    assert c.get(f"/shelf/api/v1/status?apikey={core.settings.api_key}").status_code == 200


def test_a_restore_keeps_the_journal_redoes_the_time_fix_and_refuses_unsafe_folders(client, release):
    import io
    from sceneshelf.predb import timefix
    core = client.core
    core.settings_store.save({"library_paths": [str(release.parent)]})
    when = (timefix.FIRST + timefix.LAST) // 2
    core.db.execute("UPDATE releases SET pretime=?, pretime_source='predatabase'", (when,))
    core.db.execute("DELETE FROM settings WHERE key='_state.cleanup.fix_dump_times'")  # a backup from before the fix
    core.db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES('old','move','/a','/b',NULL,1)")
    core.create_backup()
    (name,) = [b["name"] for b in core.backups()]
    data = (core.env.db_backup_dir / name).read_bytes()
    core.fix_dump_times()
    fixed = core.db.scalar("SELECT pretime FROM releases")
    assert fixed != when
    core.db.execute("DELETE FROM journal")  # undone since

    r = client.post("/backups/upload", files={"file": ("b.zip", data, "application/zip")}, follow_redirects=True)
    assert "Restored the backup" in r.text
    assert core.db.scalar("SELECT COUNT(*) FROM journal") == 0  # nothing to undo twice
    assert core.db.scalar("SELECT pretime FROM releases") == fixed  # corrected again, exactly once

    # a backup whose folders overlap the config folder is refused
    good = core.settings.library_paths
    core.settings_store.save({"library_paths": [str(core.env.config_dir)]})  # only possible by hand
    known = {b["name"] for b in core.backups()}
    core.create_backup()
    (bad,) = [b["name"] for b in core.backups() if b["name"] not in known]
    core.settings_store.save({"library_paths": good})
    out = io.BytesIO((core.env.db_backup_dir / bad).read_bytes())
    r = client.post("/backups/upload", files={"file": ("bad.zip", out.getvalue(), "application/zip")},
                    follow_redirects=True)
    assert "not safe to use" in r.text
    assert core.settings.library_paths == [str(release.parent)]


def test_settings_refuse_a_template_for_no_date_that_needs_one_and_words_in_number_fields(client, tmp_path):
    from sceneshelf.library import organize
    assert "whole number" in client.post("/settings", data={"has_check_interval_hours": "1", "check_interval_hours": "abc"},
                                          follow_redirects=True).text
    r = client.post("/settings", data={"has_sort_unknown_date": "1", "sort_unknown_date": "{year}/{release}"},
                    follow_redirects=True)
    assert "without a date" in r.text and client.core.settings.sort_unknown_date == "_Unsorted/No date/{release}"
    plan = organize.plan_for(tmp_path, tmp_path / "Artist-Album-2020-GROUP", "{genre}/{year}/{release}",
                             "{year}/{release}", "Rock", None, "UTC", "Unknown", "-")  # stored before this check
    assert plan.dst == plan.src and plan.reason.startswith("kept")


def test_a_real_server_believes_only_its_trusted_proxy(client, tmp_path):
    import socket
    import threading
    import time as _time
    import httpx
    import uvicorn
    from dataclasses import replace
    from sceneshelf.__main__ import server_options
    from sceneshelf.web.app import create_app
    core = client.core
    core.settings_store.save({"auth_disabled_for_local": True})
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    core.env = replace(core.env, host="127.0.0.1", port=port, trusted_proxies="127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(create_app(core), **server_options(core.env)))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            _time.sleep(0.02)
        url = f"http://127.0.0.1:{port}/library"
        get = lambda **headers: httpx.get(url, headers=headers, follow_redirects=False).status_code
        assert get(**{"X-Forwarded-For": "192.168.1.20"}) == 200  # a LAN client behind the trusted proxy
        assert get(**{"X-Forwarded-For": "93.184.216.34"}) == 303  # someone from outside
        assert get() == 303  # the proxy sent no X-Forwarded-For: who is behind it is unknown
        r = httpx.post(f"http://127.0.0.1:{port}/login", data={"username": "u", "password": "password-123"},
                       headers={"X-Forwarded-For": "93.184.216.34", "X-Forwarded-Proto": "https",
                                "Origin": f"https://127.0.0.1:{port}"}, follow_redirects=False)
        assert r.status_code == 303 and "secure" in r.headers["set-cookie"].lower()
        r = httpx.post(f"http://127.0.0.1:{port}/login", data={"username": "u", "password": "password-123"},
                       headers={"Origin": f"http://127.0.0.1:{port}"}, follow_redirects=False)
        assert "secure" not in r.headers["set-cookie"].lower()  # plain HTTP on the LAN keeps working
    finally:
        server.should_exit = True
        thread.join(5)


def test_a_restore_waits_for_a_sort_and_keeps_ended_logins_ended(client):
    import threading
    core = client.core
    core.create_backup()
    (name,) = [b["name"] for b in core.backups()]
    core.PAGE_WAIT = 0.2
    holding, done = threading.Event(), threading.Event()

    def sort():
        with core.moving_files():
            holding.set()
            done.wait(5)
    worker = threading.Thread(target=sort)
    worker.start()
    holding.wait(5)
    try:
        r = client.post(f"/backups/{name}/restore", follow_redirects=True)
        assert r.status_code == 200 and "Nothing restored" in r.text and "moving files" in r.text
    finally:
        done.set()
        worker.join()
    before = core.settings.auth_epoch
    r = client.post(f"/backups/{name}/restore", follow_redirects=True)
    assert "Restored the backup" in r.text
    assert core.settings.auth_epoch > before  # a stolen cookie from before the backup stays useless
    assert client.get("/library", follow_redirects=False).status_code == 200  # this browser stays in


def test_two_backups_at_the_same_moment_keep_both(client, monkeypatch):
    from sceneshelf.library.safefs import save_under_a_free_name
    folder = client.core.env.db_backup_dir
    names = ["b.zip", "b-2.zip", "b-3.zip"]
    assert save_under_a_free_name(b"one", folder, names) == "b.zip"
    assert save_under_a_free_name(b"two", folder, names) == "b-2.zip"
    assert (folder / "b.zip").read_bytes() == b"one" and not list(folder.glob(".*.part"))


def test_proxy_ranges_and_odd_autobrr_names(client):
    from sceneshelf.web.app import from_trusted_proxy
    assert from_trusted_proxy("172.18.0.5", "172.18.0.0/16") and from_trusted_proxy("::ffff:10.0.0.1", "10.0.0.1")
    assert not from_trusted_proxy("192.168.1.20", "172.18.0.0/16, 10.0.0.1") and not from_trusted_proxy("x", "*")
    assert client.post("/api/v1/autobrr/check", json={"release": 123}).status_code == 400


def test_the_about_page_shows_version_counts_and_folders(client, release, monkeypatch):
    monkeypatch.setenv("SCENESHELF_COMMIT", "0123456789abcdef")
    page = client.get("/settings/about").text
    assert "About SceneShelf" in page and "0123456" in page and "Get help" in page
    assert str(release.parent) in page and "free of" in page
    assert 'href="/settings/about"' in client.get("/library").text  # the name and version at the bottom left
    assert "data-adv-toggle" not in page  # nothing to hide on this page


def test_stored_genres_are_repaired_once_and_listed_once(client):
    core = client.core
    stored = ["House\\n Label", "Gt; Rap", "Dancehall", "Amp;lt; & Gt",
              "Tech House", "Tech House", "Tech-House", "Techhouse"]
    for index, genre in enumerate(stored):
        core.db.execute("INSERT INTO pre(name, section, pretime, genre, genre_source, source, nfo_tried) "
                        "VALUES(?, 'MP3', 1686225600, ?, 'nfo', 't', 1)", (f"Artist-Album_{index}-WEB-2023-GRP", genre))
    core.db.execute("UPDATE releases SET genre='Rap', genre_exact='Ú Rap', genre_source='nfo'")
    core.repair_genres()
    rows = core.db.query("SELECT genre, genre_source, nfo_tried FROM pre WHERE name LIKE 'Artist-%' ORDER BY name")
    assert [r["genre"] for r in rows] == ["House", "Rap", "Dance Hall", None,
                                          "Tech House", "Tech House", "Tech-House", "Techhouse"]
    assert (rows[3]["genre_source"], rows[3]["nfo_tried"]) == (None, 0)  # nothing left of it: its NFO is read again
    assert tuple(core.db.one("SELECT genre, genre_exact FROM releases")) == ("Rap", "Rap")
    assert core.repair_genres().startswith("0 ")
    assert core.state_get("cleanup.genre_spellings_2")
    core.ensure_genres_repaired()
    assert not core.jobs.busy("genre-repair")

    offered = re.findall('value="([^"]+)"', client.get("/genres").text)
    assert sorted(offered) == ["Black Metal", "Dance Hall", "House", "Rap"]  # four pres are too few for Tech House
    found = re.sub(r"<[^>]+>", "", client.get("/predb", params={"genre": "Tech House"}).text)
    assert all(f"Album_{index}-WEB" in found for index in (4, 5, 6, 7)) and "Album_0-WEB" not in found


def test_rules_and_filters_with_several_genres(client):
    core = client.core
    for name, genre in (("Deep-House-WEB-2023-GRP", "Deep House"), ("Other-Rap-WEB-2023-GRP", "Rap")):
        core.db.execute("INSERT INTO pre(name, section, pretime, genre, genre_source, source) "
                        "VALUES(?, 'MP3', 1688000000, ?, 'nfo', 't')", (name, genre))
    form = {"name": "Two", "genre": " House ,, Black Metal, house", "sections": "MP3", "enabled": "1"}
    assert "Watch rule saved" in client.post("/rules", data=form, follow_redirects=True).text
    rule = next(r for r in core.rules() if r.name == "Two")
    assert rule.genres == ["House", "Black Metal"]
    missing = {item.name for item in core.report(rule.id).missing}
    assert "Deep-House-WEB-2023-GRP" in missing and "Other-Rap-WEB-2023-GRP" not in missing
    assert '<span class="chip genre">House</span><span class="chip genre">Black Metal</span>' in client.get("/missing").text
    assert "Enter at least one genre" in client.post("/rules", data={**form, "genre": " , "}, follow_redirects=True).text

    many = ", ".join(f"Genre {n}" for n in range(1500))  # more than SQLite nests in one expression
    core.db.execute("UPDATE rules SET genre=? WHERE id=?", (many + ", House", rule.id))
    assert [item.name for item in core.report(rule.id).missing] == ["Deep-House-WEB-2023-GRP"]

    core.db.execute("UPDATE releases SET genre='Black Metal', genre_exact='Raw Black Metal'")
    assert NAME in re.sub(r"<[^>]+>", "", client.get("/library", params={"genre": "Rap, Black Metal"}).text)
    assert NAME not in re.sub(r"<[^>]+>", "", client.get("/library", params={"genre": "Rap, House"}).text)
    assert client.get("/library", params={"genre": ","}).status_code == 200


def test_the_genre_dialog_lists_genres_by_family(client):
    assert 'id="genre-dialog"' in client.get("/missing").text
    client.core.db.execute("UPDATE releases SET genre='Black Metal', genre_exact='Raw Black Metal'")
    listed = client.get("/genres", params={"of": "library"}).text
    assert "<b>Metal</b>" in listed and 'value="Black Metal"' in listed and 'value="Raw Black Metal"' in listed
    client.core.db.execute("UPDATE releases SET genre=NULL, genre_exact=NULL")
    assert "No release in your library has a genre yet" in client.get("/genres", params={"of": "library"}).text


def test_test_button_tries_the_typed_key(client, monkeypatch):
    core = client.core
    fake = type("Ngp", (), {"check": lambda self: f"tried {core.settings.ngp_key}"})
    monkeypatch.setattr(core, "ngp", fake)
    r = client.post("/settings?test=ngp", data={"has_ngp_key": "1", "ngp_key": "typed"}, follow_redirects=True)
    assert "Settings saved. NGP.re: tried typed" in r.text and core.settings.ngp_key == "typed"


def test_an_empty_reset_password_folder_removes_the_account_once(client):
    core = client.core
    marker = core.env.config_dir / "reset-password"
    assert "reset-password" in client.get("/login").text
    marker.mkdir()
    (marker / "keep").touch()
    core.reset_forgotten_password()
    assert core.settings.auth_username == "u"  # only an empty folder counts
    (marker / "keep").unlink()
    core.reset_forgotten_password()
    assert not marker.exists() and not core.settings.auth_username
    assert client.get("/library", follow_redirects=False).headers["location"] == "/setup"
    assert client.get("/login", follow_redirects=False).headers["location"] == "/setup"
    fresh = TestClient(create_app(core))
    fresh.post("/setup", data={"username": "new", "password": "password-456", "password_repeat": "password-456"})
    assert fresh.get("/library", follow_redirects=False).status_code == 200
    assert client.get("/library", follow_redirects=False).status_code == 303  # the old login has ended
    core.reset_forgotten_password()
    assert core.settings.auth_username == "new"


def test_a_mistyped_new_password_is_not_saved(client):
    core = client.core
    old = core.settings.auth_password_hash
    form = {"new_password": "a-new-password", "password_repeat": "a-new-passwort", "current_password": "password-123"}
    assert "do not match" in client.post("/settings", data=form, follow_redirects=True).text
    assert core.settings.auth_password_hash == old
    core.settings_store.save({"auth_username": "", "auth_password_hash": ""})  # as after a fresh install
    r = client.post("/setup", data={"username": "u", "password": "password-123", "password_repeat": "password-124"},
                    follow_redirects=True)
    assert "do not match" in r.text and not core.settings.auth_username


def test_startup_looks_for_the_reset_folder(monkeypatch):
    import sceneshelf.__main__ as entry
    for name in ("SceneShelf", "Scheduler", "create_app", "uvicorn", "logging"):
        monkeypatch.setattr(entry, name, MagicMock())
    entry.main()
    entry.SceneShelf.return_value.reset_forgotten_password.assert_called_once()
