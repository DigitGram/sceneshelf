"""NFO decoding and genre extraction."""

from __future__ import annotations

import contextlib
import html
import re
from dataclasses import dataclass

from . import genres

# Keys an NFO uses for the genre, strongest first. "type" is weak: it is often
# "Album" or "EP", so its value must contain a known genre word.
KEYS = [("genre", False), ("style", False), ("music type", True), ("type", True)]
KEY_RE = re.compile(
    r"(?<![A-Za-z])(?P<key>g\s?e\s?n\s?r\s?e|s\s?t\s?y\s?l\s?e|music\s+type|type)(?:\s*\((?:s|id3|id3v\d)\))?(?![A-Za-z])",
    re.IGNORECASE,
)
# Box drawing, block and shade characters that frame NFO columns.
FRAME = "".join(chr(c) for c in range(0x2190, 0x2200)) + "".join(chr(c) for c in range(0x2500, 0x2600)) + "·°«»"
SEPARATORS = set(" \t.:=-_~<>|[](){}*#+$%•'\"" + FRAME)
NEXT_KEY = re.compile(
    r"\s(?:year|date|label|bitrate|rate|codec|format|size|source|tracks?|playtime|time|length|"
    r"quality|encod(?:e|ed|er|ing)|ripp(?:ed|er)|street|grabber|url|cat(?:alog)?|store|country|language|mode|"
    r"release|retail|comment|notes?)\s*[.:=\-]{1,}",
    re.IGNORECASE,
)


@dataclass(slots=True)
class GenreHit:
    genre: str
    raw: str
    key: str
    line: int


def _misread_letters() -> dict[str, str]:
    """What the two UTF-8 bytes of À to ÿ look like when they were read as CP437 ("├ñ") or Windows-1252 ("Ã¤")."""
    found = {}
    for letter in map(chr, range(0xC0, 0x100)):
        for encoding in ("cp437", "cp1252"):
            with contextlib.suppress(UnicodeDecodeError):
                found[letter.encode().decode(encoding)] = letter
    return found


_MISREAD = _misread_letters()
_ONE_MISREAD = "|".join(map(re.escape, _MISREAD))
_MISREAD_RE = re.compile(rf"(?<=[A-Za-z])(?:{_ONE_MISREAD})+|(?:{_ONE_MISREAD})+(?=[A-Za-z])")


def _mend_letters(text: str) -> str:
    """Give words their accented letters back: some groups put UTF-8 text into DOS art, and some copies were
    converted twice. Only beside a plain letter, so art stays art."""
    return _MISREAD_RE.sub(lambda m: "".join(_MISREAD[m[0][i:i + 2]] for i in range(0, len(m[0]), 2)), text)


def decode(data: bytes) -> str:
    """Decode NFO bytes.

    UTF-8 when valid. Otherwise line by line: CP437 for lines with DOS
    box-drawing bytes (0xB0-0xDF) or no accented letters, Windows-1252 for the
    rest, so that a Spanish "Español" is not turned into "Espa±ol".
    """
    data = data.replace(b"\x00", b"").rstrip(b"\x1a")
    try:
        return _mend_letters(data.decode("utf-8"))
    except UnicodeDecodeError:
        pass
    # Decide per line: art lines are CP437, plain text lines are often Latin-1.
    lines = []
    for line in data.split(b"\n"):
        dos = any(0xB0 <= byte <= 0xDF for byte in line) or not any(byte >= 0xC0 for byte in line)
        lines.append(line.decode("cp437" if dos else "cp1252", errors="replace"))
    return _mend_letters("\n".join(lines))


def is_damaged(text: str) -> bool:
    """Lost its special characters at the source: the art of some NFOs on predb.net is only "\ufffd" signs."""
    return text.count("\ufffd") > 3


def _collapse_spaced(value: str) -> str:
    """Turn ``B l a c k   M e t a l`` into ``Black Metal``."""
    if re.fullmatch(r"(?:\S ){2,}\S(?:\s{2,}(?:\S ?)+)*", value.strip()):
        words = re.split(r"\s{2,}", value.strip())
        return " ".join(w.replace(" ", "") for w in words)
    return value


def _value_after(line: str, start: int) -> str:
    pos = start
    saw_separator = False
    while pos < len(line) and line[pos] in SEPARATORS:
        if line[pos] != " " or (pos + 1 < len(line) and line[pos + 1] == " "):
            saw_separator = True
        pos += 1
    if not saw_separator:
        return ""
    value = line[pos:]
    value = _collapse_spaced(value)
    # A value ends at a frame character, at two or more spaces, or at the next key.
    value = re.split(rf"[{re.escape(FRAME)}]|\s{{3,}}|\t", value)[0]
    cut = NEXT_KEY.search(" " + value)
    if cut:
        value = (" " + value)[: cut.start()]
    value = re.split(r"\s{2,}", value.strip())[0]
    value = re.sub(r"^[^\w(]+|[^\w)]+$", "", value)
    # Drop a bracket that lost its partner when the value was cut.
    if value.count("(") > value.count(")"):
        value = value + ")" if re.search(r"\(\w[\w /&-]*$", value) else value.replace("(", "")
    elif value.count(")") > value.count("("):
        value = value.replace(")", "")
    return value.strip()


def _readable(text: str) -> str:
    """Undo two things some NFO copies have: line breaks kept as the letters "\\n", and HTML entities."""
    if text.count("\\n") > text.count("\n"):
        text = re.sub(r"\\r\\n|\\n|\\r", "\n", text)
    if re.search(r"&(?:amp|gt|lt|quot|nbsp|#\d{2,5});", text):
        text = html.unescape(html.unescape(text))
    return text


def find_genres(text: str) -> list[GenreHit]:
    text = _readable(text)
    hits: list[GenreHit] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in KEY_RE.finditer(line):
            key = re.sub(r"\s+", " ", match["key"].lower())
            key = key.replace(" ", "") if key.replace(" ", "") in {"genre", "style"} else key
            strict = dict(KEYS).get(key, True)
            raw = _value_after(line, match.end())
            if raw and genres.is_plausible(raw, strict=strict):
                hits.append(GenreHit(genres.normalize(raw), raw, key, number))
    return hits


def extract_genre(text: str) -> GenreHit | None:
    """Best genre of an NFO.

    "Genre" wins over "Style", except when the genre is only a broad family
    ("Metal") and the style is more specific ("Atmospheric Black Metal").
    """
    hits = find_genres(text)
    if not hits:
        return None
    rank = {key: index for index, (key, _) in enumerate(KEYS)}
    hits.sort(key=lambda h: (rank.get(h.key, 99), h.line))
    best = hits[0]
    family_names = {name.lower() for name, _ in genres.FAMILIES}
    if best.genre.lower() in family_names:
        for hit in hits[1:]:
            if hit.key == "style" and genres.family(hit.genre) == best.genre:
                return hit
    return best


def extract_genre_bytes(data: bytes) -> GenreHit | None:
    return extract_genre(decode(data))
