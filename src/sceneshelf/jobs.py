"""Background jobs: one worker for disk/network heavy work, progress in the DB."""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Callable

from .i18n import _
from .db import Database
from .sources.http import redact

log = logging.getLogger(__name__)


class Cancelled(Exception):
    pass


@dataclass
class Job:
    id: int
    kind: str
    title: str
    func: Callable[["Job"], str | None]
    db: Database
    cancel_event: threading.Event = field(default_factory=threading.Event)
    _last_write: float = 0.0

    def progress(self, fraction: float, message: str = "") -> None:
        if self.cancel_event.is_set():
            raise Cancelled()
        now = time.monotonic()
        if now - self._last_write < 0.5 and fraction < 1:
            return
        self._last_write = now
        try:
            self.db.execute("UPDATE jobs SET progress=?, message=? WHERE id=?",
                            (max(0.0, min(1.0, fraction)), message[:300], self.id))
        except sqlite3.OperationalError as exc:  # a busy database costs a progress note, not the job
            log.warning("progress of job %s not written: %s", self.title, exc)

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()


# Long imports and syncs get their own worker, so inbox imports, checks and sorting never wait behind
# a dump that takes an hour.
BULK_KINDS = {"predb-import", "nfo-import", "files-import", "oldpre-import", "nzedb-import", "nuke-import", "predb-sync",
              "search-index", "predb-backup", "predb-restore", "genre-repair", "genre-policy"}
# Small lookups for the Discover page: a lane of their own, so they never wait behind an hour-long import.
WEB_KINDS = {"discover", "covers", "requests"}
# Long, slowly paced crawls (m2v.ru at one page every 3 s): their own lane, so a gap check over
# years never holds up an import, and an import never holds up the crawl.
SLOW_KINDS = {"ngp-sync", "m2v-sync", "m2v-check"}


class JobRunner:
    def __init__(self, db: Database):
        self.db = db
        self._queues: dict[str, queue.Queue[Job]] = {"main": queue.Queue(), "bulk": queue.Queue(), "web": queue.Queue(),
                                                    "slow": queue.Queue()}
        self._active: dict[str, Job] = {}  # kind+key -> job, to avoid duplicates
        self._lock = threading.Lock()
        self._threads = [threading.Thread(target=self._loop, args=(q,), name=f"sceneshelf-{lane}", daemon=True)
                         for lane, q in self._queues.items()]
        # Jobs that were running when the container stopped did not finish. SceneShelf starts the
        # ones it can safely run again (see SceneShelf.resume_jobs); the rows stay as a record.
        self.interrupted = [dict(r) for r in self.db.query(
            "SELECT id, kind, title, args, created_at FROM jobs WHERE state IN ('queued','running') ORDER BY id")]
        self.db.execute("UPDATE jobs SET state='failed', message=?, finished_at=? "
                        "WHERE state IN ('queued','running')", (_("interrupted by restart"), int(time.time())))

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def submit(self, kind: str, title: str, func: Callable[[Job], str | None], key: str = "",
               args: dict | None = None) -> int | None:
        """Queue a job. ``args`` (JSON) is what it needs to be started again after a restart."""
        dedupe = f"{kind}:{key}"
        with self._lock:
            if dedupe in self._active:
                return None
            cur = self.db.execute("INSERT INTO jobs(kind, title, state, created_at, args) VALUES(?,?,?,?,?)",
                                  (kind, title, "queued", int(time.time()),
                                   json.dumps(args) if args is not None else None))
            job = Job(int(cur.lastrowid), kind, title, func, self.db)
            self._active[dedupe] = job
        lane = ("bulk" if kind in BULK_KINDS else "web" if kind in WEB_KINDS else "slow" if kind in SLOW_KINDS
                else "main")
        self._queues[lane].put(job)
        return job.id

    def cancel(self, job_id: int) -> bool:
        with self._lock:
            for job in self._active.values():
                if job.id == job_id:
                    job.cancel_event.set()
                    return True
        return False

    def running(self) -> list[str]:
        """Kinds of the jobs that are queued or running."""
        with self._lock:
            return sorted({k.split(":", 1)[0] for k in self._active})

    def busy(self, kind: str) -> bool:
        with self._lock:
            return any(k.startswith(kind + ":") for k in self._active)

    def _loop(self, jobs: queue.Queue[Job]) -> None:
        while True:
            job = jobs.get()
            if job.cancelled:
                self._finish(job, "cancelled", _("cancelled before start"))
                continue
            self._write("UPDATE jobs SET state='running', started_at=? WHERE id=?", (int(time.time()), job.id))
            try:
                message = job.func(job) or _("done")
                self._finish(job, "done", message)
            except Cancelled:
                self._finish(job, "cancelled", _("cancelled"))
            except Exception as exc:  # report, keep the worker alive
                log.error("job %s failed: %s\n%s", job.title, exc, traceback.format_exc())  # redacted by the log format
                self._finish(job, "failed", f"{type(exc).__name__}: {exc}")

    WRITE_TRIES = 5

    def _write(self, sql: str, params: tuple) -> None:
        """Write a job's own row. A database that stays locked is logged: it must never end the worker."""
        for attempt in range(1, self.WRITE_TRIES + 1):
            try:
                self.db.execute(sql, params)
                return
            except sqlite3.OperationalError as exc:
                log.warning("job row not written (try %d of %d): %s", attempt, self.WRITE_TRIES, exc)
                time.sleep(1)

    def _finish(self, job: Job, state: str, message: str) -> None:
        self._write("UPDATE jobs SET state=?, message=?, progress=CASE WHEN ?='done' THEN 1 ELSE progress END, "
                    "finished_at=? WHERE id=?", (state, redact(message)[:300], state, int(time.time()), job.id))
        with self._lock:
            for key, active in list(self._active.items()):
                if active is job:
                    del self._active[key]
