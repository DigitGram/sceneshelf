"""Runtime settings: defaults here, user values in the database (editable in the UI).

Only bootstrap values come from the environment (see ``Env``); everything else
is changed in the web UI and takes effect without a restart.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import i18n
from .i18n import _
from .db import Database


@dataclass(slots=True)
class Env:
    config_dir: Path = Path(os.environ.get("SCENESHELF_CONFIG", "/config"))
    host: str = os.environ.get("SCENESHELF_HOST", "0.0.0.0")
    port: int = int(os.environ.get("SCENESHELF_PORT", "7979"))
    base_url: str = os.environ.get("SCENESHELF_BASE_URL", "").rstrip("/")
    # Reverse proxies whose X-Forwarded-For SceneShelf believes (comma-separated IPs). Empty: none.
    # "*" would let anyone claim any address, so it counts as none.
    trusted_proxies: str = ",".join(p.strip() for p in os.environ.get("SCENESHELF_TRUSTED_PROXIES", "").split(",")
                                    if p.strip() and p.strip() != "*")

    @property
    def db_path(self) -> Path:
        return self.config_dir / "sceneshelf.db"

    @property
    def srr_dir(self) -> Path:
        return self.config_dir / "srr"

    @property
    def backup_dir(self) -> Path:
        return self.config_dir / "backups"

    @property
    def db_backup_dir(self) -> Path:
        """Backups of SceneShelf's own data (settings, library state, history); see backup.py."""
        return self.config_dir / "db-backups"

    @property
    def export_dir(self) -> Path:
        return self.config_dir / "exports"

    @property
    def picture_dir(self) -> Path:
        return self.config_dir / "cache" / "artists"

    @property
    def thumb_dir(self) -> Path:
        return self.config_dir / "cache" / "covers"


def valid_timezone(name: str) -> str:
    """``name``, or UTC when there is no such time zone: a typo must not break every page with a date."""
    try:
        ZoneInfo(name)
        return name
    except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError; "" and "Europe" are the others
        return "UTC"


def _new_key() -> str:
    return secrets.token_urlsafe(24)


@dataclass(slots=True)
class Settings:
    # Folders (paths inside the container)
    library_paths: list[str] = field(default_factory=lambda: ["/data/music"])
    inbox_paths: list[str] = field(default_factory=lambda: ["/data/downloads"])
    inbox_watch: bool = False  # nothing gets imported before the user asks for it
    inbox_settle_seconds: int = 120
    inbox_require_complete: bool = True
    transfer_mode: str = "auto"  # auto | hardlink | client | move | copy
    torrent_client: str = "none"  # none | qbittorrent | transmission | deluge | rtorrent

    # Sorting
    sort_template: str = "{genre}/{year}/{month}/{release}"
    sort_unknown_genre: str = "_Unknown genre"
    sort_unknown_date: str = "_Unsorted/No date/{release}"
    genre_slash: str = "-"
    genre_aliases: dict[str, str] = field(default_factory=dict)
    timezone: str = valid_timezone(os.environ.get("TZ", "UTC"))
    language: str = "en"  # one of i18n.LANGUAGES
    theme_mode: str = "system"  # system | dark | light
    theme_accent: str = "violet"  # one of THEME_ACCENTS in web/app.py
    artist_info: bool = True  # band info on the release page from MusicBrainz, Wikipedia and Deezer
    discover: bool = True  # the Discover page: upcoming releases (MusicBrainz) and charts (Deezer)
    backup_daily: bool = True  # one backup per weekday, so the last seven days are always there
    backup_predb_weekly: bool = True  # the PreDB once a week, the last two kept
    unwanted_enabled: bool = False
    unwanted_template: str = "_Unwanted/{release}"

    # Health check
    verify_audio: bool = True
    auto_repair: bool = False  # off: repairs wait for your OK; on: clear cases are fixed at once
    jpeg_policy: str = "prefer_larger"  # prefer_larger | keep_local | prefer_reference
    unknown_files: str = "report"  # report | backup
    srr_store: str = "cache"  # cache: a folder of its own | release: srrdb's SRR inside the release folder | off
    srr_folder: str = ""  # empty: /config/srr
    srr_create_own: bool = True  # own SRRs for verified releases srrdb lacks (about 1 MB each)
    srr_own_for_srrdb: bool = False  # also for releases srrdb has: costs ~1 MB per release
    check_interval_hours: int = 24

    # srrdb.com
    srrdb_username: str = ""
    srrdb_password: str = ""
    srrdb_daily_budget: int = 0  # 0: until srrdb reports its limit
    srrdb_cache_days: int = 30
    srrdb_recheck: bool = True  # look up library releases on srrdb again after srrdb_cache_days
    srrdb_uploads: bool = False

    # Pre data
    predb_sources: list[str] = field(default_factory=lambda: ["local", "predatabase", "ngp", "predbnet"])
    predb_sections: list[str] = field(default_factory=lambda: ["MP3", "FLAC"])
    predatabase_key: str = ""
    ngp_key: str = ""  # NGP.re: new pres with exact times, free with an account
    predb_sync_hours: int = 6
    predb_live: bool = True  # the newest pres from NGP.re and predataba.se every minute
    genre_from_pre_field: bool = False  # the pre list's own genre tags; NFO genres are always preferred
    nfodbru_enabled: bool = True  # genres from nfodb.ru while there is no predataba.se key
    m2v_enabled: bool = True  # new pres, missing pres and NFO genres from m2v.ru's day lists
    m2v_nfos_per_run: int = 300  # NFO pages read per run; m2v.ru is paced to one request every 3 s
    nfo_store: bool = True  # keep NFOs from the web in /config/nfos.db, about 2 KB each
    predb_nfo_per_run: int = 5000  # NFOs read from predataba.se per sync, for genres

    # Missing releases / downloaders
    missing_interval_hours: int = 12
    grab_daily_limit: int = 25
    newznab: list[dict[str, str]] = field(default_factory=list)  # [{name, url, api_key, categories}]
    sabnzbd_url: str = ""
    sabnzbd_api_key: str = ""
    sabnzbd_category: str = "music"
    nzbget_url: str = ""
    nzbget_username: str = ""
    nzbget_password: str = ""
    nzbget_category: str = "music"
    usenet_client: str = "none"  # none | sabnzbd | nzbget
    slskd_url: str = ""
    slskd_api_key: str = ""
    qbittorrent_url: str = ""
    qbittorrent_username: str = ""
    qbittorrent_password: str = ""
    transmission_url: str = ""
    transmission_username: str = ""
    transmission_password: str = ""
    deluge_url: str = ""
    deluge_password: str = ""
    rtorrent_url: str = ""
    rtorrent_username: str = ""
    rtorrent_password: str = ""

    # Access
    auth_username: str = ""
    auth_password_hash: str = ""
    auth_epoch: int = 0  # raised with every new password: older logins end
    auth_disabled_for_local: bool = False
    api_key: str = field(default_factory=_new_key)


SECRET_FIELDS = {
    "srrdb_password", "predatabase_key", "ngp_key", "sabnzbd_api_key", "nzbget_password", "slskd_api_key",
    "qbittorrent_password", "transmission_password", "deluge_password", "rtorrent_password", "auth_password_hash",
    "api_key",
}
FIELD_TYPES = {f.name: f.type for f in fields(Settings)}


class SettingsStore:
    def __init__(self, db: Database):
        self.db = db
        self._cache: Settings | None = None
        self._lock = threading.Lock()
        if self.db.scalar("SELECT value FROM settings WHERE key='api_key'") is None:
            self.save({"api_key": Settings().api_key})

    def get(self) -> Settings:
        cached = self._cache  # read once: another thread may clear it at any moment
        if cached is None:
            with self._lock:  # or a slow read could put old values back after a save
                cached = self._cache = self._cache or self._load()
            i18n.set_language(cached.language)
        return cached

    def _load(self) -> Settings:
        rows = self.db.query("SELECT key, value FROM settings")
        values = {r["key"]: json.loads(r["value"]) for r in rows if r["key"] in FIELD_TYPES}
        if "timezone" in values:
            values["timezone"] = valid_timezone(values["timezone"])
        return Settings(**values)

    def save(self, changes: dict[str, Any]) -> Settings:
        with self.db.tx() as conn:
            for key, value in changes.items():
                if key not in FIELD_TYPES:
                    raise KeyError(key)
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value)),
                )
        self.reload()
        return self.get()

    def reload(self) -> None:
        """Read the settings from the database again (after a restore)."""
        with self._lock:
            self._cache = None

    def public(self) -> dict[str, Any]:
        """Settings for the UI with secrets reduced to 'is set'."""
        data = asdict(self.get())
        for key in SECRET_FIELDS:
            data[key] = bool(data[key])
        return data


def folder_problem(library: list[str], inbox: list[str], config_dir: Path, srr_folder: str = "",
                   need_library: bool = True) -> str | None:
    """Folder settings that could make SceneShelf touch the wrong files."""
    def real(path: str) -> Path:
        return Path(os.path.realpath(path))

    if not library and need_library:
        return _("Set at least one library folder.")
    config = real(str(config_dir))
    for path in library + inbox:
        if not path.startswith("/"):
            return _("%(path)s: use the full path inside the container, e.g. /data/music.", path=path)
        if real(path) == Path("/"):
            return _("The whole disk (/) cannot be a library or download folder.")
        if real(path) == config or config in real(path).parents or real(path) in config.parents:
            return _("%(path)s overlaps SceneShelf's own config folder.", path=path)
    for a in library:
        for b in inbox:
            ra, rb = real(a), real(b)
            if ra == rb or ra in rb.parents or rb in ra.parents:
                return _("The library (%(a)s) and the download folder (%(b)s) must not contain each other.",
                         a=a, b=b)
    for i, a in enumerate(library):
        for b in library[i + 1:]:
            ra, rb = real(a), real(b)
            if ra == rb or ra in rb.parents or rb in ra.parents:
                return _("The library folders %(a)s and %(b)s contain each other.", a=a, b=b)
    for i, a in enumerate(inbox):  # the inner one would look like a release in the outer one
        for b in inbox[i + 1:]:
            ra, rb = real(a), real(b)
            if ra == rb or ra in rb.parents or rb in ra.parents:
                return _("The download folders %(a)s and %(b)s contain each other.", a=a, b=b)
    if srr_folder.strip():
        folder = srr_folder.strip()
        if not folder.startswith("/"):
            return _("%(folder)s: use the full path inside the container, e.g. /data/srr.", folder=folder)
        if real(folder) == Path("/"):
            return _("The whole disk (/) cannot be the SRR folder.")
        for path in library + inbox:
            if real(path) == real(folder) or real(path) in real(folder).parents or real(folder) in real(path).parents:
                return _("The SRR folder must not be inside or around %(path)s: a scan would take it for releases.",
                         path=path)
    return None
