"""Newznab indexers plus SABnzbd and NZBGet."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from ..i18n import _
from ..sources import http

NEWZNAB_NS = "{http://www.newznab.com/DTD/2010/feeds/attributes/}"


@dataclass(slots=True)
class NzbResult:
    indexer: str
    title: str
    url: str
    size: int


def _canon(name: str) -> str:
    return re.sub(r"[\s._]+", "_", name.strip().lower())


class Newznab:
    def __init__(self, name: str, url: str, api_key: str, categories: str = "3000"):
        self.name = name
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.categories = categories or "3000"
        self._http = http.client()

    def search(self, query: str) -> list[NzbResult]:
        response = self._http.get(f"{self.url}/api", params={
            "t": "search", "q": query, "cat": self.categories, "apikey": self.api_key, "limit": 100,
        })
        response.raise_for_status()
        root = ET.fromstring(response.content)
        error = root if root.tag == "error" else root.find("error")
        if error is not None:
            raise RuntimeError(f"{self.name}: {error.get('description', 'error')}")
        out = []
        for item in root.iter("item"):
            title = item.findtext("title") or ""
            enclosure = item.find("enclosure")
            link = enclosure.get("url") if enclosure is not None else item.findtext("link") or ""
            size = 0
            for attr in item.iter(f"{NEWZNAB_NS}attr"):
                if attr.get("name") == "size":
                    size = int(attr.get("value") or 0)
            out.append(NzbResult(self.name, title, link, size))
        return out

    def find_exact(self, release: str) -> NzbResult | None:
        wanted = _canon(release)
        return next((r for r in self.search(release) if _canon(r.title) == wanted), None)


class SABnzbd:
    def __init__(self, url: str, api_key: str, category: str = ""):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.category = category
        self._http = http.client()

    def add_url(self, nzb_url: str, name: str) -> None:
        params = {"mode": "addurl", "name": nzb_url, "nzbname": name, "apikey": self.api_key, "output": "json"}
        if self.category:
            params["cat"] = self.category
        data = self._http.get(f"{self.url}/api", params=params).json()
        if not data.get("status"):
            raise RuntimeError(f"SABnzbd: {data.get('error', 'rejected')}")

    def test(self) -> str:
        data = self._http.get(f"{self.url}/api", params={"mode": "version", "apikey": self.api_key,
                                                         "output": "json"}).json()
        return f"SABnzbd {data.get('version', '?')}"


class NZBGet:
    def __init__(self, url: str, username: str = "", password: str = "", category: str = ""):
        self.url = url.rstrip("/")
        self.category = category
        self._http = http.client(auth=(username, password) if username else None)

    def _call(self, method: str, params: list) -> object:
        response = self._http.post(f"{self.url}/jsonrpc", content=json.dumps({"method": method, "params": params}))
        response.raise_for_status()
        data = response.json()
        if data.get("error"):
            raise RuntimeError(f"NZBGet: {data['error']}")
        return data.get("result")

    def add_url(self, nzb_url: str, name: str) -> None:
        # append(NZBFilename, Content(URL allowed), Category, Priority, AddToTop, AddPaused,
        #        DupeKey, DupeScore, DupeMode, PPParameters)
        result = self._call("append", [f"{name}.nzb", nzb_url, self.category, 0, False, False, "", 0, "SCORE", []])
        if not result or int(result) <= 0:
            raise RuntimeError(_("NZBGet rejected the NZB"))

    def test(self) -> str:
        return f"NZBGet {self._call('version', [])}"


def make_indexers(settings) -> list[Newznab]:
    return [Newznab(i.get("name") or i.get("url", ""), i["url"], i.get("api_key", ""), i.get("categories", "3000"))
            for i in settings.newznab if i.get("url")]


def make_downloader(settings):
    if settings.usenet_client == "sabnzbd" and settings.sabnzbd_url:
        return SABnzbd(settings.sabnzbd_url, settings.sabnzbd_api_key, settings.sabnzbd_category)
    if settings.usenet_client == "nzbget" and settings.nzbget_url:
        return NZBGet(settings.nzbget_url, settings.nzbget_username, settings.nzbget_password,
                      settings.nzbget_category)
    return None
