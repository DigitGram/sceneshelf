"""Genre normalisation and matching.

Pre sites tend to squash "Atmospheric Black Metal" into "Metal". SceneShelf keeps
the genre exactly as the NFO states it, only cleaned up, and offers token based
matching so that a "Black Metal" watch rule also finds "Black/Death Metal" or
"Raw Black Metal".

For folders and filters each release also gets a main genre: one of the 192 ID3v1
genres (the Winamp list, in its original spelling), see ``main()``.
"""

from __future__ import annotations

import html
import re
from functools import lru_cache

from mutagen.id3 import TCON

# Spellings that mean the same genre. Keys are lower case, values canonical.
ALIASES = {
    "blackmetal": "black metal",
    "black-metal": "black metal",
    "deathmetal": "death metal",
    "death-metal": "death metal",
    "heavymetal": "heavy metal",
    "heavy-metal": "heavy metal",
    "thrashmetal": "thrash metal",
    "doommetal": "doom metal",
    "powermetal": "power metal",
    "hiphop": "hip-hop",
    "hip hop": "hip-hop",
    "rnb": "r&b",
    "r'n'b": "r&b",
    "r & b": "r&b",
    "r and b": "r&b",
    "drum n bass": "drum & bass",
    "drum and bass": "drum & bass",
    "drum'n'bass": "drum & bass",
    "drumnbass": "drum & bass",
    "dnb": "drum & bass",
    "a capella": "a cappella",
    "acapella": "a cappella",
    "acappella": "a cappella",
    "progessive": "progressive",
    "psychadelic": "psychedelic",
    "trash metal": "thrash metal",
}
UPPER_WORDS = {"ebm", "idm", "uk", "us", "nwobhm", "dj", "r&b", "aor", "nsbm", "rac", "edm", "lo-fi"}
SMALL_WORDS = {"and", "n", "of", "the", "in"}

# Ordered: the first family whose keyword occurs in the genre wins.
FAMILIES: list[tuple[str, tuple[str, ...]]] = [
    ("Metal", ("metal", "grind", "doom", "sludge", "djent", "nsbm", "deathcore", "metalcore")),
    ("Punk", ("punk", "hardcore", "oi", "crust", "d-beat", "screamo")),
    ("Rock", ("rock", "grunge", "emo", "shoegaze", "post-rock", "aor", "stoner")),
    ("Electronic", (
        "techno", "house", "trance", "electro", "dubstep", "drum & bass", "breakbeat", "breaks",
        "idm", "ambient", "synth", "ebm", "industrial", "darkwave", "edm", "electronic", "dance",
        "hardstyle", "jungle", "garage", "downtempo", "chillout", "lounge", "dub", "minimal",
        "gabber", "goa",
    )),
    ("Hip-Hop", ("hip-hop", "rap", "trap", "grime", "drill")),
    ("Pop", ("pop", "schlager", "chanson", "disco")),
    ("Jazz & Blues", ("jazz", "blues", "swing", "bebop")),
    ("Soul & Funk", ("soul", "funk", "r&b", "gospel")),
    ("Folk & Country", ("folk", "country", "bluegrass", "americana", "celtic")),
    ("Classical", ("classical", "baroque", "opera", "orchestral", "symphon")),
    ("Reggae", ("reggae", "ska", "dancehall", "roots")),
    ("Soundtrack", ("soundtrack", "score", "musical")),
    ("World", ("world", "latin", "afro", "salsa", "flamenco", "oriental")),
    ("Noise", ("noise", "drone", "experimental", "avantgarde", "avant-garde")),
]

# Words that show a value really is a genre (used for weak NFO keys like "Type").
GENRE_WORDS = {kw for _, kws in FAMILIES for kw in kws} | {
    "gothic", "wave", "new age", "spoken", "comedy", "children", "instrumental", "acoustic",
    "alternative", "indie", "crossover", "oldies", "easy listening", "vocal", "electronica",
}
NOT_A_GENRE = {
    "", "-", "n/a", "na", "none", "unknown", "other", "various", "misc", "album", "ep", "single",
    "lp", "demo", "compilation", "live", "music", "mp3", "flac", "audio", "cd", "web", "vinyl",
    "id3", "unk", "?", "??", "genre", "style",
    "gt", "lt", "amp", "quot", "nbsp",  # what is left of an HTML entity
}
# NFO art in CP437 read as Windows-1252 turns its blocks and frames into these letters and signs:
# "Ú House", "Þþ Electronic", "Ÿrap". Before a space they are always art; glued to the genre only
# the ones no genre starts with.
_ART_1252 = bytes([*range(0xB0, 0xE0), 0x9F, 0xFE, 0xFF]).decode("cp1252")
_ART_NEVER_A_START = "ÞþŸ×ÐðßØø" + bytes(range(0xB0, 0xC0)).decode("cp1252")
# A line of Windows-1252 read as CP437 shows these signs instead of accented letters: "Inglθs-Electr≤nico".
_CP437_SIGNS = set("αΓπΣστΦΘΩδ∞φε∩≡±≥≤⌠⌡÷≈∙√ⁿ²γθω")  # γθω: the same, once lower-cased


def _title(word: str) -> str:
    if word.endswith(","):
        return _title(word[:-1]) + ","
    if word in UPPER_WORDS:
        return word.upper()
    if word in SMALL_WORDS:
        return word
    return "-".join(part[:1].upper() + part[1:] for part in word.split("-"))


def _repair(raw: str) -> str:
    """Undo what NFO copies do to a genre before it is read: escapes, entities, broken art, trailing junk."""
    # Some NFO copies keep their line breaks as the two letters "\n": the genre ends there.
    # A backslash before a small letter is a divider instead: "Trance\techno".
    text = re.sub(r"\\(['\"])", r"\1", raw)  # "R\'n\'B"
    text = re.split(r"\\(?:par\b|[nr](?![a-z]))", text)[0].replace("\\", "/")  # "\par": an NFO kept as RTF
    # Entities, sometimes escaped twice ("&amp;gt;"), and their remnants: "&#9474; Hip-Hop", "160;rock", "Gt; Rap".
    text = html.unescape(html.unescape(text))
    entity = r"\s*&?\s*(?:#?\d{2,5}|amp|gt|lt|quot|apos|nbsp);"
    text = re.sub(rf"^(?:{entity})+", "", text, flags=re.I)
    text = re.sub(rf"(?:{entity})+\s*$", "", text, flags=re.I)
    text = re.sub(rf"^\s*[{re.escape(''.join(sorted(_CP437_SIGNS)))}]+\s+", "", text)
    if set(text) & _CP437_SIGNS:
        try:
            text = text.translate(str.maketrans("γθω", "ΓΘΩ")).encode("cp437").decode("cp1252")
        except UnicodeError:
            pass
    art = re.escape(_ART_1252)
    text = re.sub(rf"^\s*(?:[{art}]+[\s|\[\]{{}}]+)+", "", text)
    text = re.sub(rf"^\s*[{re.escape(_ART_NEVER_A_START)}]+(?=[A-Za-z])", "", text)
    text = re.sub(r"^[\s|\[\]{}]*(?:\w{1,2}\s*\.{3,}:?)?[\s|\[\]{}]*", "", text)  # "N......: Techno", "[Rock]"
    text = re.sub(r"^\s*oo\s+(?=\w)", "", text, flags=re.I)  # a frame of "oOo" around the line
    # What follows a genre on the same line: "Trance ]|[ Encode:........ Team".
    return re.split(r"\s*[\[\]{}]|\.{3,}|\s+(?:\S{1,4}\s+)?encode\b", text, flags=re.I)[0]


def normalize(raw: str, aliases: dict[str, str] | None = None) -> str:
    """Clean an NFO genre into a canonical display form, e.g. ``"Black/Death Metal"``.

    Spellings of a genre on the ID3 list take the list's spelling ("Dancehall" -> "Dance Hall",
    "Top40" -> "Top 40"), so one genre does not show up twice.
    """
    text = _repair(raw)
    text = re.sub(r"^[^\w(]+|[^\w)!+]+$", "", text.strip())
    text = text.strip().strip(".:;,|*~=_-").strip()
    text = re.sub(r"\s*\((?:id3|id3v\d)[^)]*\)\s*", " ", text, flags=re.I)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s*/\s*", "/", text)
    text = re.sub(r"\s*,\s*", ", ", text)
    text = re.sub(r"\s*&\s*", " & ", text)
    lowered = text.lower()
    table = {**ALIASES, **{k.lower(): v.lower() for k, v in (aliases or {}).items()}}
    lowered = table.get(lowered, lowered)
    for alias, canonical in table.items():
        lowered = re.sub(rf"(?<![\w-]){re.escape(alias)}(?![\w-])", canonical, lowered)
    words = []
    for chunk in lowered.split(" "):
        words.append("/".join(_title(piece) for piece in chunk.split("/")))
    result = " ".join(words).strip()
    if words:
        result = result[:1].upper() + result[1:]
    if (known := _list_spelling(result)) != result:
        return known
    # Several genres in one: each part on its own ("Reggae/Dancehall" -> "Reggae/Dance Hall").
    return "".join(_list_spelling(part) for part in re.split(r"(/|, | \| )", result))


def _list_spelling(genre: str) -> str:
    """The ID3 list's spelling of a genre, unless that glues a genre of its own into one word:
    "Psy-Trance" stays, or a rule for "Trance" would no longer find it."""
    known = _CANONICAL.get(spelling_key(genre), genre)
    words = tokens(genre)
    glued = words - tokens(known) if len(words) > len(tokens(known)) else set()
    return genre if any(word in _CANONICAL for word in glued) else known


def spelling_key(genre: str) -> str:
    """A genre without case, spaces, hyphens and dots: "Top 40", "TOP40" and "top-40" are one."""
    return re.sub(r"[\s.\-_]", "", genre.lower())


def primary(genre: str) -> str:
    """First genre of a comma list: "Progressive House, IDM" -> "Progressive House"."""
    return genre.split(",")[0].strip()


def is_plausible(value: str, strict: bool = False) -> bool:
    """Reject obvious non-genres. ``strict`` demands a known genre word."""
    low = value.strip().lower()
    if low in NOT_A_GENRE or len(low) < 2 or len(low) > 60:
        return False
    if not re.search(r"[a-z]", low):
        return False
    if re.fullmatch(r"[\d\s:./-]+", low) or re.search(r"\b\d{2,3}\s?kbps\b|\bvbr\b|\bkhz\b", low):
        return False
    if strict:
        return any(word in low for word in GENRE_WORDS)
    return True


def family(genre: str) -> str:
    low = genre.lower()
    if "dance hall" in low:
        return "Reggae"
    words = tokens(low)
    for name, keywords in FAMILIES:
        # Short keywords only as a whole word: "noise" has an "oi" in it, "graphics" a "rap".
        if any(kw in words if len(kw) <= 3 else kw in low for kw in keywords):
            return name
    return "Other"


def tokens(value: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9&]+", value.lower()) if t}


def split(pattern: str) -> list[str]:
    """The genres of a list as rules and filters hold it: "House, Black Metal". Each genre once."""
    found: dict[str, str] = {}
    for part in pattern.split(","):
        if part := part.strip():
            found.setdefault(spelling_key(part), part)
    return list(found.values())


def choices(counts: list[tuple[str, int]], tidy: bool = True) -> list[tuple[str, int]]:
    """The genres worth offering in a list, the most common first: ``counts`` without its clutter.

    One entry per genre, in its most common spelling. Combinations ("House, Electro") are left out,
    as each of their genres finds them. ``tidy`` also drops rare finds and typos, whose words no
    other genre has. The genres of the ID3 list always stay.
    """
    words: dict[str, int] = {}
    for genre, _ in counts:
        for word in tokens(genre):
            words[word] = words.get(word, 0) + 1
    found: dict[str, list] = {}
    for genre, count in sorted(counts, key=lambda item: -item[1]):
        key = spelling_key(genre)
        if key in found:
            found[key][1] += count
        elif key in _CANONICAL or (not re.search(r'[,/|()<>;:?"]', genre) and (
                not tidy or (count >= 20 and is_plausible(genre, strict=True)
                             and all(words[word] >= 4 and len(word) > 1 for word in tokens(genre))))):
            found[key] = [genre, count]
    return sorted(((genre, count) for genre, count in found.values()), key=lambda item: -item[1])


@lru_cache(maxsize=512)
def word_sets(pattern: str) -> tuple[frozenset[str], ...]:
    """For a "contains" rule: a genre fits if it has all the words of one of these sets.

    One set per genre of the list and spelling: "Dancehall" also finds "Raw Dance Hall", and
    "Dance Hall" also finds "Raw Dancehall".
    """
    sets: dict[frozenset[str], None] = {}
    for genre in split(pattern):
        clean = normalize(genre)
        for words in (tokens(clean), tokens(genre), tokens(spelling_key(clean))):
            if words:
                sets[frozenset(words)] = None
    return tuple(sets)


@lru_cache(maxsize=512)
def _exact_keys(pattern: str) -> frozenset[str]:
    return frozenset(spelling_key(normalize(genre)) for genre in (pattern, *split(pattern)))


@lru_cache(maxsize=32768)  # a rule looks at many pres with the same few genres
def _clean_key(genre: str) -> tuple[str, frozenset[str]]:
    clean = normalize(genre)
    # Dance hall is reggae: a rule for "Dance" does not mean it.
    return spelling_key(clean), frozenset(tokens(clean.lower().replace("dance hall", "dancehall")))


def matches(genre: str | None, pattern: str, mode: str = "contains") -> bool:
    """Does ``genre`` satisfy a watch-rule ``pattern``?

    The pattern may list several genres ("House, Black Metal"): one that fits is enough.
    ``exact``: same genre after normalisation. ``contains``: every word of the
    pattern occurs in the genre ("Black Metal" matches "Raw Black Metal" and
    "Black/Death Metal", not "Blackened Death Metal"). ``regex``: Python regex,
    case-insensitive.
    """
    if not genre:
        return False
    if mode == "exact":
        return _clean_key(genre)[0] in _exact_keys(pattern)
    if mode == "regex":
        try:
            return re.search(pattern, genre, flags=re.I) is not None
        except re.error:
            return False
    words = _clean_key(genre)[1]
    return any(wanted <= words for wanted in word_sets(pattern))


def folder_safe(genre: str, slash: str = "-") -> str:
    """Make a genre usable as one path segment."""
    value = genre.replace("/", slash)
    return re.sub(r'[<>:"\\|?*\x00-\x1f]', "", value).strip(" .") or "Unknown"


# -- main genre ------------------------------------------------------------------------
# The ID3v1 list (0-191, Winamp's extension included) is the newest common list: ID3v2 and
# FLAC's Vorbis comments take any text. Wikipedia writes it in sentence case; this is the
# original spelling ("Black Metal").
ID3_GENRES: tuple[str, ...] = tuple(TCON.GENRES)
_ID3_BY_LOWER = {g.lower(): g for g in ID3_GENRES}
# Common spellings of ID3 genres the list writes differently.
_ID3_SPELLINGS = {
    "alternative rock": "Alt. Rock", "alt rock": "Alt. Rock", "psychedelic trance": "Psytrance",
    "psy trance": "Psytrance", "psy-trance": "Psytrance", "synth pop": "Synthpop", "synth-pop": "Synthpop",
    "rock and roll": "Rock & Roll", "rock n roll": "Rock & Roll", "rock'n'roll": "Rock & Roll",
    "j-pop": "JPop", "britpop": "BritPop", "trip hop": "Trip-Hop", "lofi": "Lo-Fi", "lo fi": "Lo-Fi",
    "world": "World Music", "dancehall": "Dance Hall", "post rock": "Post-Rock", "post punk": "Post-Punk",
    "avant-garde": "Avantgarde", "drum & bass": "Drum & Bass", "jazz funk": "Jazz+Funk",
    "neo-classical": "Neoclassical", "neo classical": "Neoclassical", "euro dance": "Eurodance",
    "blackgaze": "Black Metal", "euro house": "Euro-House", "gangsta": "Gangsta Rap", "psychadelic": "Psychedelic",
    "a capella": "A Cappella", "acapella": "A Cappella", "contemporrary christian": "Contemporary Christian",
    "newage": "New Age", "top40": "Top 40", "chill out": "Chillout", "chill-out": "Chillout",
    "jumpstyle": "Electronic", "makina": "Electronic", "nu skool": "Breakbeat", "nuskool": "Breakbeat", "euro techno": "Euro-Techno", "big beat": "Big Beat", "nu breakz": "Nu-Breakz",
}
# The spelling each genre of the ID3 list keeps; a few read better the way people write them.
_CANONICAL = {spelling_key(g): g for g in ID3_GENRES} | {
    "jpop": "J-Pop", "kpop": "K-Pop", "cpop": "C-Pop", "britpop": "Britpop", "lofi": "Lo-Fi"}
_PATTERNS = sorted({**_ID3_BY_LOWER, **_ID3_SPELLINGS}.items(), key=lambda kv: -len(kv[0]))
_FAMILY_TO_ID3 = {"Jazz & Blues": "Jazz", "Soul & Funk": "Soul", "Folk & Country": "Folk", "World": "World Music"}


def _best_id3(part: str) -> str | None:
    """The ID3 genre named last in ``part``; among those ending there, the longest.

    English puts the genre noun last: "super duper evil Black Metal" and "Experimental
    Rock" give Black Metal and Rock; "Post-Rock" beats "Rock" by length.
    """
    best: tuple[int, int, str] | None = None
    for words, genre in _PATTERNS:
        for hit in re.finditer(rf"(?<![a-z0-9]){re.escape(words)}(?![a-z0-9])", part):
            score = (hit.end(), len(words), genre)
            if best is None or score[:2] > best[:2]:
                best = score
    return best[2] if best else None


def id3_name(text: str) -> str | None:
    """The ID3 genre this text names exactly (any case, common spellings), else None."""
    key = text.strip().lower()
    return _ID3_BY_LOWER.get(key) or _ID3_SPELLINGS.get(key)


def main(genre: str | None) -> str | None:
    """Main genre for folders and filters: always one of ``ID3_GENRES``.

    "super duper evil Black Metal" -> "Black Metal", "Black/Death Metal" -> "Black Metal",
    "Melodic Death Metal, Folk" -> "Death Metal", "Synthwave" -> "Electronic" (by its family),
    anything else -> "Other".
    """
    if not genre or not genre.strip():
        return None
    text = normalize(genre).lower()
    if text in _ID3_BY_LOWER:
        return _ID3_BY_LOWER[text]
    if text in _ID3_SPELLINGS:
        return _ID3_SPELLINGS[text]
    # "black/death metal" -> "black metal/death metal"
    text = re.sub(r"\b([a-z-]+)/([a-z-]+) ([a-z-]+)\b", r"\1 \3/\2 \3", text)
    for part in re.split(r"\s*[,;|/]\s*|\s+-\s+", text):
        if part and (hit := _best_id3(part)):
            return hit
    name = family(text)
    return _FAMILY_TO_ID3.get(name, name)  # every other family name is an ID3 genre, "Other" too
