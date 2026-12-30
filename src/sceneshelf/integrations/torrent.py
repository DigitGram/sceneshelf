"""Torrent clients: find the torrent behind a folder and let the client move it.

When inbox and library are on different volumes a hardlink is impossible.
Moving the folder behind the client's back would break seeding, so the client
is asked to move the torrent itself; it keeps seeding from the new place.
"""

from __future__ import annotations

import itertools
import json
import os
import time
import xmlrpc.client
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from ..i18n import _
from ..sources import http


@dataclass(slots=True)
class Torrent:
    id: str  # info hash (qBittorrent, Deluge, rTorrent) or numeric id (Transmission)
    name: str
    save_path: str
    progress: float
    path: str = ""  # where the client says the content is; its name may differ from the folder's

    @property
    def content_path(self) -> str:
        return self.path or str(PurePosixPath(self.save_path) / self.name)


class TorrentClient(Protocol):
    def find(self, folder: str) -> Torrent | None: ...
    def seeds(self, folder: str) -> bool: ...
    def move(self, torrent: Torrent, new_save_path: str) -> None: ...
    def test(self) -> str: ...


class MoveUnclear(RuntimeError):
    """The client gave no answer to a move: it may still carry it out."""


def may_have_moved(exc: Exception) -> bool:
    """May a move that ended in ``exc`` still happen? Yes, once the request had reached the client."""
    if isinstance(exc, httpx.HTTPStatusError):  # from a proxy that gave up waiting for the client
        return exc.response.status_code in (502, 503, 504)
    return isinstance(exc, MoveUnclear) or (
        isinstance(exc, httpx.TransportError) and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)))


def _same(a: str, b: str) -> bool:
    return PurePosixPath(a) == PurePosixPath(b)


class _Client:
    """What all clients share: looking a folder up in the client's torrent list."""

    KEEP = 60  # seconds the list is good for seeds(), so sorting many releases asks for it once
    _listed: tuple[float, set[PurePosixPath]] | None = None

    def _torrents(self) -> list[Torrent]:
        raise NotImplementedError

    def find(self, folder: str) -> Torrent | None:
        """The torrent of a folder as the client has it right now."""
        torrents = self._torrents()
        self._listed = time.monotonic(), {PurePosixPath(t.content_path) for t in torrents}
        return next((t for t in torrents if _same(t.content_path, folder)), None)

    def seeds(self, folder: str) -> bool:
        """Does a torrent of the client use this folder?"""
        if self._listed is None or time.monotonic() - self._listed[0] > self.KEEP:
            return self.find(folder) is not None
        return PurePosixPath(folder) in self._listed[1]


class QBittorrent(_Client):
    def __init__(self, url: str, username: str = "", password: str = ""):
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        self._http = http.client(headers={"Referer": self.url})
        self._authed = False

    def _login(self) -> None:
        if self._authed:
            return
        if self.username:
            response = self._http.post(f"{self.url}/api/v2/auth/login",
                                       data={"username": self.username, "password": self.password})
            if response.text.strip() != "Ok.":
                raise PermissionError(_("qBittorrent login failed"))
        self._authed = True

    def _torrents(self) -> list[Torrent]:
        self._login()
        response = self._http.get(f"{self.url}/api/v2/torrents/info")
        response.raise_for_status()
        # content_path (since qBittorrent 4.3.2) stays right when the torrent was renamed in qBittorrent.
        return [Torrent(t["hash"], t["name"], t["save_path"], float(t.get("progress", 0)), t.get("content_path") or "")
                for t in response.json()]

    def move(self, torrent: Torrent, new_save_path: str) -> None:
        self._listed = None
        self._login()
        response = self._http.post(f"{self.url}/api/v2/torrents/setLocation",
                                   data={"hashes": torrent.id, "location": new_save_path})
        response.raise_for_status()

    def test(self) -> str:
        self._login()
        return "qBittorrent " + self._http.get(f"{self.url}/api/v2/app/version").text


class Transmission(_Client):
    def __init__(self, url: str, username: str = "", password: str = ""):
        self.url = url.rstrip("/")
        if not self.url.endswith("/rpc"):
            self.url += "/transmission/rpc"
        auth = (username, password) if username else None
        self._http = http.client(auth=auth)
        self._session = ""

    def _rpc(self, method: str, arguments: dict) -> dict:
        for _unused in range(2):
            response = self._http.post(self.url, content=json.dumps({"method": method, "arguments": arguments}),
                                       headers={"X-Transmission-Session-Id": self._session})
            if response.status_code == 409:
                self._session = response.headers.get("X-Transmission-Session-Id", "")
                continue
            response.raise_for_status()
            data = response.json()
            if data.get("result") != "success":
                raise RuntimeError(f"Transmission: {data.get('result')}")
            return data.get("arguments", {})
        raise RuntimeError(_("Transmission session handshake failed"))

    def _torrents(self) -> list[Torrent]:
        data = self._rpc("torrent-get", {"fields": ["id", "name", "downloadDir", "percentDone"]})
        return [Torrent(str(t["id"]), t["name"], t["downloadDir"], float(t.get("percentDone", 0)))
                for t in data.get("torrents", [])]

    def move(self, torrent: Torrent, new_save_path: str) -> None:
        self._listed = None
        self._rpc("torrent-set-location", {"ids": [int(torrent.id)], "location": new_save_path, "move": True})

    def test(self) -> str:
        return "Transmission " + str(self._rpc("session-get", {"fields": ["version"]}).get("version", ""))


class Deluge(_Client):
    """Deluge through its web interface (JSON-RPC on /json). The web UI has a password, no username."""

    def __init__(self, url: str, password: str = ""):
        self.url = url.rstrip("/")
        if not self.url.endswith("/json"):
            self.url += "/json"
        self.password = password
        self._http = http.client()
        self._ids = itertools.count(1)
        self._ready = False

    def _call(self, method: str, *params):
        response = self._http.post(self.url, json={"method": method, "params": list(params), "id": next(self._ids)})
        response.raise_for_status()
        data = response.json()
        if data.get("error"):
            raise RuntimeError(f"Deluge: {data['error'].get('message', data['error'])}")
        return data.get("result")

    def _connect(self) -> None:
        if self._ready:
            return
        if not self._call("auth.login", self.password):
            raise PermissionError(_("Deluge login failed: check the password of Deluge's web interface"))
        if not self._call("web.connected"):
            # The web interface talks to a Deluge daemon; connect it to the first one it knows.
            hosts = self._call("web.get_hosts") or []
            if not hosts:
                raise RuntimeError(_("Deluge's web interface knows no daemon to connect to"))
            self._call("web.connect", hosts[0][0])
        self._ready = True

    def _torrents(self) -> list[Torrent]:
        self._connect()
        data = self._call("core.get_torrents_status", {}, ["name", "save_path", "progress"]) or {}
        return [Torrent(h, t["name"], t["save_path"], float(t.get("progress", 0)) / 100) for h, t in data.items()]

    def move(self, torrent: Torrent, new_save_path: str) -> None:
        self._listed = None
        self._connect()
        self._call("core.move_storage", [torrent.id], new_save_path)

    def test(self) -> str:
        self._connect()
        return "Deluge " + str(self._call("daemon.info") or "").strip()


class RTorrent(_Client):
    """rTorrent over XML-RPC, for example ruTorrent's ``/RPC2``.

    rTorrent cannot move a torrent's data on its own. To move one, SceneShelf stops it, has rTorrent
    run ``mv`` on its side (the arguments are passed as a list, no shell), points it at the new
    folder and starts it again. The client never deletes anything else.
    """

    def __init__(self, url: str, username: str = "", password: str = ""):
        self.url = url.rstrip("/")
        if urlsplit(self.url).path in ("", "/"):
            self.url += "/RPC2"
        auth = (username, password) if username else None
        self._http = http.client(auth=auth, headers={"Content-Type": "text/xml"})

    MOVE_TIMEOUT = 6 * 3600  # rTorrent answers a mv only when it is done, after a copy to another disk

    def _call(self, method: str, *params, timeout: float | None = None):
        extra = {"timeout": timeout} if timeout else {}
        response = self._http.post(self.url, content=xmlrpc.client.dumps(params, method, allow_none=False), **extra)
        response.raise_for_status()
        try:
            return xmlrpc.client.loads(response.content)[0][0]
        except xmlrpc.client.Fault as exc:
            raise RuntimeError(f"rTorrent: {exc.faultString}") from exc

    def _torrents(self) -> list[Torrent]:
        return [torrent for torrent, _multi in self._with_kind()]

    def _with_kind(self) -> list[tuple[Torrent, bool]]:
        """Every torrent, and whether it is a folder (more than one file)."""
        rows = self._call("d.multicall2", "", "main", "d.hash=", "d.name=", "d.directory=", "d.is_multi_file=",
                          "d.completed_bytes=", "d.size_bytes=")
        torrents = []
        for hash_, name, directory, multi, done, size in rows:
            # A multi-file torrent's directory is its own folder; a single file sits in the directory.
            save_path = str(PurePosixPath(directory).parent) if multi else directory
            torrents.append((Torrent(hash_, name, save_path, done / size if size else 0.0), bool(multi)))
        return torrents

    def move(self, torrent: Torrent, new_save_path: str) -> None:
        self._listed = None
        multi = next((m for t, m in self._with_kind() if t.id == torrent.id), None)
        if multi is None:
            raise RuntimeError(_("rTorrent no longer has this torrent"))
        target = str(PurePosixPath(new_save_path) / torrent.name)
        source = torrent.content_path
        self._call("d.stop", torrent.id)
        self._call("d.close", torrent.id)
        moved = lambda: not os.path.lexists(source) and os.path.lexists(target)
        try:
            self._call("execute.throw", "", "mv", "-n", "--", source, target, timeout=self.MOVE_TIMEOUT)
        except RuntimeError:
            # rTorrent answered: mv itself failed. With the data still in its old place, seed on from there.
            if os.path.lexists(source) and not moved():
                self._call("d.start", torrent.id)
            raise
        except Exception as exc:
            # No answer (a timeout, a proxy's 502/504, a dropped connection): mv may still be running.
            # Starting the torrent at either place could damage the data, so it stays stopped.
            if not moved():
                raise MoveUnclear(_("rTorrent did not report the end of moving %(name)s; the torrent stays stopped. Start it in "
                                     "rTorrent once the move is done.",
                                     name=torrent.name)) from exc
        # Some mv versions skip an existing target with -n and still report success: SceneShelf sees
        # the same paths, so it checks what really happened before rTorrent is pointed anywhere.
        if not moved():
            if os.path.lexists(source):
                self._call("d.start", torrent.id)
            raise RuntimeError(_("rTorrent did not move %(name)s to %(target)s", name=torrent.name, target=target))
        if multi:
            self._call("d.directory_base.set", torrent.id, target)
        else:
            self._call("d.directory.set", torrent.id, new_save_path)
        self._call("d.start", torrent.id)

    def test(self) -> str:
        return "rTorrent " + str(self._call("system.client_version"))


def make_client(settings) -> TorrentClient | None:
    if settings.torrent_client == "qbittorrent" and settings.qbittorrent_url:
        return QBittorrent(settings.qbittorrent_url, settings.qbittorrent_username, settings.qbittorrent_password)
    if settings.torrent_client == "transmission" and settings.transmission_url:
        return Transmission(settings.transmission_url, settings.transmission_username,
                            settings.transmission_password)
    if settings.torrent_client == "deluge" and settings.deluge_url:
        return Deluge(settings.deluge_url, settings.deluge_password)
    if settings.torrent_client == "rtorrent" and settings.rtorrent_url:
        return RTorrent(settings.rtorrent_url, settings.rtorrent_username, settings.rtorrent_password)
    return None

