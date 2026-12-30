import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sceneshelf import i18n
from sceneshelf.library import organize, release_info, scanner
from sceneshelf.library.health import HealthChecker
from sceneshelf.library.safefs import SafeFS
from sceneshelf.predb.missing import Rule, find_missing
from sceneshelf.predb.store import PreStore
from sceneshelf.scheduler import Scheduler
from sceneshelf.scene import sfv, srr
from sceneshelf.scene.names import music_section
from sceneshelf.settings import SettingsStore
from sceneshelf.sources import dumps
from sceneshelf.sources.predatabase import PreDatabase
from sceneshelf.sources.srrdb import SrrdbFile, SrrdbRelease

from .conftest import NAME, NFO_TEXT, mysql_compress


class FakeSrrdb:
    """Stands in for srrdb.com: details from the pristine folder, SRR on demand."""

    def __init__(self, files: dict[str, bytes], stored: list[str]):
        self.files = files
        self.stored = stored
        self.downloads = 0
        self.single: list[str] = []

    def download_file(self, name, filename):
        self.downloads += 1
        self.single.append(filename)
        return self.files[filename]

    def details(self, name):
        return SrrdbRelease(name, [SrrdbFile(n, len(d), sfv.crc32_bytes(d)) for n, d in self.files.items()], [])

    def download_srr(self, name):
        self.downloads += 1
        return srr.write([srr.StoredFile(n, self.files[n]) for n in self.stored], "pyReScene fake")


def snapshot(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def small_names(files):
    return [n for n in files if not n.endswith(".mp3")]


def test_clean_release_is_ok_and_gets_own_srr(db, release, tmp_path):
    files = snapshot(release)
    # By default srrdb's releases get no snapshot: srrdb's SRR is there when a repair needs it (~1 MB saved each).
    assert HealthChecker(db, FakeSrrdb(files, small_names(files)), tmp_path / "srr").check(release).srr_data is None
    checker = HealthChecker(db, FakeSrrdb(files, small_names(files)), tmp_path / "srr", own_for_srrdb=True)
    result = checker.check(release)
    assert result.status == "ok", result.findings
    assert result.srr_origin == "own"
    stored = srr.read(result.srr_data)
    names = [item.name for item in stored.stored]
    assert names[0].endswith(".nfo")  # pyReScene's order for music
    # fake tracks have no MP3 frames, so they get no SRS; the small files are all there
    assert any(n.endswith(".sfv") for n in names) and not any(n.endswith(".mp3") for n in names)


def test_missing_nfo_comes_from_a_free_source_without_using_the_srrdb_limit(db, release, tmp_path):
    pristine = snapshot(release)
    fake = FakeSrrdb(pristine, small_names(pristine))
    nfo_path = next(release.glob("*.nfo"))
    good = pristine[nfo_path.name]
    nfo_path.unlink()
    asked = []

    def copies(name):
        asked.append(name)
        return [good.replace(b"\r\n", b"\n") + b"converted", good]  # a re-encoded copy first, then the real one

    result = HealthChecker(db, fake, tmp_path / "srr", free_nfos=copies).check(release)
    finding = next(f for f in result.findings if f.filename == nfo_path.name.lower())
    assert finding.action == "replace" and finding.data == good
    assert asked == [release.name] and fake.downloads == 0
    # Without an exact copy the SRR is still the way.
    result = HealthChecker(db, fake, tmp_path / "srr", free_nfos=lambda name: [b"other"]).check(release)
    assert next(f for f in result.findings if f.filename == nfo_path.name.lower()).data == good
    assert fake.downloads == 1


def test_own_srr_never_makes_a_release_verified(db, release, tmp_path):
    checker = HealthChecker(db, None, tmp_path / "srr")
    first = checker.check(release)
    assert first.status == "unverified" and first.srr_origin == "own"
    checker.own_srr_path(release.name).parent.mkdir(parents=True, exist_ok=True)
    checker.own_srr_path(release.name).write_bytes(first.srr_data)
    second = checker.check(release)
    assert second.reference == "srr" and second.status == "unverified"


def test_truncated_nfo_gets_replaced_cosmetic_sfv_kept(db, release, tmp_path):
    pristine = snapshot(release)
    fake = FakeSrrdb(pristine, small_names(pristine))
    nfo_path = next(release.glob("*.nfo"))
    nfo_path.write_bytes(pristine[nfo_path.name][:100])
    sfv_path = next(release.glob("*.sfv"))
    sfv_path.write_bytes(pristine[sfv_path.name].replace(b"made by test", b"other tool"))
    result = HealthChecker(db, fake, tmp_path / "srr").check(release)
    by_name = {f.filename: f for f in result.findings}
    assert by_name[nfo_path.name].action == "replace"
    assert by_name[sfv_path.name].action == "keep"  # torrent stays intact
    assert fake.downloads == 1
    assert result.srr_origin == "srrdb"


def test_corrupt_audio_asks_for_redownload(db, release, tmp_path):
    pristine = snapshot(release)
    track = next(release.glob("01-*.mp3"))
    data = bytearray(track.read_bytes())
    data[500] ^= 0xFF
    track.write_bytes(bytes(data))
    result = HealthChecker(db, FakeSrrdb(pristine, small_names(pristine)), tmp_path / "srr").check(release)
    assert result.status == "attention"
    assert any(f.action == "redownload" and f.filename == track.name for f in result.findings)


def test_sfv_only_release_without_srrdb(db, release, tmp_path):
    result = HealthChecker(db, None, tmp_path / "srr").check(release)
    assert result.status == "unverified" and result.reference == "sfv"
    assert not [f for f in result.findings if f.action in ("replace", "review", "redownload")]


def test_crc_cache_is_used(db, release, tmp_path):
    checker = HealthChecker(db, None, tmp_path / "srr")
    track = next(release.glob("*.mp3"))
    first = checker.crc(track)
    db.execute("UPDATE crc_cache SET crc='DEADBEEF' WHERE path=?", (str(track),))
    assert checker.crc(track) == "DEADBEEF" != first


def test_scan_finds_release(db, release):
    counts = scanner.sync(db, [str(release.parent)])
    assert counts == {"seen": 1, "new": 1, "gone": 0, "held": 0, "unavailable": []}
    row = db.one("SELECT * FROM releases")
    assert row["artist"] == "Nordlicht" and row["year"] == 2023


def test_template_rendering():
    pretime = 1686225600  # 2023-06-08 12:00 UTC
    out = organize.render("{year}/{month}/{day}/{genre}/{release}", NAME, "Black/Death Metal", pretime,
                          "Europe/Berlin", "_Unknown")
    assert out == f"2023/06/08/Black-Death Metal/{NAME}"
    assert organize.render("{family}/{initial}/{artist}", NAME, "Raw Black Metal", None, "UTC", "_U") == \
        "Metal/N/Nordlicht"


def test_missing_pretime_uses_fallback(tmp_path):
    plan = organize.plan_for(tmp_path, tmp_path / NAME, "{year}/{release}", "_Unsorted/{release}", None, None,
                             "UTC", "_Unknown", "-")
    assert plan.dst == tmp_path / "_Unsorted" / NAME and plan.reason == "no pre time"


def test_hardlink_transfer_and_undo(db, release, tmp_path):
    inbox_copy = release
    target = tmp_path / "music" / "Black Metal" / NAME
    plan = organize.Plan(None, NAME, inbox_copy, target)
    mover = organize.Mover(db, SafeFS([str(tmp_path / "music")], [str(release.parent)]))
    assert mover.transfer(plan, "auto", "b1", from_inbox=True) == "hardlink"
    track = next(target.glob("*.mp3"))
    assert os.stat(track).st_nlink == 2 and inbox_copy.exists()
    assert mover.undo("b1") == []
    assert not target.exists() and inbox_copy.exists()
    # Undo never deletes: the library copy went to the trash.
    assert list((tmp_path / "music" / ".sceneshelf-trash").rglob("*.mp3"))


def test_move_and_undo(db, release, tmp_path):
    target = tmp_path / "music" / "2023" / NAME
    mover = organize.Mover(db, SafeFS([str(tmp_path / "music"), str(release.parent)], []))
    mover.transfer(organize.Plan(None, NAME, release, target), "move", "b2", from_inbox=False)
    assert target.exists() and not release.exists()
    mover.undo("b2")
    assert release.exists() and not target.exists()


def test_undo_without_the_torrent_client_stays_open(db, tmp_path):
    mover = organize.Mover(db, SafeFS([str(tmp_path)], []))
    mover._journal("b3", "client", tmp_path / "a", tmp_path / "b")
    assert mover.undo("b3")  # a problem is reported
    assert db.scalar("SELECT undone FROM journal WHERE batch='b3'") == 0


def test_the_inbox_is_not_watched_on_a_fresh_install(db):
    assert SettingsStore(db).get().inbox_watch is False


def test_dump_import_and_nfo_genres(db, tmp_path):
    nfo_blob = mysql_compress(NFO_TEXT.encode("cp437")).hex().upper().encode()
    predb = (b"INSERT INTO `predb` VALUES\n(10,'MP3','" + NAME.encode() + b"','GRP',0,NULL,NULL,1686225600,12,4,"
             b"'Metal'),\n(11,'0DAY','Tool.v1-X','X',0,NULL,NULL,1,NULL,NULL,NULL),\n(12,'MP3','Other-"
             b"Album-WEB-2023-GRP','GRP',1,'dupe',NULL,1686225700,5,3,NULL);\n")
    nfos = b"INSERT INTO `nfosdb` VALUES\n(1,10,'x.nfo',0x" + nfo_blob + b"),(2,11,'y.nfo',0x00);\n"
    (tmp_path / "predb.sql").write_bytes(predb)
    (tmp_path / "nfosdb.sql").write_bytes(nfos)
    store = PreStore(db)
    assert store.import_predb_dump(tmp_path / "predb.sql", {"MP3"}) == 2
    assert store.import_nfo_dump(tmp_path / "nfosdb.sql") == 1
    row = db.one("SELECT * FROM pre WHERE name=?", (NAME,))
    assert row["genre"] == "Atmospheric Black Metal" and row["genre_source"] == "nfo"
    assert db.one("SELECT nuked FROM pre WHERE name LIKE 'Other%'")["nuked"] == 1
    # June 2023: the dump holds German summer time, stored corrected and marked.
    assert (row["pretime"], row["time_fixed"]) == (1686225600 - 7200, 1)


OLD_PREDB = (b"-- MySQL dump 10.13\nCREATE TABLE `predb` (\n  `name` varchar(150) NOT NULL,\n  `timestamp` int(10) NOT NULL,\n"
             b"  `section` varchar(12) NOT NULL,\n  `files` int(5) DEFAULT '0',\n  `size` decimal(10,2) NOT NULL,\n"
             b"  `genre` varchar(20) DEFAULT NULL,\n  `nuked` enum('no','nuked','unnuked') NOT NULL DEFAULT 'no',\n"
             b"  `reason` varchar(100) DEFAULT NULL,\n  `nuketime` int(10) DEFAULT '0',\n  PRIMARY KEY (`name`)\n"
             b") ENGINE=MyISAM;\nINSERT INTO `predb` VALUES ('Missing_Artist-Lost_Album-2013-GRP',1365000000,'MP3',12,"
             b"'81.50','Black Metal','nuked','bad.tags',0),('Known-Album-WEB-2013-GRP',1365000500,'MP3',0,'0.00','',"
             b"'no','',0),('Some.Game-RELOADED',1365000600,'GAMES',0,'0.00','','no','',0),('It\\'s_A-Clip-2013-GRP',"
             b"1365000700,'MVID',1,'50.00',NULL,'unnuked','',0);\n")
DAY_LIST = (b"2014-03-02;Day_Only-Album-WEB-2014-GRP;MP3;NULL;NULL\n0000-00-00;No_Date-Album-2003-GRP;MP3;NULL;NULL\n"
            b"2014-03-02;Some.Show.S01E01.720p-GRP;TV;NULL;NULL\n2014-03-03;Known-Album-WEB-2013-GRP;MP3;NULL;NULL\n"
            b"2014-03-04;Mark--Morning_Breaks-DVBS-02-03-2014-OMA ]-[Drum & Bass;MP3;NULL;NULL\n"
            b"2014-03-04;2_Eivissa Amigo-CDM-FLAC-2005-WRE;MP3;NULL;NULL\n2014-03-04;Known-Album-WEB-2013-GRP\x02;MP3;;\n"
            b"2014-03-04;Cut_Off-Album-CD-FLAC-1998;FLAC;;\n")


def test_older_pre_lists_only_fill_gaps(db, tmp_path):
    import gzip
    from sceneshelf.predb.store import uncertain_hours
    from sceneshelf.sources.dumps import dump_kind, sniff_kind
    (tmp_path / "supertorrents.sql").write_bytes(OLD_PREDB)
    (tmp_path / "nzedb.csv.gz").write_bytes(gzip.compress(DAY_LIST))
    (tmp_path / "predb.sql").write_bytes(b"CREATE TABLE `predb` (\n  `id` int,\n  `rlsname` varchar(255),\n"
                                         b"  `ctime` int\n);\n")
    assert dump_kind(tmp_path / "supertorrents.sql") == "oldpre" and sniff_kind(OLD_PREDB) == "oldpre"
    assert dump_kind(tmp_path / "nzedb.csv.gz") == "oldpre" and sniff_kind(gzip.compress(DAY_LIST)) == "oldpre"
    assert dump_kind(tmp_path / "predb.sql") == "predb"  # predataba.se's own list stays what it is
    assert sniff_kind(b"2017-11-28;Name-GRP;1511894779;;GRP\n") is None  # a time instead of a section
    store = PreStore(db)
    store.GAP_MIN = 1  # a real gap day lists hundreds of pres
    store.upsert([("Known-Album-WEB-2013-GRP", "MP3", "GRP", 1365009999, None, None, 0, None, None, "dump:1")], "dump")
    sections = {"MP3", "MVID"}
    assert store.import_old_pres(tmp_path / "supertorrents.sql", sections) == (3, 2)
    row = db.one("SELECT * FROM pre WHERE name='Missing_Artist-Lost_Album-2013-GRP'")
    assert (row["pretime"], row["source"], row["grp"], row["size"], row["files"]) == (1365000000, "olddump", "GRP",
                                                                                       81.5, 12)
    assert (row["nuked"], row["reason"], row["genre"], row["genre_source"]) == (1, "bad.tags", "Black Metal", "search")
    clip = db.one("SELECT * FROM pre WHERE name=?", ("It's_A-Clip-2013-GRP",))
    assert (clip["section"], clip["nuked"], clip["genre"]) == ("MVID", 0, None)
    known = db.one("SELECT pretime, source FROM pre WHERE name='Known-Album-WEB-2013-GRP'")
    assert tuple(known) == (1365009999, "dump")  # a known pre stays as it is
    assert db.scalar("SELECT COUNT(*) FROM pre WHERE name LIKE 'Some.Game%'") == 0
    # IRC leftovers: a genre after " ]-[" is kept as a provisional one, colour codes go, names with blanks are no pres.
    assert store.import_old_pres(tmp_path / "nzedb.csv.gz", sections) == (4, 2)
    day = db.one("SELECT pretime, source, grp FROM pre WHERE name='Day_Only-Album-WEB-2014-GRP'")
    assert tuple(day) == (1393761600, "daylist", "GRP")  # noon UTC stands for the day
    clip = db.one("SELECT grp, genre, genre_source FROM pre WHERE name='Mark--Morning_Breaks-DVBS-02-03-2014-OMA'")
    assert tuple(clip) == ("OMA", "Drum & Bass", "search")
    assert db.scalar("SELECT COUNT(*) FROM pre WHERE name LIKE '%Eivissa%' OR name LIKE '%' || char(2) "
                     "OR name LIKE 'Cut_Off%'") == 0
    assert uncertain_hours("daylist", day["pretime"]) == 0  # a day only: approximate, never sorts a folder
    assert uncertain_hours("olddump", 1365000000) == 0 and uncertain_hours("olddump", 1500000000) == 5
    assert store.import_old_pres(tmp_path / "supertorrents.sql", sections) == (3, 0)  # twice adds nothing
    # A pre list from predataba.se gives the exact time to a day-only pre later.
    store.upsert([("Day_Only-Album-WEB-2014-GRP", "MP3", "GRP", 1393790000, None, None, 0, None, None, "dump:9")],
                 "dump")
    assert db.one("SELECT source FROM pre WHERE name='Day_Only-Album-WEB-2014-GRP'")["source"] == "dump"


def test_a_day_list_skips_old_pres_on_its_backfill_days(db, tmp_path):
    store = PreStore(db)
    store.GAP_MIN = 1
    # nZEDb took in 25 releases the PreDB knows from 2010 and dated them 2014-04-01.
    store.upsert([(f"Known_{i}-Album-2010-GRP", "MP3", "GRP", 1270000000 + i, None, None, 0, None, None, None)
                  for i in range(25)], "dump")
    lines = [f"2014-04-01;Known_{i}-Album-2010-GRP;MP3;NULL;NULL" for i in range(25)]
    lines += ["2014-04-01;Unknown-Old_Album-2009-GRP;MP3;NULL;NULL",  # most likely taken in with them
              "2014-04-01;Unknown-New_Album-WEB-2014-GRP;MP3;NULL;NULL",  # a pre of that day
              "2014-04-02;Unknown-Oldie-1993-GRP;MP3;NULL;NULL"]  # an ordinary gap day keeps everything
    # A day the PreDB has: what only the list knows is a garbled copy, not a missing pre.
    store.upsert([(f"Day_Pre_{i}-Album-WEB-2014-GRP", "MP3", "GRP", 1396699200 + i, None, None, 0, None, None, None)
                  for i in range(3)], "dump")
    lines += [f"2014-04-05;Day_Pre_{i}-Album-WEB-2014-GRP;MP3;;" for i in range(3)]
    lines += ["2014-04-05;Day_PrE_0-Album-WEB-2014-GRP;MP3;;"]
    (tmp_path / "list.csv").write_text("\n".join(lines) + "\n")
    assert store.import_old_pres(tmp_path / "list.csv", {"MP3"}) == (32, 2)
    assert {r[0] for r in db.query("SELECT name FROM pre WHERE source='daylist'")} == {
        "Unknown-New_Album-WEB-2014-GRP", "Unknown-Oldie-1993-GRP"}
    assert store.import_old_pres(tmp_path / "list.csv", {"MP3"}) == (32, 0)
    # A lone pre on an empty day is more likely misdated than a gap.
    (tmp_path / "lone.csv").write_text("1998-08-01;Lone-Oldie-1998-GRP;MP3;;\n")
    assert PreStore(db).import_old_pres(tmp_path / "lone.csv", {"MP3"}) == (1, 0)


def nzedb_zip(path, *days):
    """nZEDb's repository as GitHub's ZIP holds it: per day a list of (name, local time, source[, category])."""
    import gzip
    import zipfile
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("nZEDbPre_Dumps-master/README.md", "lists")
        for number, lines in enumerate(days):
            data = b"".join(b"\t\t".join([f"'{name}'".encode(), b"\\N", b"'81MB'", b"'12F'", b"''", b"'0'", b"\\N",
                                           f"'{(category or ['MP3'])[0]}'".encode(), f"'{local}'".encode(),
                                           f"'{source}'".encode(), b"'0'", b"\\N"]) + b"\r\n"
                            for name, local, source, *category in lines)
            stamp = 1404152742 + number * 86400
            archive.writestr(f"nZEDbPre_Dumps-master/dumps/1404152742/{stamp}_predb_dump.csv.gz", gzip.compress(data))
    return path


def test_nzedb_lists_add_pres_and_give_exact_times(db, tmp_path):
    from datetime import datetime, timezone
    from sceneshelf.predb import timefix

    def ts(text):
        return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())

    # The dump holds German winter time; "MP3/FLAC" is another eight hours early.
    rows = [(1, "MP3/FLAC", "Estimate-Album-WEB-2017-GRP", ts("2017-01-14 04:00")),
            (2, "MP3", "Exact-Album-WEB-2017-GRP", ts("2017-01-14 12:00")),
            (3, "MP3", "Early-Album-WEB-2017-GRP", ts("2017-01-14 07:00")),
            (4, "MP3/FLAC", "No_Group-Album-WEB-2017", ts("2017-01-14 04:00"))]
    (tmp_path / "predb.sql").write_bytes(b"INSERT INTO `predb` VALUES\n" + ",\n".join(
        f"({i},'{section}','{name}','GRP',0,NULL,NULL,{time},80,12,NULL)" for i, section, name, time in rows
    ).encode() + b";\n")
    store = PreStore(db)
    store.import_predb_dump(tmp_path / "predb.sql", {"MP3"})
    mark = "SELECT time_fixed FROM pre WHERE name LIKE ?"
    assert db.scalar(mark, ("Estimate%",)) == timefix.ESTIMATE and db.scalar(mark, ("Exact%",)) == 1
    store.upsert([("Shaky-Album-WEB-2017-GRP", "MP3", "GRP", ts("2015-03-01 12:00"), None, None, 0, None, None, None)],
                 "predbnet")
    store.upsert([("Day-Album-WEB-2017-GRP", "MP3", "GRP", ts("2017-01-14 12:00"), None, None, 0, None, None, None)],
                 "m2v")
    db.execute("INSERT INTO releases(name, path, pretime, pretime_source, seen_at) VALUES(?,?,?,?,0)",
               ("Estimate-Album-WEB-2017-GRP", "/x/e", ts("2017-01-14 11:00"), "dump"))
    bot = "#pre@corrupt"
    # nZEDb wrote German time from 29 April 2016, US East Coast time before.
    lists = nzedb_zip(
        tmp_path / "nzedb.zip",
        [("Estimate-Album-WEB-2017-GRP", "2017-01-14 12:07:00", bot),
         ("Exact-Album-WEB-2017-GRP", "2017-01-14 12:30:00", bot),  # half an hour later: the dump's time stays
         ("Early-Album-WEB-2017-GRP", "2017-01-14 12:00:00", bot),  # five hours early: taken
         ("Shaky-Album-WEB-2017-GRP", "2015-03-01 07:00:05", bot),
         ("New-Album-WEB-2015-GRP", "2015-03-01 07:00:00", bot),
         ("Late-Album-WEB-2015-GRP", "2015-03-01 07:00:00", "srrdb"),  # the day srrdb got it: no pre time
         ("Cut_Off-Album-CD-FLAC-1998", "2015-03-01 07:00:00", bot),  # cut off: never added
         ("No_Group-Album-WEB-2017", "2017-01-14 12:07:00", bot),  # but a known one still gets its time
         ("Some.Show.S01E01.720p-GRP", "2015-03-01 07:00:00", bot, "TV")],
        [("Day-Album-WEB-2017-GRP", "2017-01-14 09:00:00", bot),
         ("New-Album-WEB-2015-GRP", "2015-03-02 07:00:00", bot)])  # the first list wins
    assert dumps.dump_kind(lists) == "nzedb"
    assert store.import_nzedb(lists, {"MP3"}) == (9, 1, 5)

    def pre(start):
        return tuple(db.one("SELECT pretime, source FROM pre WHERE name LIKE ?", (start + "%",)))

    assert pre("Estimate") == (ts("2017-01-14 11:07"), "dump")
    assert pre("Exact") == (ts("2017-01-14 11:00"), "dump")
    assert pre("No_Group") == (ts("2017-01-14 11:07"), "dump")
    assert pre("Early") == (ts("2017-01-14 11:00"), "dump")
    assert pre("Shaky") == (ts("2015-03-01 12:00:05"), "nzedb")
    assert pre("Day") == (ts("2017-01-14 08:00"), "nzedb")
    assert pre("New") == (ts("2015-03-01 12:00"), "nzedb")
    assert db.scalar("SELECT size FROM pre WHERE name LIKE 'New%'") == 81
    assert db.scalar("SELECT COUNT(*) FROM pre WHERE name LIKE 'Late%' OR name LIKE 'Cut%' OR name LIKE 'Some%'") == 0
    assert db.scalar("SELECT pretime FROM releases") == ts("2017-01-14 11:07")
    assert store.import_nzedb(lists, {"MP3"}) == (9, 0, 0)  # twice changes nothing
    # Reading the pre list again keeps the exact times, and does not call them estimates.
    store.import_predb_dump(tmp_path / "predb.sql", {"MP3"})
    assert pre("Estimate") == (ts("2017-01-14 11:07"), "dump") and db.scalar(mark, ("Estimate%",)) == 1
    assert store.fix_times() == 0 and pre("New") == (ts("2015-03-01 12:00"), "nzedb")


def test_newer_nfo_pack_in_base64(db, tmp_path):
    import base64
    import gzip
    from sceneshelf.sources.dumps import dump_kind
    predb = (b"CREATE TABLE `predb` (`id` int);\nINSERT INTO `predb` VALUES\n(10,'MP3','" + NAME.encode()
             + b"','GRP',0,NULL,NULL,1686225600,12,4,NULL);\n")
    text = base64.encodebytes(NFO_TEXT.encode("utf-8")).replace(b"\n", b"\\n")  # as mysqldump writes it
    nfos = (b"CREATE TABLE `nfodb` (`id` int);\nINSERT INTO `nfodb` VALUES (1,10,'x.nfo','" + text
            + b"'),(2,99,NULL,'eA==');\n")
    (tmp_path / "predb.sql").write_bytes(predb)
    (tmp_path / "nfodb.sql.gz").write_bytes(gzip.compress(nfos))
    (tmp_path / "tracer.sql").write_bytes(b"CREATE TABLE `tracer` (`id` int);\n")
    assert [dump_kind(tmp_path / n) for n in ("predb.sql", "nfodb.sql.gz", "tracer.sql")] == ["predb", "nfo", None]
    store = PreStore(db)
    store.import_predb_dump(tmp_path / "predb.sql", {"MP3"})
    assert store.import_nfo_dump(tmp_path / "nfodb.sql.gz") == 1
    assert db.one("SELECT genre FROM pre WHERE name=?", (NAME,))["genre"] == "Atmospheric Black Metal"


def test_find_missing(db, release):
    store = PreStore(db)
    t = 1686225600
    store.upsert([
        (NAME, "MP3", "GRP", t, None, None, 0, None, "Atmospheric Black Metal", None),
        ("Frostwald-Nebel-WEB-2023-XYZ", "MP3", "XYZ", t + 10, None, None, 0, None, "Black Metal", None),
        ("Popstar-Hits-WEB-2023-POP", "MP3", "POP", t + 20, None, None, 0, None, "Pop", None),
        ("Grimm-Nuked-WEB-2023-BAD", "MP3", "BAD", t + 30, None, None, 1, None, "Black Metal", None),
    ], "test")
    scanner.sync(db, [str(release.parent)])
    db.execute("INSERT INTO rules(name, genre) VALUES('BM', 'Black Metal')")
    report = find_missing(db, Rule.from_row(db.one("SELECT * FROM rules")))
    assert [m.name for m in report.missing] == ["Frostwald-Nebel-WEB-2023-XYZ"]
    assert (report.total, report.owned) == (2, 1)
    assert report.by_month == {"2023-06": [2, 1]}


def test_dump_rows_split_across_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(dumps, "CHUNK", 7)
    data = b"INSERT INTO `predb` VALUES\n" + b",\n".join(
        b"(%d,'MP3','A-B%d-2020-G','G',0,NULL,NULL,%d,1,1,NULL)" % (i, i, 1600000000 + i) for i in range(50)) + b";\n"
    path = tmp_path / "p.sql"
    path.write_bytes(data)
    rows = list(dumps.iter_predb(path, {"MP3"}))
    assert [r.id for r in rows] == list(range(50))


def test_combined_section_is_settled_by_the_name(tmp_path):
    names = [b"A-B-WEB-2017-G", b"A-B-CD-FLAC-2017-G", b"A-B-24BIT-WEBFLAC-2018-G", b"Flac-Off-WEB-2018-G"]
    rows = b",".join(b"(%d,'MP3/FLAC','%s','G',0,NULL,NULL,1510000000,1,1,NULL)" % (i, n) for i, n in enumerate(names))
    path = tmp_path / "p.sql"
    path.write_bytes(b"INSERT INTO `predb` VALUES\n" + rows + b",(9,'TV/X264','S-G','G',0,NULL,NULL,1510000000,1,1,NULL);\n")
    assert [r.section for r in dumps.iter_predb(path, {"MP3", "FLAC"})] == ["MP3", "FLAC", "FLAC", "MP3"]
    assert [r.id for r in dumps.iter_predb(path, {"FLAC"})] == [1, 2]
    entry = PreDatabase._entry({"rlsname": "A-B-WEB-2017-G", "section": "MP3/FLAC", "id": 1, "hash": "x"})
    assert entry.section == "MP3"


def test_a_music_name_settles_a_missing_or_wrong_section():
    for section, name, expected in [
        ("PRE", "Skuvlow-Zone_7_and_Neo-(3SFFR0087)-WEB-2017-wAx", "MP3"),
        ("UNCATAGORIZED", "Sylvan_Esso-Ow-24BIT-WEBFLAC-2026-PreMaxXxing", "FLAC"),
        ("", "VA_-_Time_Tunnel_Vol._6-CD-2009-USZ_INT", "MP3"),
        ("GAMES", "Simon_And_Garfunkel-Sounds_Of_Silence-REISSUE-CD-FLAC-2001-DeVOiD", "FLAC"),
        ("mp3-web", "A-B-WEB-FLAC-2022-G", "MP3-WEB"),
        ("MVID", "Niall_Horan-Too_Much_To_Ask-CONVERT-DVDRip-x264-2017-SRPx", "MVID"),
        ("MVID", "Fly_My_Pretties-Heavy_Weather-2009-FRAY", "MVID"),
        ("MUSIC-HD-X264", "Voidwomb-Live_At_Wacken_(2024)-DDC-1080p-h264-2024-SRP", "MUSIC-HD-X264"),
        ("PRE", "Jan_Weiler-Die_Aeltern-2CD-DE-2020-FKKAuDiOBooK", "PRE"),
        ("ABOOK", "Ken_Follett-Die_Tore_Der_Welt-12CD-DE-2008-GRP", "AUDIOBOOK-MP3"),
        ("FLAC-ABOOKS", "Ken_Follett-Die_Tore_Der_Welt-12CD-DE-FLAC-2008-GRP", "AUDIOBOOK-FLAC"),
        ("MP3", "L_Sherman_-_Doedens_Kyst-AUDiOBOOK-WEB-DK-2026-CRAViNGS_iNT", "AUDIOBOOK-MP3"),
        ("MP3/FLAC", "VA-TKKG_117-DE-AUDIOBOOK-CD-FLAC-1999-NBFLAC", "AUDIOBOOK-FLAC"),
        ("MP3", "The_Band-My_Audiobook-WEB-2019-GRP", "MP3"),
        ("EBOOK", "Ken.Follett.Die.Tore.2008.RETAIL.ePub.eBook-GRP", "EBOOK"),
        ("PRE", "Kings.Game.S01E03.WEB.x264-ANiURL", "PRE"),
        ("GAMES", "International.Basketball.Manager.Season.2019-2020-SKIDROW", "GAMES"),
    ]:
        assert music_section(section, name) == expected, name


def test_job_runner(db):
    from sceneshelf.jobs import JobRunner
    runner = JobRunner(db)
    runner.start()
    job_id = runner.submit("t", "test", lambda job: (job.progress(0.5, "half"), "finished")[1])
    for _ in range(50):
        state = db.one("SELECT state, message FROM jobs WHERE id=?", (job_id,))
        if state["state"] == "done":
            break
        time.sleep(0.05)
    assert state["state"] == "done" and state["message"] == "finished"


def test_bulk_job_does_not_block_inbox_work(db):
    import threading
    from sceneshelf.jobs import JobRunner
    runner = JobRunner(db)
    runner.start()
    release = threading.Event()
    bulk = runner.submit("nfo-import", "big dump", lambda job: (release.wait(5), "bulk done")[1])
    quick = runner.submit("import", "inbox release", lambda job: "imported")
    for _ in range(50):
        if db.scalar("SELECT state FROM jobs WHERE id=?", (quick,)) == "done":
            break
        time.sleep(0.05)
    assert db.scalar("SELECT state FROM jobs WHERE id=?", (quick,)) == "done"
    assert db.scalar("SELECT state FROM jobs WHERE id=?", (bulk,)) == "running"
    release.set()


def fake_predatabase(pages: list[list[dict]], nfos: dict[str, bytes]):
    """predataba.se double: newest page first, items inside a page oldest first."""
    import httpx
    from sceneshelf.sources.predatabase import PreDatabase

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/nfo/"):
            rel_id = request.url.path.split("/")[3]
            return httpx.Response(200, content=nfos[rel_id]) if rel_id in nfos else httpx.Response(404)
        index = int(request.url.params.get("page_id") or 0)
        nxt = str(index + 1) if index + 1 < len(pages) else None
        return httpx.Response(200, json={"found": sum(map(len, pages)), "results": pages[index],
                                         "next_page_id": nxt})

    client = PreDatabase("test-key")
    client._http = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://predataba.se")
    return client


def pdb_item(n: int, ctime: int, status: int = 0) -> dict:
    return {"id": str(n), "hash": f"h{n}", "rlsname": f"Artist{n}-Album-WEB-2016-GRP", "section": "MP3",
            "grp": "GRP", "ctime": ctime, "status": status, "has_nfo": True, "files": 5, "size": 40}


def test_predatabase_walk_follows_cursor_and_stops_by_page(db):
    # Page 2 straddles the cut-off: its newer half must still come through.
    pages = [[pdb_item(5, 500), pdb_item(6, 600)], [pdb_item(3, 300), pdb_item(4, 400)],
             [pdb_item(1, 100), pdb_item(2, 200, status=2)]]
    client = fake_predatabase(pages, {})
    names = [e.name for e in client.walk(["section:mp3"], since=150)]
    assert names == ["Artist5-Album-WEB-2016-GRP", "Artist6-Album-WEB-2016-GRP", "Artist3-Album-WEB-2016-GRP",
                     "Artist4-Album-WEB-2016-GRP", "Artist2-Album-WEB-2016-GRP"]
    deleted = list(client.walk(["section:mp3"]))[-1]
    assert deleted.nuked and deleted.reason == "deleted"


def test_genre_sync_uses_placeholder_until_nfo_is_read(db):
    pages = [[pdb_item(1, 1460000000), pdb_item(2, 1460000100)]]
    nfo1 = "  Genre......: Atmospheric Black Metal\r\n".encode("cp437")
    client = fake_predatabase(pages, {"1": nfo1})
    store = PreStore(db)
    assert store.sync_genre(client, "Black Metal", ["MP3"], 0) == 2
    assert db.scalar("SELECT genre_source FROM pre WHERE name='Artist1-Album-WEB-2016-GRP'") == "search"
    rule = Rule(1, "BM", "Black Metal", "contains", ["MP3"], "2016-01-01", None, [], False, True, "off", True)
    assert find_missing(db, rule).total == 2  # the placeholder already counts
    assert store.enrich_from_nfos(client, ["MP3"], 10) == 1
    row = db.one("SELECT genre, genre_source, nfo_tried FROM pre WHERE name='Artist1-Album-WEB-2016-GRP'")
    assert (row["genre"], row["genre_source"], row["nfo_tried"]) == ("Atmospheric Black Metal", "nfo", 1)
    # No NFO for the second one: it keeps the placeholder and is not asked for again.
    assert db.scalar("SELECT nfo_tried FROM pre WHERE name='Artist2-Album-WEB-2016-GRP'") == 1
    assert store.enrich_from_nfos(client, ["MP3"], 10) == 0


def test_genre_comes_from_the_next_source_when_the_nfo_is_cut_short(db):
    pages = [[pdb_item(1, 1797000000), pdb_item(2, 1797000100)]]
    cut_short = "  Artist......: Artist1\r\n".encode("cp437")  # predataba.se's copy ends before the genre
    client = fake_predatabase(pages, {"1": cut_short})
    store = PreStore(db)
    store.sync_latest(client, "MP3", 0)
    asked = []

    def other_nfos(name, pretime):
        asked.append(name)
        yield "  Artist......: Artist1\r\n", "nfodb.ru"  # no genre either: keep going
        if name.startswith("Artist1"):
            yield "  GENRE       : Hip-Hop\r\n", "predb.net"

    assert store.enrich_from_nfos(client, ["MP3"], 10, other_nfos=other_nfos) == 1
    assert db.scalar("SELECT genre FROM pre WHERE name='Artist1-Album-WEB-2016-GRP'") == "Hip-Hop"
    assert db.scalar("SELECT genre FROM pre WHERE name='Artist2-Album-WEB-2016-GRP'") is None
    assert sorted(asked) == ["Artist1-Album-WEB-2016-GRP", "Artist2-Album-WEB-2016-GRP"]


def test_predbnet_nfo_is_filed_by_first_letter():
    import httpx
    from sceneshelf.sources.predbnet import PredbNet
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(206 if "Abc" in request.url.path else 404, content=b"nfo")

    source = PredbNet()
    source._http = httpx.Client(transport=httpx.MockTransport(handler))
    assert source.nfo_bytes("Abc-Def-WEB-2026-GRP") == b"nfo"
    assert source.nfo_bytes("4Trey-Classic-EP-WEB-2026-RAGEMP3") is None
    source.nfo_bytes("_Unknown-X-WEB-2026-GRP")
    assert seen == ["/a/Abc-Def-WEB-2026-GRP.nfo", "/0-9/4Trey-Classic-EP-WEB-2026-RAGEMP3.nfo",
                    "/other/_Unknown-X-WEB-2026-GRP.nfo"]


def test_rule_section_covers_sub_sections(db):
    store = PreStore(db)
    store.upsert([("A-B-WEB-2016-GRP", "MP3-WEB", "GRP", 1460000000, 1, 1, 0, None, "Black Metal", None)], "test")
    rule = Rule(1, "BM", "Black Metal", "contains", ["MP3"], None, None, [], False, True, "off", True)
    assert find_missing(db, rule).total == 1


def test_state_round_trip(tmp_path):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "c"))
    core.state_set("a", {"floor": 1, "synced": 2})
    core.state_set("b", 5)
    core.state_set("c", "text")
    assert core.state_get("a") == {"floor": 1, "synced": 2} and core.state_get("b") == 5
    assert core.state_get("c") == "text" and core.state_get("missing", 7) == 7


def test_release_date_tokens_and_fallback(tmp_path):
    pretime = 1686225600  # pre 2023-06-08
    out = organize.render("{genre}/{rel_year}/{rel_month}/{release}", NAME, "Black Metal", pretime, "UTC", "_U",
                          release_date="2023-05-19")
    assert out == f"Black Metal/2023/05/{NAME}"
    plan = organize.plan_for(tmp_path, tmp_path / NAME, "{rel_year}/{rel_month}/{release}", "_Unsorted/{release}",
                             None, pretime, "UTC", "_U", "-", release_date="2023")
    assert plan.dst == tmp_path / "_Unsorted" / NAME and "no month" in plan.reason


def test_release_date_read_from_folder(release):
    from sceneshelf.library import release_info
    (release / "extra.nfo").write_bytes(b"Street Date: 2023-05-19\r\n")
    for nfo_file in release.glob("*.nfo"):
        if nfo_file.name != "extra.nfo":
            nfo_file.write_bytes(nfo_file.read_bytes() + b"  Rel.Date..: 2023-05-19\r\n")
    assert release_info.release_date_from_folder(release) == ("2023-05-19", "nfo")


def test_dump_import_continues_where_it_stopped(tmp_path):
    from sceneshelf.sources import dumps
    rows = b",".join(b"(%d,'MP3','Band%d-Album-WEB-2020-GRP','GRP',0,NULL,NULL,1600000000,50,10,'Black Metal')" % (i, i)
                     for i in range(1, 4001))
    dump = tmp_path / "predb.sql"
    dump.write_bytes(b"INSERT INTO `predb` VALUES " + rows + b";\n")
    old_chunk = dumps.CHUNK
    dumps.CHUNK = 64 * 1024
    try:
        marks: list[int] = []
        first = []
        for row in dumps.iter_predb(dump, {"MP3"}, on_chunk=marks.append):
            first.append(row.id)
            if len(marks) == 2:
                break  # the container stops here
        rest = [row.id for row in dumps.iter_predb(dump, {"MP3"}, start=marks[-1])]
    finally:
        dumps.CHUNK = old_chunk
    # nothing is lost, and only the unfinished part is read again
    assert set(first) | set(rest) == set(range(1, 4001))
    assert rest[0] > 1 and len(rest) < 4000


def test_interrupted_jobs_continue_or_wait_for_you(tmp_path):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    env = Env(config_dir=tmp_path / "config")
    core = SceneShelf(env)
    for kind, title, args in [("missing", "Refresh wanted list", None), ("sort", "Sort library", None),
                              ("repair", "Repair releases", None)]:
        core.db.execute("INSERT INTO jobs(kind, title, state, created_at, args) VALUES(?,?,?,?,?)",
                        (kind, title, "running", 1, args))
    again = SceneShelf(env)  # the restart
    assert [r["kind"] for r in again.jobs.interrupted] == ["missing", "sort", "repair"]
    assert again.resume_jobs() == ["Refresh wanted list"]  # moves and repairs wait for you
    queued = again.db.query("SELECT kind, title FROM jobs WHERE state='queued'")
    assert [(r["kind"], r["title"]) for r in queued] == [("missing", "Refresh wanted list (continued)")]
    warnings = [r["message"] for r in again.db.query("SELECT message FROM events WHERE level='warn'")]
    assert any("Sort library" in w for w in warnings) and any("Repair releases" in w for w in warnings)


def test_pre_browser_index_and_filters(db):
    from sceneshelf.predb import browse
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    rows = [(f"Band{i}-Album_Of_Night-WEB-2020-GRP", "MP3-WEB" if i % 2 else "MP3", "GRP", 1600000000 + i * 3600,
             50, 10, int(i == 3), "dupe" if i == 3 else None, "Black Metal" if i < 5 else "Techno", f"x:{i}")
            for i in range(8)]
    store.upsert(rows, "test")
    assert not browse.index_ready(db)
    days, _, used = browse.search(db, browse.Filters(q="album night"), 1, "UTC")
    assert not used and sum(len(d.rows) for d in days) == 8  # slow path before the index exists
    browse.build_index(db)
    store.upsert([("Late-Comer-WEB-2021-GRP", "MP3", "GRP", 1700000000, 1, 1, 0, None, None, None)], "test")
    days, _, used = browse.search(db, browse.Filters(q="late comer"), 1, "UTC")
    assert used and [r["name"] for d in days for r in d.rows] == ["Late-Comer-WEB-2021-GRP"]  # trigger keeps it current
    f = browse.Filters(q="night", genre="black", section="MP3", nuked="no")
    names = [r["name"] for d in browse.search(db, f, 1, "UTC")[0] for r in d.rows]
    assert names == [f"Band{i}-Album_Of_Night-WEB-2020-GRP" for i in (4, 2, 1, 0)]
    assert browse.build_index(db) == "search index is ready"


def test_nfodbru_merge_keeps_dates_out_of_sorting(db):
    from datetime import date
    from sceneshelf.predb.store import PreResolver, PreStore
    from sceneshelf.sources.nfodbru import Entry
    store = PreStore(db)
    store.upsert([("Mgla-Age_Of_Excuse-CD-2019-GRP", "MP3", "GRP", 1567000000, 1, 1, 0, None, None, None)], "dump")
    known, new = store.merge_nfodbru([
        Entry(1, "Mgla-Age_Of_Excuse-CD-2019", date(2019, 9, 3), "Black Metal"),  # group missing on nfodb.ru
        Entry(2, "Kriegsmaschine-Apocalypticists-WEB-2018", date(2018, 6, 1), "Black Metal"),
        Entry(3, "Noise-Track-WEB-2018", date(2018, 6, 1), "Other"),
    ])
    assert (known, new) == (1, 1)
    row = db.one("SELECT genre, genre_source, pretime FROM pre WHERE name='Mgla-Age_Of_Excuse-CD-2019-GRP'")
    assert (row["genre"], row["genre_source"], row["pretime"]) == ("Black Metal", "nfodbru", 1567000000)
    resolver = PreResolver(store, ["local"])
    assert resolver.resolve("Kriegsmaschine-Apocalypticists-WEB-2018") is None  # a day is no pre time
    assert store.get("Kriegsmaschine-Apocalypticists-WEB-2018").genre == "Black Metal"
    # A real pre time later replaces the approximate one.
    store.upsert([("Kriegsmaschine-Apocalypticists-WEB-2018", None, None, 1527840000, None, None, 0, None, None,
                   None)], "predbnet")
    assert resolver.resolve("Kriegsmaschine-Apocalypticists-WEB-2018").pretime == 1527840000


def test_file_lists_check_a_release_without_srrdb(db, release, tmp_path):
    import gzip
    pristine = snapshot(release)
    listed = sorted(pristine)
    rows = ",".join(f"({i},77,'{n}',{len(pristine[n])})" for i, n in enumerate(listed, 1))
    dump = tmp_path / "files.sql.gz"
    dump.write_bytes(gzip.compress(b"CREATE TABLE `files` (`id` int);\nINSERT INTO `files` VALUES "
                                   + rows.encode() + b",(99,78,'other.mp3',5);\n"))
    store = PreStore(db)
    store.upsert([(NAME, "MP3", "GRP", 1686225600, 1, 6, 0, None, None, "dump:77")], "dump")
    assert dumps.dump_kind(dump) == "files"
    assert store.import_files_dump(dump) == len(listed)  # id 78 is no music release here
    assert sorted(n for n, _ in store.file_list(NAME)) == listed

    checker = HealthChecker(db, None, tmp_path / "srr", file_list=store.file_list)
    clean = checker.check(release)
    assert clean.status == "ok" and clean.reference == "files", clean.findings
    assert clean.srr_origin == "own"  # verified, so tags can be restored later

    jpg = next(release.glob("*.jpg"))
    jpg.write_bytes(pristine[jpg.name][:200])  # cut off
    track = next(release.glob("02-*.mp3"))
    track.unlink()
    (release / "keep.url").write_bytes(b"[InternetShortcut]")
    by_name = {f.filename: f for f in checker.check(release).findings}
    assert by_name[jpg.name].kind == "size_mismatch" and by_name[jpg.name].action == "review"
    assert by_name[track.name].action == "redownload"
    assert by_name["keep.url"].kind == "unknown_file"


def test_file_list_names_without_their_disc_folder(db, release, tmp_path):
    disc = release / "CD1"
    disc.mkdir()
    for track in list(release.glob("*.mp3")):
        track.rename(disc / track.name)
    sizes = [(p.name, p.stat().st_size) for p in release.rglob("*") if p.is_file()]
    result = HealthChecker(db, None, tmp_path / "srr", file_list=lambda name: sizes).check(release)
    assert not [f for f in result.findings if f.kind == "missing"], result.findings


def test_file_list_still_checks_the_picture(db, release, tmp_path):
    jpg = next(release.glob("*.jpg"))
    data = jpg.read_bytes()
    jpg.write_bytes(data[:len(data) // 2] + b"\x00" * (len(data) - len(data) // 2))  # same size, half zeros
    sizes = [(p.name, p.stat().st_size) for p in release.iterdir()]
    result = HealthChecker(db, None, tmp_path / "srr", file_list=lambda name: sizes).check(release)
    assert result.status == "attention"
    assert [f.kind for f in result.findings if f.filename == jpg.name][0].startswith("jpeg_")


def test_files_srrdb_lacks_become_upload_candidates(db, release, tmp_path):
    files = snapshot(release)
    m3u = next(n for n in files if n.endswith(".m3u"))
    on_srrdb = {n: d for n, d in files.items() if n != m3u}
    (release / "keep.url").write_bytes(b"[InternetShortcut]")
    (release / "my-notes.txt").write_bytes(b"bought on bandcamp")
    findings = {f.filename: f for f in HealthChecker(db, FakeSrrdb(on_srrdb, small_names(on_srrdb)),
                                                     tmp_path / "srr").check(release).findings}
    assert findings[m3u].kind == "not_on_srrdb" and findings[m3u].upload_candidate
    assert not findings["keep.url"].upload_candidate and not findings["my-notes.txt"].upload_candidate

    # With the PreDB file list, only files that were really released (same name and size) qualify.
    listed = [(n, len(d)) for n, d in on_srrdb.items()]
    findings = {f.filename: f for f in HealthChecker(db, FakeSrrdb(on_srrdb, small_names(on_srrdb)),
                                                     tmp_path / "srr2", file_list=lambda name: listed)
                .check(release).findings}
    assert not findings[m3u].upload_candidate


def test_srrdb_recheck_checks_releases_with_news(tmp_path, release):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    from sceneshelf.jobs import Job
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(release.parent)]})
    core.scan()
    files = snapshot(release)
    old = {n: d for n, d in files.items() if not n.endswith(".jpg")}
    core.db.execute("INSERT INTO srrdb_cache(name, found, payload, fetched_at) VALUES(?,1,?,0)", (NAME, json.dumps(
        {"name": NAME, "files": [{"name": n, "size": len(d), "crc": sfv.crc32_bytes(d)} for n, d in old.items()]})))
    fake = FakeSrrdb(files, small_names(files))
    fake.details = lambda name, refresh=False: SrrdbRelease(
        name, [SrrdbFile(n, len(d), sfv.crc32_bytes(d)) for n, d in files.items()], [])
    core.srrdb = lambda: fake
    checked = []
    core.check_release = lambda rid, **kw: checked.append(rid)
    job = Job(1, "srrdb-recheck", "t", lambda j: None, core.db)
    assert "1 with news" in core.srrdb_recheck(job)
    assert checked == [1]
    news = core.db.one("SELECT message FROM events WHERE message LIKE 'srrdb has new files%'")["message"]
    assert ".jpg" in news


def test_srrdb_downloads_until_srrdb_reports_its_limit(db):
    import httpx
    import pytest
    from sceneshelf.sources.srrdb import Srrdb, SrrdbLimitReached
    answers = [b"\x69\x69\x69 an srr", b"", b"\x69\x69\x69 another"]
    client = Srrdb(db)  # no own budget
    client._http = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=answers.pop(0))))
    assert client.download_srr("A-B-WEB-2023-GRP").startswith(b"\x69\x69\x69")
    with pytest.raises(SrrdbLimitReached):
        client.download_srr("C-D-WEB-2023-GRP")  # an empty answer means the limit
    assert client.limit_reached()
    with pytest.raises(SrrdbLimitReached):
        client.download_srr("E-F-WEB-2023-GRP")  # no further requests today
    assert len(answers) == 1 and client.downloads_today() == 1


def test_main_genre_comes_from_the_id3_list():
    from sceneshelf.scene import genres
    assert genres.main("super duper evil Black Metal") == "Black Metal"
    assert genres.main("black metal") == "Black Metal"  # original spelling, not "Black metal"
    assert genres.main("Black/Death Metal") == "Black Metal"
    assert genres.main("Melodic Death Metal, Folk") == "Death Metal"
    assert genres.main("Post-Rock") == "Post-Rock" and genres.main("Experimental Rock") == "Rock"
    assert genres.main("Synthwave") == "Electronic" and genres.main("Schranz") == "Other"
    assert all(genres.main(g) in genres.ID3_GENRES for g in ("Doom Metal", "Hip Hop", "Dnb", "Psy Trance", "Blackgaze"))
    assert len(genres.ID3_GENRES) == 192 and genres.main("") is None


def test_moves_keep_crcs_and_housekeeping_trims_old_data(tmp_path, release):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(release.parent)]})
    core.scan()
    track = next(release.glob("*.mp3"))
    core.db.execute("INSERT INTO crc_cache VALUES(?,?,?,?)", (str(track), 1, 2, "ABCD1234"))
    core.db.execute("INSERT INTO crc_cache VALUES(?,?,?,?)", ("/gone/Old-Release-2001-X/01.mp3", 1, 2, "00000000"))
    moved = release.parent / "Black Metal" / release.name
    core._carry_crc_cache(release, moved, copy=False)
    assert core.db.scalar("SELECT crc FROM crc_cache WHERE path=?", (str(moved / track.name),)) == "ABCD1234"
    assert core.db.scalar("SELECT COUNT(*) FROM crc_cache WHERE path=?", (str(track),)) == 0
    core.db.execute("UPDATE releases SET path=?", (str(moved),))
    core.db.execute("INSERT INTO events(ts, level, area, message) VALUES(1, 'info', 'x', 'ancient')")
    core.db.execute("INSERT INTO jobs(kind, title, state, created_at, finished_at) VALUES('x', 'old', 'done', 1, 1)")
    summary = core.housekeeping()
    assert "1 old log entries, 1 old jobs and 1 stale CRCs" in summary
    assert core.db.scalar("SELECT COUNT(*) FROM crc_cache") == 1  # the moved release keeps its CRC


def _backup_folder(release):
    """What the old healthcheck script left behind: Healthcheck_Backup/<time>/ with an old copy of a track."""
    backup = release / "Healthcheck_Backup" / "2021-03-04-101500"
    backup.mkdir(parents=True)
    (backup / "01-nordlicht-eiskalt-grp.mp3").write_bytes(b"ID3 old copy" * 500)
    (backup / "old.sfv").write_bytes(b"01-nordlicht-eiskalt-grp.mp3 00000000\n")
    return backup


def test_a_release_with_a_backup_folder_inside_is_still_a_release(db, release):
    _backup_folder(release)
    counts = scanner.sync(db, [str(release.parent)])
    rows = db.query("SELECT name, files, size FROM releases")
    assert counts["seen"] == 1 and [r["name"] for r in rows] == [release.name]  # not the backup's time folder
    assert rows[0]["files"] == 6  # the backup is not counted
    assert scanner.foreign_dirs(release) == ["Healthcheck_Backup"]


def test_folders_with_releases_below_stay_plain_folders(db, tmp_path):
    artist = tmp_path / "library" / "Nordlicht"  # loose tracks next to an album folder: not a release
    album = artist / "Nordlicht-Frostgrab-WEB-2023-GRP"
    album.mkdir(parents=True)
    (artist / "single.mp3").write_bytes(b"ID3")
    (album / "01-track.mp3").write_bytes(b"ID3")
    named = tmp_path / "library" / "Other-Album-WEB-2024-GRP"  # a release name, but another release hides below
    hidden = named / "stuff" / "Other-Album-WEB-2024-GRP2"
    hidden.mkdir(parents=True)
    (named / "01-track.mp3").write_bytes(b"ID3")
    (hidden / "01-track.mp3").write_bytes(b"ID3")
    scanner.sync(db, [str(tmp_path / "library")])
    assert sorted(r["name"] for r in db.query("SELECT name FROM releases")) == \
        ["Nordlicht-Frostgrab-WEB-2023-GRP", "Other-Album-WEB-2024-GRP2"]


def test_the_check_reports_a_backup_folder_once_and_ignores_what_is_in_it(db, release, tmp_path):
    clean = HealthChecker(db, None, tmp_path / "srr").check(release)
    _backup_folder(release)
    result = HealthChecker(db, None, tmp_path / "srr2").check(release)
    foreign = [f for f in result.findings if f.kind == "foreign_folder"]
    assert [(f.filename, f.action) for f in foreign] == [("Healthcheck_Backup/", "info")]
    assert "2 files" in foreign[0].detail
    assert not any("healthcheck_backup" in f.filename.lower() for f in result.findings if f.kind != "foreign_folder")
    assert result.status == clean.status
    assert all(not f["name"].startswith("Healthcheck_Backup") for f in release_info.file_list(release))
    assert len(release_info.tracklist(release)) == 2


def test_nuke_history_sets_the_current_state(db, tmp_path):
    import gzip
    from sceneshelf.sources.dumps import dump_kind
    store = PreStore(db)
    store.upsert([
        ("Grimm-Fixed-WEB-2023-GRP", "MP3", "GRP", 1, None, None, 1, "bad.tags", None, "dump:20"),
        ("Grimm-Bad-WEB-2023-GRP", "MP3", "GRP", 2, None, None, 0, None, None, "21:abc"),  # from the API
        ("Grimm-P2P-WEB-2023-GRP", "MP3", "GRP", 3, None, None, 0, None, None, "dump:22"),
    ], "test")
    dump = (b"CREATE TABLE `nukehistory` (`id` int);\nINSERT INTO `nukehistory` VALUES\n"
            b"(1,20,'bad.tags','LocalNet',100,1),(2,20,'get.dirfix','LocalNet',200,0),\n"
            b"(3,21,'bad.audio_get.rerip',NULL,100,1),(4,21,'bad.audio_get.rerip_it\\'s.ok',NULL,150,3),\n"
            b"(5,22,'p2p.grp','ZoneNET',100,2),(6,999,'other.section',NULL,100,1);\n")
    (tmp_path / "nukehistory.sql.gz").write_bytes(gzip.compress(dump))
    assert dump_kind(tmp_path / "nukehistory.sql.gz") == "nukes"
    count, changed = store.import_nuke_dump(tmp_path / "nukehistory.sql.gz")
    assert count == 5  # the pre of id 999 is not in this PreDB
    state = {r["name"]: (r["nuked"], r["reason"]) for r in db.query("SELECT name, nuked, reason FROM pre")}
    assert state == {"Grimm-Fixed-WEB-2023-GRP": (0, None),  # unnuked later
                     "Grimm-Bad-WEB-2023-GRP": (1, "bad.audio_get.rerip_it's.ok"),  # the changed reason
                     "Grimm-P2P-WEB-2023-GRP": (1, "deleted")}
    assert changed == 3
    history = store.nuke_history("dump:20")
    assert [(h["status"], h["reason"], h["network"]) for h in history] == \
        [(1, "bad.tags", "LocalNet"), (0, "get.dirfix", "LocalNet")]
    assert store.import_nuke_dump(tmp_path / "nukehistory.sql.gz") == (5, 0)  # a second run changes nothing


def test_pre_browser_takes_several_genres_and_counts_the_unknown_ones(db):
    from sceneshelf.predb import browse
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    day = 1420070400  # 2015-01-01
    store.upsert([("A-House_One-WEB-2015-GRP", "MP3", "GRP", day + 3600, 1, 1, 0, None, "Deep House", None),
                  ("B-Black_One-WEB-2015-GRP", "MP3", "GRP", day + 7200, 1, 1, 0, None, "Black Metal", None),
                  ("C-Techno_One-WEB-2015-GRP", "MP3", "GRP", day + 9000, 1, 1, 0, None, "Techno", None),
                  ("D-Unknown-WEB-2015-GRP", "MP3", "GRP", day + 9500, 1, 1, 0, None, None, None),
                  ("E-Unknown-WEB-2016-GRP", "MP3", "GRP", day + 400 * 86400, 1, 1, 0, None, None, None)], "test")
    f = browse.Filters(genre="House, Black Metal", date_from="2015-01-01", date_to="2015-12-31")
    names = [r["name"] for d in browse.search(db, f, 1, "UTC")[0] for r in d.rows]
    assert names == ["B-Black_One-WEB-2015-GRP", "A-House_One-WEB-2015-GRP"]
    assert browse.without_genre(db, f, "UTC") == 1  # only the one inside the dates
    f = browse.Filters(no_genre="1", date_from="2015-01-01", date_to="2015-12-31")
    assert [r["name"] for d in browse.search(db, f, 1, "UTC")[0] for r in d.rows] == ["D-Unknown-WEB-2015-GRP"]


def test_nfodbru_finds_a_release_listed_without_its_group():
    from datetime import date
    from sceneshelf.sources.nfodbru import Entry, best_match
    listed = [Entry(1, "Abide-Nostalgic_Ep-Sblr038-WEB-2015", date(2015, 3, 10), "Trance"),
              Entry(2, "Abide-Nostalgic_Ep-Sblr038-WEB-2015-Pity", date(2015, 3, 10), "Trance")]
    assert best_match(listed, "Abide-Nostalgic_EP-SBLR038-WEB-2015-PITY").site_id == 2  # same name, other case
    assert best_match(listed[:1], "Abide-Nostalgic_EP-SBLR038-WEB-2015-PITY").site_id == 1  # group missing
    assert best_match(listed, "Abide-Other-WEB-2015-PITY") is None


M2V_DAY = """<table class="releases"><tbody>
  <tr>
    <td class="rname"><a href="/r/11" title="Known-Album-CD-FLAC-2015-GRP">Known-Album-CD-FLAC-2015-GRP</a></td>
        <td class="rgrp"><a href="/g/GRP">GRP</a></td>
    <td class="rsize">251,49 MB</td>
    <td class="rfiles">15</td>
    <td class="rdate">2015-03-10</td>
  </tr>
  <tr>
    <td class="rname"><a href="/r/12" title="Missing-Album_(Deluxe)-WEB-2015-GRP">Missing-Album_(Deluxe)-WEB-2015-GRP</a></td>
        <td class="rgrp"><a href="/g/GRP">GRP</a></td>
    <td class="rsize">1,02 GB</td>
    <td class="rfiles">20</td>
    <td class="rdate">2015-03-10</td>
  </tr>
</tbody></table>"""


def test_m2v_pages_are_read():
    from datetime import date
    from sceneshelf.sources import m2v
    entries = m2v.parse_day(M2V_DAY)
    assert [(e.site_id, e.name, e.group, e.size_mb, e.files, e.day, e.section) for e in entries] == [
        (11, "Known-Album-CD-FLAC-2015-GRP", "GRP", 251, 15, date(2015, 3, 10), "FLAC"),
        (12, "Missing-Album_(Deluxe)-WEB-2015-GRP", "GRP", 1044, 20, date(2015, 3, 10), "MP3")]
    page = '<h2>NFO</h2>\n  <pre class="nfo">  GENRE    : Black Metal &amp; Doom\n</pre>'
    assert m2v.parse_nfo(page) == "  GENRE    : Black Metal & Doom\n"
    assert m2v.M2v()._http.follow_redirects  # a release page answers /r/ID with a redirect


class FakeM2v:
    def __init__(self, days, nfos):
        self.days, self.nfos, self.nfo_reads = days, nfos, 0

    def day(self, when, on_page=None):
        from sceneshelf.sources import m2v
        yield from m2v.parse_day(self.days.get(when.isoformat(), ""))

    def nfo(self, site_id):
        self.nfo_reads += 1
        return self.nfos.get(site_id)


class FakeNfodb:
    """nfodb.ru: ``listed`` maps a name to (site id, listed genre), ``nfos`` a site id to NFO bytes."""
    def __init__(self, listed=None, nfos=None):
        self.listed, self.nfos, self.finds, self.asked = listed or {}, nfos or {}, 0, set()

    def find(self, name):
        from datetime import date
        from sceneshelf.sources.nfodbru import Entry
        self.finds += 1
        self.asked.add(name)
        if name not in self.listed:
            return None
        site_id, genre = self.listed[name]
        return Entry(site_id, name, date(2015, 3, 10), genre)

    def nfo(self, site_id):
        return self.nfos.get(site_id)


def test_m2v_adds_missing_pres_with_a_day_only_and_reads_their_genres(tmp_path, monkeypatch):
    from datetime import date
    from sceneshelf import core as core_mod
    from sceneshelf.core import SceneShelf
    from sceneshelf.predb.store import PreResolver
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.pre.upsert([("Known-Album-CD-FLAC-2015-GRP", "FLAC", "GRP", 1425990000, 251, 15, 0, None, "Hardcore",
                      "dump:1")], "dump")
    fake = FakeM2v({"2015-03-10": M2V_DAY}, {12: "ARTIST : Missing\nGENRE  : Black Metal\n"})
    monkeypatch.setattr(core_mod, "M2v", lambda: fake)
    monkeypatch.setattr(core_mod, "NfodbRu", lambda: FakeNfodb())  # nfodb.ru lacks it: m2v.ru reads it

    class Job:
        def raise_if_cancelled(self): pass
        def progress(self, *a): pass
    message = core.check_m2v_range("2015-03-10", "2015-03-10", Job())
    assert "1 missing pres added, 1 genres" in message
    row = core.db.one("SELECT * FROM pre WHERE name='Missing-Album_(Deluxe)-WEB-2015-GRP'")
    assert (row["source"], row["genre"], row["genre_source"], row["ext_id"]) == ("m2v", "Black Metal", "nfo", "m2v:12")
    assert row["pretime"] == 1425988800  # noon UTC of the listed day
    known = core.db.one("SELECT pretime, source FROM pre WHERE name='Known-Album-CD-FLAC-2015-GRP'")
    assert tuple(known) == (1425990000, "dump")  # an exact time is never replaced by a day
    assert fake.nfo_reads == 1  # the known release had its genre already
    assert PreResolver(core.pre, ["local"]).resolve(row["name"]) is None  # a day sorts no folder
    core.pre.upsert([(row["name"], None, None, 1425985000, None, None, 0, None, None, None)], "predbnet")
    assert core.pre.get(row["name"]).pretime == 1425985000  # a looked-up exact time replaces the day
    # A second look reads nothing again.
    core.check_m2v_range("2015-03-10", "2015-03-10", Job())
    assert fake.nfo_reads == 1
    assert core.state_get("m2v.check")["next"] == "2015-03-11"


def m2v_rows(day, names):
    return "<table><tbody>" + "".join(
        f'<tr><td class="rname"><a href="/r/{site_id}" title="{name}">{name}</a></td>'
        f'<td class="rgrp"><a href="/g/GRP">GRP</a></td><td class="rsize">1,00 MB</td>'
        f'<td class="rfiles">1</td><td class="rdate">{day}</td></tr>'
        for site_id, name in names.items()) + "</tbody></table>"


def test_m2v_and_nfodbru_look_up_genres_side_by_side(tmp_path, monkeypatch):
    from sceneshelf import core as core_mod
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    names = {1: "Both-Know-WEB-2015-GRP", 2: "Listed-Only-WEB-2015-GRP", 3: "M2v-Only-WEB-2015-GRP",
             4: "Nowhere-WEB-2015-GRP", 5: "Nfo-There-WEB-2015-GRP", 6: "Lossless-Album-CD-FLAC-2015-GRP"}
    m2v = FakeM2v({"2015-03-10": m2v_rows("2015-03-10", names), "2023-03-10": m2v_rows("2023-03-10", {
        9: "Too-New-WEB-2023-GRP"})},
        {1: "GENRE : Black Metal\n", 2: "no genre line\n", 3: "GENRE : Doom Metal\n", 6: "GENRE : Jazz\n", 9: "GENRE : House\n"})
    nfodb = FakeNfodb({"Both-Know-WEB-2015-GRP": (11, "Black Metal"), "Listed-Only-WEB-2015-GRP": (12, "Hardcore"),
                       "Nowhere-WEB-2015-GRP": (14, "Other"), "Lossless-Album-CD-FLAC-2015-GRP": (16, "Rock"), "Nfo-There-WEB-2015-GRP": (15, "Rock")},
                      {11: b"GENRE : Black Metal\n", 12: b"no genre line\n", 15: b"GENRE : Thrash Metal\n"})
    monkeypatch.setattr(core_mod, "M2v", lambda: m2v)
    monkeypatch.setattr(core_mod, "NfodbRu", lambda: nfodb)

    class Job:
        def raise_if_cancelled(self): pass
        def progress(self, *a): pass
    message = core.check_m2v_range("2015-03-10", "2015-03-10", Job())
    assert "6 missing pres added, 5 genres" in message
    got = {r["name"]: (r["genre"], r["genre_source"], r["m2v_tried"]) for r in core.db.query(
        "SELECT name, genre, genre_source, m2v_tried FROM pre")}
    assert got == {
        "Both-Know-WEB-2015-GRP": ("Black Metal", "nfo", 1),
        "Listed-Only-WEB-2015-GRP": ("Hardcore", "nfodbru", 1),  # no NFO genre anywhere: the listed one
        "M2v-Only-WEB-2015-GRP": ("Doom Metal", "nfo", 1),  # not on nfodb.ru: m2v.ru reads it
        "Nowhere-WEB-2015-GRP": (None, None, 1),  # "Other" is no genre
        "Nfo-There-WEB-2015-GRP": ("Thrash Metal", "nfo", 1),  # the NFO wins over the listed genre
        "Lossless-Album-CD-FLAC-2015-GRP": ("Jazz", "nfo", 1)}
    assert "Lossless-Album-CD-FLAC-2015-GRP" not in nfodb.asked  # nfodb.ru has no FLAC
    assert m2v.nfo_reads >= 1 and nfodb.finds >= 1  # both sites took a share
    reads, finds = m2v.nfo_reads, nfodb.finds
    core.check_m2v_range("2015-03-10", "2015-03-10", Job())
    assert (m2v.nfo_reads, nfodb.finds) == (reads, finds)  # nothing is read twice
    core.check_m2v_range("2023-03-10", "2023-03-10", Job())
    assert nfodb.finds == finds and m2v.nfo_reads == reads + 1  # nfodb.ru ends in July 2022
    assert core.pre.get("Too-New-WEB-2023-GRP").genre == "House"


def test_m2v_follow_up_stops_at_its_nfo_budget_and_goes_on_later(tmp_path, monkeypatch):
    from datetime import date, datetime, timedelta, timezone
    from sceneshelf import core as core_mod
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"m2v_nfos_per_run": 1})
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=3)
    core.state_set("m2v.synced_to", start.isoformat())
    page = M2V_DAY.replace("2015-03-10", start.isoformat())
    fake = FakeM2v({start.isoformat(): page}, {11: "GENRE : Hardcore\n", 12: "GENRE : Black Metal\n"})
    monkeypatch.setattr(core_mod, "M2v", lambda: fake)

    class Job:
        def raise_if_cancelled(self): pass
        def progress(self, *a): pass
    assert "2 new pres, 1 genres" in core.sync_m2v(Job())
    assert core.state_get("m2v.synced_to") == start.isoformat()  # the day is not done yet
    core.sync_m2v(Job())
    assert core.db.scalar("SELECT COUNT(*) FROM pre WHERE genre IS NOT NULL") == 2
    assert core.state_get("m2v.synced_to") == (today - timedelta(days=2)).isoformat()  # the last days stay open


def test_shaky_pre_times_sort_only_when_the_folder_is_certain(tmp_path):
    from sceneshelf.predb.store import better_elsewhere, uncertain_hours
    end_of_march = 1459463400  # 2016-03-31 22:30 UTC: within four hours of April
    mid_march = 1458043200  # 2016-03-15 12:00 UTC
    assert uncertain_hours("predbnet", end_of_march) == 5 and better_elsewhere("predbnet", end_of_march)
    assert uncertain_hours("predbnet", 1735689600) == 0  # 2025: exact again
    assert uncertain_hours("dump", end_of_march) == 0
    assert uncertain_hours("ngp", end_of_march) == 0 and uncertain_hours("ngp", 1420000000) == 5  # 2016 / 2014
    # Before mid-2014 the dump is real UTC; predb.net is off from 2013 on and NGP.re too.
    assert uncertain_hours("dump", 1370000000) == 0 and better_elsewhere("predbnet", 1370000000)
    assert uncertain_hours("predbnet", 1340000000) == 0 and uncertain_hours("ngp", 1340000000) == 5  # 2012
    # Next to a change of period no source can be checked: uncertain, but no lookup elsewhere.
    assert uncertain_hours("dump", 1461888000) == 5 and not better_elsewhere("predbnet", 1461888000)
    assert uncertain_hours("dump", 1401580800) == 0  # 2014-06-01: the first limit lies in the dump's gap
    assert uncertain_hours("dump", 1572141600) == 5  # 2019-10-27 02:00 German time happened twice
    assert uncertain_hours("dump", 1572148800) == 0  # 04:00 did not
    assert uncertain_hours("m2v", 1461888000) == 0  # a day only: handled as approximate
    plan = organize.plan_for(tmp_path, tmp_path / NAME, "{year}/{month}/{release}", "_Unsorted/{release}", None,
                             end_of_march, "UTC", "_Unknown", "-", margin_hours=5)
    assert plan.dst == tmp_path / "_Unsorted" / NAME and "too close" in plan.reason
    plan = organize.plan_for(tmp_path, tmp_path / NAME, "{year}/{month}/{release}", "_Unsorted/{release}", None,
                             mid_march, "UTC", "_Unknown", "-", margin_hours=5)
    assert plan.dst == tmp_path / "2016" / "03" / NAME
    # Only the tokens in the template count: a year folder is certain on the last day of March.
    plan = organize.plan_for(tmp_path, tmp_path / NAME, "{year}/{release}", "_Unsorted/{release}", None,
                             end_of_march, "UTC", "_Unknown", "-", margin_hours=5)
    assert plan.dst == tmp_path / "2016" / NAME


def test_an_exact_source_replaces_a_shaky_predbnet_time(db):
    from sceneshelf.predb.store import PreResolver, PreStore
    store = PreStore(db)
    old, new = "Old-Album-WEB-2016-GRP", "New-Album-WEB-2025-GRP"
    store.upsert([(old, None, None, 1459463400, None, None, 0, None, None, None),
                  (new, None, None, 1735700000, None, None, 0, None, None, None)], "predbnet")

    class Key:
        has_key = True
        calls: list[str] = []

        def lookup(self, name):
            self.calls.append(name)
            return None

    class Net:
        def pretime(self, name):
            raise AssertionError("predb.net was asked again")

    key = Key()
    resolver = PreResolver(store, ["local", "predatabase", "predbnet"], key, Net())
    # No better source has it: the shaky time stays, and predb.net is not asked a second time.
    assert resolver.resolve(old).pretime == 1459463400 and key.calls == [old]
    assert resolver.resolve(new).pretime == 1735700000 and key.calls == [old]  # 2025 is exact
    store.upsert([(old, "MP3", "GRP", 1459470600, None, None, 0, None, None, "dump:1"),
                  (new, "MP3", "GRP", 1735703600, None, None, 0, None, None, "dump:2")], "dump")
    assert (store.get(old).pretime, store.get(old).source) == (1459470600, "dump")
    assert (store.get(new).pretime, store.get(new).source) == (1735700000, "predbnet")
    assert resolver.resolve(old).source == "dump"


def test_predatabase_local_times_become_utc():
    from datetime import datetime, timezone
    from sceneshelf.predb import timefix
    def ts(text): return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())
    # Stored wall clock -> real UTC: New York until April 2016, Berlin after that, UTC in between and from 2024.
    assert timefix.fix(ts("2015-01-14 12:00")) == ts("2015-01-14 17:00")
    assert timefix.fix(ts("2015-07-14 12:00")) == ts("2015-07-14 16:00")
    assert timefix.fix(ts("2016-07-14 12:00")) == ts("2016-07-14 10:00")
    assert timefix.fix(ts("2017-01-14 12:00")) == ts("2017-01-14 11:00")
    assert timefix.fix(ts("2021-07-14 12:00")) == ts("2021-07-14 12:00")
    assert timefix.fix(ts("2022-06-01 12:00")) == ts("2022-06-01 10:00")
    assert timefix.fix(ts("2022-12-01 12:00")) == ts("2022-12-01 12:00")
    assert timefix.fix(ts("2023-06-01 12:00")) == ts("2023-06-01 10:00")
    assert timefix.fix(ts("2014-06-28 15:00")) == ts("2014-06-28 19:00")  # the dump's first day after its gap
    for same in (ts("2013-05-01 12:00"), ts("2014-01-10 12:00"), ts("2024-06-01 12:00"), ts("2022-03-10 12:00"),
                 0, None):
        assert timefix.fix(same) == same
    from sceneshelf.sources.predatabase import PreDatabase
    entry = PreDatabase._entry({"rlsname": "A-B-WEB-2017-GRP", "ctime": ts("2017-01-14 12:00"), "id": 1, "hash": "h"})
    assert entry.pretime == ts("2017-01-14 11:00")


def test_old_predatabase_times_are_corrected_once(tmp_path):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    winter = 1484395200  # 2017-01-14 12:00 as stored, 11:00 UTC
    rows = [("Dump-Album-WEB-2017-GRP", "MP3", "GRP", winter, None, None, 0, None, None, "dump:1"),
            ("Net-Album-WEB-2017-GRP", "MP3", "GRP", winter, None, None, 0, None, None, None)]
    core.pre.upsert(rows[:1], "dump")
    core.pre.upsert(rows[1:], "predbnet")
    core.db.execute("UPDATE pre SET time_fixed=0")  # stored before the fix existed
    library = tmp_path / "library" / "2017" / "01"
    library.mkdir(parents=True)
    core.db.execute("INSERT INTO releases(name, path, pretime, pretime_source, seen_at) VALUES(?,?,?,?,0)",
                    ("Dump-Album-WEB-2017-GRP", str(library / "Dump-Album-WEB-2017-GRP"), winter, "dump"))
    core.fix_dump_times()
    assert core.pre.get("Dump-Album-WEB-2017-GRP").pretime == winter - 3600
    assert core.pre.get("Net-Album-WEB-2017-GRP").pretime == winter  # predb.net was right
    assert core.db.scalar("SELECT pretime FROM releases") == winter - 3600
    core.fix_dump_times()  # never twice
    assert core.pre.get("Dump-Album-WEB-2017-GRP").pretime == winter - 3600
    assert core.db.scalar("SELECT pretime FROM releases") == winter - 3600
    # The first version started on 2014-06-30: a library it fixed gets only the days added before that.
    june = 1403967600  # 2014-06-28 15:00 as stored, 19:00 UTC
    core.db.execute("INSERT INTO releases(name, path, pretime, pretime_source, seen_at) VALUES(?,?,?,?,0)",
                    ("June-Album-WEB-2014-GRP", str(library / "June-Album-WEB-2014-GRP"), june, "dump"))
    core.state_set("cleanup.fix_dump_times", True)
    core.fix_dump_times()
    assert core.db.scalar("SELECT pretime FROM releases WHERE name LIKE 'June%'") == june + 4 * 3600
    assert core.db.scalar("SELECT pretime FROM releases WHERE name LIKE 'Dump%'") == winter - 3600
    core.fix_dump_times()
    assert core.db.scalar("SELECT pretime FROM releases WHERE name LIKE 'June%'") == june + 4 * 3600
    # New predataba.se rows come in corrected and marked.
    core.pre.upsert([("New-Album-WEB-2017-GRP", "MP3", "GRP", winter - 3600, None, None, 0, None, None, "1:h")],
                    "predatabase")
    core.pre.fix_times()
    assert core.pre.get("New-Album-WEB-2017-GRP").pretime == winter - 3600


def test_an_older_predb_backup_brings_corrected_times(tmp_path):
    import json
    import zipfile
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    winter = 1484395200  # 2017-01-14 12:00 as stored, 11:00 UTC
    core.pre.upsert([("Old-Album-WEB-2017-GRP", "MP3", "GRP", None, None, None, 0, None, None, "dump:1"),
                     ("Gone-Album-WEB-2017-GRP", "MP3", "GRP", winter, None, None, 0, None, None, "dump:2")], "dump")
    core.create_predb_backup()
    made = core.env.db_backup_dir / "predb-backup-1.zip"
    old = tmp_path / "predb-backup-old.zip"
    with zipfile.ZipFile(made) as src, zipfile.ZipFile(old, "w") as dst:  # as a SceneShelf before the fix wrote it
        info = json.loads(src.read("manifest.json"))
        cut = info["columns"]["pre"].index("time_fixed")
        info["columns"]["pre"].pop(cut)
        for name in src.namelist():
            data = src.read(name)
            if name.startswith("pre/"):
                rows = [json.loads(line) for line in data.decode().splitlines()]
                for row in rows:
                    row.pop(cut)
                    row[info["columns"]["pre"].index("pretime")] = winter  # uncorrected
                data = "".join(json.dumps(row) + "\n" for row in rows).encode()
            dst.writestr(name, json.dumps(info) if name == "manifest.json" else data)
    core.db.execute("DELETE FROM pre WHERE name='Gone-Album-WEB-2017-GRP'")
    core.restore_predb_backup(old)
    assert core.pre.get("Gone-Album-WEB-2017-GRP").pretime == winter - 3600  # restored, then corrected
    assert core.pre.get("Old-Album-WEB-2017-GRP").pretime == winter - 3600  # filled in, then corrected
    core.restore_predb_backup(old)
    assert core.pre.get("Gone-Album-WEB-2017-GRP").pretime == winter - 3600


def ngp_item(id_, name, time_, section="MP3-WEB", genre=None, nuke=None):
    return {"id": id_, "name": name, "section": section, "group": name.rsplit("-", 1)[-1], "time": time_,
            "size_mb": 81.5, "files": 12, "genre": genre, "nfo": True, "nuke": nuke, "url": ""}


def test_ngp_pages_follow_the_cursor_down_to_the_last_run():
    import httpx
    from sceneshelf.sources import ngp
    pages = {None: ([ngp_item(3, "C-Album-WEB-2026-GRP", 3000), ngp_item(2, "B-Album-WEB-2026-GRP", 2000)], "next"),
             "next": ([ngp_item(1, "A-Album-WEB-2026-GRP", 1000), ngp_item(0, "Old-Album-WEB-2026-GRP", 500)],
                      "more")}
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/releases/Missing-Album-WEB-2026-GRP"):
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "gone"}})
        if request.url.path.endswith("/api/v1"):
            return httpx.Response(401, json={"error": {"code": "invalid_key", "message": "Invalid key"}})
        data, cursor = pages[request.url.params.get("cursor")]
        return httpx.Response(200, json={"data": data, "meta": {"next_cursor": cursor}})

    client = ngp.Ngp("k", httpx.Client(transport=httpx.MockTransport(handler)))
    names = [e.name for e in client.latest("AUDIO", 1000)]
    assert names == ["C-Album-WEB-2026-GRP", "B-Album-WEB-2026-GRP", "A-Album-WEB-2026-GRP"]
    assert len(seen) == 2  # the page that reached the last run was the last one asked for
    assert seen[0].url.params["sort"] == "time" and seen[0].url.params["section"] == "AUDIO"
    assert client.release("Missing-Album-WEB-2026-GRP") is None
    try:
        client.check()
        raise AssertionError("a wrong key must fail")
    except ngp.NgpError as exc:
        assert "invalid_key" in str(exc)
    assert ngp.queries(["MP3", "FLAC"]) == ["AUDIO"]
    assert ngp.queries(["MP3", "MVID", "MBLURAY"]) == ["AUDIO", "MBLURAY,MViD"]
    assert ngp.queries(["MVID"]) == ["MViD"]
    assert [ngp.clean_genre(g) for g in ("Black/Metal", "Rock/Roll", "Drum&Bass", "Hip-Hop/Rap", "", None)] == \
        ["Black Metal", "Rock & Roll", "Drum&Bass", "Hip-Hop/Rap", None, None]


class FakeNgp:
    has_key = True

    def __init__(self, entries, single=None):
        self.entries, self.single, self.sinces, self.lookups = entries, single or {}, [], []

    def latest(self, section, since, on_page=None):
        from sceneshelf.sources import ngp
        self.sinces.append(since)
        return [ngp.parse(e) for e in self.entries if e["time"] >= since]

    def release(self, name):
        from sceneshelf.sources import ngp
        self.lookups.append(name)
        item = self.single.get(name)
        return ngp.parse(item) if item else None


def test_ngp_follows_new_pres_with_exact_times(tmp_path, monkeypatch):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"ngp_key": "test"})
    now = int(time.time())
    core.pre.upsert([("Dump-End-WEB-2026-GRP", "MP3", "GRP", now - 5 * 86400, 1, 1, 0, None, None, "dump:1"),
                     ("Day-Only-WEB-2026-GRP", None, None, now - 86400 - 43200, None, None, 0, None, None,
                      "m2v:5")], "dump")
    core.db.execute("UPDATE pre SET source='m2v' WHERE name='Day-Only-WEB-2026-GRP'")
    fake = FakeNgp([ngp_item(9, "New-Album-WEB-2026-GRP", now - 3600, genre="Techno"),
                    ngp_item(8, "Day-Only-WEB-2026-GRP", now - 86400 - 40000),
                    ngp_item(7, "Nuked-Album-WEB-2026-GRP", now - 7200, nuke={"reason": "dupe"}),
                    ngp_item(6, "Some.Movie.2026.1080p.WEB.h264-GRP", now - 100, section="X264-HD"),
                    ngp_item(5, "Too-Old-WEB-2025-GRP", now - 60 * 86400)])
    monkeypatch.setattr(core, "ngp", lambda: fake)

    class Job:
        def raise_if_cancelled(self): pass
        def progress(self, *a): pass
    message = core.sync_ngp(Job())
    assert fake.sinces == [now - 6 * 86400]  # a day before the dump's end, never further than 30 days
    assert "3 pres read, 2 of them new" in message
    new = core.db.one("SELECT * FROM pre WHERE name='New-Album-WEB-2026-GRP'")
    assert (new["source"], new["pretime"], new["genre"], new["ext_id"]) == ("ngp", now - 3600, "Techno", "ngp:9")
    day = core.db.one("SELECT pretime, source FROM pre WHERE name='Day-Only-WEB-2026-GRP'")
    assert tuple(day) == (now - 86400 - 40000, "ngp")  # the exact time replaces m2v.ru's day
    nuked = core.db.one("SELECT nuked, reason FROM pre WHERE name='Nuked-Album-WEB-2026-GRP'")
    assert tuple(nuked) == (1, "dupe")
    assert core.db.one("SELECT 1 FROM pre WHERE name LIKE 'Some.Movie%'") is None  # not a kept section
    assert core.state_get("ngp.synced_to") == now - 100  # the newest pre seen, kept or not
    core.sync_ngp(Job())
    assert fake.sinces[-1] == now - 100 - 3600  # the next run starts an hour before the newest pre seen


def test_ngp_gives_a_pre_time_and_the_order_gets_it_once(tmp_path, monkeypatch):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"predb_sources": ["local", "predatabase", "predbnet"]})
    core.add_ngp_source()
    assert core.settings.predb_sources == ["local", "predatabase", "ngp", "predbnet"]
    core.settings_store.save({"predb_sources": ["local", "predbnet"]})
    core.add_ngp_source()  # once only: a source you switched off stays off
    assert core.settings.predb_sources == ["local", "predbnet"]
    core.settings_store.save({"predb_sources": ["local", "ngp", "predbnet"], "ngp_key": "test"})
    fake = FakeNgp([], {"Lib-Album-WEB-2025-GRP": ngp_item(4, "Lib-Album-WEB-2025-GRP", 1735700000),
                        "Old-Album-WEB-2016-GRP": ngp_item(3, "Old-Album-WEB-2016-GRP", 1459463400)})
    monkeypatch.setattr(core, "ngp", lambda: fake)
    info = core.resolver().resolve("Lib-Album-WEB-2025-GRP")
    assert (info.pretime, info.source) == (1735700000, "ngp")
    assert core.pre.get("Lib-Album-WEB-2025-GRP").source == "ngp"
    old = core.resolver().resolve("Old-Album-WEB-2016-GRP")
    assert old.source == "ngp" and core.db.one("SELECT 1 FROM pre WHERE name='Old-Album-WEB-2016-GRP'")
    core.resolver().resolve("Old-Album-WEB-2016-GRP")
    assert fake.lookups.count("Old-Album-WEB-2016-GRP") == 1  # a shaky time is not asked for twice


def test_predataba_se_nfo_reads_skip_other_sites_ids(db):
    from sceneshelf.predb.store import PreStore, api_ext_id
    assert api_ext_id("123:abc") == "123:abc"
    assert [api_ext_id(x) for x in ("dump:1", "m2v:2", "ngp:3", "nfodbru:4", None)] == [None] * 5
    store = PreStore(db)
    store.upsert([("Api-Album-WEB-2026-GRP", "MP3", "GRP", 1797000000, 1, 1, 0, None, None, "12:abc"),
                  ("Ngp-Album-WEB-2026-GRP", "MP3", "GRP", 1797000000, 1, 1, 0, None, None, "ngp:3")], "x")
    asked = []

    class Client:
        def nfo(self, ext_id):
            asked.append(ext_id)
            return None
    store.enrich_from_nfos(Client(), ["MP3"], 10)
    assert asked == ["12:abc"]


def test_predatabase_finds_a_name_that_lost_its_brackets(monkeypatch):
    import dataclasses
    from sceneshelf.sources.predatabase import PreDatabase, PreEntry
    scene = "Fantasy-Freudenspruenge_(Live_aus_Berlin)-DE-16BIT-WEB-FLAC-2016-JAMBALLA"
    entry = PreEntry(name=scene, section="FLAC", group="JAMBALLA", pretime=1, size=None, files=None, nuked=False,
                     reason=None, has_nfo=True, ext_id="1:ab")
    client = PreDatabase("")
    monkeypatch.setattr(client, "search", lambda filters, page_id=None: ([entry], None, 1))
    assert client.lookup("Fantasy-Freudenspruenge_Live_aus_Berlin-DE-16BIT-WEB-FLAC-2016-JAMBALLA") is entry  # as NGP.re lists it
    assert client.lookup(scene.lower()) is entry
    twin = dataclasses.replace(entry, name=scene.replace("(", "[").replace(")", "]"), ext_id="2:cd")
    monkeypatch.setattr(client, "search", lambda filters, page_id=None: ([entry, twin], None, 2))
    assert client.lookup("Fantasy-Freudenspruenge_Live_aus_Berlin-DE-16BIT-WEB-FLAC-2016-JAMBALLA") is None  # unsure
    assert client.lookup("Fantasy-Other_Album-DE-16BIT-WEB-FLAC-2016-JAMBALLA") is None


def test_pres_without_their_brackets_join_the_scene_name(db):
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    scene, bare = "Artist-Title_(Live_in_Berlin)-WEB-2026-GRP", "Artist-Title_Live_in_Berlin-WEB-2026-GRP"
    row = lambda name, t, size=None, genre=None: (name, "MP3", "GRP", t, size, None, 0, None, genre, None)
    store.upsert([row(scene, 1797000000)], "predatabase")
    store.upsert([row(bare, 1797000001, size=80, genre="Pop")], "ngp", "search")  # NGP.re drops the brackets
    rows = db.query("SELECT name, size, genre FROM pre")
    assert [tuple(r) for r in rows] == [(scene, 80, "Pop")]
    # The other way round: the pre without brackets came first and takes the scene name.
    other_scene, other_bare = "Band-Album_(Deluxe)-WEB-2026-GRP", "Band-Album_Deluxe-WEB-2026-GRP"
    store.upsert([row(other_bare, 1797100000, size=50)], "ngp", "search")
    db.execute("INSERT INTO wanted(name, updated_at) VALUES(?, 1)", (other_bare,))
    store.upsert([row(other_scene, 1797100000)], "predatabase")
    assert db.scalar("SELECT COUNT(*) FROM pre WHERE name LIKE 'Band-%'") == 1
    assert db.scalar("SELECT name FROM pre WHERE name LIKE 'Band-%'") == other_scene
    assert db.scalar("SELECT name FROM wanted") == other_scene
    # Another release with the same words, pred an hour apart, stays apart.
    store.upsert([row("Artist-Title_Live_in_Berlin-WEB-2026-GRP", 1797003600)], "ngp", "search")
    assert db.scalar("SELECT COUNT(*) FROM pre WHERE name LIKE 'Artist-%'") == 2


def test_twins_from_before_are_merged_once(db):
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    scene, bare = "Artist-Title_(Live)-WEB-2026-GRP", "Artist-Title_Live-WEB-2026-GRP"
    store.upsert([(scene, "MP3", "GRP", 1797000000, None, None, 0, None, None, "1:ab")], "predatabase", twins=False)
    store.upsert([(bare, "MP3", "GRP", 1797000001, 70, 9, 0, None, "Pop", None)], "ngp", "search", twins=False)
    assert db.scalar("SELECT COUNT(*) FROM pre") == 2
    merged, top = store.merge_twins()
    assert merged == 1 and top >= 2
    row = db.one("SELECT * FROM pre")
    assert (row["name"], row["size"], row["files"], row["genre"], row["ext_id"]) == (scene, 70, 9, "Pop", "1:ab")
    assert store.merge_twins(top) == (0, top)


def test_live_updates_read_only_what_is_new_and_catch_up_after_a_break(tmp_path, monkeypatch):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"ngp_key": "test", "predatabase_key": "test", "predb_sections": ["MP3"]})
    now = int(time.time())
    fake = FakeNgp([ngp_item(1, "Old-Album-WEB-2026-GRP", now - 7200)])
    monkeypatch.setattr(core, "ngp", lambda: fake)
    asked = []
    monkeypatch.setattr(core.pre, "sync_latest", lambda client, section, since, progress=None, keep=None: asked.append(since) or 0)
    assert core.live_predb() == 0 and fake.sinces == [] and asked == []  # no full run yet: nothing to follow from
    core.state_set("ngp.synced_to", now - 7200)
    core.state_set("predatabase_latest.MP3", now - 60)
    fake.entries.append(ngp_item(2, "Fresh-Album-WEB-2026-GRP", now - 30))
    assert core.live_predb() == 2  # the fresh pre, and the older one inside the overlap the PreDB lacked
    assert fake.sinces == [now - 7200 - core.LIVE_OVERLAP] and asked == [now - 60 - core.LIVE_OVERLAP]
    assert core.state_get("live.ngp_to") == now - 30 and core.live_new_today() == 2
    # The full syncs keep their own cursors, so their next run still reads an hour back for late pres.
    assert core.state_get("ngp.synced_to") == now - 7200 and core.state_get("predatabase_latest.MP3") == now - 60
    assert core.live_predb() == 0  # read again, nothing new

    # NGP.re cannot be reached: noted once, and the next working round starts where the last one ended.
    def down(section, since, on_page=None):
        raise ConnectionError("network is unreachable")
    monkeypatch.setattr(fake, "latest", down)
    core.live_predb()
    core.live_predb()
    warnings = core.db.query("SELECT message FROM events WHERE message LIKE 'Live updates from NGP.re fail%'")
    assert len(warnings) == 1
    monkeypatch.setattr(fake, "latest", FakeNgp.latest.__get__(fake))
    fake.entries.append(ngp_item(3, "Missed-During-Break-WEB-2026-GRP", now - 10))
    assert core.live_predb() == 1
    assert fake.sinces[-1] == now - 30 - core.LIVE_OVERLAP
    assert core.db.one("SELECT 1 FROM events WHERE message LIKE 'Live updates from NGP.re work again%'")

    # A full sync or a bulk import running: the round waits.
    monkeypatch.setattr(core.jobs, "running", lambda: ["predb-import"])
    calls = len(fake.sinces)
    assert core.live_predb() == 0 and len(fake.sinces) == calls


def test_a_scene_name_already_known_with_another_time_takes_in_its_bare_twin(db):
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    scene, bare = "Artist-Title_(Live)-WEB-2026-GRP", "Artist-Title_Live-WEB-2026-GRP"
    row = lambda name, t, size=None: (name, "MP3", "GRP", t, size, None, 0, None, None, None)
    store.upsert([row(scene, 1797000000 - 3600)], "dump", twins=False)  # a dump's time, an hour off
    store.upsert([row(bare, 1797000000, size=80)], "ngp", "search", twins=False)
    store.upsert([row(scene, 1797000001)], "predatabase")  # matches the bare one, whose new name exists
    rows = db.query("SELECT name, size FROM pre")
    assert [tuple(r) for r in rows] == [(scene, 80)]


def test_live_rounds_read_the_genres_of_fresh_pres(tmp_path, monkeypatch):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"predatabase_key": "test", "predb_sections": ["MP3"]})
    now = int(time.time())
    row = lambda name, t, ext: (name, "MP3", "GRP", t, None, None, 0, None, None, ext)
    core.pre.upsert([row("Fresh-Album-WEB-2026-GRP", now - 300, "11:aa"), row("Late-Nfo-WEB-2026-GRP", now - 200, "12:bb"),
                     row("Just-Pred-WEB-2026-GRP", now - 10, "13:cc"), row("Old-Album-WEB-2026-GRP", now - 8 * 3600, "14:dd")],
                    "predatabase")
    nfos = {"11:aa": "Genre ....: Black Metal\n"}
    asked = []

    class Client:
        has_key = True
        def nfo(self, ext_id):
            asked.append(ext_id)
            return nfos.get(ext_id)
    monkeypatch.setattr(core, "predatabase", lambda: Client())
    monkeypatch.setattr(core.pre, "sync_latest", lambda *a, **k: 0)
    core.live_predb()
    assert sorted(asked) == ["11:aa", "12:bb"]  # not the pre of ten seconds ago, not the one of eight hours
    assert core.pre.get("Fresh-Album-WEB-2026-GRP").genre == "Black Metal"
    asked.clear()
    core.live_predb()
    assert asked == []  # the missing NFO is asked for again in two minutes, not every round
    nfos["12:bb"] = "Genre ....: Pop\n"
    core._nfo_waits["Late-Nfo-WEB-2026-GRP"] = (1, 0)  # two minutes later
    core.live_predb()
    assert asked == ["12:bb"] and core.pre.get("Late-Nfo-WEB-2026-GRP").genre == "Pop"
    assert core.live_new_today("live.genres_today") == 2


def test_a_check_on_an_unmounted_library_keeps_every_release(tmp_path, release):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    music = release.parent
    core.settings_store.save({"library_paths": [str(music)], "inbox_paths": []})
    core.scan()
    rows = core.db.scalar("SELECT COUNT(*) FROM releases")
    assert rows == 1

    class Job:
        def raise_if_cancelled(self): pass
        def progress(self, *a): pass
    music.rename(tmp_path / "unmounted")  # the NAS share drops
    music.mkdir()  # an empty mount point is left
    assert "skipped" in core.check_all(Job())
    core.check_release(core.db.scalar("SELECT id FROM releases"))  # also a single check, as after an import
    assert core.db.scalar("SELECT COUNT(*) FROM releases") == rows
    assert not core.library_available()  # still known as unmounted, so nothing else acts on it


def test_tracks_the_reference_lacks_stay_but_leftovers_go_to_the_trash(tmp_path, release, monkeypatch):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(release.parent)], "inbox_paths": [], "unknown_files": "backup"})

    class NoSrrdb(FakeSrrdb):
        def details(self, name):
            return None  # srrdb does not know it: the release's own SFV is the reference

        def search(self, *words):
            return []
    monkeypatch.setattr(core, "srrdb", lambda: NoSrrdb({}, []))
    (release / "03-bonus-track-grp.mp3").write_bytes(b"ID3" + b"x" * 500)  # a track the SFV misses
    (release / "Visit our site.url").write_bytes(b"[InternetShortcut]\n")
    core.scan()
    core.check_release(core.db.scalar("SELECT id FROM releases"))
    assert (release / "03-bonus-track-grp.mp3").exists()
    assert not (release / "Visit our site.url").exists()
    assert any(p.name == "Visit our site.url" for p in (release.parent / ".sceneshelf-trash").rglob("*"))


def test_a_client_move_counts_only_once_the_client_is_done(db, tmp_path, release):
    import threading
    from sceneshelf.integrations.torrent import Torrent

    class SlowClient:  # moves in the background, like qBittorrent's setLocation, and only its own files
        def __init__(self, start_after):
            self.start_after = start_after
            self.at = None

        def find(self, folder):
            if self.at is None:
                self.at = Path(folder)
            return Torrent("h", self.at.name, str(self.at.parent), 1.0) if Path(folder) == self.at else None

        def move(self, t, new_save_path):
            def run():
                new = Path(new_save_path) / t.name
                new.mkdir()
                for f in Path(t.content_path).iterdir():
                    if f.name != "Thumbs.db":  # not the torrent's: the client leaves it
                        os.rename(f, new / f.name)
                time.sleep(0.2)
                self.at = new  # the client points at the new place once it is done
            if self.start_after is not None:
                threading.Timer(self.start_after, run).start()

    (release / "Thumbs.db").write_bytes(b"x")
    target = tmp_path / "music" / "Black Metal" / NAME
    mover = organize.Mover(db, SafeFS([str(tmp_path / "music")], [str(release.parent)]), SlowClient(0.3))
    mover.poll = 0.05
    assert mover.transfer(organize.Plan(None, NAME, release, target), "client", "b1", from_inbox=True) == "client"
    assert target.is_dir() and mover.client.at == target  # returned only once the client was done
    assert [p.name for p in release.iterdir()] == ["Thumbs.db"]  # a leftover does not keep it waiting
    assert db.scalar("SELECT op FROM journal WHERE batch='b1'") == "client"

    # A client that never starts: an error after a while instead of a release counted as moved.
    back = tmp_path / "music" / "Other" / NAME
    mover.client, mover.CLIENT_START = SlowClient(None), 0.2
    try:
        mover.transfer(organize.Plan(None, NAME, target, back), "client", "b2", from_inbox=False)
    except organize.TransferError as exc:
        assert "did not start moving" in str(exc)
    else:
        raise AssertionError("a client that does not move must be reported")


def test_a_click_waits_for_a_running_sort_instead_of_moving_files_beside_it(tmp_path, monkeypatch):
    import threading
    import pytest
    from sceneshelf.core import SceneShelf
    from sceneshelf.library.safefs import SafetyError
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    monkeypatch.setattr(core, "PAGE_WAIT", 0.2)
    holding, release = threading.Event(), threading.Event()

    def sort():
        with core.moving_files():
            holding.set()
            release.wait(5)
    worker = threading.Thread(target=sort)
    worker.start()
    holding.wait(5)
    try:
        with pytest.raises(SafetyError, match="moving files right now"):
            core.undo("nothing")
    finally:
        release.set()
        worker.join()
    assert core.undo("nothing") == []  # free again


def test_a_scene_name_that_arrives_after_its_bare_twin_still_takes_it_in(db):
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    scene, bare = "Artist-Title_(Live)-WEB-2026-GRP", "Artist-Title_Live-WEB-2026-GRP"
    store.upsert([(bare, "MP3", "GRP", 1797000001, 70, 9, 0, None, "Pop", "ngp:5")], "ngp", "search", twins=False)
    merged, top = store.merge_twins()
    assert merged == 0
    store.upsert([(scene, "MP3", "GRP", 1797000000, None, None, 0, None, None, None)], "olddump", twins=False)
    merged, top = store.merge_twins(top)  # only the new rows are looked at, the bare one is older
    assert merged == 1
    row = db.one("SELECT * FROM pre")
    assert (row["name"], row["size"], row["genre"]) == (scene, 70, "Pop")


def test_a_merged_twin_keeps_the_way_to_its_file_list(db):
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    scene, bare = "Artist-Title_(Live)-WEB-2026-GRP", "Artist-Title_Live-WEB-2026-GRP"
    store.upsert([(scene, "MP3", "GRP", 1797000000, None, None, 0, None, None, None)], "ngp", "search", twins=False)
    store.upsert([(bare, "MP3", "GRP", 1797000001, None, None, 0, None, None, "dump:77")], "olddump", twins=False)
    store.merge_twins()
    assert db.one("SELECT name, ext_id FROM pre")[:] == (scene, "dump:77")


def test_a_bracketed_pre_with_a_guessed_time_takes_in_no_precise_one(db):
    from sceneshelf.predb.store import PreStore
    store = PreStore(db)
    scene, bare = "Artist-Title_(Live)-WEB-2026-GRP", "Artist-Title_Live-WEB-2026-GRP"
    store.upsert([(bare, "MP3", "GRP", 1797000001, None, None, 0, None, None, None)], "ngp", "search", twins=False)
    store.upsert([(scene, "MP3", "GRP", 1797000000, None, None, 0, None, None, None)], "m2v", twins=False)
    assert store.merge_twins()[0] == 0 and db.scalar("SELECT COUNT(*) FROM pre") == 2


def test_a_repair_never_recreates_a_folder_moved_away_meanwhile(tmp_path):
    import pytest
    from sceneshelf.library.safefs import SafetyError
    music = tmp_path / "music"
    music.mkdir()
    fs = SafeFS([str(music)], [])
    with pytest.raises(SafetyError, match="not there any more"):
        fs.replace_small_file(music / "Gone-Album-WEB-2026-GRP", "00-gone.nfo", b"nfo", tmp_path / "backups")
    assert list(music.iterdir()) == []


def test_a_check_whose_folder_moves_meanwhile_repairs_nothing(tmp_path, release):
    from sceneshelf.core import SceneShelf
    from sceneshelf.settings import Env
    core = SceneShelf(Env(config_dir=tmp_path / "config"))
    core.settings_store.save({"library_paths": [str(release.parent)], "auto_repair": True})
    core.scan()
    (row,) = core.db.query("SELECT id FROM releases")
    real = core.checker

    class Moving:
        def __init__(self):
            self.inner = real()

        def check(self, folder):
            result = self.inner.check(folder)
            folder.rename(folder.parent / "Moved")  # an undo or a sort, between the check and the repair
            return result

        def __getattr__(self, name):
            return getattr(self.inner, name)
    core.checker = Moving
    assert core.check_release(row["id"]) is None
    assert not release.exists() and (release.parent / "Moved").is_dir()


@pytest.mark.parametrize("sections, accepted", [
    (["FLAC", "FLAC-WEB", "MP3"], True),  # one oddly filed pre
    (["TV", "XXX", "FLAC"], False),  # the filter was ignored
    ([], False),
])
def test_predatabase_key_check(monkeypatch, sections, accepted):
    client = PreDatabase("test-key")
    entries = [SimpleNamespace(section=s) for s in sections]
    monkeypatch.setattr(client, "search", lambda filters: (entries, None, len(entries)))
    assert client.validate_key()[0] is accepted


def test_switching_the_watcher_off_drops_waiting_imports(tmp_path):
    folder = tmp_path / "release"
    folder.mkdir()
    jobs = []
    settings = SimpleNamespace(inbox_watch=False, inbox_paths=[str(tmp_path)], inbox_settle_seconds=0)
    scheduler = Scheduler(SimpleNamespace(settings=settings,
                                          jobs=SimpleNamespace(submit=lambda *a, **k: jobs.append(a))))
    scheduler.notice(folder)
    scheduler._flush_inbox()
    assert not jobs
    settings.inbox_watch = True
    scheduler._flush_inbox()
    assert not jobs  # the folder was forgotten, not just held back
    scheduler.notice(folder)
    scheduler._flush_inbox()
    assert len(jobs) == 1
    scheduler.notice(folder)
    settings.inbox_paths = []
    scheduler._flush_inbox()
    assert len(jobs) == 1 and not scheduler._pending  # its inbox was removed


def test_a_read_survives_a_reload_that_lands_in_the_middle(db, monkeypatch):
    store = SettingsStore(db)
    store.reload()
    monkeypatch.setattr(i18n, "set_language", lambda _language: store.reload())
    assert store.get() is not None
