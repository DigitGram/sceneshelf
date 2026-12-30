"""The application: wires storage, sources and library logic into jobs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import threading
from contextlib import contextmanager
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from itertools import chain
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Callable, Iterator

import httpx

from . import i18n
from .i18n import N_, _, _n
from . import album_requests as reqs
from .db import Database
from .integrations import slskd as slskd_mod
from .integrations import torrent, usenet
from . import backup as backups
from .jobs import BULK_KINDS, Job, JobRunner
from .library import organize, release_info, repair, scanner
from .library.health import ISSUE_ACTIONS, CheckResult, HealthChecker
from .nfostore import NfoStore
from .library.safefs import SafeFS, SafetyError, replace_own_file, save_under_a_free_name, take_empty_folder
from .predb import browse
from .predb.missing import MissingReport, Rule, find_missing, refresh_wanted
from .predb import timefix
from .predb.store import CORRECTED, PreResolver, PreStore, api_ext_id, better_elsewhere, uncertain_hours
from .scene import genres, srs
from .scene import names as names_mod
from .scene import nfo as nfo_mod
from .settings import Env, Settings, SettingsStore, folder_problem
from .sources import nfodbru
from .sources import http
from .sources.nfodbru import NfodbRu
from .sources.m2v import M2v
from .sources.ngp import Ngp, NgpError
from .sources import ngp as ngp_mod
from .sources.predatabase import PreDatabase, PreDatabaseError
from .sources.predbnet import PredbNet
from .sources.artistinfo import ArtistLookup
from .sources.artistinfo import fold as fold_name
from .sources.discover import Discover
from .sources.srrdb import Srrdb, SrrdbUnavailable

log = logging.getLogger(__name__)


class FilesBusy(SafetyError):
    """Another task is moving files; try again when it is done."""

KEPT_FROM = 200_000  # pres from which on counting them all is worth keeping, see SceneShelf.kept()
KEPT_SHAPE = 2  # raise it when a count given to kept() returns other fields, so old ones are counted anew


class SceneShelf:
    def __init__(self, env: Env | None = None):
        self.env = env or Env()
        self.env.config_dir.mkdir(parents=True, exist_ok=True)
        for folder in (self.env.srr_dir, self.env.backup_dir, self.env.export_dir, self.env.db_backup_dir):
            folder.mkdir(parents=True, exist_ok=True)
        # The database and its backups hold API keys, passwords and the login: for SceneShelf's user only.
        try:
            self.env.db_backup_dir.chmod(0o700)
        except OSError:
            pass
        self.db = Database(self.env.db_path)
        self.settings_store = SettingsStore(self.db)
        self.jobs = JobRunner(self.db)
        self.pre = PreStore(self.db)
        self._disk_use: tuple[float, list[Path], dict] | None = None  # see disk_use()
        self.nfos = NfoStore(self.env.config_dir / "nfos.db")
        self._inbox_lock = threading.Lock()
        # Held by everything that moves files (sorting, imports, repairs, undo, trash, P2P), so
        # two of them never work on the same folders at once, whichever lane or page starts them.
        self._files = threading.RLock()
        self._predbnet: PredbNet | None = None
        self._cover_lock = threading.Lock()
        self._own_files = threading.Lock()  # see write_own()
        self._counting_lock = threading.Lock()
        self._counting: set[str] = set()  # see kept()
        self._recount_turn = threading.Lock()
        self._torrent: tuple | None = None  # see torrent_client()
        self._cover_queue: list[tuple[str, str]] = []
        self.started_at = time.time()

    # -- plumbing ----------------------------------------------------------------
    PAGE_WAIT = 10.0  # seconds a click on a page waits for a running sort or import

    @contextmanager
    def moving_files(self, wait: float = -1):
        """Hold the file lock; a page waits ``wait`` seconds at most and then says what is busy."""
        if not self._files.acquire(timeout=wait):
            raise FilesBusy(_("SceneShelf is moving files right now (a sort, import or repair). Try again when it is done."))
        try:
            yield
        finally:
            self._files.release()

    @property
    def settings(self) -> Settings:
        return self.settings_store.get()

    def reset_forgotten_password(self) -> None:
        """An empty folder "reset-password" in the config folder removes the account; setup asks for a new one."""
        marker = self.env.config_dir / "reset-password"
        if take_empty_folder(marker):
            self.settings_store.save({"auth_username": "", "auth_password_hash": "",
                                      "auth_epoch": self.settings.auth_epoch + 1})  # ends every login
            log.warning("Account removed as asked by reset-password: open SceneShelf to create a new one.")
        elif marker.exists():
            log.warning("%s must be an empty folder that SceneShelf can remove: the account stays.", marker)

    def event(self, level: str, area: str, message: str, release: str | None = None) -> None:
        message = http.redact(message)
        self.db.execute("INSERT INTO events(ts, level, area, message, release) VALUES(?,?,?,?,?)",
                        (int(time.time()), level, area, message[:500], release))
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(
            "[%s] %s", area, message)

    def state_get(self, key: str, default=None):
        value = self.db.scalar("SELECT value FROM settings WHERE key=?", (f"_state.{key}",))
        if value is None:
            return default
        try:
            return json.loads(value)
        except ValueError:
            return value  # a plain string

    def state_set(self, key: str, value) -> None:
        self.db.execute("INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"_state.{key}", json.dumps(value)))

    def kept(self, key: str, count: Callable[[], object], shape: object = KEPT_SHAPE):
        """What ``count`` finds in the PreDB, without a page waiting for it.

        Counting millions of pres takes seconds while the disk is cold. A big PreDB shows the last count,
        also after a restart, and renews it in the background once it is a minute old. It is counted at
        once while the PreDB is small, after it grew a lot, such as by an import, and after an update
        that changed what is kept (KEPT_SHAPE). ``shape``: another JSON value that must be the same.
        """
        size = self.db.scalar("SELECT MAX(id) FROM pre") or 0
        last = self.state_get(f"kept.{key}") or {}
        if (size < KEPT_FROM or last.get("shape") != shape
                or abs(size - last.get("size", 0)) > size / 100):
            return self._count_and_keep(key, count, size, shape)
        if last["at"] < time.time() - 60:
            with self._counting_lock:
                due = key not in self._counting
                self._counting.add(key)
            if due:
                threading.Thread(target=self._recount, args=(key, count, size, shape), name="sceneshelf-count", daemon=True).start()
        return last["value"]

    def _count_and_keep(self, key: str, count: Callable[[], object], size: int, shape: object):
        value = count()
        if size >= KEPT_FROM:
            try:
                self.state_set(f"kept.{key}", {"at": time.time(), "size": size, "shape": shape, "value": value})
            except sqlite3.OperationalError:
                pass  # a long import holds the database: the next page counts again
        return value

    def _recount(self, key: str, count: Callable[[], object], size: int, shape: object) -> None:
        try:
            with self._recount_turn:  # one after the other: a NAS has little memory and one disk
                self._count_and_keep(key, count, size, shape)
        finally:
            self._counting.discard(key)

    def fs(self) -> SafeFS:
        s = self.settings
        return SafeFS(s.library_paths, s.inbox_paths)

    def srrdb(self) -> Srrdb:
        s = self.settings
        return Srrdb(self.db, s.srrdb_username, s.srrdb_password, s.srrdb_daily_budget, s.srrdb_cache_days)

    def artist_lookup(self) -> ArtistLookup:
        def save(name: str, data: bytes) -> None:  # band photos, only ever into /config/cache/artists
            if not re.fullmatch(r"[0-9a-z-]+\.(jpg|png|webp)", name):
                raise ValueError(_("unexpected picture name %(name)s", name=repr(name)))
            self.write_own(self.env.picture_dir / name, data)
        return ArtistLookup(self.db, save)

    def discover(self) -> Discover:
        return Discover(self.db, release_info.thumbnail)

    def queue_cover_lookup(self, artist: str, title: str) -> None:
        """Covers only Apple's iTunes search may have: collected here, fetched one by one in the background."""
        with self._cover_lock:
            if (artist, title) not in self._cover_queue and len(self._cover_queue) < 200:
                self._cover_queue.append((artist, title))
        self.jobs.submit("covers", _("Fetch missing covers"), self._fetch_queued_covers)

    def _fetch_queued_covers(self, job: Job) -> str:
        source, found, done = self.discover(), 0, 0
        while True:
            with self._cover_lock:
                if not self._cover_queue:
                    break
                artist, title = self._cover_queue.pop(0)
                left = len(self._cover_queue)
            job.raise_if_cancelled()
            found += source.itunes_cover(artist, title)
            done += 1
            job.progress(done / (done + left), f"{artist} – {title}")
        return _("%(found)s of %(done)s covers found", found=found, done=done)

    def refresh_discover(self, job: Job | None = None) -> str:
        def progress(done: int, total: int) -> None:
            if job:
                job.progress(done / max(1, total), _("%(done)s of %(total)s release groups",
                                                     done=done, total=total))
        source = self.discover()
        count = source.refresh_upcoming(progress)
        if source.skipped:
            return (_("%(count)s upcoming releases; MusicBrainz was too busy for %(skipped)s of the time ranges, "
                      "they follow with the next run", count=count, skipped=source.skipped))
        return _("%(count)s upcoming releases", count=count)

    def predatabase(self) -> PreDatabase:
        return PreDatabase(self.settings.predatabase_key)

    def ngp(self) -> Ngp:
        return Ngp(self.settings.ngp_key)

    def resolver(self) -> PreResolver:
        s = self.settings
        return PreResolver(self.pre, s.predb_sources, self.predatabase(), self.predbnet(), self.ngp(),
                           {x.upper() for x in s.predb_sections})

    def checker(self) -> HealthChecker:
        s = self.settings
        return HealthChecker(self.db, self.srrdb(), self.srr_dir(), s.jpeg_policy, s.verify_audio,
                             s.srr_create_own, own_for_srrdb=s.srr_own_for_srrdb, srr_dirs=self.srr_dirs(),
                             free_nfos=self.nfo_copies, file_list=self.pre.file_list,
                             similar_names=self.pre.similar_names)

    def srr_dir(self) -> Path:
        """Where new SRR files go: the folder from the settings, or /config/srr."""
        folder = self.settings.srr_folder.strip()
        return Path(folder) if folder else self.env.srr_dir

    def srr_dirs(self) -> list[Path]:
        """Every folder that may hold SRRs: the current one first, then /config/srr (before a change)."""
        return list(dict.fromkeys([self.srr_dir(), self.env.srr_dir]))

    def srr_file(self, name: str, own: bool = False) -> Path | None:
        filename = f"{name}{'.sceneshelf.srr' if own else '.srr'}"
        return next((d / filename for d in self.srr_dirs() if (d / filename).is_file()), None)

    def cover_thumb(self, release_id: int) -> bytes | None:
        """A small cached copy of a release's cover for the library grid; made on first view, renewed when
        the cover changes. One file per release name, so the cache never grows beyond the library."""
        row = self.db.one("SELECT name, path FROM releases WHERE id=?", (release_id,))
        cover = release_info.cover_file(Path(row["path"])) if row else None
        if cover is None:
            return None
        key = hashlib.sha1(row["name"].lower().encode()).hexdigest()[:20]
        target = self.env.thumb_dir / f"{key}.jpg"
        try:
            changed = cover.stat().st_ctime_ns  # not mtime: unpackers set that to the date in the archive
            # Within a microsecond: some file systems store no nanoseconds.
            if target.is_file() and abs(target.stat().st_mtime_ns - changed) <= 1000:
                return target.read_bytes()
            data = release_info.thumbnail(cover.read_bytes())
        except OSError:
            return None
        if data:
            try:
                self.write_own(target, data, mtime_ns=changed)
            except OSError as exc:  # a full disk, say: the cover still shows, it is just made again next time
                log.warning("cover preview not kept: %s", exc)
        return data

    def write_own(self, target: Path, data: bytes, private: bool = True, mtime_ns: int | None = None) -> None:
        """Swap in a complete picture or SRR: a crash leaves no half of it, and others may be reading the old one."""
        with self._own_files:
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_own_file(target, lambda handle: handle.write(data), private)
            if mtime_ns is not None:
                os.utime(target, ns=(mtime_ns, mtime_ns))

    def disk_use(self) -> dict:
        """What SceneShelf itself stores, so the user sees it never grows into a monster.

        Kept for five minutes: sizing tens of thousands of SRR files takes seconds on a NAS.
        """
        folders = self.srr_dirs()
        cached = self._disk_use
        if cached and cached[1] == folders and time.monotonic() - cached[0] < 300:
            return cached[2]
        def size(path: Path) -> int:
            try:
                return path.stat().st_size
            except OSError:
                return 0
        srrs = [p for d in self.srr_dirs() if d.is_dir() for p in d.glob("*.srr")]
        db = self.env.db_path
        pictures = list(self.env.picture_dir.glob("*")) if self.env.picture_dir.is_dir() else []
        thumbs = list(self.env.thumb_dir.glob("*.jpg")) if self.env.thumb_dir.is_dir() else []
        use = {"database": size(db) + size(db.with_name(db.name + "-wal")),
                "srr_count": len(srrs), "srr_bytes": sum(size(p) for p in srrs),
                "own_count": sum(1 for p in srrs if p.name.endswith(".sceneshelf.srr")),
                "picture_bytes": sum(size(p) for p in pictures), "thumb_bytes": sum(size(p) for p in thumbs),
                "nfo_bytes": size(self.nfos.path) + size(self.nfos.path.with_name("nfos.db-wal")),
                "discover_bytes": self.db.scalar("SELECT COALESCE(SUM(LENGTH(data)), 0) FROM discover_cover") or 0}
        self._disk_use = (time.monotonic(), folders, use)
        return use

    def nfo_copies(self, name: str):
        """NFO copies from sources without a daily limit: nfodb.ru first, then predataba.se.

        The checker only uses a copy whose CRC and size match srrdb's file list exactly.
        """
        if self.settings.nfodbru_enabled:
            client = NfodbRu()
            hit = client.find(name)  # only a copy whose CRC matches srrdb's is used, so a group-less name is safe
            if hit and (data := client.nfo(hit.site_id)):
                yield data
        predatabase = self.predatabase()
        if not predatabase.has_key:
            return
        row = self.db.one("SELECT ext_id FROM pre WHERE name=?", (name,))
        ext_id = api_ext_id(row["ext_id"]) if row else None
        try:
            if not ext_id:
                entry = predatabase.lookup(name)
                ext_id = entry.ext_id if entry else None
            data = predatabase.nfo_bytes(ext_id) if ext_id else None
        except (PreDatabaseError, httpx.HTTPError) as exc:  # the copy from nfodb.ru still counts
            log.info("NFO of %s from predataba.se: %s", name, exc)
            return
        if data:
            yield data

    def torrent_client(self):
        """The torrent client. It stays the same for a minute, so many releases share its login."""
        s, now = self.settings, time.monotonic()
        if self._torrent is None or self._torrent[0] is not s or now - self._torrent[1] > 60:
            self._torrent = s, now, torrent.make_client(s)
        return self._torrent[2]

    # -- library -------------------------------------------------------------------
    def scan(self, job: Job | None = None, drop_gone: bool = False) -> str:
        """Index library and inbox. ``drop_gone``: you confirmed that the held-back releases are really gone."""
        s = self.settings
        lib = scanner.sync(self.db, s.library_paths, "library", drop_gone)
        inbox = scanner.sync(self.db, s.inbox_paths, "inbox")
        for root in lib["unavailable"]:
            self.event("error", "library", _("%(root)s is missing or empty (share not mounted?); nothing was changed",
                                             root=root))
        if lib["held"]:
            self.event("warn", "library", _("%(n)s releases seem gone at once; they stay in the index until you confirm it "
                                            "on the dashboard", n=lib['held']))
        self.state_set("library_held", lib["held"])
        self.state_set("library_unavailable", lib["unavailable"])
        self.event("info", "library", _("scan: %(library)s releases (%(new)s new, %(gone)s gone); inbox: %(inbox)s",
                                        library=lib['seen'], new=lib['new'], gone=lib['gone'], inbox=inbox['seen']))
        return _("%(library)s releases in the library, %(inbox)s in the inbox", library=lib['seen'], inbox=inbox['seen'])

    def repair_waiting(self) -> list[int]:
        """Library releases with repairs that wait for your OK."""
        return [r["release_id"] for r in self.db.query(
            "SELECT DISTINCT f.release_id FROM findings f JOIN releases r ON r.id=f.release_id "
            "WHERE f.action IN ('replace','retag') AND f.resolved=0 AND r.location='library'")]

    def repair_all(self, job: Job) -> str:
        ids = self.repair_waiting()
        done = 0
        for index, release_id in enumerate(ids):
            job.progress(index / max(1, len(ids)), _("%(done)s of %(total)s", done=index + 1, total=len(ids)))
            try:
                result = self.check_release(release_id, apply_repairs=True)
            except Exception as exc:  # one release that cannot be read must not stop the others
                self.event("error", "health", _("repair failed: %(exc)s", exc=exc),
                           self.db.scalar("SELECT name FROM releases WHERE id=?", (release_id,)))
                continue
            done += bool(result and any(f.kind.startswith("repaired:") for f in result.findings))
        return _("%(done)s of %(total)s releases repaired", done=done, total=len(ids))

    def library_available(self) -> bool:
        """All library folders are there, and none that held releases is suddenly empty."""
        return all(scanner.root_available(root, self.db) for root in self.settings.library_paths)

    def enrich_release(self, release_id: int) -> None:
        """Fill genre, pre time and release date of a release row if they are missing."""
        row = self.db.one("SELECT * FROM releases WHERE id=?", (release_id,))
        if row is None:
            return
        folder = Path(row["path"])
        if not row["genre"] and folder.is_dir():
            found = release_info.genre_from_folder(folder, self.settings.genre_aliases)
            if found is None:
                pre = self.pre.get(row["name"])
                found = (pre.genre, "predb") if pre and pre.genre else None
            if found:
                self.db.execute("UPDATE releases SET genre=?, genre_exact=?, genre_source=? WHERE id=?",
                                (self._main_genre(row["name"], found[0]), found[0], found[1], release_id))
        pretime = row["pretime"]
        # A time only good to a few hours is looked up again: a dump or key added since gives the exact one.
        if not pretime or better_elsewhere(row["pretime_source"], pretime):
            info = self.resolver().resolve(row["name"])
            if info and (info.pretime, info.source) != (pretime, row["pretime_source"]):
                pretime = info.pretime
                self.db.execute("UPDATE releases SET pretime=?, pretime_source=? WHERE id=?",
                                (info.pretime, info.source, release_id))
        if not row["release_date"] and folder.is_dir():
            # The pre time tells 05.06. (day first) from 05.06. (month first).
            found = release_info.release_date_from_folder(folder, pretime)
            if found:
                self.db.execute("UPDATE releases SET release_date=?, release_date_source=? WHERE id=?",
                                (*found, release_id))

    # Never moved as "not part of the release", whatever the reference says: music and video.
    KEEP_UNKNOWN = scanner.AUDIO_EXTS | {".dff", ".aif", ".aiff", ".aifc", ".mpc", ".tta", ".mka", ".m4b", ".ac3",
                                         ".dts", ".mp4", ".mkv", ".avi", ".vob", ".m2ts", ".iso", ".bin", ".img"}

    def check_release(self, release_id: int, apply_repairs: bool | None = None,
                      verify_audio: bool = False) -> CheckResult | None:
        row = self.db.one("SELECT * FROM releases WHERE id=?", (release_id,))
        if row is None:
            return None
        folder = Path(row["path"])
        if not folder.is_dir():
            # Gone, or only its share is not mounted: the scan decides, with its guard against an
            # unmounted library. Dropping the row here would wipe the library state one release at a time.
            return None
        if row["origin"] == "p2p":  # no scene release: nothing to compare it with
            self.db.execute("DELETE FROM findings WHERE release_id=?", (release_id,))
            self.db.execute("UPDATE releases SET status='p2p', status_detail=?, checked_at=? "
                            "WHERE id=?", (_("P2P copy from Soulseek"), int(time.time()), release_id))
            return None
        s = self.settings
        in_inbox = repair.is_inside(folder, s.inbox_paths)
        checker = self.checker()
        if in_inbox:
            checker.create_own_srr = False  # half a download may look complete: the snapshot is taken in the library
        result = checker.check(folder, verify_audio=verify_audio)
        self._store_srr(folder, result)

        repaired: list[str] = []
        with self.moving_files():
            # The check ran without the lock: a sort, undo or trash may have moved the folder meanwhile.
            now = self.db.one("SELECT path FROM releases WHERE id=?", (release_id,))
            if now is None or now["path"] != row["path"] or not folder.is_dir():
                return None
            auto = s.auto_repair if apply_repairs is None else apply_repairs
            if auto and result.to_repair and not in_inbox:
                if self._still_seeding(folder):
                    for finding in result.to_repair:
                        finding.action = "review"
                        finding.detail += _(" (deferred: the torrent client still seeds this folder)")
                else:
                    batch = organize.new_batch()
                    fs = self.fs()
                    for finding in result.to_repair:
                        try:
                            if finding.action == "retag":
                                repair.restore_tags(self.db, fs, folder, finding.filename, finding.data, batch)
                            else:
                                repair.replace_file(self.db, fs, folder, finding.filename, finding.data,
                                                    self.env.backup_dir, batch)
                        except (OSError, SafetyError, srs.SrsError) as exc:
                            finding.action = "review"
                            finding.detail += _(" (not repaired: %(exc)s)", exc=exc)
                            self.event("warn", "health", f"{finding.filename}: {exc}", row["name"])
                            continue
                        finding.action = "keep"
                        finding.kind = f"repaired:{finding.kind}"
                        repaired.append(finding.filename)
                    if repaired:
                        self.event("info", "health", _("repaired %(repaired)s", repaired=', '.join(repaired)), row["name"])
            if s.unknown_files == "backup" and not in_inbox:
                for finding in result.findings:
                    if finding.kind == "unknown_file":
                        if Path(finding.filename).suffix.lower() in self.KEEP_UNKNOWN:
                            # An SFV or file list that misses a track, or names it differently, must not
                            # cost a track: audio stays where it is, whatever the reference says.
                            finding.detail = _("not in the reference; audio stays where it is, check it yourself")
                            continue
                        try:
                            repair.move_aside(self.fs(), folder, finding.filename)
                            finding.detail = _("moved to the trash folder")
                        except (OSError, SafetyError) as exc:
                            finding.detail = _("left in place: %(exc)s", exc=exc)

        # What you have hidden stays hidden: the same file with the same problem.
        hidden = {(r["filename"].lower(), r["kind"]) for r in self.db.query(
            "SELECT filename, kind FROM findings WHERE release_id=? AND resolved=1", (release_id,))}
        shown = [f for f in result.findings if (f.filename.lower(), f.kind) not in hidden]
        status = result.status
        if in_inbox and result.unproven and status == "ok":
            status = "unverified"  # right names and sizes prove little; the inbox offers "Import anyway"
        if repaired and status == "attention" and not any(
                f.action in ISSUE_ACTIONS for f in shown):
            status = "repaired"
        elif repaired and status == "ok":
            status = "repaired"
        elif status == "attention" and not any(f.action in ISSUE_ACTIONS for f in shown):
            status, result.detail = "unverified", _("you have hidden its findings")
        with self.db.tx() as conn:
            conn.execute("DELETE FROM findings WHERE release_id=?", (release_id,))
            conn.executemany(
                "INSERT INTO findings(release_id, filename, kind, action, detail, upload_candidate, resolved) "
                "VALUES(?,?,?,?,?,?,?)",
                [(release_id, f.filename, f.kind, f.action if f in shown else "keep", f.detail,
                  int(f.upload_candidate), int(f not in shown)) for f in result.findings],
            )
            conn.execute("UPDATE releases SET status=?, status_detail=?, checked_at=? WHERE id=?",
                         (status, result.detail, int(time.time()), release_id))
        if not in_inbox and any(f.action == "redownload" for f in shown):
            self.db.execute("INSERT INTO wanted(name, state, note, updated_at) VALUES(?,'wanted',?,?) "
                            "ON CONFLICT(name) DO UPDATE SET state='wanted', note=excluded.note, "
                            "updated_at=excluded.updated_at WHERE state='done'",
                            (row["name"], _("damaged audio in the library"), int(time.time())))
        return result

    def hide_finding(self, finding_id: int) -> None:
        """Take a finding off the list. A release with nothing else open needs no attention any more."""
        with self.db.tx() as conn:
            conn.execute("UPDATE findings SET resolved=1, action='keep' WHERE id=?", (finding_id,))
            conn.execute("UPDATE releases SET status='unverified', status_detail=? WHERE status='attention' "
                         "AND id=(SELECT release_id FROM findings WHERE id=?) AND NOT EXISTS (SELECT 1 FROM findings f "
                         f"WHERE f.release_id=releases.id AND f.resolved=0 AND f.action IN {tuple(sorted(ISSUE_ACTIONS))})",
                         (_("you have hidden its findings"), finding_id))

    def rename_to_release_name(self, release_id: int) -> str:
        """Give a folder the release name the check found for it. Sorting → History can undo it."""
        with self.moving_files(self.PAGE_WAIT):
            row = self.db.one("SELECT path FROM releases WHERE id=?", (release_id,))
            found = self.db.one("SELECT filename FROM findings WHERE release_id=? AND kind='wrong_name' "
                                "AND resolved=0", (release_id,))
            if row is None or found is None:
                raise ValueError(_("there is nothing to rename here"))
            src = Path(row["path"])
            dst = src.with_name(found["filename"])
            if dst.parent != src.parent or dst.name != found["filename"]:
                raise ValueError(_("there is nothing to rename here"))
            if self._still_seeding(src):
                raise ValueError(_("the torrent client still seeds this folder, so it keeps its name"))
            self.fs().rename(src, dst)
            batch = organize.new_batch()
            self.db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
                            (batch, "move", str(src), str(dst), None, int(time.time())))
            self._carry_crc_cache(src, dst, copy=False)
            parsed = names_mod.parse(dst.name)
            self.db.execute("UPDATE OR REPLACE releases SET path=?, name=?, artist=?, title=?, grp=?, year=? WHERE id=?",
                            (str(dst), dst.name, parsed.artist, parsed.title, parsed.group, parsed.year, release_id))
            self.db.execute("DELETE FROM findings WHERE release_id=? AND kind='wrong_name'", (release_id,))
            self.state_set("last_batch", batch)
            self.event("info", "sort", _("renamed %(old)s to its release name", old=src.name), dst.name)
            return dst.name

    def _store_srr(self, folder: Path, result: CheckResult) -> None:
        name = result.name or folder.name
        # Single files from srrdb: kept, so the repair after the check does not download them again.
        for rel, data in result.fetched.items():
            self.write_own(self.srr_dir() / "files" / name / rel, data, private=False)
        if not result.srr_data or self.settings.srr_store == "off":
            return
        old = result.srr_path
        if old is not None:  # srrdb's SRR got new files: the kept copy is brought up to date
            if (old == folder / f"{name}.srr" and self.settings.srr_store == "release"
                    and not repair.is_inside(folder, self.settings.inbox_paths)):
                try:
                    with self.moving_files():
                        repair.replace_file(self.db, self.fs(), folder, old.name, result.srr_data,
                                            self.env.backup_dir, organize.new_batch())
                    return
                except (OSError, SafetyError) as exc:
                    log.warning("SRR not updated in %s: %s", folder, exc)
        elif self.settings.srr_store == "release" and result.srr_origin == "srrdb":
            # Only srrdb's SRR goes into the release folder: it is the scene's own file, SceneShelf's
            # snapshot is not. A release still seeding in the download folder is left alone.
            in_folder = folder / f"{name}.srr"
            if in_folder.exists():
                return
            if not repair.is_inside(folder, self.settings.inbox_paths):
                try:
                    self.fs().write_new(in_folder, result.srr_data)
                    return
                except (OSError, SafetyError) as exc:
                    log.warning("SRR not stored in %s: %s", folder, exc)
        own = result.srr_origin != "srrdb"
        self.write_own(self.srr_dir() / f"{name}{'.sceneshelf.srr' if own else '.srr'}", result.srr_data, private=False)

    def _still_seeding(self, folder: Path) -> bool:
        client = self.torrent_client()
        if client is None:
            return False
        try:
            return client.find(str(folder)) is not None
        except Exception as exc:
            self.event("warn", "torrent", _("cannot ask the torrent client: %(exc)s", exc=exc))
            return True  # unsure: do not touch

    def check_all(self, job: Job, only_unchecked: bool = False, older_than_hours: int = 0, before: int = 0) -> str:
        if not self.library_available():
            return _("skipped: the library folder is missing or empty")
        self.scan()
        sql = "SELECT id, name FROM releases WHERE location='library'"
        params: list = []
        if only_unchecked:
            sql += " AND checked_at IS NULL"
        elif older_than_hours or before:
            sql += " AND (checked_at IS NULL OR checked_at < ?)"
            params.append(before or int(time.time()) - older_than_hours * 3600)
        rows = self.db.query(sql + " ORDER BY checked_at IS NOT NULL, checked_at", params)
        for index, row in enumerate(rows):
            job.progress(index / max(1, len(rows)), row["name"])
            try:
                self.enrich_release(row["id"])
                self.check_release(row["id"])
            except Exception as exc:
                self.db.execute("UPDATE releases SET status='error', status_detail=? WHERE id=?",
                                (http.redact(str(exc))[:300], row["id"]))
                self.event("error", "health", _("check failed: %(exc)s", exc=exc), row["name"])
        return _n("checked %(n)s release", "checked %(n)s releases", len(rows))

    def uploadable(self) -> dict[int, str]:
        """Intact library releases with something for srrdb: {release id: "files" | "srr"}.

        "srr" only when SceneShelf made an SRR from the verified release; never for a damaged one.
        """
        out: dict[int, str] = {}
        for row in self.db.query(
                "SELECT r.id, r.name FROM releases r JOIN srrdb_cache c ON c.name = r.name AND c.found = 0 "
                "WHERE r.location='library' AND r.status NOT IN ('attention','error')"):
            if self.srr_file(row["name"], own=True):
                out[row["id"]] = "srr"
        for row in self.db.query(
                "SELECT DISTINCT r.id FROM findings f JOIN releases r ON r.id = f.release_id WHERE f.upload_candidate=1 "
                "AND f.resolved=0 AND r.location='library' AND r.status NOT IN ('attention','error')"):
            out.setdefault(row["id"], "files")
        # Under the folder's wrong name an upload would go to no release: rename first.
        for row in self.db.query("SELECT release_id FROM findings WHERE kind='wrong_name' AND resolved=0"):
            out.pop(row["release_id"], None)
        return out

    def srrdb_recheck(self, job: Job, limit: int = 0) -> str:
        """Compare releases with srrdb again: covers, playlists or whole releases often arrive months later.

        Lookups are free (no daily limit). A release is checked again only when srrdb has changed.
        """
        if not self.library_available():
            return _("skipped: the library folder is missing or empty")
        client = self.srrdb()
        cutoff = int(time.time()) - max(1, self.settings.srrdb_cache_days) * 86400
        rows = self.db.query(
            # a folder with another name than its release is looked up as the release
            "SELECT r.id, COALESCE(w.filename, r.name) AS name, c.found, c.payload FROM releases r "
            "LEFT JOIN findings w ON w.release_id = r.id AND w.kind = 'wrong_name' "
            "LEFT JOIN srrdb_cache c ON c.name = COALESCE(w.filename, r.name) "
            "WHERE r.location='library' AND (c.fetched_at IS NULL OR c.fetched_at < ?) "
            "ORDER BY c.fetched_at IS NOT NULL, c.fetched_at LIMIT ?", (cutoff, limit or -1))
        changed = 0
        for index, row in enumerate(rows):
            job.progress(index / max(1, len(rows)), row["name"])
            before = ({(f.name.lower(), f.size, f.crc) for f in Srrdb._parse(json.loads(row["payload"])).files}
                      if row["found"] and row["payload"] else None)
            try:
                details = client.details(row["name"], refresh=True)
            except SrrdbUnavailable as exc:
                self.event("warn", "srrdb", _("srrdb is not reachable (%(exc)s); the comparison goes on next time",
                                              exc=exc))
                break
            after = {(f.name.lower(), f.size, f.crc) for f in details.files} if details else None
            if after == before or (before is not None and after is None):
                continue  # unchanged, or gone from srrdb for now: keep what we know
            changed += 1
            if before is None:
                self.event("info", "srrdb", _("the release is on srrdb now"), row["name"])
            else:
                added = sorted({name for name, _, _ in after} - {name for name, _, _ in before})
                self.event("info", "srrdb", _("srrdb has new files: ") + (", ".join(added) or _("changed entries")),
                           row["name"])
            try:
                self.check_release(row["id"])
            except Exception as exc:
                self.event("error", "health", _("check failed: %(exc)s", exc=exc), row["name"])
        return _("%(n)s releases compared with srrdb, %(changed)s with news", n=len(rows), changed=changed)

    # -- sorting ---------------------------------------------------------------------
    def plan(self, release_ids: list[int] | None = None, template: str | None = None,
             location: str = "library") -> list[organize.Plan]:
        s = self.settings
        fs = self.fs()
        default_root = Path(s.library_paths[0])
        sql = "SELECT * FROM releases WHERE location=?"
        params: list = [location]
        if release_ids:
            sql += f" AND id IN ({','.join('?' * len(release_ids))})"
            params += release_ids
        plans = []
        rules = self.rules() if s.unwanted_enabled else []
        for row in self.db.query(sql, params):
            src = Path(row["path"])
            # Only folders with a scene release name are moved; anything else stays where you put it.
            if not organize.sortable_name(src.name):
                plans.append(organize.Plan(row["id"], src.name, src, src, _("kept: not a scene release name")))
                continue
            # A library release stays on its own library volume.
            root = fs.root_of(src, fs.library) if location == "library" else None
            use = template or s.sort_template
            exact = row["genre_exact"] or row["genre"]
            if rules and not any(r.enabled and genres.matches(exact, r.genre, r.match_mode) for r in rules):
                use = s.unwanted_template
            plans.append(organize.plan_for(Path(root or default_root), src, use, s.sort_unknown_date, row["genre"],
                                           row["pretime"], s.timezone, s.sort_unknown_genre, s.genre_slash, row["id"],
                                           release_date=row["release_date"], genre_exact=exact,
                                           margin_hours=uncertain_hours(row["pretime_source"], row["pretime"])))
        return plans

    def apply_plans(self, plans: list[organize.Plan], job: Job | None = None, from_inbox: bool = False,
                    batch: str = "") -> str:
        with self.moving_files():
            if not self.library_available():
                self.event("error", "sort", _("library folder missing or empty (share not mounted?); nothing was moved"))
                return _("nothing moved: the library folder is missing or empty")
            mover = organize.Mover(self.db, self.fs(), self.torrent_client(), self.env.backup_dir)
            batch = batch or organize.new_batch()
            ops: dict[str, int] = {}
            failed = 0
            moves = [p for p in plans if p.changes]
            for index, plan in enumerate(moves):
                if job:
                    job.progress(index / max(1, len(moves)), plan.name)
                # Inside the library a plain rename is right, unless a torrent client seeds the folder.
                mode = self.settings.transfer_mode if from_inbox else "auto"
                try:
                    op = mover.transfer(plan, mode, batch, from_inbox)
                    self._after_transfer(plan, op)
                    ops[op] = ops.get(op, 0) + 1
                except Exception as exc:
                    failed += 1
                    self.event("error", "sort", f"{plan.name}: {exc}", plan.name)
            self.state_set("last_batch", batch)
            verbs = {"hardlink": _("hardlinked"), "copy": _("copied"), "move": _("moved"), "client": _("moved by the torrent client")}
            summary = ", ".join(f"{n} {verbs.get(op, op)}" for op, n in ops.items()) or _("nothing to do")
            if failed:
                summary += _(", %(failed)s failed", failed=failed)
            self.event("error" if failed else "info", "sort", _("batch %(batch)s: %(summary)s",
                                                                batch=batch, summary=summary))
            return _("%(summary)s (batch %(batch)s)", summary=summary, batch=batch)

    def _carry_crc_cache(self, src: Path, dst: Path, copy: bool) -> None:
        """Keep the CRCs of a moved or linked release: otherwise the next check reads every track again."""
        old, new = f"{src}/", f"{dst}/"
        with self.db.tx() as conn:
            rows = conn.execute("SELECT path, size, mtime_ns, crc FROM crc_cache WHERE substr(path, 1, ?) = ?",
                                (len(old), old)).fetchall()
            conn.executemany("INSERT OR REPLACE INTO crc_cache(path, size, mtime_ns, crc) VALUES(?,?,?,?)",
                             [(new + r[0][len(old):], r[1], r[2], r[3]) for r in rows])
            if not copy:
                conn.execute("DELETE FROM crc_cache WHERE substr(path, 1, ?) = ?", (len(old), old))

    def housekeeping(self, job: Job | None = None) -> str:
        """Keep SceneShelf's own data small on a library of many thousand releases."""
        now = int(time.time())
        with self.db.tx() as conn:
            events = conn.execute("DELETE FROM events WHERE ts < ? OR id <= (SELECT MAX(id) FROM events) - 50000",
                                  (now - 90 * 86400,)).rowcount
            jobs = conn.execute("DELETE FROM jobs WHERE state NOT IN ('queued','running') AND "
                                "COALESCE(finished_at, created_at) < ?", (now - 30 * 86400,)).rowcount
            conn.execute("DELETE FROM discover_cover WHERE fetched_at < ?", (now - 30 * 86400,))  # stay a few MB
        # CRCs of files whose release is gone (removed, or moved outside SceneShelf)
        folders = {row["path"] for row in self.db.query("SELECT path FROM releases")}
        stale = []
        for (path,) in self.db.execute("SELECT path FROM crc_cache"):
            parents = Path(path).parents
            if not any(str(parents[i]) in folders for i in range(min(3, len(parents) - 1))):
                stale.append((path,))
        with self.db.tx() as conn:
            conn.executemany("DELETE FROM crc_cache WHERE path=?", stale)
        self.db.execute("PRAGMA optimize")
        return _("removed %(events)s old log entries, %(jobs)s old jobs and %(stale)s stale CRCs",
                 events=events, jobs=jobs, stale=len(stale))

    def _after_transfer(self, plan: organize.Plan, op: str) -> None:
        self._carry_crc_cache(plan.src, plan.dst, copy=op in ("hardlink", "copy"))
        if op in ("hardlink", "copy"):
            # The inbox row stays for the seeding copy; the library gets its own row.
            src = self.db.one("SELECT * FROM releases WHERE path=?", (str(plan.src),))
            self.db.execute(
                "INSERT INTO releases(name, path, location, artist, title, grp, year, genre, genre_exact, genre_source, "
                "pretime, pretime_source, files, size, seen_at) SELECT name, ?, 'library', artist, title, grp, year, "
                "genre, genre_exact, genre_source, pretime, pretime_source, files, size, ? FROM releases WHERE path=? "
                "ON CONFLICT(path) DO NOTHING", (str(plan.dst), int(time.time()), str(plan.src)))
            if src:
                self.db.execute("UPDATE releases SET status='imported' WHERE id=?", (src["id"],))
        else:
            self.db.execute("UPDATE releases SET path=?, location='library' WHERE path=?", (str(plan.dst), str(plan.src)))

    # -- duplicates ------------------------------------------------------------------
    STATUS_RANK = {"ok": 0, "repaired": 1, "unverified": 2, "new": 3, "attention": 4, "error": 5}

    def duplicate_key(self, row) -> tuple:
        """Sort key for copies of one release: the healthiest first, then the most complete."""
        return self.STATUS_RANK.get(row["status"], 9), -(row["files"] or 0), -(row["size"] or 0), row["id"]

    def other_copies(self, release_id: int) -> list:
        row = self.db.one("SELECT name FROM releases WHERE id=?", (release_id,))
        if row is None:
            return []
        return self.db.query("SELECT * FROM releases WHERE location='library' AND lower(name)=lower(?) AND id != ? "
                             "ORDER BY path", (row["name"], release_id))

    def trash_copy(self, release_id: int) -> str:
        """Move one copy of a release that is in the library more than once to the trash folder (undo: Sorting)."""
        with self.moving_files(self.PAGE_WAIT):
            row = self.db.one("SELECT * FROM releases WHERE id=?", (release_id,))
            if row is None or row["location"] != "library":
                raise ValueError(_("no such release in the library"))
            others = [Path(r["path"]) for r in self.other_copies(release_id)]
            if not any(p.is_dir() for p in others):
                raise SafetyError(_("this is the only copy in the library; SceneShelf keeps it"))
            folder = Path(row["path"])
            if self._still_seeding(folder):
                raise SafetyError(_("the torrent client still seeds this copy; remove the torrent first"))
            batch = organize.new_batch()
            target = self.fs().to_trash(folder)
            self.db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
                            (batch, "trash", str(folder), str(target), None, int(time.time())))
            self.db.execute("DELETE FROM releases WHERE id=?", (release_id,))
            self.fs().remove_empty_dirs(folder.parent)
            self.event("info", "library", _("duplicate moved to the trash folder: %(folder)s (undo: batch %(batch)s)",
                                            folder=folder, batch=batch),
                       row["name"])
            return batch

    FOREIGN = "SELECT f.id, f.filename, r.id release_id, r.name, r.path FROM findings f JOIN releases r ON r.id=f.release_id " \
              "WHERE f.kind='foreign_folder' AND f.resolved=0 AND r.location='library'"

    def foreign_folders(self) -> list:
        """Folders inside library releases that are no part of them, as the last check found them."""
        return self.db.query(self.FOREIGN + " ORDER BY r.name COLLATE NOCASE, f.filename")

    def stats_foreign(self) -> int:
        """Library releases with at least one folder that is no part of them."""
        return self.db.scalar("SELECT COUNT(DISTINCT release_id) FROM (" + self.FOREIGN + ")") or 0

    def trash_foreign(self, finding_id: int, batch: str | None = None) -> str:
        """Move a folder that is no part of its release, with everything in it, to the trash folder.

        Undo: Sorting → History. Only a direct sub-folder that is still foreign is moved.
        """
        with self.moving_files(self.PAGE_WAIT):
            row = self.db.one(self.FOREIGN + " AND f.id=?", (finding_id,))
            if row is None:
                raise ValueError(_("no such folder in the library"))
            folder = Path(row["path"])
            name = row["filename"].rstrip("/")
            target = folder / name
            if "/" in name or name in ("", ".", "..") or target.is_symlink() or not target.is_dir():
                raise SafetyError(_("%(target)s is not a folder inside the release", target=target))
            if name not in scanner.foreign_dirs(folder):
                raise SafetyError(_("%(name)s looks like a part of the release; SceneShelf leaves it", name=name))
            batch = batch or organize.new_batch()
            trashed = self.fs().to_trash(target)
            self.db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
                            (batch, "trash", str(target), str(trashed), None, int(time.time())))
            self.db.execute("DELETE FROM findings WHERE id=?", (finding_id,))
            files, size = scanner.measure(folder)
            self.db.execute("UPDATE releases SET files=?, size=? WHERE id=?", (files, size, row["release_id"]))
            self.event("info", "library", _("moved %(name)s/ to the trash folder (undo: batch %(batch)s)",
                                            name=name, batch=batch), row["name"])
            return batch

    def trash_all_foreign(self, job: Job) -> str:
        rows = self.foreign_folders()
        batch, moved, problems = organize.new_batch(), 0, 0
        with self.moving_files():  # once for the whole run, not ten seconds per folder
            for i, row in enumerate(rows):
                job.raise_if_cancelled()
                job.progress(i / max(1, len(rows)), f"{row['name']}/{row['filename']}")
                try:
                    self.trash_foreign(row["id"], batch)
                    moved += 1
                except (ValueError, SafetyError, OSError) as exc:
                    problems += 1
                    self.event("warn", "library", _("%(name)s left in place: %(exc)s",
                                                    name=row["filename"], exc=exc), row["name"])
        message = _n("%(n)s folder moved to the trash folder", "%(n)s folders moved to the trash folder", moved)
        if problems:
            message += _(", %(problems)s left in place (see Activity)", problems=problems)
        return message + _("; undo: batch %(batch)s", batch=batch)

    def local_time(self, ts: int) -> datetime:
        """A Unix time in the time zone of the settings (UTC when that one is unknown)."""
        try:
            zone = ZoneInfo(self.settings.timezone)
        except Exception:
            zone = timezone.utc
        return datetime.fromtimestamp(int(ts), timezone.utc).astimezone(zone)

    # -- backups of SceneShelf's own data ---------------------------------------------
    BACKUP_KINDS = {"daily": N_("Daily"), "manual": N_("Made by hand"), "before-restore": N_("Before a restore")}

    def create_backup(self, kind: str = "manual", job: Job | None = None) -> str:
        """Write a backup to /config/db-backups. Daily ones reuse one file per weekday (seven at most)."""
        data, info = backups.build(self.db.path)
        created = self.local_time(info["created"])
        name = (f"sceneshelf-daily-{created.strftime('%a').lower()}.zip" if kind == "daily"
                else f"sceneshelf-{kind}-{created.strftime('%Y%m%d-%H%M%S')}.zip")
        if kind == "daily":  # one per weekday: last week's is replaced, but only by a complete file
            replace_own_file(self.env.db_backup_dir / name, lambda handle: handle.write(data))
        else:  # two in the same second keep both
            stem = name.removesuffix(".zip")
            name = save_under_a_free_name(data, self.env.db_backup_dir,
                                          [name, *(f"{stem}-{n}.zip" for n in range(2, 100))])
        releases = info["tables"].get("releases", 0)
        self.event("info", "backup", _("backup %(name)s written: %(releases)s releases, %(size)s MB",
                                       name=name, releases=releases, size=i18n.decimal(len(data) / 1e6, 1)))
        return _("%(name)s: %(releases)s releases, %(size)s MB",
                 name=name, releases=releases, size=i18n.decimal(len(data) / 1e6, 1))

    def backups(self) -> list[dict]:
        out = []
        for path in self.env.db_backup_dir.glob("sceneshelf-*.zip"):
            entry = {"name": path.name, "size": path.stat().st_size, "created": int(path.stat().st_mtime),
                     "kind": next((label for key, label in self.BACKUP_KINDS.items()
                                   if path.name.startswith(f"sceneshelf-{key}-")), "Other"), "releases": None}
            try:
                info = backups.manifest(path)
                entry["created"], entry["releases"] = info["created"], info["tables"].get("releases")
            except (OSError, backups.BackupError):
                entry["kind"] = "Unreadable"
            out.append(entry)
        return sorted(out, key=lambda e: e["created"], reverse=True)

    def backup_path(self, name: str) -> Path | None:
        """A backup file by name; only plain names of files in the backup folder."""
        if not re.fullmatch(r"sceneshelf-[\w-]+\.zip", name):
            return None
        path = self.env.db_backup_dir / name
        return path if path.is_file() else None

    def restore_backup(self, data: bytes) -> str:
        """Put a backup's data back. The current state is saved as a backup first, so this can be undone."""
        schema = int(self.db.scalar("PRAGMA user_version"))
        info, conn = backups.open_backup(data, schema)
        try:
            theirs = backups.backup_settings(conn)
            library, inbox, srr = theirs.get("library_paths") or [], theirs.get("inbox_paths") or [], \
                theirs.get("srr_folder") or ""
            if not (isinstance(library, list) and isinstance(inbox, list) and isinstance(srr, str)
                    and all(isinstance(p, str) for p in library + inbox)):
                raise backups.BackupError(_("the folder settings in this backup cannot be read"))
            problem = folder_problem(library, inbox, self.env.config_dir, srr, need_library=False)
            if problem:
                raise backups.BackupError(_("the folders in this backup are not safe to use: %(problem)s",
                                            problem=problem))
            busy = [k for k in self.jobs.running() if k not in BULK_KINDS]
            if busy:
                raise backups.BackupError(_("wait until these tasks are done: %(busy)s", busy=', '.join(busy)))
            epoch = self.settings.auth_epoch
            try:
                with self.moving_files(self.PAGE_WAIT):
                    before = self.create_backup("before-restore")
                    restored = backups.restore(self.db, conn)
            except FilesBusy as exc:
                raise backups.BackupError(str(exc).rstrip(".")) from exc
        finally:
            conn.close()
        self.settings_store.reload()  # the restored settings apply at once
        # Logins a password change ended stay ended, whatever the backup's state was.
        self.settings_store.save({"auth_epoch": max(epoch, self.settings.auth_epoch) + 1})
        # The library's pre times come back as they were in the backup: corrected or not, as its
        # state says, so the time fix runs again on exactly what it had not fixed then.
        fixed_from = theirs["_state"].get("cleanup.fix_dump_times")
        if fixed_from is None:
            self.db.execute("DELETE FROM settings WHERE key='_state.cleanup.fix_dump_times'")
        else:
            self.state_set("cleanup.fix_dump_times", fixed_from)
        self.fix_dump_times()
        when = self.local_time(info["created"]).strftime("%Y-%m-%d %H:%M")
        saved = before.split(":")[0]
        self.event("info", "backup", _("restored the backup from %(when)s: %(releases)s releases; the state before it is in "
                                       "%(saved)s",
                                       when=when, releases=restored.get('releases', 0), saved=saved))
        self.jobs.submit("scan", _("Scan folders"), self.scan)  # match the restored list with the disk
        return _("Restored the backup from %(when)s (%(releases)s releases). The state before it is saved as "
                 "%(saved)s.", when=when, releases=restored.get('releases', 0), saved=saved)

    # The PreDB is backed up on its own: it is large, and building it can take months in free mode.
    # Two slots, each new backup replaces the older one; uploaded backups keep their own names.
    PREDB_SLOTS = ("predb-backup-1.zip", "predb-backup-2.zip")
    PREDB_BACKUP_NAME = re.compile(r"predb-[\w-]+\.zip")

    def create_predb_backup(self, job: Job | None = None) -> str:
        if not self.db.scalar("SELECT 1 FROM pre LIMIT 1"):
            return _("skipped: the PreDB is empty")
        slots = [self.env.db_backup_dir / name for name in self.PREDB_SLOTS]
        target = min(slots, key=lambda p: p.stat().st_mtime if p.exists() else -1.0)
        info: dict = {}

        def write(handle) -> None:
            info.update(backups.write_predb(self.db.path, handle, job.progress if job else None))

        size = replace_own_file(target, write)
        pres = info["tables"].get("pre", 0)
        message = _("%(name)s: %(pres)s pres, %(size)s MB", name=target.name, pres=pres, size=i18n.decimal(size / 1e6, 0))
        self.event("info", "backup", _("PreDB backup %(message)s", message=message))
        return message

    def predb_backups(self) -> list[dict]:
        out = []
        for path in self.env.db_backup_dir.glob("predb-*.zip"):
            entry = {"name": path.name, "size": path.stat().st_size, "created": int(path.stat().st_mtime),
                     "pres": None, "kind": N_("Uploaded") if path.name not in self.PREDB_SLOTS else "Backup"}
            try:
                info = backups.read_predb_manifest(path)
                entry["created"], entry["pres"] = info["created"], info["tables"].get("pre")
            except backups.BackupError:
                entry["kind"] = "Unreadable"
            out.append(entry)
        return sorted(out, key=lambda e: e["created"], reverse=True)

    def predb_backup_path(self, name: str) -> Path | None:
        if not self.PREDB_BACKUP_NAME.fullmatch(name):
            return None
        path = self.env.db_backup_dir / name
        return path if path.is_file() else None

    def restore_predb_backup(self, path: Path, job: Job | None = None) -> str:
        """Add a PreDB backup's pres, nukes and file lists to the PreDB; nothing is removed."""
        schema = int(self.db.scalar("PRAGMA user_version"))
        top = int(self.db.scalar("SELECT MAX(id) FROM pre") or 0)
        gained = backups.merge_predb(self.db, path, schema, job.progress if job else None)
        self.pre.fix_times()  # an older backup brings uncorrected times back; first, or twins seem hours apart
        self.merge_pre_twins(top)  # the backup's rows came in without the twin check
        if gained.get("pre_file"):
            self.state_set("files.releases", int(self.db.scalar(
                "SELECT COUNT(*) FROM (SELECT DISTINCT predb_id FROM pre_file)") or 0))
        message = (_("%(pres)s pres, %(nukes)s nuke entries and %(files)s file list entries added from "
                     "%(name)s",
                     pres=gained.get('pre', 0), nukes=gained.get('pre_nuke', 0),
                     files=gained.get('pre_file', 0), name=path.name))
        self.event("info", "backup", message)
        self.ensure_search_index()  # a ready index took the new rows in through its triggers
        return message

    def undo(self, batch: str) -> list[str]:
        with self.moving_files(self.PAGE_WAIT):
            problems = organize.Mover(self.db, self.fs(), self.torrent_client(), self.env.backup_dir).undo(batch)
        self.scan()
        self._check_undone_repairs(batch)
        self.event("info", "sort", _n("undo %(batch)s: %(n)s problem", "undo %(batch)s: %(n)s problems", len(problems), batch=batch))
        return problems

    def _check_undone_repairs(self, batch: str) -> None:
        """A release whose repair was undone is damaged again: check it anew, without repairing it at once.
        An SRR in the release folder says nothing about the release, and a check would only renew it."""
        undone = self.db.query("SELECT dst FROM journal WHERE batch=? AND undone=1 AND op IN ('replace','retag') "
                               "AND dst NOT LIKE '%.srr'", (batch,))
        for folder in {str(p) for row in undone for p in Path(row["dst"]).parents}:  # the file may be in CD1/
            row = self.db.one("SELECT id, name FROM releases WHERE path=?", (folder,))
            if row is None:
                continue
            self.db.execute("UPDATE releases SET status='new', status_detail=NULL, checked_at=NULL WHERE id=?", (row["id"],))
            self.jobs.submit("check-one", _("Check %(name)s", name=row["name"]),
                             lambda job, release_id=row["id"]: (self.check_release(release_id, apply_repairs=False),
                                                                _("checked"))[-1], key=str(row["id"]))

    # -- inbox ---------------------------------------------------------------------
    def import_folder(self, folder: Path, job: Job | None = None, approved: bool = False) -> str:
        """Check, enrich and sort one finished download from the inbox.

        ``approved``: you said it is complete, although there is nothing to compare it with. A library
        copy with damaged audio, or one you want a new copy of, is replaced by a download that checks out.
        """
        with self._inbox_lock:
            s = self.settings
            if not folder.is_dir():
                return "gone"
            name = folder.name
            row = self.db.one("SELECT id, status FROM releases WHERE path=?", (str(folder),))
            if row is None:
                scanner.sync(self.db, s.inbox_paths, "inbox")
                row = self.db.one("SELECT id, status FROM releases WHERE path=?", (str(folder),))
            if row is None:
                return _("not a release folder")
            # A copy the scan has just found may be damaged without a finding yet.
            for copy in self.db.query("SELECT id FROM releases WHERE location='library' AND checked_at IS NULL "
                                      "AND name=? COLLATE NOCASE", (name,)):
                try:
                    self.check_release(copy["id"], apply_repairs=False)
                except OSError as exc:  # an unreadable copy must not stop the import of everything else
                    log.warning("library copy of %s not checked: %s", name, exc)
            copies = self.db.query(
                "SELECT id, path, EXISTS(SELECT 1 FROM findings WHERE release_id=releases.id AND action='redownload' "
                "AND resolved=0) AS damaged FROM releases WHERE location='library' AND name=? COLLATE NOCASE", (name,))
            replace = bool(copies) and (all(c["damaged"] for c in copies) or bool(
                self.db.one("SELECT 1 FROM wanted WHERE name=? AND renew=1", (name,))))
            if row["status"] == "imported" and not replace:
                return _("already imported")
            if copies and not replace:
                self.db.execute("UPDATE releases SET status='imported', status_detail=? WHERE id=?",
                                (_("already in the library"), row["id"]))
                return _("already in the library")
            self.enrich_release(row["id"])
            result = self.check_release(row["id"], apply_repairs=False, verify_audio=replace)
            if not organize.sortable_name(name):
                message = _("kept: not a scene release name")
                self.db.execute("UPDATE releases SET status_detail=? WHERE id=?", (message, row["id"]))
                return message
            broken = result is not None and any(f.action == "redownload" for f in result.findings)
            unproven = result is None or result.unproven
            if replace and (message := self._replace_refusal(folder, result, copies)):
                self.db.execute("UPDATE releases SET status_detail=? WHERE id=?", (message, row["id"]))
                self.event("warn", "inbox", message, name)
                return message
            if s.inbox_require_complete and broken:
                self.event("warn", "inbox", _("incomplete or damaged audio; not imported yet"), name)
                return "incomplete"
            if s.inbox_require_complete and unproven and not approved:
                message = _("not every track can be checked (no SFV, not on srrdb); import it by hand when it is complete")
                self.db.execute("UPDATE releases SET status_detail=? WHERE id=?", (message, row["id"]))
                self.event("warn", "inbox", message, name)
                return message
            plans = self.plan([row["id"]], location="inbox")
            batch = organize.new_batch()
            with self.moving_files():
                if replace:
                    try:
                        self._make_room([Path(c["path"]) for c in copies], batch)
                    except (OSError, SafetyError) as exc:
                        message = _("the library copy was not replaced: %(exc)s", exc=exc)
                        self.event("error", "inbox", message, name)
                        return message + self._put_back(batch, name)
                message = self.apply_plans(plans, job, from_inbox=True, batch=batch)
                lib = self.db.one("SELECT id FROM releases WHERE location='library' AND name=? COLLATE NOCASE", (name,))
                if lib is None:
                    return message + (self._put_back(batch, name) if replace else "")
            if replace:
                self.event("info", "inbox", _("the library copy was replaced; the old one is in the trash folder "
                                              "(undo: batch %(batch)s)", batch=batch), name)
            # Repairs happen on the library copy, never on the seeding download.
            result = self.check_release(lib["id"])
            if result and any(f.action == "redownload" for f in result.findings):
                return message  # still wanted
            refresh = self.db.execute("UPDATE wanted SET state='done', renew=0, updated_at=? WHERE name=? COLLATE NOCASE",
                                      (int(time.time()), name))
            if refresh.rowcount:
                self.event("info", "missing", _("wanted release arrived"), name)
            return message

    def _replace_refusal(self, folder: Path, result: CheckResult | None, copies: list) -> str:
        """Why a download may not replace the library copies; empty when every track of it matches its checksum
        and none is missing."""
        if result is None or result.unproven or any(
                f.action in ("redownload", "retag")
                or f.kind == "unknown_file" and Path(f.filename).suffix.lower() in scanner.AUDIO_EXTS
                for f in result.findings):
            return _("this download does not check out, so nothing in the library was replaced")
        # Without srrdb the download's own SFV says what belongs to it, and half a download may have only
        # half of the SFVs: every track the library has, or knows to be missing, must be there.
        known = {r["filename"].lower() for c in copies for r in self.db.query(
            "SELECT filename FROM findings WHERE release_id=? AND action='redownload'", (c["id"],))}
        for copy in copies:
            path = Path(copy["path"])
            foreign = {d.lower() for d in scanner.foreign_dirs(path)}
            known |= {key for key in HealthChecker.local_files(path)
                      if Path(key).suffix in scanner.AUDIO_EXTS and key.split("/", 1)[0] not in foreign}
        if known <= HealthChecker.local_files(folder).keys():
            return ""
        return _("the library copy has tracks this download lacks, so nothing was replaced; to import it anyway, "
                 "move the library copy out of the library folder yourself first")

    def _put_back(self, batch: str, name: str) -> str:
        """Undo a replacement that failed: the old copy is better than none. Returns a warning when it is not back."""
        if self.db.one("SELECT 1 FROM journal WHERE batch=? AND op='client' AND undone=0", (batch,)):
            problems = [_("the torrent client may still move the new copy there; undo later, or remove the torrent in the "
                          "client first")]
            # When that copy arrives it ends the search. Until then the library lacks the release anyway.
            self.db.execute("UPDATE wanted SET renew=0 WHERE name=? COLLATE NOCASE", (name,))
        else:
            problems = self.undo(batch)
        if not problems:
            return ""
        message = _("the old copy is in the trash folder, not in the library: %(problems)s (undo: batch %(batch)s)",
                    problems="; ".join(problems), batch=batch)
        self.event("error", "inbox", message, name)
        return f"; {message}"

    def _make_room(self, folders: list[Path], batch: str) -> None:
        """Move library copies to the trash folder, as part of the import that replaces them."""
        if not self.library_available():
            raise SafetyError(_("the library folder is missing or empty"))
        if any(self._still_seeding(folder) for folder in folders):
            raise SafetyError(_("the torrent client still seeds this copy; remove the torrent first"))
        for folder in folders:
            target = self.fs().to_trash(folder)
            self.db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
                            (batch, "trash", str(folder), str(target), None, int(time.time())))
            self.db.execute("DELETE FROM releases WHERE path=?", (str(folder),))

    def import_inbox(self, job: Job) -> str:
        s = self.settings
        scanner.sync(self.db, s.inbox_paths, "inbox")
        rows = self.db.query("SELECT path FROM releases WHERE location='inbox' AND status NOT IN ('imported')")
        results = []
        for index, row in enumerate(rows):
            job.progress(index / max(1, len(rows)), Path(row["path"]).name)
            results.append(self.import_folder(Path(row["path"]), None))
        if rows:
            self.check_requests(network=False)  # a scene release that arrived ends its request at once
        return _("%(n)s inbox folders processed", n=len(rows))

    # -- missing releases ----------------------------------------------------------
    def rules(self) -> list[Rule]:
        return [Rule.from_row(r) for r in self.db.query("SELECT * FROM rules ORDER BY name COLLATE NOCASE")]

    def report(self, rule_id: int) -> MissingReport | None:
        row = self.db.one("SELECT * FROM rules WHERE id=?", (rule_id,))
        return find_missing(self.db, Rule.from_row(row)) if row else None

    def rule_numbers(self, rule: Rule) -> dict:
        """How complete a watch rule is, for the pages that list all rules: kept, because comparing takes seconds."""
        def count() -> dict:
            report = find_missing(self.db, rule)
            return {"owned": report.owned, "total": report.total, "missing": len(report.missing),
                    "unknown_genre": report.unknown_genre, "coverage": report.coverage}
        shape = [KEPT_SHAPE, rule.genre, rule.match_mode, rule.sections, rule.date_from, rule.date_to, rule.exclude,
                 rule.include_nuked, rule.skip_dupes]
        return {"rule": rule, "problem": rule.problem(), **self.kept(f"rule.{rule.id}", count, shape)}

    def refresh_missing(self, job: Job) -> str:
        self.nfodbru_for_rules(job)  # only fills the PreDB, so it needs no library
        if not self.library_available():
            # Otherwise an unmounted share would make every owned release look missing.
            self.event("error", "missing", _("library folder missing or empty; wanted list not touched"))
            return _("skipped: the library folder is missing or empty")
        added = done = 0
        for rule in self.rules():
            if not rule.enabled:
                continue
            job.progress(0.1, rule.name)
            report = find_missing(self.db, rule)
            a, d = refresh_wanted(self.db, report)
            added, done = added + a, done + d
            if rule.auto_grab != "off":
                self.auto_grab(rule, job)
        self.event("info", "missing", _("wanted list: %(added)s new, %(done)s arrived", added=added, done=done))
        return _("%(added)s new wanted, %(done)s arrived", added=added, done=done)

    def nfodbru_for_rules(self, job: Job) -> None:
        """Without a predataba.se key, read the genres the watch rules need from nfodb.ru.

        The site no longer changes, so every genre is read once; a stopped run goes on
        at the page where it stopped.
        """
        s = self.settings
        rules = [r for r in self.rules() if r.enabled and r.genre]
        if not s.nfodbru_enabled or s.predatabase_key or not rules:
            return
        client = NfodbRu()
        try:
            site = client.genres()
        except Exception as exc:
            self.event("warn", "predb", _("nfodb.ru is not reachable: %(exc)s", exc=exc))
            return
        wanted = {gid: name for name, gid in site.items()
                  if any(genres.matches(genres.normalize(name), r.genre, r.match_mode) for r in rules)}
        for gid, name in sorted(wanted.items()):
            key = f"nfodbru.genre.{gid}"
            state = self.state_get(key) or {"page": 0, "done": False}
            if state["done"]:
                continue
            page, known, new = state["page"], 0, 0
            try:
                while True:
                    entries = client.genre_page(gid, page + 1)
                    if not entries:
                        break
                    with self.db.tx():
                        k, n = self.pre.merge_nfodbru(entries)
                    page, known, new = page + 1, known + k, new + n
                    self.state_set(key, {"page": page, "done": False})
                    job.progress(0.05, _("%(name)s from nfodb.ru: page %(page)s, %(new)s releases",
                                         name=name, page=page, new=known + new))
                    if len(entries) < nfodbru.PER_PAGE:
                        break
            except Exception as exc:
                self.event("warn", "predb", _("nfodb.ru stopped at page %(page)s of %(name)s: %(exc)s; the next run goes on there",
                                              page=page + 1, name=name, exc=exc))
                continue
            self.state_set(key, {"page": page, "done": True})
            self.event("info", "predb", _("%(name)s from nfodb.ru: %(new)s new releases, %(known)s known ones got a genre",
                                          name=name, new=new, known=known))

    def grabs_today(self) -> int:
        start = int(time.time()) - 86400
        return int(self.db.scalar("SELECT COUNT(*) FROM wanted WHERE state IN ('grabbed','done') AND last_try>?",
                                  (start,)) or 0)

    def grab_usenet(self, name: str) -> str:
        """Search the indexers for a release and send it to the downloader: the job's message."""
        indexer = self.send_to_usenet(name)
        return _("sent via %(name)s", name=indexer) if indexer else _("not found")

    def send_to_usenet(self, name: str) -> str | None:
        """The indexer whose NZB went to the downloader, or None when no indexer has the release."""
        s = self.settings
        downloader = usenet.make_downloader(s)
        indexers = usenet.make_indexers(s)
        if downloader is None or not indexers:
            raise RuntimeError(_("set up a Newznab indexer and SABnzbd or NZBGet first"))
        now = int(time.time())
        for indexer in indexers:
            try:
                hit = indexer.find_exact(name)
            except Exception as exc:
                self.event("warn", "usenet", f"{indexer.name}: {exc}", name)
                continue
            if hit:
                downloader.add_url(hit.url, name)
                self.db.execute("INSERT INTO wanted(name, state, attempts, last_try, note, updated_at) "
                                "VALUES(?,?,1,?,?,?) ON CONFLICT(name) DO UPDATE SET state='grabbed', "
                                "attempts=attempts+1, last_try=excluded.last_try, note=excluded.note, "
                                "updated_at=excluded.updated_at", (name, "grabbed", now, _("via %(name)s",
                                                                                           name=indexer.name), now))
                self.event("info", "usenet", _("sent to the downloader via %(name)s", name=indexer.name), name)
                return indexer.name
        self.db.execute("UPDATE wanted SET attempts=attempts+1, last_try=?, note=?, updated_at=? "
                        "WHERE name=?", (now, _("not found on Usenet"), now, name))
        return None

    def auto_grab(self, rule: Rule, job: Job) -> None:
        if rule.auto_grab != "usenet":
            return  # Soulseek results need a human eye; only offered in the UI
        limit = self.settings.grab_daily_limit - self.grabs_today()
        retry_after = int(time.time()) - 3 * 86400
        rows = self.db.query("SELECT name FROM wanted WHERE rule_id=? AND state='wanted' AND attempts<5 "
                             "AND (last_try IS NULL OR last_try<?) ORDER BY id LIMIT ?",
                             (rule.id, retry_after, max(0, limit)))
        for row in rows:
            job.progress(0.5, _("searching %(name)s", name=row['name']))
            try:
                self.grab_usenet(row["name"])
            except Exception as exc:
                self.event("error", "usenet", str(exc), row["name"])
                break

    def slskd(self):
        return slskd_mod.make_slskd(self.settings)

    # -- requests ------------------------------------------------------------------
    def add_request(self, artist: str, title: str = "", source: str = "both", fmt: str = "MP3",
                    keep_scene: bool = True, exact: str = "") -> int:
        """A new request. With ``exact`` (a scene release name) only that release counts; it sets artist,
        album and format itself."""
        exact = reqs.exact_release_name(exact)
        if exact:
            parsed = names_mod.parse(exact)
            artist, title, keep_scene = parsed.artist, parsed.title, False
            fmt = "FLAC" if reqs.is_flac(exact) else "MP3"
            if self.db.one("SELECT 1 FROM releases WHERE location='library' AND name=? COLLATE NOCASE", (exact,)):
                raise ValueError(_("%(name)s is already in your library", name=exact))
        artist, title = artist.strip(), title.strip()
        if not artist:
            raise ValueError(_("a request needs an artist or a scene release name"))
        for other in reqs.open_requests(self.db):
            if exact or other.exact_name:
                if exact and other.exact_name and exact.lower() == other.exact_name.lower():
                    raise ValueError(_("%(request)s is already requested", request=exact))
            elif reqs.same_artist(artist, other.artist) and fold_name(title) == fold_name(other.title or ""):
                raise ValueError(_("%(request)s is already requested", request=f"{artist} - {title or _('the next album')}"))
        source = source if source in reqs.SOURCES else "both"
        fmt = fmt.upper() if fmt.upper() in reqs.FORMATS else "MP3"
        now = int(time.time())
        cur = self.db.execute("INSERT INTO requests(artist, title, source, format, keep_scene, exact_name, created_at, "
                              "updated_at) VALUES(?,?,?,?,?,?,?,?)",
                              (artist, title or None, source, fmt, int(keep_scene), exact or None, now, now))
        self.event("info", "requests", _("new request: %(request)s",
                                         request=exact or f"{artist} - {title or _('the next album')}"))
        return int(cur.lastrowid)

    def check_requests(self, job: Job | None = None, network: bool = True) -> str:
        """Look after every open request. Without ``network`` only the library is looked at (after an import)."""
        open_ = reqs.open_requests(self.db)
        done = 0
        for index, req in enumerate(open_):
            if job:
                job.raise_if_cancelled()
                job.progress(index / max(1, len(open_)), f"{req.artist} - {req.album or _('the next album')}")
            try:
                done += self._check_request(req, network) == "done"
            except FilesBusy:  # a sort or import is moving files: the next round tries again
                reqs.update(self.db, req.id, note=_("waits until SceneShelf has finished moving files"))
            except Exception as exc:  # one request must never stop the others
                log.exception("request %s", req.id)
                reqs.update(self.db, req.id, note=http.redact(_("error: %(exc)s", exc=exc)))
                self.event("error", "requests", f"{req.artist} - {req.album or _('the next album')}: {exc}")
        return _n("%(n)s open request looked at, %(done)s done", "%(n)s open requests looked at, %(done)s done",
                  len(open_), done=done)

    def _check_request(self, req: reqs.AlbumRequest, network: bool) -> str:
        label = req.exact_name or f"{req.artist} - {req.album or _('the next album')}"
        # 1. The scene release is in the library: done, and the P2P copy makes room.
        scene = reqs.library_scene(self.db, req)
        if scene:
            note = _("the scene release is in the library: %(name)s", name=scene['name'])
            if req.p2p_path and req.keep_scene and Path(req.p2p_path).is_dir():
                batch = self._trash_p2p_copy(Path(req.p2p_path))
                note += _("; the P2P copy went to the trash folder (undo: Sorting, batch %(batch)s)", batch=batch)
            reqs.update(self.db, req.id, state="done", scene_name=scene["name"], note=note)
            self.event("info", "requests", note, label)
            return "done"
        if not network:
            return req.state
        if req.state == "inbox":  # fetched from Soulseek: the inbox import checks it and sorts it in
            row = self.db.one("SELECT status FROM releases WHERE location='inbox' AND name=? COLLATE NOCASE",
                              (req.exact_name,))
            if row and row["status"] in ("attention", "error"):
                reqs.update(self.db, req.id, note=_("the check found damaged or missing files: see the inbox"))
            elif row and row["status"] == "unverified":
                reqs.update(self.db, req.id, note=_("downloaded; it waits in the inbox for your OK"))
            return req.state
        now = int(time.time())
        due = not req.searched_at or now - req.searched_at >= reqs.SEARCH_EVERY
        # 2. The scene: the pre shows up in the PreDB, Usenet fetches it.
        if req.state == "scene-grabbed" and req.searched_at and now - req.searched_at > 2 * 86400:
            reqs.update(self.db, req.id, state="p2p" if req.p2p_path else "scene-found",
                        note=_("Usenet did not deliver within two days; SceneShelf tries again"))
            req = reqs.load(self.db, req.id)
            due = True
        if req.wants_scene and req.state != "scene-grabbed":
            if req.exact_name:  # searched for by name, whether the PreDB knows it or not
                pre = {"name": req.scene_name or req.exact_name}
            else:
                pre = reqs.find_scene(self.db, req) if not req.scene_name else {"name": req.scene_name}
            fresh = False
            if pre:
                found = names_mod.parse(pre["name"]).title
                if not req.scene_name:
                    fresh = True
                    news = (_("looking for %(name)s", name=pre["name"]) if req.exact_name
                            else _("the pre is out: %(name)s", name=pre["name"]))
                    self.db.execute("INSERT OR IGNORE INTO wanted(name, state, note, updated_at) VALUES(?,?,?,?)",
                                    (pre["name"], "wanted", _("requested"), now))
                    reqs.update(self.db, req.id, scene_name=pre["name"], found_title=req.found_title or found,
                                state="scene-found" if req.state in ("waiting", "choose") else req.state, note=news)
                    self.event("info", "requests", news, label)
                    req = reqs.load(self.db, req.id)
                if req.state == "p2p-loading":
                    pass  # the Soulseek download came first; Usenet gets its turn once it is in the library
                elif usenet.make_downloader(self.settings) and usenet.make_indexers(self.settings):
                    if due or fresh:
                        if self.send_to_usenet(req.scene_name):
                            reqs.update(self.db, req.id, state="scene-grabbed", searched_at=now,
                                        note=_("sent to the Usenet downloader: %(name)s",
                                               name=req.scene_name))
                            return "scene-grabbed"
                        reqs.update(self.db, req.id, searched_at=now,
                                    note=_("no Usenet indexer has %(name)s yet", name=req.scene_name) if req.exact_name else
                                    _("the pre is out (%(name)s), but no Usenet indexer has it yet",
                                      name=req.scene_name))
                elif req.state == "scene-found":
                    reqs.update(self.db, req.id, note=_("%(name)s is on the wanted list, fetch it by hand (no Usenet set up)",
                                                        name=req.scene_name) if req.exact_name else
                                _("the pre is out (%(name)s); it is on the wanted list, fetch it by hand (no Usenet set "
                                  "up)", name=req.scene_name))
            if not pre and req.state == "waiting" and req.note is None:
                reqs.update(self.db, req.id, note=_("no pre in the PreDB yet"))
        # 3. P2P through Soulseek: a download running, or time to search.
        if not req.wants_p2p or req.p2p_path or req.state == "scene-grabbed":
            return req.state
        client = self.slskd()
        if client is None:
            if req.source == "p2p":
                reqs.update(self.db, req.id, note=_("set up slskd under Settings → Download Clients"))
            return req.state
        if req.state == "p2p-loading":
            return self._follow_p2p_download(req, client, label)
        if not due:
            return req.state
        reqs.update(self.db, req.id, searched_at=now)
        if req.exact_name:
            return self._search_exact_p2p(req, client)
        album = None
        if not req.album or req.tracks is None:
            album = self._itunes_album(req)
            if album:
                reqs.update(self.db, req.id, found_title=req.found_title or album["title"],
                            tracks=album["tracks"] or 0, released=album["released"])
            elif req.album:
                reqs.update(self.db, req.id, tracks=0)  # Apple does not know it: do without a track count
            req = reqs.load(self.db, req.id)
        if not req.album:
            reqs.update(self.db, req.id, note=_("no title yet: neither the PreDB nor iTunes knows a new album"))
            return req.state
        today = self.local_time(now).strftime("%Y-%m-%d")
        if req.released and req.released > today:
            reqs.update(self.db, req.id, note=_("%(album)s comes out on %(released)s",
                                                album=req.album, released=req.released))
            return req.state
        candidates = client.find(req.artist, req.album, req.tracks or None)
        pick, plausible = reqs.pick_folder(candidates, req.artist, req.album, req.format, req.tracks or None)
        if pick is None:
            if plausible:
                reqs.update(self.db, req.id, state="choose",
                            note=_n("%(n)s folder on Soulseek, not sure enough to take without asking: choose one",
                                    "%(n)s folders on Soulseek, none sure enough to take without asking: choose one",
                                    plausible))
            else:
                reqs.update(self.db, req.id, note=_("%(name)s is not on Soulseek yet", name=req.album))
            return req.state
        self.start_p2p_download(req.id, pick)
        return "p2p-loading"

    def _search_exact_p2p(self, req: reqs.AlbumRequest, client) -> str:
        """Soulseek, for one exact release: only a folder of exactly that name, never a guess."""
        pick, same = reqs.pick_exact(client.find_release(req.exact_name), req.exact_name)
        if pick is None:
            reqs.update(self.db, req.id, note=_("%(name)s is on Soulseek, but only with locked or no music files",
                                                name=req.exact_name) if same else _("%(name)s is not on Soulseek yet",
                                                                     name=req.exact_name))
            return req.state
        self.start_p2p_download(req.id, pick)
        return "p2p-loading"

    def start_p2p_download(self, request_id: int, candidate) -> None:
        """Queue a Soulseek folder in slskd for a request (picked by SceneShelf or by you)."""
        client = self.slskd()
        if client is None:
            raise RuntimeError(_("set up slskd under Settings → Download Clients"))
        client.download(candidate)
        reqs.update(self.db, request_id, state="p2p-loading", p2p_user=candidate.username,
                    p2p_folder=candidate.folder, p2p_files=[f["filename"] for f in candidate.files],
                    note=_("downloading from %(user)s: %(folder)s",
                           user=candidate.username, folder=candidate.folder))
        req = reqs.load(self.db, request_id)
        self.event("info", "requests", _("Soulseek download from %(user)s: %(folder)s",
                                         user=candidate.username, folder=candidate.folder),
                   req.exact_name or f"{req.artist} - {req.album}")

    def _follow_p2p_download(self, req: reqs.AlbumRequest, client, label: str) -> str:
        state, progress = reqs.transfer_state(client.transfers(req.p2p_user), req.p2p_files)
        if state == "running":
            reqs.update(self.db, req.id, note=_("downloading from %(user)s: %(progress)s",
                                                user=req.p2p_user, progress=f"{progress:.0%}"))
            return req.state
        if state == "failed":
            reqs.update(self.db, req.id, state="waiting", p2p_user=None, p2p_folder=None, p2p_files=[],
                        note=_("the download from %(user)s failed; SceneShelf searches again later",
                               user=req.p2p_user))
            self.event("warn", "requests", _("Soulseek download from %(user)s failed", user=req.p2p_user), label)
            return "waiting"
        folder = reqs.local_folder(self.settings.inbox_paths, req.p2p_folder, req.p2p_files)
        if folder is None:
            if state == "gone":
                reqs.update(self.db, req.id, state="waiting", p2p_user=None, p2p_folder=None, p2p_files=[],
                            note=_("slskd no longer knows the download, and its folder is not in the inbox"))
                return "waiting"
            reqs.update(self.db, req.id, note=_("downloaded, but the folder is not in the inbox: slskd's download folder has to be one of "
                                                "the inbox folders"))
            return req.state
        if req.exact_name:  # the scene release itself: checked and sorted in like any other
            reqs.update(self.db, req.id, state="inbox", p2p_path=None,
                        note=_("downloaded from %(user)s; the inbox import checks it and sorts it in",
                               user=req.p2p_user))
            self.event("info", "requests", _("downloaded from Soulseek into the inbox: %(folder)s", folder=folder), label)
            return "inbox"
        return self._import_p2p(req, folder, label)

    def _import_p2p(self, req: reqs.AlbumRequest, folder: Path, label: str) -> str:
        with self.moving_files(self.PAGE_WAIT):
            if not self.library_available():
                reqs.update(self.db, req.id, note=_("downloaded; the library folder is missing, so it waits in the inbox"))
                return req.state
            year = int(req.released[:4]) if req.released else self.local_time(req.created_at).year
            dst = reqs.p2p_target(Path(self.settings.library_paths[0]), req.artist, req.album, year)
            mode = self.settings.transfer_mode if self.settings.transfer_mode != "client" else "auto"
            mover = organize.Mover(self.db, self.fs(), None, self.env.backup_dir)
            batch = organize.new_batch()
            op = mover.transfer(organize.Plan(None, dst.name, folder, dst), mode, batch, from_inbox=True)
            files, size = scanner.measure(dst)
            now = int(time.time())
            self.db.execute(
                "INSERT INTO releases(name, path, location, artist, title, year, files, size, status, status_detail, "
                "origin, checked_at, seen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
                "origin='p2p', status='p2p'", (dst.name, str(dst), "library", req.artist, req.album, year, files, size,
                                              "p2p", _("P2P copy from Soulseek"), "p2p", now, now))
            if op == "move":
                self.db.execute("DELETE FROM releases WHERE path=?", (str(folder),))
            else:
                self.db.execute("UPDATE releases SET status='imported', status_detail=? "
                                "WHERE path=?", (_("P2P copy in the library"), str(folder)))
            finished = req.source == "p2p" or not req.keep_scene or not req.wants_scene
            note = _("P2P copy in the library: %(dst)s", dst=dst) + ("" if finished else
                                                        _("; it goes to the trash folder when the scene release arrives"))
            reqs.update(self.db, req.id, state="done" if finished else "p2p", p2p_path=str(dst), note=note)
            self.event("info", "requests", note, label)
            return "done" if finished else "p2p"

    def _trash_p2p_copy(self, folder: Path) -> str:
        with self.moving_files(self.PAGE_WAIT):
            batch = organize.new_batch()
            trashed = self.fs().to_trash(folder)
            self.db.execute("INSERT INTO journal(batch, op, src, dst, backup, created_at) VALUES(?,?,?,?,?,?)",
                            (batch, "trash", str(folder), str(trashed), None, int(time.time())))
            self.db.execute("DELETE FROM releases WHERE path=?", (str(folder),))
            self.fs().remove_empty_dirs(folder.parent)
            return batch

    def _itunes_album(self, req: reqs.AlbumRequest) -> dict | None:
        """Title, track count and release date from Apple's iTunes search (no key; small labels publish there)."""
        from .sources import http
        from .sources.discover import ITUNES
        try:
            with http.client() as client:
                response = client.get(ITUNES, params={"term": req.artist, "entity": "album",
                                                      "attribute": "artistTerm", "limit": 200})
            results = response.json().get("results", []) if response.status_code == 200 else []
        except Exception as exc:  # Apple is a help, not a must
            log.info("iTunes lookup for %s: %s", req.artist, exc)
            return None
        return reqs.pick_itunes(results, req.artist, req.album, req.since)

    # -- pre database ----------------------------------------------------------------
    def _dump_checkpoint(self, kind: str, path: Path) -> tuple[int, Callable[[int], None], Callable[[], None]]:
        """Where an earlier import of this very file stopped, and how to record progress."""
        stat = path.stat()
        key = f"import.{kind}.{path}"
        mark = {"size": stat.st_size, "mtime": int(stat.st_mtime)}
        saved = self.state_get(key) or {}
        start = saved.get("offset", 0) if isinstance(saved, dict) and all(saved.get(k) == v for k, v in mark.items()) else 0
        return (start, lambda offset: self.state_set(key, {**mark, "offset": offset}),
                lambda: self.db.execute("DELETE FROM settings WHERE key=?", (f"_state.{key}",)))

    def import_predb_dump(self, path: Path, job: Job) -> str:
        sections = {s.upper() for s in self.settings.predb_sections}
        start, save, done = self._dump_checkpoint("predb", path)
        if start:
            self.event("info", "predb", _("continuing the import of %(name)s where it stopped", name=path.name))
        count = self.pre.import_predb_dump(path, sections, lambda f, m: job.progress(f, m), start, save,
                                           field_genres=self.settings.genre_from_pre_field)
        done()
        self._sync_from_the_dumps_end(sections)
        self.event("info", "predb", _("imported %(count)s releases from %(name)s", count=count, name=path.name))
        return _("%(count)s releases imported", count=count)

    DUMP_GAP_DAYS = 90
    # Where predataba.se puts music pres that came without a section (its spelling).
    LOOSE_SECTIONS = ("UNCATAGORIZED", "NUKE", "PRE")

    def _sync_from_the_dumps_end(self, sections: set[str]) -> None:
        """Let the next predataba.se sync start where the dump ends: earlier syncs began later than that."""
        now = int(time.time())
        newest = self.db.scalar("SELECT MAX(pretime) FROM pre WHERE source='dump' AND pretime <= ?", (now,))
        if not newest:
            return
        start = max(newest, now - self.DUMP_GAP_DAYS * 86400)
        for section in (*sections, *self.LOOSE_SECTIONS):
            key = f"predatabase_latest.{section}"
            if start < int(self.state_get(key) or now):
                self.state_set(key, start)

    def import_old_pres(self, path: Path, job: Job) -> str:
        """Fill the PreDB's gaps from an older dump or day list."""
        sections = {s.upper() for s in self.settings.predb_sections}
        start, save, done = self._dump_checkpoint("oldpre", path)
        if start:
            self.event("info", "predb", _("continuing the import of %(name)s where it stopped", name=path.name))
        read, added = self.pre.import_old_pres(path, sections, lambda f, m: job.progress(f, m), start, save)
        done()
        self.merge_pre_twins(0)  # an older list may name pres without their brackets
        message = _("%(name)s: %(read)s music pres read, %(added)s of them were missing and are added",
                    name=path.name, read=read, added=added)
        self.event("info", "predb", message)
        return message

    def import_nzedb(self, path: Path, job: Job) -> str:
        """Add the pres of nZEDb's daily lists and take their exact times."""
        sections = {s.upper() for s in self.settings.predb_sections}
        top = int(self.db.scalar("SELECT MAX(id) FROM pre") or 0)
        read, added, corrected = self.pre.import_nzedb(path, sections, lambda f, m: job.progress(f, m))
        self.merge_pre_twins(top)
        message = _("%(name)s: %(read)s music pres read, %(added)s added, %(corrected)s pre times corrected. Check the "
                    "sorting preview for releases that now belong in another folder.",
                    name=path.name, read=read, added=added, corrected=corrected)
        self.event("info", "predb", message)
        return message

    def import_nfo_dump(self, path: Path, job: Job) -> str:
        start, save, done = self._dump_checkpoint("nfo", path)
        if start:
            self.event("info", "predb", _("continuing the import of %(name)s where it stopped", name=path.name))
        count = self.pre.import_nfo_dump(path, lambda f, m: job.progress(f, m), start, save)
        done()
        self.event("info", "predb", _("read %(count)s genres from %(name)s", count=count, name=path.name))
        return _("%(count)s genres read", count=count)

    def import_files_dump(self, path: Path, job: Job) -> str:
        start, save, done = self._dump_checkpoint("files", path)
        if start:
            self.event("info", "predb", _("continuing the import of %(name)s where it stopped", name=path.name))
        count = self.pre.import_files_dump(path, lambda f, m: job.progress(f, m), start, save)
        done()
        job.progress(0.99, _("counting releases with a file list"))
        self.state_set("files.releases", int(self.db.scalar("SELECT COUNT(*) FROM (SELECT DISTINCT predb_id "
                                                             "FROM pre_file)") or 0))
        self.event("info", "predb", _("read %(count)s file entries from %(name)s; checks no longer need srrdb for the releases it "
                                      "covers", count=count, name=path.name))
        return _("%(count)s file entries read", count=count)

    def import_nuke_dump(self, path: Path, job: Job) -> str:
        count, changed = self.pre.import_nuke_dump(path, lambda f, m: job.progress(f, m))
        self.event("info", "predb", _("read %(count)s nukes, unnukes and deletes from %(name)s; %(changed)s pres changed their "
                                      "nuke state",
                                      count=count, name=path.name, changed=changed))
        return _("%(count)s history entries read, %(changed)s pres updated", count=count, changed=changed)

    def find_nfo(self, name: str, ext_id: str | None = None, folder: Path | None = None,
                 pretime: int | None = None) -> tuple[str | None, str]:
        """The NFO of a release: your own copy, else the one kept from an earlier look, else the first
        good one from predataba.se, predb.net, m2v.ru or nfodb.ru, else the best one found at all.
        Returns (text, where from).

        Some copies are cut short or lost their special characters, so one without a genre or with
        damaged characters does not end the search. For a damaged one even srrdb is asked, whose
        downloads are limited.
        """
        if folder is None:
            row = self.db.one("SELECT path FROM releases WHERE name=? COLLATE NOCASE AND location='library'", (name,))
            folder = Path(row["path"]) if row else None
        if folder is not None and folder.is_dir():
            for path in sorted(p for p in folder.iterdir() if p.suffix.lower() == ".nfo" and p.is_file()):
                return nfo_mod.decode(path.read_bytes()), _("your files")
        kept = self.nfos.get(name)
        if kept and kept[2]:
            return kept[:2]
        found: list[tuple[str, str]] = [kept[:2]] if kept else []
        for text, origin in chain(self._predatabase_nfo(name, ext_id), self.other_nfos(name, pretime, ext_id)):
            if nfo_mod.extract_genre(text) and not nfo_mod.is_damaged(text):
                return text, origin
            found.append((text, origin))
        intact = [copy for copy in found if not nfo_mod.is_damaged(copy[0])]
        if found and not intact:
            intact = list(self._srrdb_nfo(name))
        if intact:
            self.nfos.searched(name)
        return (intact or found or [(None, "")])[0]

    def _srrdb_nfo(self, name: str) -> Iterator[tuple[str, str]]:
        try:
            client = self.srrdb()
            release = client.details(name)
            stored = next((f for f in release.files if f.name.lower().endswith(".nfo")), None) if release else None
            if stored:
                text = nfo_mod.decode(client.download_file(release.name, stored.name))
                yield self.keep_nfo(name, text, "srrdb"), "srrdb"
        except Exception as exc:  # also when the daily limit is reached: the damaged copy is shown then
            log.info("NFO of %s from srrdb: %s", name, exc)

    def keep_nfo(self, name: str, text: str, origin: str) -> str:
        """Keep an NFO that came from the web, unless that is switched off. Returns the text."""
        if self.settings.nfo_store:
            self.nfos.put(name, text, origin)
        return text

    def _predatabase_nfo(self, name: str, ext_id: str | None) -> Iterator[tuple[str, str]]:
        client = self.predatabase()
        if not client.has_key:
            return
        try:
            if not api_ext_id(ext_id):
                entry = client.lookup(name)
                ext_id = entry.ext_id if entry else None
            text = client.nfo(ext_id) if ext_id else None
        except Exception as exc:  # a lookup must never break the page
            log.info("NFO of %s from predataba.se: %s", name, exc)
            return
        if text:
            yield self.keep_nfo(name, text, "predataba.se"), "predataba.se"

    def other_nfos(self, name: str, pretime: int | None = None,
                   ext_id: str | None = None) -> Iterator[tuple[str, str]]:
        """NFOs from the sources after predataba.se, in order: predb.net, m2v.ru (for pres it listed),
        then nfodb.ru (only up to July 2022)."""
        if "predbnet" in self.settings.predb_sources:
            try:
                if data := self.predbnet().nfo_bytes(name):
                    yield self.keep_nfo(name, nfo_mod.decode(data), "predb.net"), "predb.net"
            except Exception as exc:
                log.info("NFO of %s from predb.net: %s", name, exc)
        if self.settings.m2v_enabled and ext_id and ext_id.startswith("m2v:"):
            try:
                if text := M2v().nfo(int(ext_id[4:])):
                    yield self.keep_nfo(name, text, "m2v.ru"), "m2v.ru"
            except Exception as exc:
                log.info("NFO of %s from m2v.ru: %s", name, exc)
        known = bool(ext_id and ext_id.startswith("nfodbru:"))
        if self.settings.nfodbru_enabled and (known or not pretime or pretime < nfodbru.LAST_ADDED):
            # nfodb.ru has no daily limit (srrdb has), but some of its names differ from the scene name.
            try:
                client = NfodbRu()
                hit = None if known else client.find(name)
                site_id = int(ext_id[8:]) if known else hit.site_id if hit else None
                if site_id and (data := client.nfo(site_id)):
                    yield self.keep_nfo(name, nfo_mod.decode(data), "nfodb.ru"), "nfodb.ru"
            except Exception as exc:
                log.info("NFO of %s from nfodb.ru: %s", name, exc)

    def predbnet(self) -> PredbNet:
        if self._predbnet is None:
            self._predbnet = PredbNet()
        return self._predbnet

    def apply_genre_policy(self, job: Job | None = None) -> None:
        """Without "genres from the pre list", drop those genres: they would hide that the NFO genre is missing."""
        if self.settings.genre_from_pre_field:
            return
        top = int(self.db.scalar("SELECT MAX(id) FROM pre") or 0)
        for start in range(0, top, 200_000):  # short writes: other tasks and pages go on
            self.db.execute("UPDATE pre SET genre=NULL, genre_source=NULL WHERE genre_source='predb' AND id>? AND id<=?",
                            (start, start + 200_000))
            if job:
                job.progress(start / top)

    def clean_genres(self) -> None:
        """Once: repair genres that kept HTML entity remnants from NFO art ("9474; Hip-Hop")."""
        if self.state_get("cleanup.genre_entities"):
            return
        bad = "genre GLOB '[0-9]*;*' OR genre LIKE '%&#%' OR genre LIKE '%&amp;%' OR genre LIKE '%&nbsp;%'"
        with self.db.tx() as conn:
            for table in ("pre", "releases"):
                for (old,) in conn.execute(f"SELECT DISTINCT genre FROM {table} WHERE {bad}").fetchall():
                    new = genres.normalize(old)
                    conn.execute(f"UPDATE {table} SET genre=? WHERE genre=?", (new or None, old))
        self.state_set("cleanup.genre_entities", True)

    def ensure_genres_repaired(self) -> None:
        """Once, in the background: clean the stored genres the way NFOs are read now."""
        if not self.state_get("cleanup.genre_spellings_2") and not self.jobs.busy("genre-repair"):
            self.jobs.submit("genre-repair", _("Clean up genre spellings"), self.repair_genres)

    def repair_genres(self, job: Job | None = None) -> str:
        """Run every stored genre through ``genres.normalize`` again: genres read from broken NFO copies
        ("House\\n Label", "Gt; Rap", "Ú House") come out clean, and spellings of one genre become one.

        Each distinct genre is one short write, so the pages stay usable. Where nothing is left
        of a genre, the pre forgets it and its NFO may be read again. Music files are not touched.
        """
        aliases, changed = self.settings.genre_aliases, 0
        for table, column in (("pre", "genre"), ("releases", "genre_exact")):
            values = [row[0] for row in self.db.query(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL")]
            for index, old in enumerate(values):
                if job and index % 50 == 0:
                    job.raise_if_cancelled()
                    job.progress(index / max(1, len(values)) * (0.95 if table == "pre" else 1),
                                 _("%(changed)s pres and releases with a cleaner genre", changed=changed))
                new = genres.normalize(old, aliases)
                if new == old:
                    continue
                if not genres.is_plausible(new[:60]):  # a long list is no reason to forget it
                    new = None
                with self.db.tx() as conn:
                    if new is None and table == "releases":
                        cursor = conn.execute("UPDATE releases SET genre=NULL, genre_exact=NULL, genre_source=NULL "
                                              "WHERE genre_exact=?", (old,))
                    elif new is None:
                        cursor = conn.execute("UPDATE pre SET genre=NULL, genre_source=NULL, nfo_tried=0 WHERE genre=?",
                                              (old,))
                    else:
                        cursor = conn.execute(f"UPDATE {table} SET {column}=? WHERE {column}=?", (new, old))
                    changed += cursor.rowcount
        self.sync_main_genres()
        self.state_set("cleanup.genre_spellings_2", True)
        return _("%(changed)s pres and releases with a cleaner genre", changed=changed)

    def retry_nfo_genres(self) -> None:
        """Once: read the NFO genres again that predataba.se alone could not give, now that more sources follow it."""
        if self.state_get("cleanup.retry_nfo_genres"):
            return
        self.db.execute("UPDATE pre SET nfo_tried=0 WHERE nfo_tried=1 "
                        "AND (genre_source IS NULL OR genre_source='search')")
        self.state_set("cleanup.retry_nfo_genres", True)

    def add_ngp_source(self) -> None:
        """Once: put NGP.re into a pre time order saved before it existed, after predataba.se."""
        if self.state_get("cleanup.add_ngp_source"):
            return
        order = list(self.settings.predb_sources)
        if "ngp" not in order:
            at = order.index("predatabase") + 1 if "predatabase" in order else len(order)
            self.settings_store.save({"predb_sources": order[:at] + ["ngp"] + order[at:]})
        self.state_set("cleanup.add_ngp_source", True)

    def clear_false_times(self) -> None:
        """Once: drop the impossible pre times of an earlier dump import (a new import does it itself)."""
        if self.state_get("cleanup.false_times"):
            return
        if cleared := self.pre.clear_false_times():
            self.event("info", "predb", _("%(count)s pres had an impossible pre time; their date now shows as unknown.",
                                          count=cleared))
        self.state_set("cleanup.false_times", True)

    def file_audiobooks(self) -> None:
        """Once: give the audiobooks that were filed as music their own section."""
        if self.state_get("cleanup.audiobooks"):
            return
        if moved := self.pre.file_audiobooks():
            self.event("info", "predb", _("%(count)s audiobooks moved from the music to a section of their own.", count=moved))
        self.state_set("cleanup.audiobooks", True)

    def fix_dump_times(self) -> None:
        """Turn predataba.se's local-time pre times of 2014 to 2023 into UTC (see predb/timefix.py).

        PreDB rows carry their own mark, so this is cheap once done and also catches rows an older
        PreDB backup brings back. The library's copies are fixed once; the state keeps where that
        started, so a correction reaching further back later fixes only the stretch it added."""
        fixed = self.pre.fix_times()
        done_from = self.state_get("cleanup.fix_dump_times")
        if done_from is True:
            done_from = 1404086400  # 2014-06-30, where the first version started
        until = int(done_from) if done_from else timefix.LAST
        if until <= timefix.FIRST:
            return
        marks = ",".join("?" * len(CORRECTED))
        rows = self.db.query(f"SELECT id, pretime FROM releases WHERE pretime_source IN ({marks}) "
                             "AND pretime >= ? AND pretime < ?", (*CORRECTED, timefix.FIRST, until))
        changed = [(new, row["id"]) for row in rows if (new := timefix.fix(row["pretime"])) != row["pretime"]]
        with self.db.tx() as conn:
            conn.executemany("UPDATE releases SET pretime=? WHERE id=?", changed)
        self.state_set("cleanup.fix_dump_times", timefix.FIRST)
        if fixed or changed:
            self.event("info", "predb", _("Corrected the pre times predataba.se stores in local time: %(fixed)s pres, %(changed)s "
                                          "releases in the library. Check the sorting preview for releases that now belong in another "
                                          "folder.",
                                          fixed=fixed, changed=len(changed)))

    def merge_pre_twins(self, since: int | None = None) -> int:
        """Merge pres a pre list named without their brackets into the pre under the scene's name.
        New pres are matched as they come in; this catches the ones from before, once, and the ones
        a bulk import or a PreDB backup brought in (``since``: the highest id before them)."""
        cursor = int(self.state_get("cleanup.pre_twins_to") or 0)
        merged = self.pre.merge_twin_steps(cursor if since is None else since, lambda reached, _top: (
            self.state_set("cleanup.pre_twins_to", reached) if reached > cursor else None))
        if merged:
            self.event("info", "predb", _("Merged %(merged)s pres that a pre list named without their brackets into the pre under the "
                                          "scene's own name.",
                                          merged=merged))
        return merged

    def _main_genre(self, name: str, exact: str) -> str | None:
        """The genre of an audiobook is its topic ("Crime"), which no music genre stands for."""
        if names_mod.is_audiobook(name, self.db.scalar("SELECT section FROM pre WHERE name=?", (name,))):
            return "Audiobook"
        return genres.main(exact)

    def sync_main_genres(self) -> None:
        """Derive every release's main genre (ID3 list) from its exact genre, also after the list or its rules change."""
        rows = self.db.query("SELECT id, name, genre, genre_exact FROM releases WHERE genre_exact IS NOT NULL")
        changed = [(main, row["id"]) for row in rows
                   if (main := self._main_genre(row["name"], row["genre_exact"])) != row["genre"]]
        if changed:
            with self.db.tx() as conn:
                conn.executemany("UPDATE releases SET genre=? WHERE id=?", changed)

    def build_search_index(self, job: Job) -> str:
        return browse.build_index(self.db, lambda f, m: job.progress(f, m))

    def ensure_search_index(self) -> None:
        """Start building the pre name index if it is not there yet (once, in the background)."""
        if not browse.index_ready(self.db) and not self.jobs.busy("search-index"):
            self.jobs.submit("search-index", _("Build the pre search index"), self.build_search_index)

    # -- after a restart -----------------------------------------------------------
    # Jobs that only read, or that pick up by themselves where they were, start again on their own.
    # Jobs that move, repair or grab do not: after a crash you decide; running them again skips
    # whatever is already done (a moved release is already in its place).
    RESUMABLE = {"predb-import", "nfo-import", "files-import", "oldpre-import", "nzedb-import", "srrdb-recheck", "predb-sync", "scan",
                 "check", "import", "missing", "search-index", "m2v-sync", "m2v-check"}

    def resume_jobs(self) -> list[str]:
        started = []
        for row in self.jobs.interrupted:
            kind, args = row["kind"], json.loads(row["args"] or "{}")
            func = None
            if kind in ("predb-import", "nfo-import", "files-import", "oldpre-import", "nzedb-import") \
                    and args.get("path") \
                    and Path(args["path"]).is_file():
                importer = {"predb-import": self.import_predb_dump, "nfo-import": self.import_nfo_dump,
                            "files-import": self.import_files_dump, "oldpre-import": self.import_old_pres,
                            "nzedb-import": self.import_nzedb}[kind]
                func = (lambda job, p=Path(args["path"]), run=importer: run(p, job))
            elif kind == "predb-sync":
                func = self.sync_predb
            elif kind == "search-index":
                func = self.build_search_index
            elif kind == "m2v-sync":
                func = self.sync_m2v
            elif kind == "m2v-check" and args.get("from") and args.get("to"):
                func = (lambda job, a=args["from"], b=args["to"]: self.check_m2v_range(a, b, job))
            elif kind == "scan":
                func = self.scan
            elif kind == "srrdb-recheck":
                func = self.srrdb_recheck
            elif kind == "missing":
                func = self.refresh_missing
            elif kind == "check":
                if args.get("only_unchecked"):
                    func = lambda job: self.check_all(job, only_unchecked=True)
                else:  # what this run had not reached yet
                    func = lambda job, before=row["created_at"]: self.check_all(job, before=before)
            elif kind == "import" and args.get("folder"):
                if Path(args["folder"]).is_dir():
                    func = lambda job, f=Path(args["folder"]), ok=bool(args.get("approved")): self.import_folder(f, job, ok)
            elif kind == "import":
                func = self.import_inbox
            if func is None:
                if kind not in self.RESUMABLE:
                    self.event("warn", "jobs", _("“%(title)s” was interrupted by a restart. Start it again when you are ready; finished parts "
                                                 "are skipped.",
                                                 title=row["title"]))
                continue
            title = row["title"].removesuffix(" (continued)")  # a second restart adds no second suffix
            if self.jobs.submit(kind, _("%(title)s (continued)", title=title), func, key=args.get("folder", ""), args=args):
                started.append(row["title"])
        if started:
            self.event("info", "jobs", _("continued after a restart: %(started)s", started=', '.join(started)))
        return started

    def sync_predb(self, job: Job) -> str:
        """New pres per section, every watch rule's genre back to its start date, then NFO genres."""
        client = self.predatabase()
        if not client.has_key:
            return _("skipped: no predataba.se API key")
        s = self.settings
        now = int(time.time())
        progress = lambda fraction, message: job.progress(fraction, message)
        added = 0
        wanted = {x.upper() for x in s.predb_sections}
        for section in (*s.predb_sections, *(x for x in self.LOOSE_SECTIONS if x not in wanted)):
            key = f"predatabase_latest.{section.upper()}"
            since = int(self.state_get(key) or now - 7 * 86400)
            added += self.pre.sync_latest(client, section, since - 3600, progress, wanted)
            self.state_set(key, now)
            job.raise_if_cancelled()
        for rule in self.rules():
            if not rule.enabled or rule.match_mode == "regex":
                continue
            sections = rule.sections or s.predb_sections
            floor = _day_start(rule.date_from)
            for genre in rule.genres:
                key = f"predatabase_genre.{genre.lower()}|{','.join(sorted(sections))}"
                done = self.state_get(key) or {}
                # A rule whose start date moved back needs the older part as well.
                if done.get("floor", 0) <= floor and done.get("synced"):
                    since = done["synced"] - 3600
                else:
                    since = floor
                added += self.pre.sync_genre(client, genre, sections, since, progress)
                self.state_set(key, {"floor": min(floor, done.get("floor", floor)), "synced": now})
                job.raise_if_cancelled()
        genres_found = self.pre.enrich_from_nfos(client, s.predb_sections, s.predb_nfo_per_run, progress,
                                                  self.other_nfos, self.keep_nfo)
        self.state_set("last_predb_sync", now)
        message = _("%(added)s pre entries fetched, %(genres)s genres read from NFOs",
                    added=added, genres=genres_found)
        self.event("info", "predb", f"predataba.se: {message}")
        return message

    # -- m2v.ru: new pres without a key, pres a dump lacks, genres from NFOs -------------------
    def _m2v_day(self, client: M2v, day, budget: int, job: Job | None,
                 fraction: float = 0.0) -> tuple[int, int, int, bool]:
        """One day of m2v.ru: add the pres the PreDB lacks, then look up the genres of up to ``budget`` of them.

        For days nfodb.ru covers (up to July 2022) it reads the NFOs of MP3 releases from nfodb.ru
        while m2v.ru reads the others: each site keeps its own pace, so both work at the same time.
        An MP3 release that one site has no genre for is tried on the other. Only the main thread
        writes to the database.

        Returns (pres added, genres found, releases looked up, whether the day is complete).
        """
        def note(text: str) -> None:
            if job:
                job.progress(fraction, f"m2v.ru {day}: {text}")

        wanted = {x.upper() for x in self.settings.predb_sections}
        entries = [e for e in client.day(day, on_page=lambda page: note(_("page %(page)s", page=page)))
                   if names_mod.in_sections(e.section, wanted) or not names_mod.is_audiobook(e.name)]
        added = self.pre.add_m2v(entries)
        need = self.pre.without_genre([e.name for e in entries])
        todo = [e for e in entries if e.name.lower() in need]

        # A fetch returns (genre, genre source) or None, and whether the release is settled
        # (no point in asking the other site).
        def from_m2v(entry) -> tuple[tuple[str, str] | None, bool]:
            text = client.nfo(entry.site_id)
            if text:
                self.keep_nfo(entry.name, text, "m2v.ru")
            hit = nfo_mod.extract_genre(text) if text else None
            return ((hit.genre, "nfo"), True) if hit else (None, False)  # nfodb.ru may still list a genre

        def from_nfodbru(entry) -> tuple[tuple[str, str] | None, bool]:
            try:
                listed = nfodb.find(entry.name)
                data = nfodb.nfo(listed.site_id) if listed else None
                text = self.keep_nfo(entry.name, nfo_mod.decode(data), "nfodb.ru") if data else None
                hit = nfo_mod.extract_genre(text) if text else None
            except Exception as exc:  # nfodb.ru failing leaves the release to m2v.ru
                log.info("nfodb.ru lookup of %s: %s", entry.name, exc)
                return None, False
            if hit:
                return (hit.genre, "nfo"), True
            if listed and genres.is_plausible(listed.genre):
                return (genres.normalize(listed.genre), "nfodbru"), True
            return None, data is not None  # an NFO without a genre reads the same on m2v.ru

        fetchers = {"m2v": from_m2v}
        if self.settings.nfodbru_enabled and day < datetime.fromtimestamp(nfodbru.LAST_ADDED, timezone.utc).date():
            nfodb = NfodbRu()
            fetchers["nfodbru"] = from_nfodbru
        # nfodb.ru holds MP3 releases only: FLAC goes to m2v.ru alone, which takes it first.
        def sources_for(entry) -> list[str]:
            return [s for s in fetchers if s == "m2v" or not entry.section.endswith("FLAC")]
        mp3 = deque(e for e in todo[:budget] if len(sources_for(e)) > 1)
        only_m2v = deque(e for e in todo[:budget] if len(sources_for(e)) == 1)
        queues = {"m2v": (only_m2v, mp3), "nfodbru": (mp3,)}
        retry: dict[str, deque] = {source: deque() for source in fetchers}
        tried: dict[str, set[str]] = {}
        running: dict[Future, tuple[str, object]] = {}
        found = settled = 0
        with ThreadPoolExecutor(max_workers=len(fetchers)) as pool:
            while True:
                if job:
                    job.raise_if_cancelled()
                busy = {source for source, _ in running.values()}
                for source, fetch in fetchers.items():
                    queue = next((q for q in (retry[source], *queues[source]) if q), None)
                    if source in busy or queue is None:
                        continue
                    entry = queue.popleft()
                    tried.setdefault(entry.name, set()).add(source)
                    running[pool.submit(fetch, entry)] = (source, entry)
                if not running:
                    break
                for future in wait(running, return_when=FIRST_COMPLETED).done:
                    source, entry = running.pop(future)
                    genre, done = future.result()
                    if genre and self.pre.set_genre(entry.name, genre[0], genre[1]):
                        found += 1
                    left = [other for other in sources_for(entry) if other not in tried[entry.name]]
                    if genre or done or not left:
                        # m2v_tried: the genre was looked up, on whichever site, so it is not read again
                        self.db.execute("UPDATE pre SET m2v_tried=1 WHERE name=?", (entry.name,))
                        settled += 1
                        if settled % 10 == 0:
                            note(_("NFO %(done)s of %(total)s", done=settled, total=len(todo)))
                    else:
                        retry[left[0]].append(entry)
        return added, found, min(len(todo), budget), len(todo) <= budget

    # -- NGP.re: new pres with exact times, with a free key ------------------------------
    NGP_FIRST_DAYS = 30  # a first run reaches back this far at most: NGP.re asks not to crawl it all

    def sync_ngp(self, job: Job) -> str:
        """Follow NGP.re's new pres from the last run on (an hour back, for late entries)."""
        s = self.settings
        if not s.ngp_key:
            return _("skipped: no NGP.re key")
        now = int(time.time())
        if synced := self.state_get("ngp.synced_to"):
            since = int(synced) - 3600
        else:  # first run: from the newest exact pre on, so the dump's end is covered
            newest = self.db.scalar("SELECT MAX(pretime) FROM pre WHERE source NOT IN ('nfodbru', 'm2v') "
                                    "AND pretime <= ?", (now,))
            since = max((newest or 0) - 86400, now - self.NGP_FIRST_DAYS * 86400)
        before = self.pre.count()
        added = self._follow_ngp(since, job)
        self.state_set("ngp.last_sync", now)
        new = self.pre.count() - before
        message = _("NGP.re: %(added)s pres read, %(new)s of them new", added=added, new=new)
        if new:
            self.event("info", "predb", message)
        return message

    def _follow_ngp(self, since: int, job: Job | None = None, cursor: str = "ngp.synced_to") -> int:
        """Read NGP.re's pres from ``since`` on into the PreDB. Returns how many were read.

        ``cursor`` is the state key that remembers how far it got: the full sync and the live rounds
        each keep their own, so the live rounds never shorten the full sync's hour of overlap.
        """
        s = self.settings
        client = self.ngp()
        sections = {x.upper() for x in s.predb_sections}
        added = 0
        now = int(time.time())
        newest_seen = since
        for query in ngp_mod.queries(s.predb_sections):
            batch = []
            on_page = (lambda page, q=query: job.progress(0.0, _("NGP.re %(query)s: page %(page)s",
                                                                 query=q.split(',')[0], page=page + 1))) \
                if job else None
            for entry in client.latest(query, since, on_page):
                if job:
                    job.raise_if_cancelled()
                batch.append(entry)
                newest_seen = max(newest_seen, entry.pretime)
                if len(batch) >= 500:
                    with self.db.tx():
                        added += self.pre.add_ngp(batch, sections)
                    batch.clear()
            with self.db.tx():
                added += self.pre.add_ngp(batch, sections)
        self.state_set(cursor, max(int(self.state_get(cursor) or 0), min(newest_seen, now)))
        return added

    # -- live: the newest pres every minute ------------------------------------------------
    LIVE_OVERLAP = 600  # seconds read again each round: lists sometimes add a pre a little late
    LIVE_NFOS = 20  # NFOs read per round, newest pres first
    # A fresh pre's NFO often comes a little after the pre: first asked a minute after it, then again
    # after these waits, then once an hour. From six hours on the full sync takes over, with its
    # further NFO sources.
    LIVE_NFO_WAITS = (120, 300, 900)
    LIVE_NFO_HOURS = 6  # older pres are left to the full sync

    def live_predb(self) -> int:
        """One round of live updates: the newest pres from NGP.re and predataba.se.

        Runs every minute outside the job list. It only reads what is new since the last round,
        so after a break (router restart, SceneShelf stopped) the next round catches up on its own.
        A source waits for the next round while its full sync or a bulk import runs, and until its
        first full sync has set where to start. Returns the number of new pres.
        """
        s = self.settings
        running = set(self.jobs.running())
        if running & BULK_KINDS:
            return 0
        before = self.pre.count()
        # Live rounds keep cursors of their own ("live.…"), which start where the first full sync ended.
        # The full syncs' cursors stay theirs: each full run still reads an hour back, for pres a list
        # adds late, which the live rounds' ten minutes of overlap would miss.
        if s.ngp_key and "ngp-sync" not in running and (synced := self.state_get("ngp.synced_to")):
            since = max(int(self.state_get("live.ngp_to") or 0), int(synced))
            self._live_round("ngp", lambda: self._follow_ngp(since - self.LIVE_OVERLAP, cursor="live.ngp_to"))
        if s.predatabase_key and "predb-sync" not in running:
            client = self.predatabase()
            for section in s.predb_sections:
                full = self.state_get(f"predatabase_latest.{section.upper()}")
                key = f"live.predatabase_latest.{section.upper()}"
                if since := max(int(self.state_get(key) or 0), int(full or 0)):
                    now = int(time.time())
                    if self._live_round("predatabase", lambda: self.pre.sync_latest(
                            client, section, int(since) - self.LIVE_OVERLAP, keep={x.upper() for x in s.predb_sections})):
                        self.state_set(key, now)
            self._live_round("predatabase", lambda: self._live_genres(client))
        new = self.pre.count() - before
        self.state_set("live.at", int(time.time()))
        if new:
            self.state_set("live.new_today", self._live_today(new))
        return new

    def _live_genres(self, client) -> int:
        """Genres of fresh pres from their predataba.se NFOs, a few per round. Returns how many were found."""
        now = int(time.time())
        waits = getattr(self, "_nfo_waits", {})  # name -> (attempts so far, not before)
        self._nfo_waits = waits = {n: w for n, w in waits.items() if w[1] > now - 3600}  # forget old ones
        rows = self.pre.fresh_without_genre(self.settings.predb_sections, now - self.LIVE_NFO_HOURS * 3600,
                                            now - 60, self.LIVE_NFOS * 5)
        found = asked = 0
        for row in rows:
            attempts, not_before = waits.get(row["name"], (0, 0))
            if attempts > len(self.LIVE_NFO_WAITS) or now < not_before:
                continue
            if asked >= self.LIVE_NFOS:
                break
            asked += 1
            try:
                text = client.nfo(row["ext_id"])
            except PreDatabaseError:
                text = None  # asked again later, like an NFO that is not there yet
            if text:
                self.keep_nfo(row["name"], text, "predataba.se")
            hit = nfo_mod.extract_genre(text) if text else None
            if hit:
                if self.pre.set_genre(row["name"], hit.genre, "nfo"):
                    found += 1
                self.db.execute("UPDATE pre SET nfo_tried=1 WHERE name=?", (row["name"],))
                waits.pop(row["name"], None)
            else:
                wait = self.LIVE_NFO_WAITS[attempts] if attempts < len(self.LIVE_NFO_WAITS) else 0
                waits[row["name"]] = (attempts + 1, now + wait)
        if found:
            self.state_set("live.genres_today", self._live_today(found, "live.genres_today"))
        return found

    def _live_round(self, source: str, read) -> bool:
        """Run one source's live read. A failure is noted once per outage, and its end as well."""
        name = {"ngp": "NGP.re", "predatabase": "predataba.se"}[source]
        failing = self.state_get(f"live.failing.{source}")
        try:
            read()
        except Exception as exc:
            if not failing:
                self.event("warn", "predb", _("Live updates from %(name)s fail: %(exc)s. SceneShelf keeps trying and catches up once it "
                                              "answers again.",
                                              name=name, exc=exc))
                self.state_set(f"live.failing.{source}", int(time.time()))
            return False
        if failing:
            self.event("info", "predb", _("Live updates from %(name)s work again; the gap is filled.", name=name))
            self.state_set(f"live.failing.{source}", 0)
        return True

    def live_new_today(self, key: str = "live.new_today") -> int:
        counts = self.state_get(key) or {}
        return counts.get("n", 0) if counts.get("day") == datetime.now(timezone.utc).date().isoformat() else 0

    def _live_today(self, new: int, key: str = "live.new_today") -> dict:
        today = datetime.now(timezone.utc).date().isoformat()
        counts = self.state_get(key) or {}
        return {"day": today, "n": (counts.get("n", 0) if counts.get("day") == today else 0) + new}

    def sync_m2v(self, job: Job) -> str:
        """Follow m2v.ru's day lists from where the PreDB ends up to today.

        Each run reads the last finished day again (m2v.ru's days end hours after midnight UTC)
        and at most ``m2v_nfos_per_run`` NFO pages, so a run stays short; the rest follows next time.
        """
        s = self.settings
        if not s.m2v_enabled:
            return _("skipped: m2v.ru is switched off")
        today = datetime.now(timezone.utc).date()
        if synced := self.state_get("m2v.synced_to"):
            day = date.fromisoformat(synced)
        else:  # first run: from the newest exact pre on, so the dump's end is covered
            newest = self.db.scalar("SELECT MAX(pretime) FROM pre WHERE source NOT IN ('nfodbru', 'm2v') "
                                    "AND pretime <= ?", (int(time.time()),))
            day = (datetime.fromtimestamp(newest, timezone.utc).date() - timedelta(days=1) if newest
                   else today - timedelta(days=7))
        client = M2v()
        budget = s.m2v_nfos_per_run
        added = found = 0
        first, span = day, max(1, (today - day).days + 1)
        while day <= today:
            job.raise_if_cancelled()
            a, g, used, complete = self._m2v_day(client, day, budget, job, (day - first).days / span)
            added, found, budget = added + a, found + g, budget - used
            if not complete:
                break
            self.state_set("m2v.synced_to", min(day, today - timedelta(days=2)).isoformat())
            day += timedelta(days=1)
        self.state_set("m2v.last_sync", int(time.time()))
        message = _("m2v.ru: %(added)s new pres, %(found)s genres from NFOs", added=added, found=found)
        if added or found:
            self.event("info", "predb", message)
        return message

    def check_m2v_range(self, start: str, end: str, job: Job) -> str:
        """Compare a stretch of days with m2v.ru: add the pres the PreDB lacks and read missing genres.

        It goes on where it stopped after a restart or a cancel; a new range starts afresh.
        """
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if last < first:
            first, last = last, first
        state = self.state_get("m2v.check") or {}
        day = first
        if state.get("from") == first.isoformat() and state.get("to") == last.isoformat() and state.get("next"):
            day = date.fromisoformat(state["next"])
        else:
            state = {}
        client = M2v()
        total = (last - first).days + 1
        added = found = 0
        while day <= last:
            job.raise_if_cancelled()
            a, g, _a, _b = self._m2v_day(client, day, 10 ** 9, job, (day - first).days / total)
            added, found = added + a, found + g
            day += timedelta(days=1)
            self.state_set("m2v.check", {"from": first.isoformat(), "to": last.isoformat(), "next": day.isoformat(),
                                         "added": state.get("added", 0) + added, "genres": state.get("genres", 0) + found})
        message = _("%(first)s to %(last)s compared with m2v.ru: %(added)s missing pres added, %(found)s genres "
                    "from NFOs", first=first, last=last, added=added, found=found)
        self.event("info", "predb", message)
        return message

    def stats(self) -> dict:
        q = self.db.scalar
        uploadable = self.uploadable()
        return {
            "releases": q("SELECT COUNT(*) FROM releases WHERE location='library'") or 0,
            "inbox": q("SELECT COUNT(*) FROM releases WHERE location='inbox' AND status!='imported'") or 0,
            "ok": q("SELECT COUNT(*) FROM releases WHERE location='library' AND status IN ('ok','repaired')") or 0,
            "attention": q("SELECT COUNT(*) FROM releases WHERE location='library' AND status IN ('attention','error')") or 0,
            "unverified": q("SELECT COUNT(*) FROM releases WHERE location='library' AND status='unverified'") or 0,
            "unchecked": q("SELECT COUNT(*) FROM releases WHERE location='library' AND checked_at IS NULL") or 0,
            **self.kept("numbers", lambda: {
                "pre": q("SELECT COUNT(*) FROM pre") or 0,
                "pre_genre": q("SELECT COUNT(*) FROM pre WHERE genre IS NOT NULL") or 0}),
            "file_lists": int(self.state_get("files.releases", 0) or 0),
            "wanted": q("SELECT COUNT(*) FROM wanted WHERE state IN ('wanted','searching')") or 0,
            "grabbed": q("SELECT COUNT(*) FROM wanted WHERE state='grabbed'") or 0,
            "disk": self.disk_use(),
            "srrdb_today": self.srrdb().downloads_today(),
            "srrdb_budget": self.settings.srrdb_daily_budget,
            "srrdb_limit": self.srrdb().limit_reached(),
            "uploads": sum(1 for kind in uploadable.values() if kind == "files"),
            "srr_uploads": sum(1 for kind in uploadable.values() if kind == "srr"),
            "trash": self.fs().trash_size(),
            "duplicates": self.db.scalar("SELECT COUNT(*) FROM (SELECT 1 FROM releases WHERE location='library' "
                                         "GROUP BY lower(name) HAVING COUNT(*) > 1)") or 0,
            "repairs": len(self.repair_waiting()),
            "foreign": self.stats_foreign(),
            "library_ok": self.library_available(),
            "held": self.state_get("library_held", 0),
        }

    def about(self) -> dict:
        """What Settings > About shows: the version, what SceneShelf holds and where it keeps it."""
        q = self.db.scalar

        def space(path: str | Path) -> dict:
            entry = {"path": str(path), "there": Path(path).is_dir(), "free": None, "total": None}
            if entry["there"]:
                try:
                    usage = shutil.disk_usage(path)
                    entry["free"], entry["total"] = usage.free, usage.total
                except OSError:
                    pass
            return entry

        s, disk = self.settings, self.disk_use()
        return {
            "commit": os.environ.get("SCENESHELF_COMMIT", "").strip()[:40],
            "started": self.started_at,
            "python": platform.python_version(),
            "system": f"{platform.system()} {platform.machine()}",
            "releases": q("SELECT COUNT(*) FROM releases WHERE location='library'") or 0,
            "inbox": q("SELECT COUNT(*) FROM releases WHERE location='inbox' AND status!='imported'") or 0,
            "requests": len(reqs.open_requests(self.db)),
            "rules": q("SELECT COUNT(*) FROM rules") or 0,
            "pres": q("SELECT COUNT(*) FROM pre") or 0,
            "database": disk["database"],
            "srr_count": disk["srr_count"], "srr_bytes": disk["srr_bytes"],
            "config": space(self.env.config_dir),
            "library": [space(p) for p in s.library_paths],
            "inbox_paths": [space(p) for p in s.inbox_paths],
            "timezone": s.timezone,
        }


def _day_start(date: str | None) -> int:
    """Unix time of a YYYY-MM-DD date (UTC), 0 for none."""
    if not date:
        return 0
    try:
        return int(datetime.strptime(date[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0
