"""Periodic tasks and the inbox watcher.

The watcher uses inotify through ``watchfiles`` when it can and falls back to
polling (network shares do not deliver inotify events; set
``SCENESHELF_FORCE_POLLING=1`` to always poll). A new folder is imported only
after it has been quiet for ``inbox_settle_seconds``.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from .i18n import _
from .core import SceneShelf

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, app: SceneShelf):
        self.app = app
        self._pending: dict[Path, float] = {}  # inbox folder -> last change (monotonic)
        self._lock = threading.Lock()
        self._forgotten = False  # pending folders were dropped: the watcher has to look at the inbox anew

    def start(self) -> None:
        threading.Thread(target=self._timer_loop, name="sceneshelf-timer", daemon=True).start()
        threading.Thread(target=self._watch_loop, name="sceneshelf-watch", daemon=True).start()
        threading.Thread(target=self._live_loop, name="sceneshelf-live", daemon=True).start()

    # -- timers ------------------------------------------------------------------
    def _due(self, key: str, hours: int) -> bool:
        if hours <= 0:
            return False
        last = int(self.app.state_get(f"last_run.{key}", 0))
        return time.time() - last >= hours * 3600

    def _mark(self, key: str) -> None:
        self.app.state_set(f"last_run.{key}", int(time.time()))

    def _timer_loop(self) -> None:
        time.sleep(15)  # let the web server come up first
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            time.sleep(60)

    def _live_loop(self) -> None:
        """Every minute the newest pres, in a thread of its own so a slow answer delays nothing else."""
        time.sleep(30)
        while True:
            try:
                s = self.app.settings
                if s.predb_live and (s.ngp_key or s.predatabase_key):
                    self.app.live_predb()
            except Exception:
                log.exception("live PreDB round failed")
            time.sleep(60)

    def tick(self) -> None:
        app, s = self.app, self.app.settings
        if self._due("check", s.check_interval_hours):
            self._mark("check")
            app.jobs.submit("check", _("Scheduled health check"),
                            lambda job: app.check_all(job, older_than_hours=s.check_interval_hours * 7))
        if s.srrdb_recheck and self._due("srrdb-recheck", 24):
            self._mark("srrdb-recheck")
            app.jobs.submit("srrdb-recheck", _("Compare with srrdb"), app.srrdb_recheck)
        if s.predatabase_key and self._due("predb", s.predb_sync_hours):
            self._mark("predb")
            app.jobs.submit("predb-sync", _("Sync predataba.se"), app.sync_predb)
        if s.ngp_key and self._due("ngp", s.predb_sync_hours):
            self._mark("ngp")
            app.jobs.submit("ngp-sync", _("Follow NGP.re"), app.sync_ngp)
        if s.m2v_enabled and self._due("m2v", s.predb_sync_hours):
            self._mark("m2v")
            app.jobs.submit("m2v-sync", _("Follow m2v.ru"), app.sync_m2v)
        if self._due("missing", s.missing_interval_hours):
            self._mark("missing")
            app.jobs.submit("missing", _("Refresh wanted list"), app.refresh_missing)
        if self._due("requests", 1) and app.db.scalar("SELECT 1 FROM requests WHERE state != 'done' LIMIT 1"):
            self._mark("requests")
            app.jobs.submit("requests", _("Look after requests"), app.check_requests)
        if s.discover and self._due("discover", 24):
            self._mark("discover")
            app.jobs.submit("discover", _("Look up upcoming releases"), app.refresh_discover)
        if s.backup_daily and self._due("backup", 24):
            self._mark("backup")
            app.jobs.submit("backup", _("Back up SceneShelf's data"), lambda job: app.create_backup("daily", job))
        if s.backup_predb_weekly and self._due("predb-backup", 7 * 24):
            self._mark("predb-backup")
            app.jobs.submit("predb-backup", _("Back up the PreDB"), app.create_predb_backup)
        if self._due("housekeeping", 24):
            self._mark("housekeeping")
            app.jobs.submit("housekeeping", _("Tidy up SceneShelf's own data"), app.housekeeping)
        self._flush_inbox()

    # -- inbox -------------------------------------------------------------------
    def notice(self, folder: Path) -> None:
        with self._lock:
            self._pending[folder] = time.monotonic()

    def _flush_inbox(self) -> None:
        settle = self.app.settings.inbox_settle_seconds
        now = time.monotonic()
        s = self.app.settings
        roots = {Path(p) for p in s.inbox_paths} if s.inbox_watch else set()
        with self._lock:
            for folder in [f for f in self._pending if f.parent not in roots]:
                del self._pending[folder]  # watching was switched off, or this inbox removed
                self._forgotten = True
            ready = [f for f, t in self._pending.items() if now - t >= settle]
            for folder in ready:
                del self._pending[folder]
        for folder in ready:
            if folder.is_dir():
                self.app.jobs.submit("import", _("Import %(name)s", name=folder.name),
                                     lambda job, f=folder: self.app.import_folder(f, job), key=str(folder),
                                     args={"folder": str(folder)})

    def _top_folder(self, changed: Path, roots: list[Path]) -> Path | None:
        for root in roots:
            try:
                rel = changed.relative_to(root)
            except ValueError:
                continue
            if rel.parts:
                return root / rel.parts[0]
        return None

    def _watch_loop(self) -> None:
        while True:
            try:
                self._watch_inbox()
            except Exception:  # the share went away, for example
                log.exception("inbox watcher failed; retrying in 60 s")
                time.sleep(60)

    def _watch_inbox(self) -> None:
        """Note every change in the inbox until its settings change."""
        from watchfiles import watch

        s = self.app.settings
        roots = [Path(p) for p in s.inbox_paths if Path(p).is_dir()]
        if not s.inbox_watch or not roots:
            time.sleep(30)
            return
        self._forgotten = False
        # Existing folders that were never imported get picked up on start.
        for root in roots:
            for child in root.iterdir():
                if child.is_dir() and not self.app.db.one(
                        "SELECT 1 FROM releases WHERE path=? AND status='imported'", (str(child),)):
                    self.notice(child)
        force = os.environ.get("SCENESHELF_FORCE_POLLING", "").lower() in ("1", "true", "yes")
        for changes in watch(*roots, force_polling=force or None, poll_delay_ms=30000, rust_timeout=60000,
                             yield_on_timeout=True):
            for _change, raw in changes:
                top = self._top_folder(Path(raw), roots)
                if top is not None:
                    self.notice(top)
            current = self.app.settings
            if current.inbox_paths != s.inbox_paths or not current.inbox_watch or self._forgotten:
                return
