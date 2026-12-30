"""srrdb.com client.

Two kinds of requests:

* API lookups (``/v1/details``, ``/v1/search``, ``/v1/nfo``): cheap, cached in
  the database. ``details`` lists every file with size and CRC, which is enough
  to verify a release without downloading anything.
* Downloads (``/download/srr``, ``/download/file``): count against srrdb's daily
  limit. SceneShelf downloads until srrdb reports the limit (or until an optional
  budget of your own is used up), then waits for the next day. It stores every
  SRR it gets so it never has to download the same one twice.

Upload endpoints are those of the official srrDB uploader
(github.com/srrDB/srrdb-uploader): ``/upload`` for a new SRR and
``/release/add/<release>`` for a stored file missing from a release.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from ..i18n import _
from ..db import Database
from . import http

API = "https://api.srrdb.com/v1"
SITE = "https://www.srrdb.com"
LIMIT_TEXT = "daily download limit"
NEGATIVE_TTL = 14 * 86400


class SrrdbLimitReached(RuntimeError):
    pass


class SrrdbUnavailable(RuntimeError):
    pass


@dataclass(slots=True)
class SrrdbFile:
    name: str
    size: int
    crc: str


@dataclass(slots=True)
class SrrdbRelease:
    name: str
    files: list[SrrdbFile]
    adds: list[dict]

    def file(self, filename: str) -> SrrdbFile | None:
        low = filename.lower()
        return next((f for f in self.files if f.name.lower() == low), None)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class Srrdb:
    def __init__(self, db: Database, username: str = "", password: str = "", daily_budget: int = 0,
                 cache_days: int = 30):
        self.db = db
        self.username = username
        self.password = password
        self.daily_budget = daily_budget
        self.cache_ttl = cache_days * 86400
        self._http = http.client()
        self._logged_in = False

    # -- API lookups -------------------------------------------------------
    def details(self, name: str, refresh: bool = False) -> SrrdbRelease | None:
        row = self.db.one("SELECT found, payload, fetched_at FROM srrdb_cache WHERE name=?", (name,))
        now = int(time.time())
        if row and not refresh:
            ttl = self.cache_ttl if row["found"] else NEGATIVE_TTL
            if now - row["fetched_at"] < ttl:
                return self._parse(json.loads(row["payload"])) if row["found"] else None
        try:
            response = self._http.get(f"{API}/details/{quote(name)}")
        except httpx.HTTPError as exc:
            raise SrrdbUnavailable(str(exc)) from exc
        payload = {}
        if response.status_code != 404:  # srrdb answers [] with status 200 for a release it does not have
            if response.status_code != 200:
                raise SrrdbUnavailable(f"HTTP {response.status_code}")
            try:
                payload = response.json() or {}
            except ValueError as exc:  # an error page: no answer, so nothing to remember
                raise SrrdbUnavailable(_("srrdb sent no proper answer")) from exc
        found = bool(payload.get("name") and payload.get("files"))
        self.db.execute(
            "INSERT INTO srrdb_cache(name, found, payload, fetched_at) VALUES(?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET found=excluded.found, payload=excluded.payload, "
            "fetched_at=excluded.fetched_at",
            (name, int(found), json.dumps(payload) if found else None, now),
        )
        return self._parse(payload) if found else None

    @staticmethod
    def _parse(payload: dict) -> SrrdbRelease:
        files = [SrrdbFile(f["name"], int(f.get("size") or 0), str(f.get("crc") or "").upper())
                 for f in payload.get("files", [])]
        return SrrdbRelease(payload["name"], files, payload.get("adds") or [])

    def search(self, *terms: str) -> list[dict]:
        path = "/".join(quote(t, safe=":") for t in terms)
        response = self._http.get(f"{API}/search/{path}")
        response.raise_for_status()
        return response.json().get("results", [])

    def exact_name(self, name: str) -> str | None:
        """srrdb's spelling of a release (fixes case differences in folder names)."""
        results = self.search(f"r:{name}")
        return results[0]["release"] if results else None

    # -- downloads (count against the daily limit) --------------------------
    def downloads_today(self) -> int:
        return int(self.db.scalar("SELECT count FROM srrdb_downloads WHERE day=?", (_today(),)) or 0)

    def limit_reached(self) -> bool:
        """srrdb said "daily download limit" today, or your own budget (if set) is used up."""
        if self.db.scalar("SELECT value FROM settings WHERE key='_state.srrdb.limit_day'") == json.dumps(_today()):
            return True
        return bool(self.daily_budget) and self.downloads_today() >= self.daily_budget

    def _count_download(self) -> None:
        self.db.execute("INSERT INTO srrdb_downloads(day, count) VALUES(?, 1) "
                        "ON CONFLICT(day) DO UPDATE SET count = count + 1", (_today(),))

    def _mark_limit(self) -> None:
        self.db.execute("INSERT INTO settings(key, value) VALUES('_state.srrdb.limit_day', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(_today()),))

    def _download(self, url: str) -> bytes:
        if self.limit_reached():
            raise SrrdbLimitReached(_("srrdb's daily download limit is reached; downloads go on tomorrow"))
        self._ensure_login()
        try:
            response = self._http.get(url)
        except httpx.HTTPError as exc:
            raise SrrdbUnavailable(str(exc)) from exc
        if response.status_code == 404:
            self._count_download()
            raise FileNotFoundError(url)
        if response.status_code >= 500:
            raise SrrdbUnavailable(f"HTTP {response.status_code}")
        body = response.content
        # srrdb answers with a page saying so, or (seen in older scripts) with an empty file.
        if not body.strip() or LIMIT_TEXT.encode() in body[:2000].lower():
            self._mark_limit()
            raise SrrdbLimitReached(_("srrdb reports the daily download limit"))
        self._count_download()
        return body

    def download_srr(self, name: str) -> bytes:
        data = self._download(f"{SITE}/download/srr/{quote(name)}")
        if not data.startswith(b"\x69\x69\x69"):
            raise FileNotFoundError(_("srrdb returned no SRR for %(name)s", name=name))
        return data

    def download_file(self, name: str, filename: str) -> bytes:
        return self._download(f"{SITE}/download/file/{quote(name)}/{quote(filename)}")

    # -- account ------------------------------------------------------------
    def _ensure_login(self) -> None:
        if self._logged_in or not (self.username and self.password):
            return
        try:
            response = self._http.post(
                f"{SITE}/account/login",
                data={"username": self.username, "password": self.password, "login": "Login"},
                headers={"Referer": SITE + "/"},
            )
        except httpx.HTTPError as exc:
            raise SrrdbUnavailable(str(exc)) from exc
        self._logged_in = f"{self.username} - " in response.text or "logged-in-links" in response.text
        if not self._logged_in:
            raise PermissionError(_("srrdb login failed: check user name and password"))

    def check_login(self) -> bool:
        self._logged_in = False
        self._ensure_login()
        return self._logged_in

    def upload_srr(self, filename: str, data: bytes) -> str:
        self._require_account()
        response = self._http.post(
            f"{SITE}/upload",
            data={"upload": "Upload"},
            files={"file": (filename, data, "application/octet-stream")},
            headers={"Referer": SITE + "/upload"},
        )
        text = response.text
        if re.search(r" was uploaded\.", text):
            return "uploaded"
        if re.search(r" is.*administrator", text):
            return "exists"
        raise RuntimeError(_("srrdb did not accept the upload"))

    def add_file(self, release: str, filename: str, data: bytes, folder: str = "") -> bool:
        self._require_account()
        response = self._http.post(
            f"{SITE}/release/add/{quote(release)}",
            data={"folder": folder, "add": "Add"},
            files={"file": (filename, data, "application/octet-stream")},
            headers={"Referer": f"{SITE}/release/details/{quote(release)}"},
        )
        if response.status_code == 404:
            raise FileNotFoundError(release)
        return filename in response.text

    def _require_account(self) -> None:
        if not (self.username and self.password):
            raise PermissionError(_("uploads need an srrdb account"))
        self._ensure_login()
