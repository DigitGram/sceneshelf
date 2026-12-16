"""The PreDB statistics, the kept NFOs and the sync after an import."""

import html
import re
import time
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from sceneshelf.nfostore import NfoStore
from sceneshelf.predb import stats
from sceneshelf.predb.browse import Filters
from sceneshelf.predb.store import PreStore
from sceneshelf.sources.predatabase import PreDatabase
from sceneshelf.sources.srrdb import SrrdbFile, SrrdbLimitReached, SrrdbRelease

from .conftest import NFO_TEXT
from .test_web import client  # noqa: F401  (a fixture)

TODAY = date(2026, 12, 16)
MAY = 1746093600  # 1 May 2025, 12:00 in Berlin


def pre(name, at=MAY, section="MP3", nuked=0, reason=None, genre="House", size=100):
    return (name, section, name.rsplit("-", 1)[1], at, size, 10, nuked, reason, genre, None)


@pytest.fixture
def filled(db):
    PreStore(db).upsert([
        pre("Some_Artist-One-WEB-2025-XTC"), pre("some_artist-Two-WEB-2025-XTC_iNT", nuked=1, reason="dupe.XTC.2025-04-01"),
        pre("Some_Artist-Three-WEB-FLAC-2025-ABC", section="FLAC-WEB", nuked=1, reason="bad.encoding_rule.3.1", size=400),
        pre("VA-Four-WEB-2025-ABC", nuked=1, reason="deleted", genre="Techno"),
        pre("D-Nox-Five-WEB-2025-ABC", at=MAY + 86400, genre=None),
        pre("Old-Album-WEB-2024-XTC", at=MAY - 365 * 86400), pre("Wrong-Date-WEB-2025-XTC", at=1000),
    ], "dump", twins=False)
    return db


def test_period():
    def of(*args):
        p = stats.period(*args, TODAY)
        return p.kind, p.start.isoformat(), p.end.isoformat()
    assert of("2025", "", "", "") == ("year", "2025-01-01", "2025-12-31")
    assert of("", "", "", "") == of("rubbish", "2025-13", "x", "") == ("year", "2026-01-01", "2026-12-16")
    assert of("2025", "2024-02", "", "") == ("month", "2024-02-01", "2024-02-29")
    assert of("2025", "2024-02", "2025-05-03", "2025-05-01") == ("range", "2025-05-01", "2025-05-03")
    assert of("", "", "1970-01-01", "1970-02-01") == ("range", "1996-01-01", "1996-01-01")
    assert of("", "", "2030-01-01", "2031-01-01") == ("range", "2026-12-16", "2026-12-16")
    assert of("all", "", "", "") == ("all", "1996-01-01", "2026-12-16")
    leap = stats.period("", "2025-02", "", "", TODAY).year_before()
    assert (leap.start, leap.end) == (date(2024, 2, 1), date(2024, 2, 29))
    assert stats.period("", "2026-12", "", "", TODAY).beside(TODAY) == ("month=2026-11", None)
    assert stats.period("1996", "", "", "", TODAY).beside(TODAY) == (None, "year=1997")


def test_round_up():
    assert [stats.round_up(n) for n in (0, 4, 5, 12, 13, 99, 101, 1763, 24834)] == [4, 4, 5, 12, 16, 100, 120, 2000, 30000]


def test_statistics_of_a_year(filled):
    s = stats.collect(filled, Filters(), stats.period("2025", "", "", "", TODAY), "Europe/Berlin")
    assert (s.total, s.nuked, s.deleted, s.before, s.group_count) == (5, 2, 1, 1, 2)
    assert (s.best_day, s.best_count) == (date(2025, 5, 1), 4)
    assert [c.count for c in s.columns] == [0, 0, 0, 0, 5] + [0] * 7 and s.columns[4].before == 1
    assert s.hours[12] == 5
    assert [(g.name, g.count) for g in s.groups] == [("ABC", 3), ("XTC", 2)]  # XTC_iNT counts for XTC
    assert [(g.name, g.count, g.total) for g in s.nuked_groups] == [("XTC", 1, 2), ("ABC", 1, 3)]
    assert {(r.name, r.count) for r in s.reasons} == {("dupe", 1), ("bad.encoding", 1)}
    assert [(g.name, g.count) for g in s.genres] == [("House", 3), ("Techno", 1)]
    assert [(a.name, a.count) for a in s.artists] == [("Some Artist", 3)]
    assert [(k.name, k.count, k.average) for k in s.formats] == [("MP3", 4, 100), ("FLAC", 1, 400)]


def test_statistics_with_filters_and_empty(filled):
    year = stats.period("2025", "", "", "", TODAY)
    assert stats.collect(filled, Filters(section="FLAC"), year, "UTC").total == 1
    assert stats.collect(filled, Filters(genre="Techno"), year, "UTC").total == 1
    assert stats.collect(filled, Filters(), stats.period("2001", "", "", "", TODAY), "UTC").total == 0
    everything = stats.collect(filled, Filters(), stats.period("all", "", "", "", TODAY), "UTC")
    assert everything.total == 6 and everything.period.step == "year"  # not the one dated 1970


def test_statistics_page(client):
    core = client.core
    PreStore(core.db).upsert([pre("Some_Artist-One-WEB-2025-XTC"), pre("Some_Artist-Two-WEB-2025-XTC_iNT")], "dump", twins=False)
    page = client.get("/predb/stats?year=2025").text
    assert 'data-load="/predb/stats/numbers?year=2025"' in page
    numbers = client.get("/predb/stats/numbers?year=2025").text
    assert "/predb?from=2025-01-01&to=2025-12-31&group=XTC" in html.unescape(numbers)
    for query in ("year=all", "month=2025-05", "from=2025-05-01&to=2025-05-03&section=MP3&genre=House", "year=1999"):
        assert client.get(f"/predb/stats/numbers?{query}").status_code == 200
    # the link behind a group finds its internal releases as well
    found = client.get("/predb?from=2025-01-01&to=2025-12-31&group=XTC").text
    assert "/predb/nfo/" in found and found.count("nfo-open") == 2


def test_statistics_still_counting(monkeypatch, db):
    monkeypatch.setattr(stats, "collect", lambda *a: time.sleep(0.3) or "done")
    cache = stats.Cache()
    year = stats.period("2025", "", "", "", TODAY)
    assert cache.get(db, Filters(), year, "UTC", wait=0.01) is None
    assert cache.get(db, Filters(), year, "UTC", wait=5) == "done"
    monkeypatch.setattr(stats, "collect", lambda *a: 1 / 0)
    assert cache.get(db, Filters(), year, "UTC") == "done"  # kept
    with pytest.raises(ZeroDivisionError):
        cache.get(db, Filters(section="FLAC"), year, "UTC")


def test_nfo_store(tmp_path):
    store = NfoStore(tmp_path / "nfos.db")
    assert store.get("A-B-2025-C") is None and not store.path.exists()
    store.put("A-B-2025-C", "cut ░▒▓ short", "predataba.se")
    assert store.get("a-b-2025-c") == ("cut ░▒▓ short", "predataba.se", False)
    store.searched("A-B-2025-C")
    assert store.get("A-B-2025-C")[2]
    store.put("A-B-2025-C", NFO_TEXT, "m2v.ru")  # a whole one wins
    store.put("A-B-2025-C", "cut short", "predb.net")
    assert store.get("A-B-2025-C") == (NFO_TEXT, "m2v.ru", True)
    (tmp_path / "broken.db").write_bytes(b"not a database" * 100)
    broken = NfoStore(tmp_path / "broken.db")
    broken.put("A-B-2025-C", NFO_TEXT, "m2v.ru")
    assert broken.get("A-B-2025-C") is None


def test_an_nfo_is_fetched_once_and_then_opens_offline(client, monkeypatch):
    core, asked = client.core, []

    def online(name, *_):
        asked.append(name)
        yield core.keep_nfo(name, NFO_TEXT, "predb.net"), "predb.net"
    monkeypatch.setattr(core, "_predatabase_nfo", lambda *_: iter(()))
    monkeypatch.setattr(core, "other_nfos", online)
    assert core.find_nfo("X-Y-WEB-2025-Z") == core.find_nfo("X-Y-WEB-2025-Z") == (NFO_TEXT, "predb.net")
    assert asked == ["X-Y-WEB-2025-Z"]
    core.settings_store.save({"nfo_store": False})
    core.find_nfo("Not-Kept-WEB-2025-Z"), core.find_nfo("Not-Kept-WEB-2025-Z")
    assert asked.count("Not-Kept-WEB-2025-Z") == 2


def test_a_damaged_nfo_is_replaced_by_an_intact_one(client, monkeypatch):
    core, name, broken = client.core, "X-Y-WEB-2018-Z", NFO_TEXT + "\ufffd" * 80
    downloads = []
    copies = [(broken, "predb.net")]
    monkeypatch.setattr(core, "_predatabase_nfo", lambda *_: iter(()))
    monkeypatch.setattr(core, "other_nfos", lambda *_: ((core.keep_nfo(name, t, o), o) for t, o in copies))

    class Srr:
        def details(self, _name):
            return SrrdbRelease(name, [SrrdbFile("00-x.nfo", 1, "0")], [])

        def download_file(self, _name, filename):
            downloads.append(filename)
            if len(downloads) == 1:
                raise SrrdbLimitReached("limit")
            return NFO_TEXT.encode()
    srrdb = Srr()
    monkeypatch.setattr(core, "srrdb", lambda: srrdb)
    assert core.find_nfo(name) == (broken, "predb.net")  # no better one today
    assert core.find_nfo(name) == (NFO_TEXT, "srrdb")  # tomorrow
    assert core.find_nfo(name) == (NFO_TEXT, "srrdb")
    assert len(downloads) == 2
    # An intact copy from a source without a limit spares the srrdb download.
    name = "X-Y2-WEB-2018-Z"
    copies.append(("no genre, but intact", "nfodb.ru"))
    assert core.find_nfo(name) == ("no genre, but intact", "nfodb.ru")
    assert core.nfos.get(name)[:2] == ("no genre, but intact", "nfodb.ru")
    assert len(downloads) == 2


def test_sync_goes_on_where_an_imported_dump_ends(client, tmp_path):
    core, now = client.core, int(time.time())
    core.settings_store.save({"predb_sections": ["MP3", "FLAC"]})
    core.state_set("predatabase_latest.MP3", now - 60)  # a sync before the import
    job = SimpleNamespace(progress=lambda *_: None)

    def import_dump(end):
        path = tmp_path / f"{end}.sql"
        path.write_bytes(b"INSERT INTO `predb` VALUES\n(%d,'MP3','A-B%d-WEB-2026-G','G',0,NULL,NULL,%d,1,1,NULL),"
                         b"(1,'MP3','Wrong-Date-WEB-2026-G','G',1,NULL,NULL,2147483640,1,1,NULL);\n" % (end, end, end))
        core.import_predb_dump(path, job)
        return [now - core.state_get(f"predatabase_latest.{s}") for s in ("MP3", "FLAC")]
    assert all(89 * 86400 < ago < 91 * 86400 for ago in import_dump(now - 900 * 86400))
    core.db.execute("DELETE FROM pre")
    core.state_set("predatabase_latest.MP3", now - 60)
    core.state_set("predatabase_latest.FLAC", now - 50 * 86400)
    mp3, flac = import_dump(now - 30 * 86400)
    assert 29 * 86400 < mp3 < 31 * 86400 and flac == 50 * 86400


def test_sync_finds_music_filed_without_a_section(client, monkeypatch):
    core = client.core
    core.settings_store.save({"predb_sections": ["MP3", "FLAC"]})
    filed = {"uncatagorized": ["A-B-WEBFLAC-2026-G", "Tool.v1.2-G"], "pre": ["C-D-WEB-2026-G"], "mp3": ["Odd.Name-G"]}

    def search(self, filters, page_id=None):
        section = filters[0].removeprefix("section:")
        return [PreDatabase._entry({"rlsname": n, "section": section, "id": 1, "hash": n, "ctime": int(time.time())})
                for n in filed.get(section, [])], None, 1
    monkeypatch.setattr(PreDatabase, "search", search)
    monkeypatch.setattr(core, "predatabase", lambda: PreDatabase("x"))
    monkeypatch.setattr(core.pre, "enrich_from_nfos", lambda *a, **k: 0)
    core.sync_predb(SimpleNamespace(progress=lambda *_: None, raise_if_cancelled=lambda: None))
    assert {r["name"]: r["section"] for r in core.db.query("SELECT name, section FROM pre WHERE source='predatabase'")} == {
        "A-B-WEBFLAC-2026-G": "FLAC", "C-D-WEB-2026-G": "MP3", "Odd.Name-G": "MP3"}


def test_impossible_pre_times_become_unknown(client):
    core = client.core
    store = core.pre
    day = lambda text: int(datetime.fromisoformat(text + "T12:00+00:00").timestamp())

    def add(name, when, source="dump"):
        store.upsert([(name, "MP3", name.rsplit("-", 1)[-1], when, None, None, 0, None, None, None)], source, twins=False)
    for i in range(60):
        add(f"New-Album_{i}-2002-EOS", day("2002-01-01") + i * 86400)
        add(f"New-Album_{i}-1999-RNS", day("1999-07-01") + i * 86400)
    false = {"Slayer-Divine_Intervention-1994-EOS": day("1994-09-26"),  # the day the album came out
             "Ks_Choice-Cocoon_Crash-1998-EOS_INT": day("1998-09-05"),
             "Life_Story-2000-WCR": 7200, "Toob-How_to_Spell_Toob-2005-bmw": 1999999999}
    true = {"Madonna-Ray_Of_Light-1998-RNS": day("1998-02-27"),  # shortly before the group's other pres
            "Beastie_Boys-Tough_Guys-1997-FGR": day("1997-05-12"),  # nothing known about the group
            "Simon_the_Sorcerer-TDT": day("1993-10-07")}  # a game filed as MP3
    for name, when in {**false, **true}.items():
        add(name, when)
    assert store.clear_false_times() == len(false)
    assert {n: core.db.scalar("SELECT pretime FROM pre WHERE name=?", (n,)) for n in false} == dict.fromkeys(false, 0)
    assert {n: core.db.scalar("SELECT pretime FROM pre WHERE name=?", (n,)) for n in true} == true
    page = client.get("/predb?q=Toob").text
    page = re.sub(r"<svg.*?</svg>", "", page, flags=re.S)  # the logo's coordinates contain any number
    assert "Date unknown" in page and "1970" not in page
    add("Toob-How_to_Spell_Toob-2005-bmw", day("2005-03-01"), "ngp")  # a real time still fills it
    assert core.db.scalar("SELECT pretime FROM pre WHERE name LIKE 'Toob%'") == day("2005-03-01")


def test_the_combined_section_is_eight_hours_early(client, tmp_path):
    utc = lambda text: int(datetime.fromisoformat(text + "+00:00").timestamp())
    stored = utc("2018-02-27T13:30:00")  # 22:30 in Germany, less 8 hours and the clock's drift
    path = tmp_path / "p.sql"
    path.write_bytes(b"INSERT INTO `predb` VALUES\n(1,'MP3/FLAC','A-B-WEB-2018-G','G',0,NULL,NULL,%d,1,1,NULL),"
                     b"(2,'MP3','C-D-WEB-2018-G','G',0,NULL,NULL,%d,1,1,NULL);\n" % (stored, stored))
    client.core.pre.import_predb_dump(path, {"MP3"})
    times = {r["name"]: r["pretime"] for r in client.core.db.query("SELECT name, pretime FROM pre WHERE source='dump'")}
    assert times["A-B-WEB-2018-G"] == utc("2018-02-27T20:30:00")
    assert times["C-D-WEB-2018-G"] == utc("2018-02-27T12:30:00")
    entry = PreDatabase._entry({"rlsname": "A-B-WEB-2018-G", "section": "MP3/FLAC", "id": 1, "hash": "x", "ctime": stored})
    assert entry.pretime == times["A-B-WEB-2018-G"]


def test_the_counts_of_a_big_predb_never_keep_a_page_waiting(client, monkeypatch):
    core = client.core
    monkeypatch.setattr("sceneshelf.core.KEPT_FROM", 200)

    def add(count, section):
        start = core.db.scalar("SELECT COALESCE(MAX(id), 0) FROM pre")
        with core.db.tx() as conn:
            conn.executemany("INSERT INTO pre(name, section, pretime, source) VALUES(?,?,1500000000,'dump')",
                             [(f"A{start + i}-B-WEB-2017-G", section) for i in range(count)])

    def shown():
        return core.stats()["pre"]

    before = shown()
    add(100, "MP3")
    assert shown() == before + 100  # small: always counted
    add(10_000, "MP3")
    assert shown() == before + 10_100  # grew a lot: counted at once
    assert 'value="MP3"' in client.get("/predb").text
    add(100, "FLAC")
    client.get("/predb/sources")
    assert shown() == before + 10_100  # the kept count
    for key in ("numbers", "facets"):
        core.state_set(f"kept.{key}", {**core.state_get(f"kept.{key}"), "at": 0})
    assert shown() == before + 10_100  # old by now, but shown at once
    assert 'value="FLAC"' not in client.get("/predb").text
    for _ in range(100):
        if all(core.state_get(f"kept.{key}")["at"] for key in ("numbers", "facets")):
            break
        time.sleep(0.05)
    assert shown() == before + 10_200
    assert 'value="FLAC"' in client.get("/predb").text
    old = core.state_get("kept.facets")  # as a version without audiobooks left it
    del old["shape"], old["value"]["topics"], old["value"]["popular_topics"]
    core.state_set("kept.facets", {**old, "at": time.time()})
    assert client.get("/genres?of=audiobooks").status_code == 200
    assert client.get("/predb?section=AUDIOBOOK").status_code == 200


def test_audiobooks_have_a_section_of_their_own(client, tmp_path):
    core = client.core
    book, flac = "L_Sherman_-_Doedens_Kyst-AUDiOBOOK-WEB-DK-2026-CRAViNGS_iNT", "VA-TKKG_117-DE-AUDIOBOOK-CD-FLAC-1999-NBFLAC"
    sql = tmp_path / "p.sql"
    sql.write_bytes(("INSERT INTO `predb` VALUES\n" + ",".join(
        f"({i},'{section}','{name}','G',0,NULL,NULL,1797000000,1,1,NULL)" for i, (section, name) in enumerate(
            [("ABOOK", book), ("MP3/FLAC", flac), ("MP3", "Band-Song-WEB-2026-GRP")], 1)) + ";\n").encode())
    assert core.pre.import_predb_dump(sql, {"MP3", "FLAC"})
    held = lambda: dict(core.db.execute("SELECT name, section FROM pre WHERE name IN (?,?)", (book, flac)).fetchall())
    assert held() == {}  # only where the section is kept
    core.pre.import_predb_dump(sql, {"MP3", "FLAC", "AUDIOBOOK"})
    assert held() == {book: "AUDIOBOOK-MP3", flac: "AUDIOBOOK-FLAC"}
    # Those an earlier version filed as music move once.
    core.db.execute("UPDATE pre SET section='MP3' WHERE name=?", (book,))
    assert core.pre.file_audiobooks() == 1 and core.pre.file_audiobooks() == 0
    assert held()[book] == "AUDIOBOOK-MP3"
    # The genre is the topic: shown as it is, never among the music genres or in the statistics.
    core.db.execute("UPDATE pre SET genre='Crime' WHERE name IN (?,?)", (book, flac))
    assert core._main_genre(book, "Crime") == "Audiobook" != core._main_genre("Band-Song-WEB-2026-GRP", "Crime")
    shown = lambda query: "Doedens" in client.get(f"/predb?{query}").text
    assert shown("section=AUDIOBOOK&genre=crime") and shown("") and not shown("section=MUSIC")
    day = date(2026, 12, 11)
    count = lambda section: stats.collect(core.db, Filters(section=section), stats.period("", "2026-12", "", "", day), "UTC").total
    assert count("AUDIOBOOK") == 2
    music = count("")
    core.db.execute("DELETE FROM pre WHERE name IN (?,?)", (book, flac))
    assert count("") == music
