"""M3U playlists: the entries are what matters, comments are not."""

from __future__ import annotations


def entries(data: bytes) -> list[str]:
    text = data.decode("utf-8", errors="replace").lstrip("﻿")
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append(line.replace("\\", "/").lower())
    return out


def render(names: list[str]) -> bytes:
    return ("\r\n".join(names) + "\r\n").encode()
