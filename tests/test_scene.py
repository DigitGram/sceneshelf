import pytest

from sceneshelf.scene import compare, genres, jpeg, names, nfo, sfv, srr

from .conftest import NFO_TEXT, make_jpeg


@pytest.mark.parametrize("raw,artist,title,year,group,source", [
    ("Abigail-Beatrix--Sacrificial_Black_Metal_Bitch-Split-2023-BERC", "Abigail-Beatrix",
     "Sacrificial Black Metal Bitch", 2023, "BERC", ""),
    ("Echosilence-Distorted_Horizon-CDM-2005-NNB", "Echosilence", "Distorted Horizon", 2005, "NNB", "CDM"),
    ("PMM-Rap_Stresy_Hulana_Interesy-WEB-PL-2010-TNMY", "PMM", "Rap Stresy Hulana Interesy", 2010, "TNMY", "WEB"),
    ("Mgla-Exercises_In_Futility-(NH062)-LP-2015-GRP", "Mgla", "Exercises In Futility", 2015, "GRP", "LP"),
])
def test_parse_names(raw, artist, title, year, group, source):
    rel = names.parse(raw)
    assert (rel.artist, rel.title, rel.year, rel.group, rel.source) == (artist, title, year, group, source)


def test_album_key_ignores_group():
    a = names.parse("Mgla-Age_Of_Excuse-WEB-2019-GRP1")
    b = names.parse("Mgla-Age_Of_Excuse-2019-GRP2")
    assert a.album_key == b.album_key


@pytest.mark.parametrize("line,expected", [
    ("  Genre.....: Atmospheric Black Metal          Year: 2023", "Atmospheric Black Metal"),
    ("║       Genre.............►     Psychedelic Rock                   ║", "Psychedelic Rock"),
    ("  GENRE : black metal   BITRATE : 320", "Black Metal"),
    ("  G e n r e : B l a c k   M e t a l", "Black Metal"),
    ("$$    genre       $$$    House                                         $$", "House"),
    ("  Style: Raw Black Metal", "Raw Black Metal"),
    ("  Genre: Blackmetal", "Black Metal"),
    ("  Genre (ID3): Metal", "Metal"),
])
def test_genre_lines(line, expected):
    hit = nfo.extract_genre(line)
    assert hit and hit.genre == expected


def test_type_needs_genre_word():
    assert nfo.extract_genre("  Type .... : EP") is None
    assert nfo.extract_genre("  Type .... : Death Metal").genre == "Death Metal"


def test_style_refines_broad_genre():
    text = "Genre : Metal\nStyle : Atmospheric Black Metal\n"
    assert nfo.extract_genre(text).genre == "Atmospheric Black Metal"


def test_nfo_decoding_keeps_spanish_letters():
    data = "Genre: Español-Pop\r\n".encode("cp1252")
    assert nfo.extract_genre_bytes(data).genre.startswith("Español")


def test_misread_utf8_letters_are_mended_and_art_is_not():
    art = " ▄▄██ ─░ ├▒ ├╢ ██▄▄ "
    text = "Genre......: Spänningsromaner\r\nTitle: Sömnlös på ön"
    for data in (art.encode("cp437") + b"\r\n" + text.encode(),  # UTF-8 text in DOS art
                 (art + "\r\n" + text.encode().decode("cp437")).encode(),  # converted twice
                 (art + "\r\n" + text.encode().decode("cp1252")).encode()):
        assert nfo.decode(data) == art + "\r\n" + text
        assert nfo.extract_genre_bytes(data).genre == "Spänningsromaner"


@pytest.mark.parametrize("genre,pattern,mode,ok", [
    ("Raw Black Metal", "Black Metal", "contains", True),
    ("Black/Death Metal", "Black Metal", "contains", True),
    ("Blackened Death Metal", "Black Metal", "contains", False),
    ("Black Metal", "black metal", "exact", True),
    ("Atmospheric Black Metal", "Black Metal", "exact", False),
    ("Depressive Black Metal", r"^(depressive|dsbm)", "regex", True),
])
def test_genre_matching(genre, pattern, mode, ok):
    assert genres.matches(genre, pattern, mode) is ok


def test_sfv_roundtrip():
    entries = {"01-a.mp3": "0A1B2C3D", "02-b.mp3": "FFFFFFFF"}
    assert sfv.parse_bytes(sfv.render(entries, "comment")) == entries


def test_srr_roundtrip():
    files = [srr.StoredFile("x.sfv", b"a 00000000\r\n"), srr.StoredFile("CD1/x.nfo", b"hello")]
    parsed = srr.read(srr.write(files, "SceneShelf test"))
    assert parsed.app_name == "SceneShelf test"
    assert [(f.name, f.data) for f in parsed.stored] == [(f.name, f.data) for f in files]
    assert parsed.get("x.nfo").data == b"hello"


def test_srr_rejects_garbage():
    with pytest.raises(srr.SrrError):
        srr.read(b"You've reached your daily download limit.")


def test_jpeg_detection():
    good = make_jpeg((300, 300))
    assert jpeg.check(good).ok
    assert jpeg.check(good[: len(good) // 2]).status in ("truncated", "corrupt")
    assert jpeg.check(good[: len(good) // 2] + b"\x00" * 4000).status == "zero_filled"
    assert jpeg.check(b"PNG...").status == "not_jpeg"


def test_jpeg_damage_that_still_loads():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.effect_noise((400, 400), 60).convert("RGB").save(buf, "JPEG", quality=90)
    good = buf.getvalue()
    half = len(good) // 2
    cut = jpeg.check(good[:half] + b"\xff\xd9")  # cut off, then given an end marker
    assert cut.status == "grey_filled" and "pixel rows are plain grey" in cut.detail
    hole = good[:half // 2] + b"\x00" * 16384 + good[half // 2 + 16384:]  # a torrent piece never arrived
    assert jpeg.check(hole).status == "zero_filled"
    flat = io.BytesIO()  # a picture that is grey on purpose is fine
    Image.new("RGB", (64, 64), (128, 128, 128)).save(flat, "JPEG")
    assert jpeg.check(flat.getvalue()).ok


class TestCompare:
    ref = NFO_TEXT.encode("cp437")

    def test_cosmetic_line_endings_are_kept(self):
        local = self.ref.replace(b"\r\n", b"\n")
        verdict = compare.compare("x.nfo", local, self.ref)
        assert verdict.kind == compare.Kind.COSMETIC and verdict.action == compare.Action.KEEP

    def test_truncated_nfo_is_replaced(self):
        verdict = compare.compare("x.nfo", self.ref[:120], self.ref)
        assert verdict.kind == compare.Kind.LOCAL_INCOMPLETE and verdict.action == compare.Action.REPLACE

    def test_longer_local_nfo_is_upload_candidate(self):
        verdict = compare.compare("x.nfo", self.ref, self.ref[:120])
        assert verdict.action == compare.Action.KEEP and verdict.upload_candidate

    def test_different_text_needs_review(self):
        other = self.ref.replace(b"Frostgrab", b"Something")
        assert compare.compare("x.nfo", other, self.ref).action == compare.Action.REVIEW

    def test_sfv_comment_only_difference(self):
        a = b"; made by tool A\r\n01-a.mp3 0a1b2c3d\r\n"
        b = b"; other comment\r\n01-A.mp3 0A1B2C3D\r\n"
        assert compare.compare("x.sfv", a, b).kind == compare.Kind.COSMETIC

    def test_sfv_missing_entry(self):
        a = b"01-a.mp3 0a1b2c3d\r\n"
        b = b"01-a.mp3 0a1b2c3d\r\n02-b.mp3 11111111\r\n"
        assert compare.compare("x.sfv", a, b).action == compare.Action.REPLACE

    def test_m3u_missing_track(self):
        assert compare.compare("x.m3u", b"01.mp3\r\n", b"#EXTM3U\r\n01.mp3\r\n02.mp3\r\n").action == compare.Action.REPLACE

    def test_truncated_jpeg_replaced_by_good_one(self):
        good = make_jpeg((300, 300))
        verdict = compare.compare("x.jpg", good[:2000], good)
        assert verdict.action == compare.Action.REPLACE

    def test_damaged_reference_jpeg_is_upload_candidate(self):
        good = make_jpeg((300, 300))
        verdict = compare.compare("x.jpg", good, good[:2000])
        assert verdict.action == compare.Action.KEEP and verdict.upload_candidate

    def test_two_valid_jpegs_prefer_larger(self):
        small, big = make_jpeg((50, 50)), make_jpeg((400, 400), (200, 10, 10))
        assert compare.compare("x.jpg", small, big, "prefer_larger").action == compare.Action.REPLACE
        assert compare.compare("x.jpg", small, big, "keep_local").action == compare.Action.KEEP


# -- release dates -------------------------------------------------------------------

from sceneshelf.scene import dates  # noqa: E402


@pytest.mark.parametrize("line, expected", [
    ("Street Date: 2019-08-19", "2019-08-19"),
    ("RELDATE... : Dec-04-2020", "2020-12-04"),
    ("Released Date........: 31-Aug-2008", "2008-08-31"),
    (":|   Street Date: 22 September 2013     |:", "2013-09-22"),
    ("Retail.Date..: 2004-00-00", "2004"),
    ("RELEASE DATE : 05/2020", "2020-05"),
    ("Streetdate  : 2021.06.11", "2021-06-11"),
    ("Rel.date..: 05.22.2020", "2020-05-22"),        # month first: 22 cannot be a month
    ("Rel.Date..: 22.05.2020", "2020-05-22"),        # day first
])
def test_release_date_formats(line, expected):
    assert str(dates.from_nfo(line)) == expected


def test_ambiguous_day_month_follows_the_pre_time():
    pre_june = 1591574400  # 2020-06-08
    pre_may = 1588896000   # 2020-05-08
    assert str(dates.from_nfo("Rel.date: 05.06.2020", pre_june)) == "2020-06-05"
    assert str(dates.from_nfo("Rel.date: 05.06.2020", pre_may)) == "2020-05-06"
    assert dates.from_nfo("Rel.date: 05.06.2020") is None  # no way to tell without a pre time


def test_scene_dates_are_not_release_dates():
    text = "Rip Date....: 2020-12-05\r\nRls.Date: 2020-12-06\r\nScene Release Date: Dec-07-2020\r\n"
    assert dates.from_nfo(text) is None
    text += "Street Date.: 2020-11-27\r\n"
    assert str(dates.from_nfo(text)) == "2020-11-27"


def test_street_date_beats_release_date():
    text = "Release Date: 2020-12-05\r\nStreet Date: 2020-11-27\r\n"
    assert str(dates.from_nfo(text)) == "2020-11-27"


def test_genre_entity_remnants_from_nfo_art():
    from sceneshelf.scene.genres import normalize
    assert normalize("9474; Hip-Hop") == "Hip-Hop"
    assert normalize("160;progressive Rock") == "Progressive Rock"
    assert normalize("9516; & #9474; Rap") == "Rap"
    assert normalize("&#9474; Soul") == "Soul"
    assert normalize("R&B") == "R&B" and normalize("Drum & Bass") == "Drum & Bass"


@pytest.mark.parametrize("stored,clean", [
    ("House\\n", "House"), ("House\\n Label", "House"), ("Alternative\\n", "Alternative"),  # "\n" kept as letters
    ("Gt; Rap", "Rap"), ("&amp;gt; Rap", "Rap"),  # entities, also escaped twice
    ("Ú House", "House"), ("Þþ Electronic", "Electronic"), ("Ÿrap", "Rap"),  # CP437 art read as Windows-1252
    ("Inglθs-Electr≤nico", "Inglés-Electrónico"), ("Électro", "Électro"),  # and the other way round
    ("Trance ]|[ Encode:........................ Team Se", "Trance"), ("Black/Death Metal", "Black/Death Metal"),
])
def test_genres_from_broken_nfo_copies_come_out_clean(stored, clean):
    assert genres.normalize(stored) == clean
    assert genres.normalize(clean) == clean  # a second cleaning changes nothing


@pytest.mark.parametrize("stored,clean", [
    ("A Capella", "A Cappella"), ("Top40", "Top 40"), ("Dancehall", "Dance Hall"), ("Newage", "New Age"),
    ("Chill Out", "Chillout"), ("Jpop", "J-Pop"), ("LO-FI", "Lo-Fi"), ("Folk Rock", "Folk-Rock"),
    ("Reggae,full Album", "Reggae, Full Album"), ("Psy-Trance", "Psy-Trance"),
])
def test_one_genre_has_one_spelling(stored, clean):
    assert genres.normalize(stored) == clean
    assert genres.normalize(clean) == clean  # a second cleaning changes nothing


def test_nfo_copies_with_escaped_line_breaks_and_entities():
    assert nfo.extract_genre(r"Artist: X\r\n  Genre......: Alternative\r\n  Label......: Foo").genre == "Alternative"
    assert nfo.extract_genre("  Genre : &amp;gt; Rap").genre == "Rap"
    assert nfo.extract_genre("  Genre: Trance ]|[ Encode:........ Team").genre == "Trance"
    assert not genres.is_plausible(genres.normalize("Amp;lt; & Gt"))  # nothing left of it


@pytest.mark.parametrize("genre,rule", [
    ("Reggae/Dancehall", "Dancehall"), ("Reggae/Dancehall", "Dance Hall"), ("Raw Dancehall", "Dance Hall"),
    ("Downtempo, Chill Out", "Chill Out"), ("Rock/Jpop", "Jpop"),
    ("Psy-Trance", "Trance"), ("Ambient/Synth-Pop", "Pop"), ("Kraut-Rock", "Rock"),
])
def test_rules_find_a_genre_in_every_spelling(genre, rule):
    assert genres.matches(genre, rule)
    assert genres.matches(genres.normalize(genre), rule)


def test_exact_rules_ignore_hyphens_and_spaces():
    assert genres.matches("Psytrance", "Psy-Trance", "exact")
    assert not genres.matches("Psy-Trance", "Trance", "exact")


def test_genre_families():
    assert genres.family("Noise") == "Noise" and genres.family("Oi") == "Punk"  # "noise" has an "oi" in it
    assert genres.family("Graphics") == "Other" and genres.family("Rap") == "Hip-Hop"
    assert genres.family("Dance Hall") == "Reggae" and genres.family("Dance") == "Electronic"


@pytest.mark.parametrize("stored,clean", [
    ("Progessive Rock", "Progressive Rock"), ("Trash Metal", "Thrash Metal"), ("Psychadelic", "Psychedelic"),
    ("Oo Drum & Bass", "Drum & Bass"), ("Oi", "Oi"),
])
def test_common_genre_typos(stored, clean):
    assert genres.normalize(stored) == clean


def test_a_rule_may_name_several_genres():
    rule = "House, Black Metal, house"
    assert genres.split(rule) == ["House", "Black Metal"]
    assert genres.matches("Raw Black Metal", rule) and genres.matches("Deep House", rule)
    assert not genres.matches("Death Metal", rule) and not genres.matches("Metal", " , ")
    assert genres.matches("Black Metal", rule, "exact") and not genres.matches("Raw Black Metal", rule, "exact")
    assert genres.matches("Trance", "^(trance|techno){1,2}$", "regex")  # a comma in a pattern stays one


def test_a_dance_rule_leaves_dance_hall_out():
    assert not genres.matches("Dance Hall", "Dance") and genres.matches("Eurodance, Dance", "Dance")
    assert genres.matches("Dance Hall", "Dancehall") and genres.matches("Raw Dance Hall", "Dance Hall")


def test_the_genre_list_leaves_out_clutter():
    counts = [("House", 900), ("Tech House", 50), ("Deep House", 40), ("Techhouse", 30), ("Acid House", 30),
              ("House, Techno", 80), ("Instrumental Houseraber", 60), ("Whom Knows", 500), ("Math Rock", 2)]
    counts += [(f"Tech {word}", 1) for word in ("One", "Two", "Three")]
    assert genres.choices(counts) == [("House", 900), ("Tech House", 80), ("Math Rock", 2)]
    assert ("Whom Knows", 500) in genres.choices(counts, tidy=False)  # the library's own genres all count
