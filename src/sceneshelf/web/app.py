"""Web UI and HTTP API."""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import httpx
from markupsafe import Markup, escape
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.middleware.sessions import SessionMiddleware

from .. import i18n
from ..i18n import N_, _, _n
from .. import __version__
from .. import album_requests
from .. import backup as backups
from ..core import SceneShelf
from ..db import any_of
from ..library import organize, release_info, repair, scanner
from ..library.safefs import SafetyError, save_new_file
from ..predb import browse
from ..predb import stats as pre_stats
from ..predb.missing import Rule, export_csv, export_text
from ..predb.store import uncertain_hours, uncertain_reason
from ..scene import genres, names, srr
from ..sources.http import redact
from ..sources.srrdb import SrrdbUnavailable
from ..sources import artistinfo
from ..sources import discover as disc
from ..sources import dumps as dump_files
from ..settings import FIELD_TYPES, SECRET_FIELDS, folder_problem, valid_timezone
from . import auth

HERE = Path(__file__).parent
PAGE_SIZE = 100
PUBLIC_PATHS = ("/login", "/setup", "/static/", "/api/v1/health")
FORWARD_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def same_site_request(request: Request) -> bool:
    """A form sent from SceneShelf's own pages, not from another site the browser has open (CSRF).

    Browsers send Origin with every cross-site POST. Behind a reverse proxy the page's host may
    arrive as X-Forwarded-Host instead of Host.
    """
    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin is None:
        return True  # not from a browser page (curl, scripts)
    page = urlsplit(origin)
    if not page.hostname:
        return False  # "null": a sandboxed or privacy-stripped page
    default = {"http": 80, "https": 443}.get(page.scheme)
    page_host = (page.hostname, page.port or default)
    if _host_port(request.headers.get("host", ""), default) == page_host:
        return True
    # A proxy that rewrites Host hands the page's own on in X-Forwarded-Host or Forwarded: host=.
    forwarded = [h.strip() for h in request.headers.get("x-forwarded-host", "").split(",")]
    forwarded += re.findall(r'(?i)host="?([^;,"\s]+)', request.headers.get("forwarded", ""))
    return any(h and _host_port(h, default)[0] == page.hostname for h in forwarded)


def _host_port(value: str, default: int | None) -> tuple[str | None, int | None]:
    parts = urlsplit(f"//{value.strip()}")
    try:
        port = parts.port
    except ValueError:
        return None, None
    return parts.hostname, port or default


def from_trusted_proxy(host: str, trusted: str) -> bool:
    """The address is one of SCENESHELF_TRUSTED_PROXIES: an address or a range such as 172.18.0.0/16."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    for entry in (p.strip() for p in trusted.split(",") if p.strip()):
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


class SecureCookie:
    """The login cookie gets the Secure flag when the page was opened over HTTPS (also behind a
    trusted proxy that says so), so it never travels over plain HTTP afterwards. Plain HTTP on the
    LAN keeps working."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("scheme") != "https":
            return await self.app(scope, receive, send)

        async def secured(message):
            if message["type"] == "http.response.start":
                headers = [(name, value + b"; secure" if name.lower() == b"set-cookie"
                            and value.startswith(b"sceneshelf=") and b"secure" not in value.lower() else value)
                           for name, value in message.get("headers", [])]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, secured)


# Codes the pages show as words: states of jobs, releases and wanted releases, kinds of findings with
# their actions, what a sort did, the parts of the log. The filter ``t`` translates them.
STORED_WORDS = (
    N_("queued"), N_("running"), N_("done"), N_("failed"), N_("cancelled"),
    N_("wanted"), N_("searching"), N_("grabbed"), N_("ignored"), N_("waiting"),
    N_("new"), N_("ok"), N_("repaired"), N_("attention"), N_("unverified"), N_("error"), N_("imported"), N_("p2p"),
    N_("missing"), N_("foreign folder"), N_("unknown file"), N_("size mismatch"), N_("crc mismatch"), N_("tags changed"),
    N_("not on srrdb"), N_("no sfv"), N_("no nfo"), N_("not in sfv"), N_("playlist broken"), N_("zero filled"),
    N_("wrong name"), N_("jpeg not jpeg"), N_("jpeg zero filled"), N_("jpeg truncated"), N_("jpeg corrupt"), N_("jpeg grey filled"),
    N_("not jpeg"), N_("truncated"), N_("corrupt"), N_("grey filled"),
    N_("identical"), N_("cosmetic"), N_("local incomplete"), N_("local damaged"), N_("reference incomplete"),
    N_("reference damaged"), N_("different"),
    N_("keep"), N_("replace"), N_("retag"), N_("review"), N_("redownload"), N_("info"),
    N_("auto"), N_("hardlink"), N_("client"), N_("move"), N_("copy"), N_("trash"), N_("untrash"), N_("restore"), N_("write"),
    N_("health"), N_("library"), N_("requests"), N_("sort"), N_("backup"), N_("jobs"), N_("inbox"),
    N_("uploaded"), N_("exists"), N_("Unreadable"),
)

# One result in a message: worked (None: just a note), what, and details.
Line = tuple[bool | None, str, str]
# autobrr does not wait long for an external filter, and an answer after it stopped is lost.
AUTOBRR_LOOKUP_SECONDS = 10


class BodyLimit:
    """Refuse a request body above its route's limit while it arrives (413).

    Content-Length cannot be trusted: a chunked upload has none, and Starlette spools every
    upload to disk, so without this a client could fill the config disk.
    """

    def __init__(self, app, limits: dict[str, int], default: int = 16 * 1024 ** 2):
        self.app, self.limits, self.default = app, limits, default

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            return await self.app(scope, receive, send)
        path, root = scope["path"], scope.get("root_path", "")
        if root and path.startswith(root):
            path = path[len(root):] or "/"
        limit = self.limits.get(path, self.default)
        seen, refused = 0, False

        async def checked():
            nonlocal seen, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    refused = True
                    await PlainTextResponse(_("This upload is too large."), status_code=413)(scope, receive, send)
                    return {"type": "http.disconnect"}
            return message

        async def guarded(message):
            if not refused:
                await send(message)

        try:
            await self.app(scope, checked, guarded)
        except Exception:
            if not refused:
                raise


class BasePath:
    """Behind a reverse proxy at a path (SCENESHELF_BASE_URL): every local redirect gets the prefix.

    Routes redirect to paths such as "/missing"; this keeps them right without each one knowing the prefix.
    """

    def __init__(self, app, base: str):
        self.app, self.base = app, base.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.base:
            return await self.app(scope, receive, send)

        async def prefixed(message):
            if message["type"] == "http.response.start":
                headers = []
                for name, value in message.get("headers", []):
                    if (name.lower() == b"location" and value.startswith(b"/") and not value.startswith(b"//")
                            and value != self.base and not value.startswith(self.base + b"/")
                            and not value.startswith(self.base + b"?")):
                        value = self.base + value
                    headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, prefixed)


def local_target(target: str | None, default: str = "/") -> str:
    """Only a path on this server: never //other.site or a full address (open redirect)."""
    return target if target and target.startswith("/") and not target.startswith(("//", "/\\")) else default



# Settings pages, in the sidebar order (like Radarr and Sonarr).
SETTINGS_SECTIONS = [
    ("library", N_("Library & Inbox"), N_("Folders, automatic import and how releases get into the library.")),
    ("sorting", N_("Sorting"), N_("Folder templates, pre date or release date, genre spellings.")),
    ("health", N_("Health & Repair"), N_("Checks, repairs from the SRR, srrdb.com account and limits.")),
    ("predb", N_("Pre Data"), N_("predataba.se and NGP.re keys, m2v.ru, nfodb.ru, pre time sources and sync.")),
    ("clients", N_("Download Clients"), N_("Torrent client, SABnzbd or NZBGet, Soulseek (slskd).")),
    ("indexers", N_("Indexers"), N_("Newznab indexers and the automatic search for missing releases.")),
    ("backup", N_("Backup"), N_("Back up and restore your settings, library state, rules and history.")),
    ("general", N_("General"), N_("Language, time zone, login, API key and autobrr.")),
    ("about", N_("About"), N_("Version, what SceneShelf holds and where, and where to get help.")),
]

# What a stored secret is called in "Remove the stored …?".
# Colours of the interface (Settings -> General -> Appearance), stored in the settings, set on <html>.
THEME_MODES = [("system", N_("Like the system")), ("dark", N_("Dark")), ("light", N_("Light"))]
THEME_ACCENTS = [("violet", N_("Violet")), ("green", N_("Green")), ("blue", N_("Blue")), ("orange", N_("Orange")),
                 ("rose", N_("Rose")), ("teal", N_("Teal"))]

# Settings most people set once or never: hidden until "Show advanced" is on, like Radarr's.
ADVANCED_SETTINGS = frozenset({
    "inbox_settle_seconds", "transfer_mode", "sort_unknown_date", "genre_slash", "check_interval_hours",
    "srr_folder", "srr_own_for_srrdb", "srrdb_daily_budget", "srrdb_cache_days", "m2v_nfos_per_run",
    "genre_from_pre_field", "predb_sources", "predb_sync_hours", "missing_interval_hours", "timezone",
})

SECRET_NAMES = {
    "srrdb_password": N_("srrdb password"), "predatabase_key": N_("predataba.se key"), "ngp_key": N_("NGP.re key"),
    "sabnzbd_api_key": N_("SABnzbd API key"), "nzbget_password": N_("NZBGet password"), "slskd_api_key": N_("slskd API key"),
    "qbittorrent_password": N_("qBittorrent password"), "transmission_password": N_("Transmission password"),
    "deluge_password": N_("Deluge password"), "rtorrent_password": N_("rTorrent password"),
}


def create_app(core: SceneShelf, scheduler=None) -> FastAPI:
    app = FastAPI(title="SceneShelf", version=__version__, docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.add_extension("jinja2.ext.i18n")
    templates.env.policies["ext.i18n.trimmed"] = True
    templates.env.install_gettext_callables(i18n.translate, i18n.translate_n, newstyle=True)
    secret = core.state_get("session_secret")
    if not secret:
        secret = secrets.token_urlsafe(32)
        core.state_set("session_secret", secret)

    # -- template helpers ------------------------------------------------------
    def fmt_time(ts, fmt="%Y-%m-%d %H:%M"):
        if not ts:
            return "–"
        try:
            zone = ZoneInfo(core.settings.timezone)
        except Exception:
            zone = timezone.utc
        return datetime.fromtimestamp(int(ts), timezone.utc).astimezone(zone).strftime(fmt)

    SCENE_TAGS = {
        "PROPER": ("t-proper", "proper", N_("A fixed release that replaces a flawed one")),
        "REPACK": ("t-proper", "proper", N_("Packed again by the same group to fix a mistake")),
        "RERIP": ("t-proper", "proper", N_("Ripped again to fix a flawed rip")),
        "DIRFIX": ("t-fix", "repair", N_("Fixes the folder name of an earlier release")),
        "NFOFIX": ("t-fix", "repair", N_("Fixes the NFO of an earlier release")),
        "PROOFFIX": ("t-fix", "repair", N_("Adds or fixes the proof picture of an earlier release")),
        "SAMPLEFIX": ("t-fix", "repair", N_("Fixes the sample of an earlier release")),
        "TRACKFIX": ("t-fix", "repair", N_("Fixes single tracks of an earlier release")),
        "SFVFIX": ("t-fix", "repair", N_("Fixes the SFV of an earlier release")),
        "M3UFIX": ("t-fix", "repair", N_("Fixes the playlist of an earlier release")),
        "READ_NFO": ("t-nfo", "nfo", N_("The group explains something in the NFO")),
        "INTERNAL": ("t-int", "flag", N_("An internal release of the group")),
    }

    def scene_tags(name: str) -> list[tuple[str, str, str, str]]:
        """(label, css class, icon, tooltip) for the tags in a release name that matter: PROPER, DIRFIX ..."""
        out = []
        for tag in names.parse(name or "").tags:
            if tag in SCENE_TAGS:
                cls, ic, tip = SCENE_TAGS[tag]
                out.append((tag.replace("_", " "), cls, ic, tip))
        return out

    def short_date(value: str) -> str:
        """"2027-01-23" -> "Jan 23", "2027-01" -> "Jan 2027", "2027" -> "2027"."""
        parts = (value or "").split("-")
        try:
            if len(parts) == 3:
                return i18n.day_month(int(parts[1]), int(parts[2]))
            if len(parts) == 2:
                return f"{i18n.months()[int(parts[1]) - 1]} {parts[0]}"
        except (ValueError, IndexError):
            pass
        return value or ""

    def fmt_duration(seconds):
        seconds = int(seconds or 0)
        if not seconds:
            return ""
        hours, rest = divmod(seconds, 3600)
        return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"

    def fmt_size(num):
        if not num:
            return "–"
        units = ["B", "KB", "MB", "GB", "TB"]
        power = min(int(math.log(num, 1024)), len(units) - 1)
        return f"{i18n.decimal(num / 1024 ** power, 1)} {units[power]}"

    def ago(ts):
        if not ts:
            return _("never")
        delta = int(time.time()) - int(ts)
        for text, seconds in ((N_("%(n)sd ago"), 86400), (N_("%(n)sh ago"), 3600), (N_("%(n)sm ago"), 60)):
            if delta >= seconds:
                return _(text, n=delta // seconds)
        return _("just now")

    def label(value) -> str:
        """A word the code stores or defines in English (a state, a file type, a kind of finding)."""
        text = str(value or "")
        if text.startswith("repaired:"):  # "repaired:crc mismatch"
            return f"{_('repaired')}: {_(text.removeprefix('repaired:'))}"
        return _(text)

    def breakable(value):
        """Let long release names wrap after - _ . instead of mid-word."""
        text = str(escape(value))
        return Markup(re.sub(r"([-_./])", r"\1<wbr>", text))

    templates.env.filters.update(hue=lambda text: int(hashlib.md5(str(text).encode()).hexdigest()[:4], 16) % 360,
                                 source=lambda name: names.parse(name).source, short_date=short_date, scene_tags=scene_tags, time=fmt_time, size=fmt_size, duration=fmt_duration, ago=ago, urlquote=lambda v: quote(str(v)),
                                 wrap=breakable, num=i18n.number, decimal=i18n.decimal, short_day=i18n.short_day,
                                 month_year=i18n.month_year, round_up=pre_stats.round_up, t=label)
    # Cache-busting key from the static files themselves, so style changes always reach the browser.
    asset_key = hashlib.sha1(b"".join(f.read_bytes() for f in sorted((HERE / "static").iterdir())
                                       if f.is_file())).hexdigest()[:10]
    # What app.js says, so the page can hand it the translations.
    script_keys = re.findall(r'\btr\("([^"]+)"', (HERE / "static" / "app.js").read_text("utf-8"))
    templates.env.globals.update(script_texts=lambda: {text: _(text) for text in script_keys})
    templates.env.globals.update(uncertain_hours=uncertain_hours, uncertain_reason=uncertain_reason)
    templates.env.globals.update(version=__version__, asset_key=asset_key, base=core.env.base_url,
                                 settings_sections=SETTINGS_SECTIONS, theme_modes=THEME_MODES, theme_accents=THEME_ACCENTS, languages=list(i18n.LANGUAGES.items()),
                                 language=i18n.language, months=i18n.months, weekdays=lambda: [_(day) for day in i18n.WEEKDAYS])

    def appearance() -> tuple[str, str]:
        s = core.settings
        mode = s.theme_mode if s.theme_mode in dict(THEME_MODES) else "system"
        return mode, s.theme_accent if s.theme_accent in dict(THEME_ACCENTS) else "violet"
    templates.env.globals.update(appearance=appearance)

    def nav_counts() -> dict:
        marks = ",".join("?" * len(album_requests.OPEN))
        return {"inbox": core.db.scalar("SELECT COUNT(*) FROM releases WHERE location='inbox' AND status!='imported'") or 0,
                "requests": core.db.scalar(f"SELECT COUNT(*) FROM requests WHERE state IN ({marks})", album_requests.OPEN) or 0}
    templates.env.globals.update(nav_counts=nav_counts)

    def render(request: Request, name: str, **ctx) -> HTMLResponse:
        # A part loaded into a page (an NFO, a shelf) leaves the message to the page around it.
        partial = name.startswith("_")
        flash = request.session.pop("flash", None) if "session" in request.scope and not partial else None
        running = core.db.query("SELECT * FROM jobs WHERE state IN ('queued','running') ORDER BY id")
        return templates.TemplateResponse(request, name, {"flash": flash, "running_jobs": running,
                                                          "nav": name.split(".")[0],
                                                          "username": core.settings.auth_username, **ctx})

    def flash(request: Request, message: str, kind: str = "ok", lines: list[Line] = ()) -> None:
        """The message on top of the next page. ``lines``: one row per result; a failed one turns the message red."""
        if any(ok is False for ok, *_rest in lines):
            kind = "error"
        # It travels in the session cookie, which holds 4 KB: long texts are cut until everything fits.
        for width in (160, 80, 40, 20):
            request.session["flash"] = {"message": redact(message)[:4 * width], "kind": kind, "lines": [
                (ok, redact(label)[:width], redact(detail)[:width]) for ok, label, detail in lines[:8]]}
            if len(json.dumps(request.session["flash"])) <= 2500:
                break

    def usenet_ready() -> bool:
        return bool(core.settings.newznab and core.settings.usenet_client != "none")

    def start(request: Request, message: str, kind: str, title: str, func, **options) -> None:
        """Start a job and say so, or that the same one is already waiting or running."""
        if core.jobs.submit(kind, title, func, **options) is None:
            message = _("Already running: %(title)s.", title=title)
        flash(request, message)

    def back(request: Request, default: str = "/") -> RedirectResponse:
        referer = request.headers.get("referer")
        target = default
        if referer and same_site_request(request):
            parts = urlsplit(referer)
            target = local_target(parts.path + (f"?{parts.query}" if parts.query else ""), default)
        return RedirectResponse(target, status_code=303)

    def logged_in(request: Request) -> bool:
        """A login from this password: a new password ends every older login, on every device."""
        return bool(request.session.get("user")) and request.session.get("epoch", 0) == core.settings.auth_epoch

    def log_in(request: Request, username: str) -> None:
        request.session["user"] = username
        request.session["epoch"] = core.settings.auth_epoch

    def local_without_login(request: Request) -> bool:
        """"No login from the local network": only for a client SceneShelf can be sure of.

        Through a reverse proxy that is not in SCENESHELF_TRUSTED_PROXIES every request seems to come
        from the proxy's private address, so a forwarded request never counts as local then.
        """
        if not core.settings.auth_disabled_for_local or not request.client:
            return False
        if not core.env.trusted_proxies and any(h in request.headers for h in FORWARD_HEADERS):
            return False
        if from_trusted_proxy(request.client.host, core.env.trusted_proxies):
            # The address is still the proxy's own: it sent no X-Forwarded-For, so who is behind it is unknown.
            return False
        return auth.is_local(request.client.host)

    # -- auth middleware ------------------------------------------------------------
    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        base = core.env.base_url
        if base and (path == base or path.startswith(base + "/")):  # uvicorn puts the prefix into the path
            path = path[len(base):] or "/"
        s = core.settings
        key = request.headers.get("x-api-key") or request.query_params.get("apikey")
        key_ok = bool(key and s.api_key and hmac.compare_digest(key.encode(), s.api_key.encode()))
        if request.method not in SAFE_METHODS and not key_ok and not same_site_request(request):
            return PlainTextResponse(_("Refused: this form was sent from another site. Behind a reverse proxy, pass the Host header "
                                       "on to SceneShelf."), status_code=403)
        if path.startswith(PUBLIC_PATHS):
            return await call_next(request)
        if path.startswith("/api/"):
            if key_ok:
                return await call_next(request)
            # The pages ask for the running tasks here too: whoever may open them may ask.
            if logged_in(request) or local_without_login(request):
                return await call_next(request)
            return JSONResponse({"error": "missing or wrong API key"}, status_code=401)
        if not s.auth_username:
            return RedirectResponse(f"{core.env.base_url}/setup", status_code=303)
        if logged_in(request) or local_without_login(request):
            return await call_next(request)
        return RedirectResponse(f"{core.env.base_url}/login?next={quote(path)}", status_code=303)

    app.add_middleware(SessionMiddleware, secret_key=secret, session_cookie="sceneshelf", same_site="lax",
                       max_age=30 * 86400)
    app.add_middleware(SecureCookie)
    app.add_middleware(BasePath, base=core.env.base_url)
    slack = 64 * 1024  # the form around the file
    app.add_middleware(BodyLimit, limits={"/predb/upload": 1024 ** 3 + slack, "/backups/upload": backups.MAX_UPLOAD + slack,
                                          "/predb-backups/upload": 16 * 1024 ** 3 + slack})
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request):
        if core.settings.auth_username:
            return RedirectResponse("/", status_code=303)
        if core.db.scalar("SELECT 1 FROM settings WHERE key='language'") is None:  # a first guess, to change later
            core.settings_store.save({"language": i18n.from_browser(request.headers.get("accept-language", ""))})
        return render(request, "setup.html")

    @app.post("/setup")
    def setup_save(request: Request, username: str = Form(...), password: str = Form(...),
                   password_repeat: str = Form("")):
        if core.settings.auth_username:
            raise HTTPException(403)
        if len(password) < 8:
            flash(request, _("Use at least 8 characters for the password."), "error")
            return RedirectResponse("/setup", status_code=303)
        if password != password_repeat:
            flash(request, _("The two passwords do not match."), "error")
            return RedirectResponse("/setup", status_code=303)
        core.settings_store.save({"auth_username": username.strip(), "auth_password_hash": auth.hash_password(password)})
        log_in(request, username.strip())
        flash(request, _("Welcome to SceneShelf. Set your folders first."))
        return RedirectResponse("/settings/library", status_code=303)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/"):
        if not core.settings.auth_username:  # e.g. the same tab, reloaded after a password reset
            return RedirectResponse("/setup", status_code=303)
        return render(request, "login.html", next=next)

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
        s = core.settings
        if username == s.auth_username and auth.verify_password(password, s.auth_password_hash):
            log_in(request, username)
            return RedirectResponse(local_target(next), status_code=303)
        time.sleep(1)
        flash(request, _("Wrong username or password."), "error")
        return RedirectResponse("/login", status_code=303)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # -- dashboard ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        events = core.db.query("SELECT * FROM events ORDER BY id DESC LIMIT 12")
        recent_jobs = core.db.query("SELECT * FROM jobs WHERE state NOT IN ('queued','running') ORDER BY id DESC LIMIT 6")
        attention = core.db.query("SELECT * FROM releases WHERE location='library' AND status IN ('attention','error') "
                                  "ORDER BY checked_at DESC LIMIT 8")
        rules = [core.rule_numbers(rule) for rule in core.rules() if rule.enabled]
        s = core.settings
        return render(request, "dashboard.html", stats=core.stats(), events=events, recent_jobs=recent_jobs,
                      attention=attention, reports=rules, settings=s)

    @app.post("/actions/{action}")
    def run_action(request: Request, action: str):
        titles = {
            "scan": ("scan", _("Scan folders"), core.scan),
            "drop-gone": ("scan", _("Remove vanished releases from the list"), lambda job: core.scan(job, drop_gone=True)),
            "check": ("check", _("Check new releases"), lambda job: core.check_all(job, only_unchecked=True)),
            "check-all": ("check", _("Check whole library"), lambda job: core.check_all(job, before=int(time.time()))),
            "inbox": ("import", _("Import inbox"), core.import_inbox),
            "missing": ("missing", _("Refresh wanted list"), core.refresh_missing),
            "predb-sync": ("predb-sync", _("Sync predataba.se"), core.sync_predb),
            "ngp-sync": ("ngp-sync", _("Follow NGP.re"), core.sync_ngp),
            "m2v-sync": ("m2v-sync", _("Follow m2v.ru"), core.sync_m2v),
            "repair-all": ("repair", _("Repair releases"), core.repair_all),
            "discover": ("discover", _("Look up upcoming releases"), core.refresh_discover),
            "trash-foreign": ("trash-foreign", _("Move foreign folders to the trash"), core.trash_all_foreign),
            "requests": ("requests", _("Look after requests"), core.check_requests),
        }
        if action not in titles:
            raise HTTPException(404)
        kind, title, func = titles[action]
        start(request, _("Started: %(title)s.", title=title), kind, title, func, args={"only_unchecked": action == "check"})
        return back(request)

    # -- library ----------------------------------------------------------------------
    INDEXER_CATEGORIES = [("3000", N_("All music")), ("3010", "MP3"), ("3040", N_("Lossless (FLAC)")),
                          ("3010,3040", N_("MP3 and lossless"))]

    @app.get("/library", response_class=HTMLResponse)
    def library(request: Request, status: str = "", q: str = "", genre: str = "", page: int = 1,
                sort: str = "name", view: str = ""):
        view = view if view in ("table", "covers") else request.cookies.get("library_view", "table")
        if view not in ("table", "covers"):
            view = "table"
        clauses, params = ["location='library'"], []
        if status == "issues":
            clauses.append("status IN ('attention','error')")
        elif status == "repairable":
            clauses.append("id IN (SELECT release_id FROM findings WHERE action IN ('replace','retag') AND resolved=0)")
        elif status == "duplicates":
            clauses.append("lower(name) IN (SELECT lower(name) FROM releases WHERE location='library' "
                           "GROUP BY lower(name) HAVING COUNT(*) > 1)")
        elif status == "foreign":
            clauses.append("id IN (SELECT release_id FROM findings WHERE kind='foreign_folder' AND resolved=0)")
        elif status == "names":
            clauses.append("id IN (SELECT release_id FROM findings WHERE kind='wrong_name' AND resolved=0)")
        elif status == "upload":
            clauses.append("id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(list(core.uploadable())))
        elif status:
            clauses.append("status=?")
            params.append(status)
        if q:
            clauses.append("(name LIKE ? OR genre_exact LIKE ?)")
            params += [f"%{q.replace(' ', '%')}%", f"%{q}%"]
        if listed := genres.split(genre):  # the main genre or the exact one: "Hard Rock" also finds "Classic Hard Rock"
            clauses.append(any_of("genre LIKE ? OR genre_exact LIKE ?" for _ in listed))
            params += [f"%{g}%" for g in listed for _ in (1, 2)]
        order = {"name": "name COLLATE NOCASE", "pre": "pretime DESC", "checked": "checked_at DESC",
                 "genre": "genre COLLATE NOCASE, name"}.get(sort, "name COLLATE NOCASE")
        where = " AND ".join(clauses)
        total = core.db.scalar(f"SELECT COUNT(*) FROM releases WHERE {where}", params)
        rows = core.db.query(f"SELECT * FROM releases WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                             params + [PAGE_SIZE, (max(page, 1) - 1) * PAGE_SIZE])
        counts = {r["status"]: r["n"] for r in core.db.query(
            "SELECT status, COUNT(*) n FROM releases WHERE location='library' GROUP BY status")}
        response = render(request, "library.html", rows=rows, total=total, page=page, pages=max(1, math.ceil(total / PAGE_SIZE)),
                      status=status, q=q, genre=genre, sort=sort, counts=counts, view=view,
                      repairable=len(core.repair_waiting()), foreign=core.foreign_folders() if status == "foreign" else [],
                      foreign_n=core.stats_foreign(),
                      names_n=core.db.scalar("SELECT COUNT(*) FROM findings f JOIN releases r ON r.id = f.release_id "
                                             "WHERE f.kind='wrong_name' AND f.resolved=0 AND r.location='library'") or 0,
                      uploadable=len(core.uploadable()) if core.settings.srrdb_uploads else 0,
                      duplicates=core.db.scalar("SELECT COUNT(*) FROM releases WHERE location='library' AND lower(name) IN "
                                                "(SELECT lower(name) FROM releases WHERE location='library' "
                                                "GROUP BY lower(name) HAVING COUNT(*) > 1)") or 0)
        response.set_cookie("library_view", view, max_age=365 * 86400, samesite="lax", httponly=True)
        return response

    @app.get("/release/{release_id}", response_class=HTMLResponse)
    def release_page(request: Request, release_id: int):
        row = core.db.one("SELECT * FROM releases WHERE id=?", (release_id,))
        if row is None:
            raise HTTPException(404)
        findings = core.db.query("SELECT * FROM findings WHERE release_id=? ORDER BY action='keep', filename",
                                 (release_id,))
        plans = core.plan([release_id], location=row["location"])
        folder_srr = Path(row["path"]) / f"{row['name']}.srr"
        srr_cached = "srrdb" if folder_srr.is_file() or core.srr_file(row["name"]) else \
            "own" if core.srr_file(row["name"], own=True) else ""
        pre = core.db.one("SELECT * FROM pre WHERE name=?", (row["name"],))
        nukes = core.pre.nuke_history(pre["ext_id"]) if pre else []
        nuke_state = {"nuked": pre["nuked"], "reason": pre["reason"],
                      "lifted": (nukes[-1]["reason"] or "") if nukes and not pre["nuked"] else None} if pre else {}
        folder = Path(row["path"])
        tracks = release_info.tracklist(folder, row["artist"], row["grp"]) if folder.is_dir() else []
        # tracks the check found missing appear as gaps in the list
        for f in findings:
            name = f["filename"]
            if f["kind"] == "missing" and not f["resolved"] and Path(name).suffix.lower() in scanner.AUDIO_EXTS:
                base = Path(name).name
                tracks.append({"file": name, "size": 0, "length": 0, "bitrate": 0, "artist": "", "missing": True,
                               "number": str(int(base.split("-")[0])) if base.split("-")[0].isdigit() else "",
                               "title": release_info.title_from_filename(Path(base).stem, row["artist"], row["grp"])})
        tracks.sort(key=lambda t: t["file"].lower())
        files = release_info.file_list(folder) if folder.is_dir() else []
        present_names = {f["name"].lower() for f in files}
        for f in findings:  # files the check found missing belong in the list too
            if f["kind"] == "missing" and not f["resolved"] and "*" not in f["filename"] \
                    and f["filename"].lower() not in present_names:
                ext = Path(f["filename"]).suffix.lower()
                files.append({"name": f["filename"], "size": 0, "missing": True,
                              "kind": N_("Audio") if ext in scanner.AUDIO_EXTS else release_info.FILE_KINDS.get(ext, N_("Other"))})
        files.sort(key=lambda f: f["name"].lower())
        file_notes = {f["filename"].lower(): f for f in findings if not f["resolved"]}
        has_cover = folder.is_dir() and release_info.cover_file(folder) is not None
        wanted = core.db.one("SELECT state FROM wanted WHERE name=? AND state IN ('wanted','searching','grabbed')",
                             (row["name"],))
        upload_kind, upload_files = upload_plan(row)
        copies = core.other_copies(release_id)
        keep = None
        if copies:  # the copy SceneShelf would keep: the healthiest, then the most complete
            keep = min(copies + [row], key=core.duplicate_key)
        return render(request, "release.html", r=row, findings=findings, plan=plans[0] if plans else None,
                      srr_cached=srr_cached, pre=pre, settings=core.settings, nukes=nukes, nuke_state=nuke_state,
                      upload_kind=upload_kind, upload_files=upload_files, copies=copies, keep=keep,
                      tracks=tracks, has_cover=has_cover, wanted=wanted, files=files, file_notes=file_notes,
                      length=sum(t["length"] for t in tracks), present=[t for t in tracks if not t.get("missing")],
                      problems={f["filename"].lower(): f for f in findings
                                if not f["resolved"] and f["action"] not in ("keep", "info")})

    @app.post("/release/{release_id}/{action}")
    def release_action(request: Request, release_id: int, action: str):
        row = core.db.one("SELECT * FROM releases WHERE id=?", (release_id,))
        if row is None:
            raise HTTPException(404)
        name = row["name"]
        if action == "check":
            start(request, _("Check started."), "check-one", _("Check %(name)s", name=name),
                  lambda job: (core.enrich_release(release_id), core.check_release(release_id, apply_repairs=False),
                               _("checked"))[-1], key=str(release_id))
        elif action == "repair":
            start(request, _("Repair started. Replaced files are backed up."), "check-one", _("Repair %(name)s", name=name),
                  lambda job: (core.check_release(release_id, apply_repairs=True), _("repaired"))[-1],
                  key=f"repair {release_id}")  # a waiting check must not swallow it
        elif action == "regenre":
            core.db.execute("UPDATE releases SET genre=NULL, genre_exact=NULL, genre_source=NULL WHERE id=?", (release_id,))
            core.enrich_release(release_id)
            flash(request, _("The genre was read again."))
        elif action == "sort":
            plans = core.plan([release_id], location=row["location"])
            start(request, _("Sorting started."), "sort", _("Sort %(name)s", name=name),
                  lambda job: core.apply_plans(plans, job, from_inbox=row["location"] == "inbox"), key=str(release_id))
        elif action == "import":
            if row["location"] != "inbox":  # an old inbox page: it has been moved into the library since
                flash(request, _("%(name)s is in the library already.", name=name))
                return back(request)
            folder = Path(row["path"])
            start(request, _("Import started."), "import", _("Import %(name)s", name=name),
                  lambda job: core.import_folder(folder, job, approved=True), key=str(folder),
                  args={"folder": str(folder), "approved": True})
        elif action == "rename":
            try:
                new_name = core.rename_to_release_name(release_id)
            except (ValueError, SafetyError, OSError) as exc:
                flash(request, _("Not renamed: %(exc)s", exc=exc), "error")
                return back(request)
            flash(request, _("Renamed to %(name)s. Sorting → History can undo it.", name=new_name))
            core.jobs.submit("check-one", _("Check %(name)s", name=new_name), lambda job: (core.enrich_release(release_id),
                             core.check_release(release_id, apply_repairs=False), _("checked"))[-1], key=str(release_id))
        elif action == "srr":
            checker = core.checker()
            core.write_own(checker.own_srr_path(name), checker.build_srr(Path(row["path"])), private=False)
            flash(request, _("SRR created from the local files."))
        elif action == "upload":
            try:
                message, sent = upload_release(release_id)
                flash(request, message, lines=[(True, name, "") for name in sent])
            except (SrrdbUnavailable, PermissionError, httpx.HTTPError, srr.SrrError) as exc:
                flash(request, _("Not uploaded: %(exc)s", exc=exc), "error")
        elif action == "trash":
            others = core.other_copies(release_id)
            try:
                batch = core.trash_copy(release_id)
            except (ValueError, SafetyError, OSError) as exc:
                flash(request, _("Not moved: %(exc)s", exc=exc), "error")
                return back(request)
            flash(request, _("This copy is in the trash folder now. Sorting → History can put it back (run %(batch)s).",
                             batch=batch))
            kept = min(others, key=core.duplicate_key)
            return RedirectResponse(f"{core.env.base_url}/release/{kept['id']}", status_code=303)
        elif action == "wanted":
            core.db.execute("INSERT INTO wanted(name, state, note, renew, updated_at) VALUES(?,'wanted',?,1,?) "
                            "ON CONFLICT(name) DO UPDATE SET state='wanted', attempts=0, note=excluded.note, renew=1, "
                            "updated_at=excluded.updated_at", (name, _("added by hand"), int(time.time())))
            if usenet_ready():
                start(request, _("Added to the wanted list. Searching the indexers for it."), "grab",
                      _("Usenet: %(name)s", name=name), lambda job: core.grab_usenet(name), key=name)
            else:
                flash(request, _("Added to the wanted list. Wanted shows its progress."))
        else:
            raise HTTPException(404)
        return back(request)

    def upload_plan(row) -> tuple[str, list[str]]:
        """What an upload would send: ("srr", []) for a release srrdb lacks, ("files", names), or ("", [])."""
        kind = core.uploadable().get(row["id"], "")
        if kind != "files":
            return kind, []
        return kind, [f["filename"] for f in core.db.query(
            "SELECT filename FROM findings WHERE release_id=? AND upload_candidate=1 AND resolved=0 ORDER BY filename",
            (row["id"],))]

    def upload_release(release_id: int) -> tuple[str, list[str]]:
        """What to tell about the upload, and the files srrdb took."""
        s = core.settings
        if not s.srrdb_uploads:
            return _("Uploads are switched off in the settings."), []
        row = core.db.one("SELECT * FROM releases WHERE id=?", (release_id,))
        if row is None or not upload_plan(row)[0]:
            return _("Nothing to upload."), []
        client = core.srrdb()
        details = client.details(row["name"], refresh=True)
        folder = Path(row["path"])
        if details is None:
            data = core.srr_file(row["name"], own=True).read_bytes()
            srr.read(data)  # never upload one that is cut off
            result = client.upload_srr(f"{row['name']}.srr", data)
            client.details(row["name"], refresh=True)
            core.event("info", "srrdb", _("SRR upload: %(result)s", result=_(result)), row["name"])
            return {"uploaded": _("The SRR is on srrdb now. Thanks for sharing!"),
                    "exists": _("srrdb already has this release.")}.get(result, f"srrdb: {result}"), []
        sent = []
        for finding in core.db.query("SELECT * FROM findings WHERE release_id=? AND upload_candidate=1 AND resolved=0",
                                     (release_id,)):
            path = repair.on_disk(folder, finding["filename"])
            sub = finding["filename"].rsplit("/", 1)[0] if "/" in finding["filename"] else ""
            if path.exists() and client.add_file(details.name, path.name, path.read_bytes(), sub):
                sent.append(finding["filename"])
                core.db.execute("UPDATE findings SET resolved=1 WHERE id=?", (finding["id"],))
        client.details(row["name"], refresh=True)
        core.event("info", "srrdb", _("uploaded %(sent)s", sent=', '.join(sent) or _("nothing")), row["name"])
        return _("Uploaded to srrdb:") if sent else _("srrdb accepted none of the files."), sent

    @app.post("/finding/{finding_id}/trash")
    def trash_finding_folder(request: Request, finding_id: int):
        try:
            batch = core.trash_foreign(finding_id)
        except (ValueError, SafetyError, OSError) as exc:
            flash(request, _("Not moved: %(exc)s", exc=exc), "error")
            return back(request)
        flash(request, _("The folder is in the trash folder now. Sorting → History can put it back (run %(batch)s).",
                         batch=batch))
        return back(request)

    @app.post("/finding/{finding_id}/resolve")
    def resolve_finding(request: Request, finding_id: int):
        core.hide_finding(finding_id)
        return back(request)

    # -- inbox ----------------------------------------------------------------------
    @app.get("/inbox", response_class=HTMLResponse)
    def inbox(request: Request):
        rows = core.db.query(
            "SELECT r.*, r.status IN ('unverified', 'attention') "
            "AND NOT EXISTS(SELECT 1 FROM findings WHERE release_id=r.id AND action='redownload' AND resolved=0) "
            "AND NOT EXISTS(SELECT 1 FROM releases l WHERE l.location='library' AND l.name=r.name COLLATE NOCASE) AS held "
            "FROM releases r WHERE r.location='inbox' ORDER BY r.status='imported', r.seen_at DESC LIMIT 300")
        importable = {r["id"] for r in rows if r["held"] and organize.sortable_name(r["name"])}
        return render(request, "inbox.html", rows=rows, importable=importable, settings=core.settings)

    # -- sorting ----------------------------------------------------------------------
    @app.get("/sorting", response_class=HTMLResponse)
    def sorting(request: Request, template: str = ""):
        s = core.settings
        tpl = template or s.sort_template
        error = ""
        plans = []
        try:
            organize.template_tokens(tpl)
            plans = [p for p in core.plan(template=tpl) if p.changes]
        except organize.TemplateError as exc:
            error = str(exc)
        batches = core.db.query("SELECT batch, MIN(created_at) created, COUNT(*) n, SUM(undone) undone, "
                                "GROUP_CONCAT(DISTINCT op) ops FROM journal GROUP BY batch ORDER BY created DESC LIMIT 20")
        return render(request, "sorting.html", template=tpl, plans=plans[:300], plan_count=len(plans), error=error,
                      batches=batches, settings=s, tokens=sorted(organize.TOKENS))

    @app.post("/sorting/apply")
    def sorting_apply(request: Request, template: str = Form(...), save: str = Form("")):
        try:
            organize.template_tokens(template)
        except organize.TemplateError as exc:
            flash(request, str(exc), "error")
            return back(request)
        if save:
            core.settings_store.save({"sort_template": template})
        plans = core.plan(template=template)
        start(request, _("Sorting %(n)s releases. You can undo the whole run.", n=sum(p.changes for p in plans)),
              "sort", _("Sort library"), lambda job: core.apply_plans(plans, job))
        return RedirectResponse("/sorting", status_code=303)

    @app.post("/sorting/undo/{batch}")
    def sorting_undo(request: Request, batch: str):
        try:
            problems = core.undo(batch)
        except SafetyError as exc:  # a sort or import is moving files
            flash(request, str(exc), "error")
            return RedirectResponse("/sorting", status_code=303)
        lines = [(False, problem, "") for problem in problems[:5]]
        if more := len(problems) - len(lines):
            lines.append((None, _("and %(n)s more", n=more), ""))
        flash(request, _("Undone with problems:") if problems else _("Undone."), lines=lines)
        return RedirectResponse("/sorting", status_code=303)

    # -- missing ----------------------------------------------------------------------
    @app.get("/missing", response_class=HTMLResponse)
    def missing(request: Request):
        reports = [core.rule_numbers(rule) for rule in core.rules()]
        wanted = core.db.query("SELECT w.*, r.name AS rule FROM wanted w LEFT JOIN rules r ON r.id=w.rule_id "
                               "WHERE state NOT IN ('done','ignored') ORDER BY w.updated_at DESC LIMIT 200")
        s = core.settings
        return render(request, "missing.html", reports=reports, wanted=wanted,
                      usenet=usenet_ready(), slskd=bool(s.slskd_url))

    # -- requests ----------------------------------------------------------------------
    REQUEST_STATES = {"waiting": (N_("waiting"), "queued"), "scene-found": (N_("pre is out"), "wanted"),
                      "scene-grabbed": ("Usenet", "grabbed"), "p2p-loading": (N_("downloading"), "running"),
                      "choose": (N_("choose a folder"), "attention"), "p2p": (N_("P2P copy"), "p2p"),
                      "inbox": (N_("in the inbox"), "info"), "done": (N_("done"), "done")}

    @app.get("/requests", response_class=HTMLResponse)
    def requests_page(request: Request):
        s = core.settings
        rows = core.db.query("SELECT * FROM requests ORDER BY state = 'done', CASE WHEN state = 'done' THEN -updated_at "
                             "ELSE id END LIMIT 300")
        return render(request, "requests.html", open=[r for r in rows if r["state"] != "done"],
                      done=[r for r in rows if r["state"] == "done"][:30], states=REQUEST_STATES,
                      sources=album_requests.SOURCES, formats=album_requests.FORMATS,
                      usenet=usenet_ready(), slskd=bool(s.slskd_url),
                      prefill_artist=request.query_params.get("artist", ""),
                      prefill_title=request.query_params.get("title", ""))

    @app.post("/requests")
    def request_add(request: Request, artist: str = Form(""), title: str = Form(""), source: str = Form("both"),
                    format: str = Form("MP3"), keep_scene: str = Form(""), exact: str = Form("")):
        try:
            rid = core.add_request(artist, title, source, format, bool(keep_scene), exact)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return back(request, "/requests")
        core.jobs.submit("requests", _("Look after requests"), core.check_requests, key=str(rid))
        req = album_requests.load(core.db, rid)
        flash(request, _("Request added: %(request)s. SceneShelf looks for it now and then every hour.",
                         request=req.exact_name or f"{req.artist} - {req.title or _('the next album')}"))
        return back(request, "/requests")

    @app.post("/requests/{request_id}/delete")
    def request_delete(request: Request, request_id: int):
        core.db.execute("DELETE FROM requests WHERE id=?", (request_id,))
        flash(request, _("Request removed. Files it brought stay where they are."))
        return RedirectResponse(f"{core.env.base_url}/requests", status_code=303)

    @app.post("/rules")
    def rule_save(request: Request, rule_id: int = Form(0), name: str = Form(...), genre: str = Form(...),
                  match_mode: str = Form("contains"), sections: str = Form("MP3"), date_from: str = Form(""),
                  date_to: str = Form(""), exclude: str = Form(""), include_nuked: str = Form(""),
                  skip_dupes: str = Form(""), auto_grab: str = Form("off"), enabled: str = Form("")):
        if match_mode != "regex":
            genre = ", ".join(genres.split(genre))
        if not genre.strip():
            flash(request, _("Enter at least one genre."), "error")
            return RedirectResponse("/missing", status_code=303)
        values = (name.strip(), genre.strip(), match_mode, sections.upper().replace(" ", ""), date_from or None,
                  date_to or None, exclude.strip(), int(bool(include_nuked)), int(bool(skip_dupes)), auto_grab,
                  int(bool(enabled)))
        columns = ("name", "genre", "match_mode", "sections", "date_from", "date_to", "exclude", "include_nuked",
                   "skip_dupes", "auto_grab", "enabled")
        if problem := Rule.from_row({"id": rule_id, **dict(zip(columns, values))}).problem():
            flash(request, _("Watch rule not saved: %(problem)s", problem=problem), "error")
            return RedirectResponse("/missing", status_code=303)
        if rule_id:
            core.db.execute("UPDATE rules SET name=?, genre=?, match_mode=?, sections=?, date_from=?, date_to=?, "
                            "exclude=?, include_nuked=?, skip_dupes=?, auto_grab=?, enabled=? WHERE id=?",
                            (*values, rule_id))
        else:
            core.db.execute("INSERT INTO rules(name, genre, match_mode, sections, date_from, date_to, exclude, "
                            "include_nuked, skip_dupes, auto_grab, enabled) VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
        flash(request, _("Watch rule saved."))
        return RedirectResponse("/missing", status_code=303)

    @app.post("/rules/{rule_id}/delete")
    def rule_delete(request: Request, rule_id: int):
        core.db.execute("DELETE FROM rules WHERE id=?", (rule_id,))
        core.db.execute("DELETE FROM settings WHERE key=?", (f"_state.kept.rule.{rule_id}",))
        flash(request, _("Watch rule deleted."))
        return RedirectResponse("/missing", status_code=303)

    @app.get("/missing/{rule_id}", response_class=HTMLResponse)
    def missing_rule(request: Request, rule_id: int, month: str = ""):
        report = core.report(rule_id)
        if report is None:
            raise HTTPException(404)
        items = report.missing
        if month:
            items = [m for m in items if fmt_time(m.pretime, "%Y-%m") == month]
        years = sorted({k[:4] for k in report.by_month})
        s = core.settings
        states = {r["name"].lower(): r for r in core.db.query("SELECT * FROM wanted")}
        return render(request, "rule.html", report=report, items=items[:1000], item_count=len(items), month=month,
                      years=years, states=states, usenet=usenet_ready(), slskd=bool(s.slskd_url))

    @app.get("/missing/{rule_id}/export.{fmt}")
    def missing_export(rule_id: int, fmt: str):
        report = core.report(rule_id)
        if report is None or fmt not in ("txt", "csv"):
            raise HTTPException(404)
        body = export_text(report) if fmt == "txt" else export_csv(report)
        filename = f"sceneshelf-missing-{report.rule.name.replace(' ', '_')}.{fmt}"
        return PlainTextResponse(body, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}"})

    @app.post("/wanted/{action}")
    def wanted_action(request: Request, action: str, name: str = Form(...)):
        now = int(time.time())
        if action == "ignore":
            core.db.execute("INSERT INTO wanted(name, state, updated_at) VALUES(?, 'ignored', ?) "
                            "ON CONFLICT(name) DO UPDATE SET state='ignored', renew=0, "
                            "updated_at=excluded.updated_at", (name, now))
            flash(request, _("Ignoring %(name)s.", name=name))
        elif action == "usenet":
            start(request, _("Searching the indexers for %(name)s.", name=name), "grab", _("Usenet: %(name)s", name=name),
                  lambda job: core.grab_usenet(name), key=name)
        elif action == "reset":
            core.db.execute("UPDATE wanted SET state='wanted', attempts=0, updated_at=? WHERE name=?", (now, name))
        elif action == "add":
            core.db.execute("INSERT OR IGNORE INTO wanted(name, state, note, updated_at) VALUES(?,?,?,?)",
                            (name, "wanted", _("added on Discover"), now))
            flash(request, _("Added %(name)s to the wanted list.", name=name))
        else:
            raise HTTPException(404)
        return back(request)

    slsk_searches: dict[str, tuple[float, str, list]] = {}

    @app.get("/soulseek", response_class=HTMLResponse)
    def soulseek(request: Request, name: str = "", request_id: int = Query(0, alias="request")):
        client = core.slskd()
        if client is None:
            flash(request, _("Set up slskd in the settings first."), "error")
            return back(request)
        req = album_requests.load(core.db, request_id) if request_id else None
        if request_id and (req is None or not req.album):
            flash(request, _("This request has no album title yet."), "error")
            return back(request)
        if not req and not name:
            raise HTTPException(404)
        if req:
            name = req.exact_name or f"{req.artist} - {req.album}"
        pre = core.db.one("SELECT files FROM pre WHERE name=?", (name,)) if not req else None
        expected = (pre["files"] - 3) if pre and pre["files"] and pre["files"] > 3 else None
        try:
            if req and req.exact_name:
                candidates = client.find_release(req.exact_name)
            elif req:
                candidates = client.find(req.artist, req.album, req.tracks or None)
            else:
                candidates = client.search(name, expected)
        except Exception as exc:
            flash(request, f"slskd: {exc}", "error")
            return back(request)
        # Search results can be far larger than a cookie, so they stay on the server for a while.
        now = time.time()
        for token in [t for t, (ts, _, _) in slsk_searches.items() if now - ts > 3600]:
            del slsk_searches[token]
        token = secrets.token_urlsafe(12)
        slsk_searches[token] = (now, f"request:{req.id}" if req else name, candidates)
        return render(request, "soulseek.html", name=name, candidates=candidates, token=token, req=req)

    @app.post("/soulseek/download")
    def soulseek_download(request: Request, token: str = Form(...), index: int = Form(...)):
        client = core.slskd()
        try:
            _unused, name, candidates = slsk_searches[token]
            cand = candidates[index]
        except (KeyError, IndexError):
            flash(request, _("That search has expired. Search again."), "error")
            return RedirectResponse("/missing", status_code=303)
        if client is None:
            flash(request, _("Set up slskd in the settings first."), "error")
            return RedirectResponse("/settings/clients", status_code=303)
        if name.startswith("request:"):
            try:
                core.start_p2p_download(int(name[8:]), cand)
            except Exception as exc:
                flash(request, f"slskd: {exc}", "error")
                return RedirectResponse(f"{core.env.base_url}/requests", status_code=303)
            req = album_requests.load(core.db, int(name[8:]))
            flash(request, _("Download queued in slskd from %(user)s.", user=cand.username) + " " + (
                _("The inbox import checks it and sorts it in when it is complete.") if req and req.exact_name else
                _("It goes to the P2P folder when it is complete.")))
            return RedirectResponse(f"{core.env.base_url}/requests", status_code=303)
        try:
            client.download(cand)
        except Exception as exc:
            flash(request, f"slskd: {exc}", "error")
            return RedirectResponse("/missing", status_code=303)
        core.db.execute("INSERT INTO wanted(name, state, note, updated_at) VALUES(?, 'grabbed', ?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET state='grabbed', note=excluded.note, updated_at=excluded.updated_at",
                        (name, _("via Soulseek"), int(time.time())))
        flash(request, _("Download queued in slskd from %(user)s.", user=cand.username))
        return RedirectResponse("/missing", status_code=303)

    # -- pre database --------------------------------------------------------------------
    def count_facets() -> dict:
        sections = [r["section"] for r in core.db.query(
            "SELECT section, COUNT(*) n FROM pre WHERE section IS NOT NULL GROUP BY section HAVING n >= 100")]
        music, topics = [], []
        for genre, spoken, n in core.db.connect().execute(
                "SELECT genre, COALESCE(section, '') LIKE 'AUDIOBOOK%', COUNT(*) FROM pre "
                "WHERE genre IS NOT NULL GROUP BY 1, 2"):
            (topics if spoken else music).append((genre, n))
        choices = genres.choices(music)
        # An audiobook's genre is its topic: any word can be one, but "Speech" or "Audio Books" says nothing.
        no_topic = {"speech", "audiobook", "audiobooks", "hoerbuch", "hörbuch", "talbok", "other"}
        topics = [(genre, n) for genre, n in genres.choices(topics, tidy=False)
                  if n >= 3 and genres.spelling_key(genre) not in no_topic]
        return {"sections": sorted({*sections, *(s.split("-", 1)[0] for s in sections)}, key=str.casefold),
                "topics": topics,
                "popular_topics": sorted((genre for genre, _ in topics[:14]), key=str.casefold),
                "genres": choices,
                "popular": sorted((genre for genre, _ in choices[:14]), key=str.casefold)}  # quick chips

    def pre_facets() -> dict:
        """Sections and genres for the filters, A to Z."""
        return core.kept("facets", count_facets)

    @app.get("/genres", response_class=HTMLResponse)
    def genre_list(request: Request, of: str = ""):
        """What the genre dialog offers, by family: the genres of the PreDB, or those of the library."""
        own: dict[str, int] = {}
        for column in ("genre", "genre_exact"):  # the main genres and the exact ones
            for r in core.db.query(f"SELECT {column} g, COUNT(*) n FROM releases WHERE location='library' "
                                   f"AND {column} IS NOT NULL GROUP BY {column}"):
                own[r["g"]] = max(own.get(r["g"], 0), r["n"])
        if of == "audiobooks":
            return render(request, "_genres.html", own=False, families={"Audiobook": [
                (genre, genres.spelling_key(genre), count) for genre, count in pre_facets()["topics"]]})
        if of == "library":
            choices = genres.choices(list(own.items()), tidy=False)
        else:
            choices = pre_facets()["genres"]
            known = {genres.spelling_key(genre) for genre, _ in choices}
            choices = choices + [(g, 0) for g in own if "," not in g and genres.spelling_key(g) not in known]
        families: dict[str, list] = {name: [] for name, _ in genres.FAMILIES}
        for genre, count in choices:
            families.setdefault(genres.family(genre), []).append((genre, genres.spelling_key(genre), count))
        return render(request, "_genres.html", families={name: found for name, found in families.items() if found},
                      own=of == "library")

    @app.get("/predb", response_class=HTMLResponse)
    def predb(request: Request, q: str = "", genre: str = "", section: str = "", group: str = "",
              date_from: str = Query("", alias="from"), date_to: str = Query("", alias="to"), nuked: str = "",
              have: str = "", month: str = "", no_genre: str = "", page: int = 1):
        if re.fullmatch(r"\d{4}-\d{2}", month):  # a whole month, e.g. to compare with a YYYY/MM folder
            year, mon = map(int, month.split("-"))
            date_from = f"{month}-01"
            date_to = f"{month}-{calendar.monthrange(year, mon)[1]:02d}"
        filters = browse.Filters(q=q, genre=genre, no_genre="1" if no_genre else "", section=section, group=group,
                                 date_from=date_from, date_to=date_to, nuked=nuked, have=have)
        days, has_more, _unused = browse.search(core.db, filters, max(1, page), core.settings.timezone)
        # A genre filter cannot find releases whose genre is unknown: say how many it leaves out.
        unknown = (browse.without_genre(core.db, filters, core.settings.timezone)
                   if filters.genres and not filters.no_genre and page <= 1 else 0)
        params = {k: v for k, v in request.query_params.items() if k != "page" and v}
        return render(request, "predb.html", days=days, f=filters, month=month, page=max(1, page), has_more=has_more,
                      params=params, facets=pre_facets(), stats=core.stats(), settings=core.settings,
                      index_ready=browse.index_ready(core.db), unknown=unknown)

    stats_cache = pre_stats.Cache()

    def stats_choice(request: Request) -> tuple[browse.Filters, pre_stats.Period]:
        chosen = request.query_params.get
        today = datetime.now(ZoneInfo(core.settings.timezone)).date()
        return (browse.Filters(section=chosen("section", ""), genre=chosen("genre", "").strip()),
                pre_stats.period(chosen("year", ""), chosen("month", ""), chosen("from", ""), chosen("to", ""), today))

    def kept(f: browse.Filters) -> str:
        """The filters as the end of a link, so that they stay on while looking around."""
        return "".join(f"&{k}={quote(v)}" for k, v in (("section", f.section), ("genre", f.genre)) if v)

    @app.get("/predb/stats", response_class=HTMLResponse)
    def predb_stats(request: Request):
        f, p = stats_choice(request)
        today = datetime.now(ZoneInfo(core.settings.timezone)).date()
        return render(request, "predb_stats.html", f=f, period=p, beside=p.beside(today), facets=pre_facets(),
                      keep=kept(f), years=range(today.year, pre_stats.FIRST_YEAR - 1, -1))

    @app.get("/predb/stats/numbers", response_class=HTMLResponse)
    def predb_stats_numbers(request: Request):
        """The part of the page that takes a while; 202 while it is still being counted."""
        f, p = stats_choice(request)
        found = stats_cache.get(core.db, f, p, core.settings.timezone)
        if found is None:
            return HTMLResponse("", status_code=202)
        return render(request, "_stats.html", s=found, f=f, keep=kept(f))

    @app.get("/predb/nfo/{pre_id}", response_class=HTMLResponse)
    def predb_nfo(request: Request, pre_id: int):
        row = core.db.one("SELECT * FROM pre WHERE id=?", (pre_id,))
        if row is None:
            raise HTTPException(404)
        text, origin = core.find_nfo(row["name"], row["ext_id"])
        return render(request, "_nfo.html", release=row["name"], text=text, origin=origin)

    @app.get("/release/{release_id}/nfo", response_class=HTMLResponse)
    def release_nfo(request: Request, release_id: int):
        row = core.db.one("SELECT name, path FROM releases WHERE id=?", (release_id,))
        if row is None:
            raise HTTPException(404)
        text, origin = core.find_nfo(row["name"], folder=Path(row["path"]))
        return render(request, "_nfo.html", release=row["name"], text=text, origin=origin)

    @app.get("/release/{release_id}/cover")
    def release_cover(release_id: int):
        row = core.db.one("SELECT path FROM releases WHERE id=?", (release_id,))
        cover = release_info.cover_file(Path(row["path"])) if row else None
        if cover is None:
            raise HTTPException(404)
        return FileResponse(cover, headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/release/{release_id}/thumb")
    def release_thumb(release_id: int):
        thumb = core.cover_thumb(release_id)
        if thumb is None:
            raise HTTPException(404)
        return Response(thumb, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/release/{release_id}/artist", response_class=HTMLResponse)
    def release_artist(request: Request, release_id: int):
        row = core.db.one("SELECT artist, genre FROM releases WHERE id=?", (release_id,))
        if row is None or not row["artist"] or not core.settings.artist_info:
            raise HTTPException(404)
        info = core.artist_lookup().get(row["artist"], row["genre"])
        return render(request, "_artist.html", info=info, artist=row["artist"].replace("_", " "),
                      links=info.links if info else artistinfo.search_links(row["artist"], row["genre"]))

    # -- discover ---------------------------------------------------------------------
    def library_genres(limit: int = 8) -> list[str]:
        rows = core.db.query("SELECT genre, COUNT(*) n FROM releases WHERE location='library' AND genre IS NOT NULL "
                             "AND genre != 'Other' GROUP BY genre ORDER BY n DESC LIMIT ?", (limit,))
        return [r["genre"] for r in rows]

    @app.get("/discover", response_class=HTMLResponse)
    def discover_page(request: Request, genre: str = ""):
        if not core.settings.discover:
            return render(request, "discover.html", off=True, shelves=[], top=[], genre="", chart=None, waiting=False,
                          age=None)
        top = library_genres()
        genre = genre if genre in top or genres.main(genre) == genre else ""
        wanted = [genre] if genre else top
        source = core.discover()
        upcoming = source.upcoming()
        waiting = not upcoming and source.upcoming_age() is None
        if waiting and time.time() - int(core.state_get("last_run.discover", 0)) > 3600:
            core.state_set("last_run.discover", int(time.time()))  # at most once an hour, even if it fails
            core.jobs.submit("discover", _("Look up upcoming releases"), core.refresh_discover)
        artists = {artistinfo.fold(r["artist"]) for r in core.db.query(
            "SELECT DISTINCT artist FROM releases WHERE location='library' AND artist IS NOT NULL")}
        for item in upcoming:
            item.yours = artistinfo.fold(item.artist) in artists
        yours = [i for i in upcoming if i.yours and (not genre or i.genre == genre)]
        rest = [i for i in upcoming if not i.yours and (i.genre in wanted if wanted else i.genre)]
        label = genre or _("your genres")
        for days in (30, 90, 365):  # while a fresh sync still reads the genres, look further back
            scene = disc.new_in_scene(core.db, wanted, days=days)
            if len(scene) >= 12:
                break
        shelves = [
            disc.Shelf("yours", _("Coming soon from your artists"), _("new albums by bands in your library"),
                       yours[:40], _("None of your artists has a release date in the next four months yet.")),
            disc.Shelf("scene", _("New in the scene"), _("the latest pres in %(label)s that your library lacks",
                                                      label=label),
                       scene,
                       _("Nothing new in your PreDB for this genre. Is the PreDB up to date?")),
            disc.Shelf("soon", _("Coming soon in %(label)s", label=label), _("the next four months, from MusicBrainz"),
                       rest[:40], _("MusicBrainz knows no upcoming albums in this genre yet.")),
        ]
        chart = disc.deezer_genre(genre or (top[0] if top else ""))
        return render(request, "discover.html", off=False, shelves=shelves, top=top, genre=genre, chart=chart,
                      waiting=waiting or core.jobs.busy("discover"), found=len(upcoming), age=source.upcoming_age())

    @app.get("/discover/chart/{genre_id}", response_class=HTMLResponse)
    def discover_chart(request: Request, genre_id: int, label: str = ""):
        if not core.settings.discover:
            raise HTTPException(404)
        items = core.discover().chart(genre_id)
        if not items:
            raise HTTPException(404)
        shelf = disc.Shelf("chart", _("Popular now: %(label)s", label=label) if label else _("Popular now"), _("the Deezer chart"), items[:30])
        return render(request, "_shelf.html", shelf=shelf)

    @app.get("/discover/cover")
    def discover_cover(a: str, t: str, m: str = "", u: str = ""):
        if not core.settings.discover:
            raise HTTPException(404)
        if m and not re.fullmatch(r"[0-9a-f-]{36}", m):
            raise HTTPException(404)
        if u and not re.fullmatch(r"https://[a-z0-9-]+\.dzcdn\.net/[\w./-]+", u):
            raise HTTPException(404)  # only Deezer's image servers, never an address from elsewhere
        data = core.discover().cover(a[:200], t[:200], m, u, later=core.queue_cover_lookup)
        if not data:
            raise HTTPException(404)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})

    @app.get("/artist-picture/{name}")
    def artist_picture(name: str):
        if not re.fullmatch(r"[0-9a-z-]+\.(jpg|png|webp)", name):
            raise HTTPException(404)
        path = core.env.picture_dir / name
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/predb/sources", response_class=HTMLResponse)
    def predb_sources(request: Request):
        by_source, by_genre_source = core.kept("sources", lambda: [[dict(row) for row in core.db.query(sql)] for sql in (
            "SELECT source, COUNT(*) n FROM pre GROUP BY source ORDER BY n DESC",
            "SELECT COALESCE(genre_source,'none') g, COUNT(*) n FROM pre GROUP BY g")])
        dump_dir = core.env.config_dir / "dumps"
        dumps = []
        if dump_dir.is_dir():
            for f in sorted(dump_dir.iterdir()):
                if f.is_file() and f.name.lower().endswith((".sql", ".sql.gz", ".csv", ".csv.gz", ".zip")):
                    try:
                        kind = dump_files.dump_kind(f)
                    except (OSError, EOFError):
                        kind = None
                    dumps.append({"name": f.name, "path": str(f), "size": f.stat().st_size, "kind": kind})
        dumps.sort(key=lambda d: ({"predb": 0, "nfo": 1, "files": 2, "nukes": 3, "nzedb": 4, "oldpre": 5}.get(d["kind"], 6),
                                  d["name"].casefold()))
        return render(request, "predb_sources.html", stats=core.stats(), by_source=by_source,
                      by_genre_source=by_genre_source, settings=core.settings, dumps=dumps, dump_dir=dump_dir,
                      m2v_synced=core.state_get("m2v.synced_to"), m2v_last=core.state_get("m2v.last_sync"),
                      ngp_synced=max(int(core.state_get("ngp.synced_to") or 0), int(core.state_get("live.ngp_to") or 0)) or None, ngp_last=core.state_get("ngp.last_sync"),
                      live_at=core.state_get("live.at"), live_today=core.live_new_today(),
                      live_genres=core.live_new_today("live.genres_today"),
                      m2v_check=core.state_get("m2v.check"), m2v_busy=core.jobs.busy("m2v-check"))

    @app.post("/predb/m2v-check")
    def predb_m2v_check(request: Request, date_from: str = Form(""), date_to: str = Form("")):
        try:
            first, last = sorted((datetime.strptime(date_from, "%Y-%m-%d").date(),
                                  datetime.strptime(date_to, "%Y-%m-%d").date()))
        except ValueError:
            flash(request, _("Give a first and a last day."), "error")
            return back(request)
        last = min(last, datetime.now(timezone.utc).date())
        if core.jobs.busy("m2v-check"):
            flash(request, _("A comparison with m2v.ru is already running; cancel it in the sidebar to start another."),
                  "error")
            return back(request)
        days = (last - first).days + 1
        core.jobs.submit("m2v-check", _("Compare %(first)s to %(last)s with m2v.ru", first=first, last=last),
                         lambda job: core.check_m2v_range(first.isoformat(), last.isoformat(), job),
                         args={"from": first.isoformat(), "to": last.isoformat()})
        flash(request, _n("Comparing %(n)s day with m2v.ru.", "Comparing %(n)s days with m2v.ru.", days) + " "
              + _("m2v.ru is read slowly, about half a minute per day plus three seconds for each NFO; progress is in "
                  "the sidebar."))
        return back(request)

    def start_dump_import(request: Request, message: str, kind: str, dump: Path) -> None:
        name = dump.name
        job_kind, title, read = {
            "predb": ("predb-import", _("Import %(name)s", name=name), core.import_predb_dump),
            "files": ("files-import", _("Read file lists from %(name)s", name=name), core.import_files_dump),
            "nukes": ("nuke-import", _("Read nuke history from %(name)s", name=name), core.import_nuke_dump),
            "nzedb": ("nzedb-import", _("Add pres and exact times from %(name)s", name=name), core.import_nzedb),
            "oldpre": ("oldpre-import", _("Fill gaps from %(name)s", name=name), core.import_old_pres),
        }.get(kind, ("nfo-import", _("Read genres from %(name)s", name=name), core.import_nfo_dump))
        start(request, message, job_kind, title, lambda job: read(dump, job), args={"path": str(dump)})

    @app.post("/predb/import")
    def predb_import(request: Request, kind: str = Form(...), path: str = Form(...)):
        dump = Path(path.strip())
        if not dump.is_file():
            flash(request, _("File not found inside the container: %(path)s", path=dump), "error")
            return back(request)
        start_dump_import(request, _("Import started. Large dumps take a while; progress is shown in the sidebar."), kind, dump)
        return back(request)

    DUMP_UPLOAD_MAX = 1024 ** 3  # the pre list (about 400 MB) and the file lists fit; the NFO packs go via the folder
    DUMP_NAME = re.compile(r"[\w.+-]+\.((sql|csv)(\.gz)?|zip)", re.I)

    @app.post("/predb/upload")
    async def predb_upload(request: Request):
        """Save an uploaded dump in /config/dumps and start its import; the kind is read from the file itself.

        The page uploads with a progress bar and reloads itself afterwards (X-Upload header): then
        the answer is empty, so the message waits for that reload instead of a redirect nobody sees.
        """
        def done():
            return Response(status_code=204) if request.headers.get("x-upload") else back(request)

        if int(request.headers.get("content-length") or 0) > DUMP_UPLOAD_MAX + 64 * 1024:
            flash(request, _("This file is larger than 1 GB. Put it into the dumps folder instead."), "error")
            return done()
        form = await request.form(max_files=1, max_fields=2)
        upload = form.get("file")
        if not isinstance(upload, StarletteUploadFile) or not upload.filename:
            flash(request, _("Choose a dump file first."), "error")
            return done()
        name = Path(upload.filename).name
        if not DUMP_NAME.fullmatch(name):
            flash(request, _("%(name)s is not a dump: SceneShelf reads .sql and .csv files, plain or .gz, and the ZIP of nZEDb's "
                             "daily lists.",
                             name=name), "error")
            return done()
        if name.lower().endswith(".zip"):  # what a ZIP holds is listed at its end, not in its first bytes
            kind = await run_in_threadpool(dump_files.zip_kind, upload.file)
        else:
            kind = dump_files.sniff_kind(await upload.read(64 * 1024))
        await upload.seek(0)
        if kind is None:
            flash(request, _("%(name)s holds nothing SceneShelf uses (it reads the pre list, the NFO packs, files.sql, "
                             "nukehistory.sql, nZEDb's daily lists and older pre lists). Nothing was saved.",
                             name=name), "error")
            return done()
        dump_dir = core.env.config_dir / "dumps"
        dump_dir.mkdir(parents=True, exist_ok=True)
        target = dump_dir / name
        try:
            await run_in_threadpool(save_new_file, upload.file, target)
        except FileExistsError:
            flash(request, _("%(name)s is already in the dumps folder; import it from the list below.", name=name), "error")
            return done()
        except OSError as exc:
            flash(request, _("%(name)s could not be saved: %(exc)s", name=name, exc=exc), "error")
            return done()
        label = {"predb": _("pre list"), "nfo": _("NFO pack"), "files": _("file lists"), "nukes": _("nuke history"),
                 "oldpre": _("older pre list"), "nzedb": _("nZEDb lists")}[kind]
        start_dump_import(request, _("%(name)s is saved and recognised as the %(label)s; its import has started.",
                                     name=name, label=label), kind, target)
        return done()

    # -- activity ------------------------------------------------------------------------
    @app.get("/activity", response_class=HTMLResponse)
    def activity(request: Request, level: str = ""):
        jobs = core.db.query("SELECT * FROM jobs ORDER BY id DESC LIMIT 50")
        sql, params = "SELECT * FROM events", []
        if level:
            sql += " WHERE level=?"
            params.append(level)
        events = core.db.query(sql + " ORDER BY id DESC LIMIT 300", params)
        return render(request, "activity.html", jobs=jobs, events=events, level=level)

    @app.post("/jobs/{job_id}/cancel")
    def job_cancel(request: Request, job_id: int):
        core.jobs.cancel(job_id)
        return back(request)

    # -- settings -------------------------------------------------------------------------
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        return RedirectResponse(f"{core.env.base_url}/settings/{SETTINGS_SECTIONS[0][0]}", status_code=303)

    @app.get("/settings/{section}", response_class=HTMLResponse)
    def settings_section(request: Request, section: str):
        if section not in {key for key, _, _ in SETTINGS_SECTIONS}:
            raise HTTPException(404)
        return render(request, "settings.html", section=section, s=core.settings,
                      secret=core.settings_store.public(), api_key=core.settings.api_key, secret_names=SECRET_NAMES, advanced=ADVANCED_SETTINGS,
                      indexer_categories=INDEXER_CATEGORIES,
                      backups=core.backups() if section == "backup" else [], backup_dir=core.env.db_backup_dir,
                      predb_backups=core.predb_backups() if section == "backup" else [],
                      about=core.about() if section == "about" else None)

    # -- backups ------------------------------------------------------------------------
    @app.post("/backups/create")
    def backup_create(request: Request):
        try:
            flash(request, _("Backup written: %(backup)s.", backup=core.create_backup("manual")))
        except (OSError, sqlite3.Error) as exc:
            flash(request, _("No backup written: %(exc)s", exc=exc), "error")
        return back(request)

    @app.get("/backups/{name}")
    def backup_download(name: str):
        path = core.backup_path(name)
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, media_type="application/zip", filename=name)

    def restore(request: Request, data: bytes):
        try:
            flash(request, core.restore_backup(data))
        except backups.BackupError as exc:
            flash(request, _("Nothing restored: %(exc)s.", exc=exc), "error")
        else:
            log_in(request, core.settings.auth_username)  # the restore ended every login but this one
        return back(request)

    @app.post("/backups/{name}/restore")
    def backup_restore_stored(request: Request, name: str):
        path = core.backup_path(name)
        if path is None:
            raise HTTPException(404)
        return restore(request, path.read_bytes())

    @app.post("/backups/upload")
    async def backup_restore_upload(request: Request, file: UploadFile = File(...)):
        data = await file.read(backups.MAX_UPLOAD + 1)
        if len(data) > backups.MAX_UPLOAD:
            flash(request, _("Nothing restored: the file is far too large for a SceneShelf backup."), "error")
            return back(request)
        return await run_in_threadpool(restore, request, data)  # it may wait for a sort: not on the event loop

    # -- PreDB backups ---------------------------------------------------------------------
    PREDB_UPLOAD_MAX = 16 * 1024 ** 3

    @app.post("/predb-backups/create")
    def predb_backup_create(request: Request):
        if core.jobs.submit("predb-backup", _("Back up the PreDB"), core.create_predb_backup) is None:
            flash(request, _("A PreDB backup is already on its way."))
        else:
            flash(request, _("PreDB backup started. A large PreDB takes a few minutes; progress is shown in the sidebar."))
        return back(request)

    @app.get("/predb-backups/{name}")
    def predb_backup_download(name: str):
        path = core.predb_backup_path(name)
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, media_type="application/zip", filename=name)

    def start_predb_restore(request: Request, message: str, path: Path) -> None:
        start(request, message, "predb-restore", _("Restore the PreDB from %(name)s", name=path.name),
              lambda job: core.restore_predb_backup(path, job), key=path.name)

    @app.post("/predb-backups/{name}/restore")
    def predb_backup_restore(request: Request, name: str):
        path = core.predb_backup_path(name)
        if path is None:
            raise HTTPException(404)
        start_predb_restore(request, _("Restoring the PreDB from %(name)s. Its pres are added to yours; nothing is removed.",
                                       name=name), path)
        return back(request)

    @app.post("/predb-backups/upload")
    async def predb_backup_upload(request: Request):
        """Save an uploaded PreDB backup next to the others and restore it (see /predb/upload for X-Upload)."""
        def done():
            return Response(status_code=204) if request.headers.get("x-upload") else back(request)

        if int(request.headers.get("content-length") or 0) > PREDB_UPLOAD_MAX + 64 * 1024:
            flash(request, _("This file is larger than 16 GB. Copy it into the backup folder instead."), "error")
            return done()
        form = await request.form(max_files=1, max_fields=2)
        upload = form.get("file")
        if not isinstance(upload, StarletteUploadFile) or not upload.filename:
            flash(request, _("Choose a PreDB backup first."), "error")
            return done()
        try:  # the manifest sits at the end of the ZIP, so check the whole upload before it is kept
            info = await run_in_threadpool(lambda: backups.predb_manifest(zipfile.ZipFile(upload.file)))
        except (backups.BackupError, zipfile.BadZipFile, OSError):
            flash(request, _("%(name)s is not a SceneShelf PreDB backup. Nothing was saved.",
                             name=Path(upload.filename).name),
                  "error")
            return done()
        await upload.seek(0)
        made = time.strftime("%Y%m%d-%H%M%S", time.gmtime(info.get("created") or time.time()))
        target = core.env.db_backup_dir / f"predb-upload-{made}.zip"
        try:
            await run_in_threadpool(save_new_file, upload.file, target)
        except FileExistsError:
            flash(request, _("This backup is already there as %(name)s; restore it from the list.",
                             name=target.name), "error")
            return done()
        except OSError as exc:
            flash(request, _("The backup could not be saved: %(exc)s", exc=exc), "error")
            return done()
        start_predb_restore(request, _("Saved as %(name)s. Its pres are being added to your PreDB.", name=target.name), target)
        return done()

    @app.post("/settings")
    async def settings_save(request: Request):
        # In a thread: the folder checks and the database must not hold up every other page.
        return await run_in_threadpool(save_settings, request, await request.form())

    def save_settings(request: Request, form) -> Response:
        changes: dict = {}
        for key, kind in FIELD_TYPES.items():
            if key in ("auth_password_hash", "auth_username", "auth_epoch", "api_key"):
                continue
            if f"has_{key}" not in form:
                continue  # field not on this form
            raw = form.get(key)
            if key in SECRET_FIELDS and not raw:
                continue  # empty secret field = keep the stored value
            if "bool" in str(kind):
                changes[key] = raw is not None
            elif "int" in str(kind):
                try:
                    changes[key] = int(str(raw or 0).strip())
                except ValueError:
                    flash(request, _("%(field)s: enter a whole number.",
                                     field=key.replace('_', ' ').capitalize()), "error")
                    return back(request)
            elif "list[str]" in str(kind):
                changes[key] = [line.strip() for line in str(raw).replace(",", "\n").splitlines() if line.strip()]
            elif str(kind).startswith("dict[str, str]"):
                pairs = [line.split("=", 1) for line in str(raw).splitlines() if "=" in line]
                changes[key] = {k.strip(): v.strip() for k, v in pairs}
            elif "list[dict" in str(kind):
                try:
                    entries = [e for e in json.loads(raw or "[]") if isinstance(e, dict) and e.get("url")]
                except json.JSONDecodeError:
                    flash(request, _("The indexer list could not be read."), "error")
                    return back(request)
                # The page never shows stored API keys: an empty one means "keep it".
                stored = {e.get("url"): e for e in getattr(core.settings, key)}
                for entry in entries:
                    for k in ("name", "url", "api_key", "categories"):
                        entry[k] = str(entry.get(k) or "").strip()
                    was = entry.pop("was", None)  # the address may just have been edited
                    if not entry["api_key"]:
                        entry["api_key"] = (stored.get(was) or stored.get(entry["url"]) or {}).get("api_key", "")
                    entry["name"] = entry["name"] or entry["url"]
                    entry["categories"] = entry["categories"] or "3000"
                changes[key] = entries
            else:
                changes[key] = str(raw).strip()
        if "sort_template" in changes:
            try:
                organize.template_tokens(changes["sort_template"])
            except organize.TemplateError as exc:
                flash(request, _("Folder template: %(exc)s", exc=exc), "error")
                return back(request)
        if "sort_unknown_date" in changes:
            try:
                organize.check_unknown_date_template(changes["sort_unknown_date"])
            except organize.TemplateError as exc:
                flash(request, _("Template for releases without a date: %(exc)s", exc=exc), "error")
                return back(request)
        zone = changes.get("timezone", "UTC")
        if valid_timezone(zone) != zone:
            flash(request, _("“%(zone)s” is not a time zone. Write it like Europe/Berlin.", zone=zone), "error")
            return back(request)
        problem = folder_problem(changes.get("library_paths", core.settings.library_paths),
                                 changes.get("inbox_paths", core.settings.inbox_paths), core.env.config_dir,
                                 changes.get("srr_folder", core.settings.srr_folder))
        if problem:
            flash(request, problem, "error")
            return back(request)
        new_password = str(form.get("new_password") or "")
        if new_password:
            current = core.settings
            if not auth.verify_password(str(form.get("current_password") or ""), current.auth_password_hash):
                flash(request, _("To set a new password, enter the current one too."), "error")
                return back(request)
            if len(new_password) < 8:
                flash(request, _("Use at least 8 characters for the password."), "error")
                return back(request)
            if new_password != str(form.get("password_repeat") or ""):
                flash(request, _("The two passwords do not match."), "error")
                return back(request)
            changes["auth_password_hash"] = auth.hash_password(new_password)
            changes["auth_epoch"] = current.auth_epoch + 1
        drop_genres = core.settings.genre_from_pre_field and changes.get("genre_from_pre_field") is False
        core.settings_store.save(changes)
        if "auth_epoch" in changes:
            log_in(request, core.settings.auth_username)  # this browser stays logged in, all others are out
        if drop_genres:
            core.jobs.submit("genre-policy", _("Remove the genres that came from the pre list"), core.apply_genre_policy)
        flash(request, _("Settings saved."))
        if service := request.query_params.get("test"):  # a Test button: it tries what was just typed
            return test_service(request, service)
        return back(request, "/settings")

    @app.post("/settings/new-api-key")
    def new_api_key(request: Request):
        core.settings_store.save({"api_key": secrets.token_urlsafe(24)})
        flash(request, _("New API key created. Update autobrr and other tools."))
        return back(request)

    @app.post("/settings/clear/{key}")
    def clear_secret(request: Request, key: str):
        if key not in SECRET_FIELDS or key in ("auth_password_hash", "api_key"):
            raise HTTPException(400)
        core.settings_store.save({key: ""})
        flash(request, _("The %(name)s is removed.", name=_(SECRET_NAMES.get(key, key))))
        return back(request)

    def test_service(request: Request, service: str):
        from ..integrations import slskd as slskd_mod
        from ..integrations import torrent, usenet
        s = core.settings
        saved = _("Settings saved.") + " "  # a Test button saves first, and says so
        lines: list[Line] = []

        def attempt(label: str, call) -> None:
            try:
                lines.append((True, label, call()))
            except Exception as exc:
                lines.append((False, label, str(exc)))

        try:
            if service == "srrdb":
                message = (_("srrdb: the login works.") if core.srrdb().check_login()
                           else _("srrdb: no account is set, so SceneShelf uses srrdb anonymously."))
            elif service == "predatabase":
                ok, message = core.predatabase().validate_key()
                if not ok:
                    raise ValueError(message)
                message = f"predataba.se: {message}"
            elif service == "ngp":
                message = f"NGP.re: {core.ngp().check()}"
            elif service == "torrent":
                client = torrent.make_client(s)
                message = client.test() if client else _("No torrent client is set.")
            elif service == "usenet":
                client = usenet.make_downloader(s)
                message = "Usenet:" if client else _("No Usenet downloader is set.")
                if client:
                    attempt(_("Downloader"), client.test)
                for indexer in usenet.make_indexers(s):
                    attempt(indexer.name, lambda: (indexer.search("test"), _("answers"))[1])
            elif service == "indexers":
                indexers = usenet.make_indexers(s)
                if not indexers:
                    raise ValueError(_("no indexer is set"))
                message = _("Indexers") + ":"
                for indexer in indexers:
                    attempt(indexer.name, lambda: _n("%(n)s result", "%(n)s results", len(indexer.search("hard rock"))))
            elif service == "slskd":
                client = slskd_mod.make_slskd(s)
                message = client.test() if client else _("slskd is not set up.")
            elif service == "folders":
                message = _("Folders") + ":"
                for path in s.library_paths + s.inbox_paths:
                    found = Path(path).is_dir()
                    lines.append((found, path, _("found") if found else _("not found; is it mounted into the container?")))
                if s.inbox_paths and s.library_paths and Path(s.inbox_paths[0]).is_dir():
                    link = organize.can_hardlink(Path(s.inbox_paths[0]), Path(s.library_paths[0]))
                    # Without hardlinks everything works too, with copies: a hint, no error.
                    lines.append((link or None, _("Hardlinks from inbox to library"),
                                  _("possible") if link else _("not possible")))
            else:
                raise HTTPException(404)
            flash(request, saved + message, lines=lines)
        except HTTPException:
            raise
        except Exception as exc:
            names = {"predatabase": "predataba.se", "ngp": "NGP.re", "torrent": _("Torrent client"), "usenet": "Usenet",
                     "indexers": _("Indexers"), "folders": _("Folders")}
            flash(request, f"{saved}{names.get(service, service)}: {exc}", "error")
        return back(request)

    # -- JSON API ------------------------------------------------------------------------
    @app.get("/api/v1/health")
    def health():
        return {"ok": True, "version": __version__}

    @app.get("/api/v1/status")
    def api_status(stats: bool = True):
        jobs = [dict(r) for r in core.db.query("SELECT id, kind, title, state, progress, message FROM jobs "
                                               "WHERE state IN ('queued','running') ORDER BY id")]
        # Every open page polls this for the jobs alone (?stats=false): counting everything is not free.
        return {"stats": core.stats(), "jobs": jobs} if stats else {"jobs": jobs}

    @app.get("/api/v1/release/{name}")
    def api_release(name: str):
        row = core.db.one("SELECT name, path, status, genre, pretime FROM releases WHERE name=? COLLATE NOCASE", (name,))
        pre = core.db.one("SELECT name, section, pretime, genre, genre_source, nuked FROM pre WHERE name=?", (name,))
        return {"owned": dict(row) if row else None, "pre": dict(pre) if pre else None}

    @app.post("/api/v1/autobrr/check")
    async def autobrr_check(request: Request, unknown: str = "accept"):
        """autobrr external filter: HTTP 200 = grab, 403 = skip.

        Skips releases that are already in the library (or a dupe of an owned
        album) and releases whose genre is known and matches no watch rule.
        ``unknown`` decides about a genre that is not known yet: accept (200), reject (403)
        or wait (425 Too Early, for autobrr to ask again a little later, when the NFO is out).
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        name = body.get("release") or body.get("torrentName") or request.query_params.get("release") or ""
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            return JSONResponse({"want": False, "reason": "no release name"}, status_code=400)
        from ..scene import names as scene_names
        # A copy waiting in the inbox counts too: it is on its way into the library.
        if core.db.one("SELECT 1 FROM releases WHERE name=? COLLATE NOCASE AND location IN ('library','inbox')",
                       (name,)):
            return JSONResponse({"want": False, "reason": "already in library"}, status_code=403)
        key = scene_names.parse(name).album_key
        owned_keys = {scene_names.parse(r["name"]).album_key for r in core.db.query(
            "SELECT name FROM releases WHERE location IN ('library','inbox') AND artist=? COLLATE NOCASE",
            (scene_names.parse(name).artist,))}
        if key in owned_keys:
            return JSONResponse({"want": False, "reason": "dupe of an owned album"}, status_code=403)
        genre = placeholder = None
        pre = core.pre.get(name)
        if pre and pre.genre and pre.genre_source != "search":
            genre = pre.genre
        else:
            # NGP's ID3 genre is a guess until the NFO is out: it may grant a grab, never refuse one.
            placeholder = pre.genre if pre else None
            from ..scene import nfo

            def lookup() -> str | None:
                # Every NFO source in turn (predataba.se, predb.net): they are paced, so off the event loop.
                text, _unused = core.find_nfo(name, None, None, int(time.time()))
                hit = nfo.extract_genre(text) if text else None
                if hit and pre:
                    # The next ask, or the same release announced on another tracker, needs no lookup;
                    # also when the answer comes after autobrr stopped waiting.
                    core.pre.set_genre(pre.name, genres.normalize(hit.genre, core.settings.genre_aliases), "nfo")
                return hit.genre if hit else None

            try:
                genre = await asyncio.wait_for(asyncio.to_thread(lookup), AUTOBRR_LOOKUP_SECONDS)
            except TimeoutError:
                genre = None
        rules = [r for r in core.rules() if r.enabled]
        if not rules:
            return {"want": True, "reason": "no watch rules", "genre": genre}
        if genre is None and placeholder:
            matched = [r.name for r in rules if genres.matches(placeholder, r.genre, r.match_mode)]
            if matched:
                return {"want": True, "reason": f"matches {', '.join(matched)} (genre from the tags, no NFO yet)",
                        "genre": placeholder}
        if genre is None:
            if unknown == "wait":
                return JSONResponse({"want": False, "reason": "genre not known yet, ask again later", "genre": None},
                                    status_code=425)
            ok = unknown != "reject"
            return JSONResponse({"want": ok, "reason": "genre unknown", "genre": None}, status_code=200 if ok else 403)
        matched = [r.name for r in rules if genres.matches(genre, r.genre, r.match_mode)]
        if matched:
            return {"want": True, "reason": f"matches {', '.join(matched)}", "genre": genre}
        return JSONResponse({"want": False, "reason": "genre matches no watch rule", "genre": genre}, status_code=403)

    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    return app
