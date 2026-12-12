"""Smoke test: every page renders with real data behind it."""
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
        assert c.post("/setup", data={"username": "u", "password": "password-123"},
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
