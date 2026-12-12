"""predb.net lookups (paced to about one request per second)."""

from __future__ import annotations

import httpx

from . import http

API = "https://api.predb.net/"
NFO = "https://nfo.predb.net/"


class PredbNet:
    def __init__(self) -> None:
        self._http = http.client()

    def pretime(self, name: str) -> tuple[str, int] | None:
        """Return ``(exact name, unix pre time)`` or None."""
        try:
            data = self._http.get(API, params={"type": "pre", "release": name}).json()
        except (httpx.HTTPError, ValueError):
            return None
        rows = data.get("data") or []
        if data.get("results") == 1 and rows and rows[0].get("pretime"):
            return rows[0].get("release", name), int(rows[0]["pretime"])
        return None

    def nfo_bytes(self, name: str) -> bytes | None:
        """The NFO as predb.net keeps it, filed under the name's first letter (a-z, 0-9 or other)."""
        first = name[:1].lower()
        folder = first if "a" <= first <= "z" else "0-9" if first.isdigit() else "other"
        try:
            response = self._http.get(f"{NFO}{folder}/{name}.nfo")
        except httpx.HTTPError:
            return None
        # The NFO host answers 206 for a whole file now and then.
        if response.status_code not in (200, 206) or not response.content:
            return None
        return response.content

    def search(self, text: str) -> list[dict]:
        try:
            data = self._http.get(API, params={"q": text}).json()
        except (httpx.HTTPError, ValueError):
            return []
        return data.get("data") or []
