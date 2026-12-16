"""Every text of the pages, messages and app.js has a German translation that fits."""

import ast
import json
import re
from functools import cache
from html.parser import HTMLParser
from pathlib import Path

import jinja2
import pytest

from sceneshelf import i18n

SRC = Path(i18n.__file__).parent
TEMPLATES = SRC / "web" / "templates"
PLACEHOLDER = re.compile(r"%\((\w+)\)s")
GERMAN = json.loads((SRC / "locales" / "de.json").read_text("utf-8"))


@cache
def texts() -> dict[str, tuple[str, str | None]]:
    """Text -> (where it is used, its plural)."""
    found: dict[str, tuple[str, str | None]] = {}
    env = jinja2.Environment(extensions=["jinja2.ext.i18n"])
    env.policies["ext.i18n.trimmed"] = True
    for path in sorted(TEMPLATES.glob("*.html")):
        for line, function, message in env.extract_translations(path.read_text("utf-8")):
            parts = (message,) if isinstance(message, str) else message  # the arguments, None for a value
            one, many = parts[0], parts[1] if function == "ngettext" else None
            if one:
                found[one] = (f"{path.name}:{line}", many)
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id in ("_", "N_") and isinstance(node.args[0], ast.Constant):
                found[node.args[0].value] = (f"{path.name}:{node.lineno}", None)
            elif node.func.id == "_n":
                found[node.args[0].value] = (f"{path.name}:{node.lineno}", node.args[1].value)
    for text in re.findall(r'\btr\("([^"]+)"', (SRC / "web" / "static" / "app.js").read_text("utf-8")):
        found[text] = ("app.js", None)
    return found


def test_every_text_is_translated():
    missing = [f"{where}: {text}" for text, (where, _) in texts().items() if text not in GERMAN]
    assert not missing, "\n".join(missing)


def test_no_translation_is_left_over():
    assert not [text for text in GERMAN if text not in texts()]


def test_plurals_are_plurals():
    wrong = [text for text, (_, many) in texts().items()
             if text in GERMAN and isinstance(GERMAN[text], list) != (many is not None)]
    assert not wrong


def test_placeholders_match():
    wrong = []
    for text, (_, many) in texts().items():
        german = GERMAN.get(text, text)
        pairs = zip((text, many), german) if isinstance(german, list) else [(text, german)]
        for english, translated in pairs:
            same = set(PLACEHOLDER.findall(english)) == set(PLACEHOLDER.findall(translated))
            # A lone % would break the formatting; a text without values is not formatted in Python.
            lone = [("%(" in t and "%" in PLACEHOLDER.sub("", t).replace("%%", "")) for t in (english, translated)]
            if not same or lone[0] != lone[1]:
                wrong.append(f"{english} -> {translated}")
    assert not wrong, "\n".join(wrong)


class Tags(HTMLParser):
    def __init__(self, text: str):
        super().__init__()
        self.found: list = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, sorted(attrs)))

    def handle_endtag(self, tag):
        self.found.append(("/" + tag,))


def test_markup_matches():
    """The same tags with the same attributes; a quote outside a tag would end an attribute early."""
    wrong = []
    for text, german in GERMAN.items():
        for translated in german if isinstance(german, list) else [german]:
            if sorted(map(str, Tags(text).found)) != sorted(map(str, Tags(translated).found)):
                wrong.append(f"tags: {text} -> {translated}")
            if '"' in re.sub(r"<[^>]*>", "", translated):
                wrong.append(f"quote: {translated}")
    assert not wrong, "\n".join(wrong)


def test_the_underscore_is_only_the_translation():
    """``for _ in ...`` would hide the function in the whole function around it."""
    wrong = []
    for path in SRC.rglob("*.py"):
        source = path.read_text("utf-8")
        if not re.search(r"^from \.+i18n import .*\b_\b", source, re.M):
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.Assign, ast.For)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(n, ast.Name) and n.id == "_" for t in targets for n in ast.walk(t)):
                    wrong.append(f"{path.name}:{node.lineno}")
    assert not wrong


@pytest.fixture
def german():
    i18n.set_language("de")
    yield
    i18n.set_language("en")


def test_numbers_dates_and_plurals(german):
    from datetime import datetime
    assert i18n.number(1234567) == "1.234.567"
    assert i18n.decimal(1234.56) == "1.234,6"
    assert i18n.day_month(3, 23) == "23. Mär"
    assert i18n.long_date(datetime(2026, 1, 23)) == "Freitag, 23. Januar 2026"
    assert i18n._n("%(n)s issue", "%(n)s issues", 1) == "1 Problem"
    assert i18n._n("%(n)s issue", "%(n)s issues", 1200) == "1.200 Probleme"


def test_the_browser_decides_the_first_language():
    assert i18n.from_browser("de-DE,de;q=0.9,en;q=0.8") == "de"
    assert i18n.from_browser("fr;q=0.9, en;q=0.5, de;q=0.7") == "de"
    assert i18n.from_browser("") == i18n.from_browser("fr") == i18n.from_browser("x;q=abc") == "en"
