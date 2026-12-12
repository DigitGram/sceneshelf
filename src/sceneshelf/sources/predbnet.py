"""predb.net lookups (paced to about one request per second)."""

from __future__ import annotations

import httpx

from . import http

API = "https://api.predb.net/"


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

    def search(self, text: str) -> list[dict]:
        try:
            data = self._http.get(API, params={"q": text}).json()
        except (httpx.HTTPError, ValueError):
            return []
        return data.get("data") or []
