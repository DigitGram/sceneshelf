"""Shared HTTP client with per-host pacing."""

from __future__ import annotations

import re
import threading
import time
from urllib.parse import urlsplit

import httpx

from .. import USER_AGENT

# Minimum seconds between two requests to the same host. Be a good citizen.
PACE = {
    "api.srrdb.com": 1.0,
    "www.srrdb.com": 2.0,
    "api.predb.net": 1.1,
    "nfo.predb.net": 1.1,
    "predataba.se": 0.2,
    "nfodb.ru": 2.0,  # its robots.txt asks for a crawl delay of 2 s
    "m2v.ru": 3.0,
    "ngp.re": 1.1,  # its API allows 60 requests a minute
    "musicbrainz.org": 1.1,  # MusicBrainz allows one request per second
    "api.deezer.com": 0.3,
    "www.wikidata.org": 0.3,
    "en.wikipedia.org": 0.3,
    "itunes.apple.com": 3.1,  # Apple allows about 20 searches a minute
}


class Pacer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def wait(self, host: str) -> None:
        gap = PACE.get(host, 0.0)
        if not gap:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(host, 0.0))
            self._next[host] = start + gap
        if start > now:
            time.sleep(start - now)


_pacer = Pacer()


class PacedClient(httpx.Client):
    def send(self, request: httpx.Request, **kwargs) -> httpx.Response:  # type: ignore[override]
        _pacer.wait(urlsplit(str(request.url)).hostname or "")
        return super().send(request, **kwargs)


def client(**kwargs) -> httpx.Client:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    return PacedClient(headers=headers, timeout=kwargs.pop("timeout", 30.0), follow_redirects=True, **kwargs)


# Keys in addresses, such as an indexer's ?apikey= or an NZB link's &r=. An error such as httpx's
# "Client error '401' for url ..." carries them, and they must not reach events, logs or backups.
_SECRET_PARAM = re.compile(r"(?i)((?:[?&;]|%26|%3F)(?:apikey|api_key|api-key|token|key|password|pass|passkey|r)"
                           r"(?:=|%3D))[^&\s'\"<>%]+")
_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/@\s'\"<>]+@")  # http://user:password@host
_PATH_LOGIN = re.compile(r"(?i)(://[^/\s'\"<>]+/)[^/:@\s'\"<>]+:[^/@\s'\"<>]+(/(?:json|xml)rpc)")  # NZBGet's /user:pass/jsonrpc


def redact(text: str) -> str:
    text = _USERINFO.sub(r"\1•••@", text)
    text = _PATH_LOGIN.sub(r"\1•••\2", text)
    return _SECRET_PARAM.sub(r"\1•••", text)
