"""Soulseek through slskd (https://github.com/slskd/slskd).

Soulseek shares are not scene-named, so SceneShelf groups the search results by
folder, scores each folder against the release and leaves the choice to you.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from urllib.parse import quote

from ..library.scanner import AUDIO_EXTS
from ..scene import names
from ..sources import http

AUDIO = tuple(sorted(AUDIO_EXTS))
SCENE_FORMATS = (".mp3", ".flac")  # other formats are listed for you to choose, never fetched on their own


@dataclass(slots=True)
class Candidate:
    username: str
    folder: str
    files: list[dict] = field(default_factory=list)
    score: float = 0.0
    free_slot: bool = False

    @property
    def size(self) -> int:
        return sum(int(f.get("size") or 0) for f in self.files)

    @property
    def audio(self) -> list[dict]:
        """The music files (a scene release folder also holds its NFO, SFV, playlist and cover)."""
        return [f for f in self.files if str(f.get("filename", "")).lower().endswith(AUDIO)]

    @property
    def formats(self) -> list[str]:
        """The audio formats in the folder, such as ["MP3"] or ["MP3", "OGG"]."""
        return sorted({PureWindowsPath(str(f.get("filename", ""))).suffix.lstrip(".").upper() for f in self.audio})

    @property
    def other_format(self) -> bool:
        """Holds audio that is neither MP3 nor FLAC (OGG, WMA, M4A …)."""
        return any(not str(f.get("filename", "")).lower().endswith(SCENE_FORMATS) for f in self.audio)


class Slskd:
    def __init__(self, url: str, api_key: str):
        self.url = url.rstrip("/") + "/api/v0"
        self._http = http.client(headers={"X-API-Key": api_key})

    def test(self) -> str:
        version = self._http.get(f"{self.url}/application").json().get("version", "?")
        if isinstance(version, dict):
            version = version.get("current", "?")
        return f"slskd {version}"

    def search(self, release: str, files_expected: int | None = None, wait: float = 25.0) -> list[Candidate]:
        parsed = names.parse(release)
        text = f"{parsed.artist} {parsed.title}".strip() or release
        return self._rank(self._search(text, wait), parsed, files_expected)

    def find(self, artist: str, title: str, files_expected: int | None = None, wait: float = 25.0) -> list[Candidate]:
        """Folders of an album by artist and title (a request has no scene name to go by)."""
        from ..album_requests import ascii_words
        text = " ".join(ascii_words(f"{artist} {title}")) or f"{artist} {title}"
        return self._rank(self._search(text, wait), names.ReleaseName(raw="", artist=artist, title=title),
                          files_expected)

    def find_release(self, name: str, wait: float = 25.0) -> list[Candidate]:
        """Folders that may be this very scene release, with every file in them (NFO, SFV, playlist, cover).

        Soulseek matches each word anywhere in the path, so the words of the name are the search;
        folders named exactly like the release come first.
        """
        from ..album_requests import ascii_words
        text = " ".join(ascii_words(name)) or name
        found = self._rank(self._search(text, wait), names.parse(name), None, every_file=True)
        exact = [c for c in found if PureWindowsPath(c.folder).name.lower() == name.lower()]
        return exact + [c for c in found if c not in exact]

    def _search(self, text: str, wait: float) -> list[dict]:
        started = self._http.post(f"{self.url}/searches", json={"searchText": text}).json()
        search_id = started["id"]
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            state = self._http.get(f"{self.url}/searches/{search_id}").json()
            if state.get("isComplete"):
                break
            time.sleep(2)
        return self._http.get(f"{self.url}/searches/{search_id}/responses").json()

    def transfers(self, username: str) -> list[dict]:
        """Every download from one user that slskd still knows, with its state and progress."""
        response = self._http.get(f"{self.url}/transfers/downloads/{quote(username, safe='')}")
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return [f for d in response.json().get("directories", []) for f in d.get("files", [])]

    @staticmethod
    def _rank(responses: list[dict], parsed: names.ReleaseName, files_expected: int | None,
              every_file: bool = False) -> list[Candidate]:
        groups: dict[tuple[str, str], Candidate] = {}
        for response in responses:
            for item in response.get("files", []):
                filename = item.get("filename", "")
                if not every_file and not filename.lower().endswith(AUDIO):
                    continue
                folder = str(PureWindowsPath(filename).parent)
                key = (response["username"], folder)
                cand = groups.setdefault(key, Candidate(response["username"], folder,
                                                        free_slot=bool(response.get("hasFreeUploadSlot"))))
                cand.files.append(item)
        if every_file:  # a folder without music is no release
            groups = {k: c for k, c in groups.items() if c.audio}
        artist, title = parsed.artist.lower(), parsed.title.lower()
        for cand in groups.values():
            folder = cand.folder.lower().replace("_", " ")
            score = 0.0
            score += 2 if artist and artist in folder else 0
            score += 2 if title and title in folder else 0
            score += 3 if parsed.group and parsed.group.lower() in folder else 0
            if files_expected:
                score += 2 if len(cand.files) == files_expected else -abs(len(cand.files) - files_expected) * 0.3
            score += 0.5 if cand.free_slot else 0
            score -= 3 if cand.other_format else 0  # listed, but below the MP3 and FLAC folders
            cand.score = score
        return sorted(groups.values(), key=lambda c: c.score, reverse=True)[:20]

    def download(self, candidate: Candidate) -> None:
        payload = [{"filename": f["filename"], "size": f.get("size", 0)} for f in candidate.files]
        response = self._http.post(f"{self.url}/transfers/downloads/{quote(candidate.username, safe='')}",
                                   json=payload)
        response.raise_for_status()


def make_slskd(settings) -> Slskd | None:
    if settings.slskd_url and settings.slskd_api_key:
        return Slskd(settings.slskd_url, settings.slskd_api_key)
    return None

