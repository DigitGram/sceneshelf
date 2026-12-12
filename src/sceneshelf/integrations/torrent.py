"""Torrent clients: find the torrent behind a folder and let the client move it.

When inbox and library are on different volumes a hardlink is impossible.
Moving the folder behind the client's back would break seeding, so the client
is asked to move the torrent itself; it keeps seeding from the new place.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol

from ..sources import http


@dataclass(slots=True)
class Torrent:
    id: str  # info hash (qBittorrent) or numeric id (Transmission)
    name: str
    save_path: str
    progress: float

    @property
    def content_path(self) -> str:
        return str(PurePosixPath(self.save_path) / self.name)


class TorrentClient(Protocol):
    def find(self, folder: str) -> Torrent | None: ...
    def move(self, torrent: Torrent, new_save_path: str) -> None: ...
    def test(self) -> str: ...


def _same(a: str, b: str) -> bool:
    return PurePosixPath(a) == PurePosixPath(b)


class QBittorrent:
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
                raise PermissionError("qBittorrent login failed")
        self._authed = True

    def _torrents(self) -> list[Torrent]:
        self._login()
        response = self._http.get(f"{self.url}/api/v2/torrents/info")
        response.raise_for_status()
        return [Torrent(t["hash"], t["name"], t["save_path"], float(t.get("progress", 0))) for t in response.json()]

    def find(self, folder: str) -> Torrent | None:
        return next((t for t in self._torrents() if _same(t.content_path, folder)), None)

    def move(self, torrent: Torrent, new_save_path: str) -> None:
        self._login()
        response = self._http.post(f"{self.url}/api/v2/torrents/setLocation",
                                   data={"hashes": torrent.id, "location": new_save_path})
        response.raise_for_status()

    def test(self) -> str:
        self._login()
        return "qBittorrent " + self._http.get(f"{self.url}/api/v2/app/version").text


class Transmission:
    def __init__(self, url: str, username: str = "", password: str = ""):
        self.url = url.rstrip("/")
        if not self.url.endswith("/rpc"):
            self.url += "/transmission/rpc"
        auth = (username, password) if username else None
        self._http = http.client(auth=auth)
        self._session = ""

    def _rpc(self, method: str, arguments: dict) -> dict:
        for _ in range(2):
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
        raise RuntimeError("Transmission session handshake failed")

    def find(self, folder: str) -> Torrent | None:
        data = self._rpc("torrent-get", {"fields": ["id", "name", "downloadDir", "percentDone"]})
        for t in data.get("torrents", []):
            torrent = Torrent(str(t["id"]), t["name"], t["downloadDir"], float(t.get("percentDone", 0)))
            if _same(torrent.content_path, folder):
                return torrent
        return None

    def move(self, torrent: Torrent, new_save_path: str) -> None:
        self._rpc("torrent-set-location", {"ids": [int(torrent.id)], "location": new_save_path, "move": True})

    def test(self) -> str:
        return "Transmission " + str(self._rpc("session-get", {"fields": ["version"]}).get("version", ""))


def make_client(settings) -> TorrentClient | None:
    if settings.torrent_client == "qbittorrent" and settings.qbittorrent_url:
        return QBittorrent(settings.qbittorrent_url, settings.qbittorrent_username, settings.qbittorrent_password)
    if settings.torrent_client == "transmission" and settings.transmission_url:
        return Transmission(settings.transmission_url, settings.transmission_username,
                            settings.transmission_password)
    return None

