"""Parse scene music release names.

Scene music names follow a loose convention::

    Artist-Title-(CATNO)-LANG-TAGS-SOURCE-YEAR-GROUP
    Artist_A-Artist_B--Split_Title-Split-2023-GRP

Spaces are underscores, "--" separates several artists from the title, and the
group always comes last. The parser is forgiving: whatever it cannot place
stays in ``title``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SOURCES = {
    "WEB", "CD", "CDS", "CDM", "CDR", "CDEP", "MCD", "2CD", "3CD", "4CD", "VINYL", "VLS", "LP",
    "2LP", "EP", "DVD", "BD", "BLURAY", "TAPE", "CASSETTE", "MC", "FM", "SAT", "CABLE", "DAB",
    "LINE", "SBD", "AUD", "DVBS", "DVBC", "DVBT", "HDTV", "MD", "STREAM", "WEBFLAC", "FLAC",
}
TYPES = {
    "SINGLE", "EP", "DEMO", "BOOTLEG", "LIVE", "SPLIT", "PROMO", "REISSUE", "REMASTERED",
    "REMASTER", "LTD", "LIMITED", "DIGIPAK", "BOXSET", "BOX", "OST", "DELUXE", "COMPILATION",
    "RERIP", "PROPER", "REPACK", "READ_NFO", "DIRFIX", "NFOFIX", "BONUS", "RETAIL", "ADVANCE",
    "MIXTAPE", "ANTHOLOGY", "UNOFFICIAL", "EXPANDED", "VA",
    "PROOFFIX", "SAMPLEFIX", "TRACKFIX", "SFVFIX", "M3UFIX", "INTERNAL", "AUDIOBOOK", "ABOOK", "HOERBUCH",
}
LANGUAGE = re.compile(r"^[A-Z]{2}$")
YEAR = re.compile(r"^(19[5-9]\d|20\d\d)$")
CATNO = re.compile(r"^\(.*\)$")


@dataclass(slots=True)
class ReleaseName:
    raw: str
    artist: str = ""
    title: str = ""
    group: str = ""
    year: int | None = None
    source: str = ""
    language: str = ""
    catalog: str = ""
    tags: list[str] = field(default_factory=list)

    @property
    def album_key(self) -> str:
        """Group-independent key: two releases of the same album share it."""
        return re.sub(r"[^a-z0-9]", "", f"{self.artist}{self.title}".lower())

    @property
    def initial(self) -> str:
        first = self.artist[:1].upper()
        return first if first.isalpha() else "#"

    def display(self, value: str) -> str:
        return value.replace("_", " ").strip()


def parse(name: str) -> ReleaseName:
    rel = ReleaseName(raw=name)
    base = name.strip().strip("/")
    if "-" not in base:
        rel.title = base
        return rel

    head, _, rel.group = base.rpartition("-")
    # Pull the "--" artist separator out before splitting on single dashes.
    artist_part = ""
    if "--" in head:
        artist_part, _, head = head.partition("--")
    parts = [p for p in head.split("-") if p]

    # Walk from the right and peel off year, source, type, language and catalog tags.
    while parts:
        token = parts[-1]
        upper = token.upper()
        if rel.year is None and YEAR.match(token):
            rel.year = int(token)
        elif upper in SOURCES and not rel.source:
            rel.source = upper
        elif upper in TYPES or upper.rstrip("0123456789") in {"CD", "DISC"}:
            rel.tags.insert(0, upper)
        elif LANGUAGE.match(token) and not rel.language and len(parts) > 1:
            rel.language = token
        elif CATNO.match(token):
            rel.catalog = token.strip("()")
        else:
            break
        parts.pop()

    if artist_part:
        rel.artist = artist_part
        rel.title = "-".join(parts)
    elif parts:
        rel.artist = parts[0]
        rel.title = "-".join(parts[1:])
    rel.artist = rel.display(rel.artist)
    rel.title = rel.display(rel.title)
    return rel


def is_music_name(name: str) -> bool:
    """Cheap plausibility check for a scene music folder name."""
    rel = parse(name)
    return bool(rel.group and rel.year and rel.artist)


_FLAC_NAME = re.compile(r"-(?:WEB)?FLAC-", re.I)
# "Artist-Title[-...]-2017-GROUP": 96% of the pres in the MP3 and FLAC sections end like this, and
# next to nothing outside music does, apart from music videos and audiobooks.
_MUSIC_NAME = re.compile(r"^[^/-]+-.+-(?:19|20)\d\d-\w+$")
_NOT_MUSIC = re.compile(
    r"audi?o?book|(?:^|[-_.(])(?:x26[45]|h\.?26[45]|xvid|divx|vp9|av1|hevc|mpeg2?|s?vcd|m?dvdr?|dvd(?:ivx|rip)|"
    r"m?blu-?ray|bdrip|ddc|\d{3,4}[pi]|wmv|abooks?|ebook|hoerbuch|hoerspiel)(?=[-_.)]|$)", re.I)
# Audiobooks and music videos are named like music, not always with a word that gives them away.
_OTHER_SECTION = re.compile(r"BOOK|^MV|VIDEO")
_AUDIOBOOK_NAME = re.compile(r"-(?:audi?o?book|abook|hoerbuch)(?=-)", re.I)
_AUDIOBOOK_SECTION = re.compile(r"^(?:MP3-|FLAC-)?(?:ABOOK|AUDIO-?BOOK)")


def is_audiobook(name: str, section: str | None = "") -> bool:
    return bool(_AUDIOBOOK_NAME.search(name) or _AUDIOBOOK_SECTION.match((section or "").upper()))


def in_sections(section: str, wanted: set[str]) -> bool:
    """"MP3" in ``wanted`` also covers "MP3-WEB"; "MP3-WEB" covers only itself."""
    return section.upper() in wanted or section.upper().split("-", 1)[0] in wanted


def music_section(section: str, name: str) -> str:
    """The section in capitals; where it does not say MP3 or FLAC, a music name does.

    predataba.se files most music pres of 2017 to 2019 under "MP3/FLAC", and over 140,000 under
    "PRE", "MUSIC", "UNCATAGORIZED" or a wrong section such as "GAMES". Audiobooks are spread over
    "ABOOK", "AUDIOBOOK-MP3", "MP3" and others; here they all are AUDIOBOOK-MP3 or AUDIOBOOK-FLAC.
    """
    section = section.upper()
    if is_audiobook(name, section):
        return "AUDIOBOOK-FLAC" if _FLAC_NAME.search(name) else "AUDIOBOOK-MP3"
    if section.split("-", 1)[0] in ("MP3", "FLAC"):
        return section
    if set(section.split("/")) == {"MP3", "FLAC"} or (
            not _OTHER_SECTION.search(section) and _MUSIC_NAME.match(name) and not _NOT_MUSIC.search(name)):
        return "FLAC" if _FLAC_NAME.search(name) else "MP3"
    return section
