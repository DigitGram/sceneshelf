"""The language of the pages and messages.

English is the source: ``_("Scan folders")`` looks the text up in ``locales/<language>.json`` and
falls back to the English. A value is the translation, or ``[one, many]`` for a text with a number.
Placeholders are written ``%(name)s``. The whole instance has one language (Settings → General), so
messages of background jobs use it too. A stored message (the log, a job, a finding) keeps the
language it was written in.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from functools import lru_cache
from importlib import resources

LANGUAGES = {"en": "English", "de": "Deutsch"}

_current = "en"


@lru_cache
def catalog(language: str) -> dict[str, str | list[str]]:
    if language == "en" or language not in LANGUAGES:
        return {}
    return json.loads(resources.files("sceneshelf").joinpath("locales", f"{language}.json").read_text("utf-8"))


def set_language(language: str) -> None:
    global _current
    _current = language if language in LANGUAGES else "en"


def language() -> str:
    return _current


def from_browser(accept: str) -> str:
    """The first language of an Accept-Language header that SceneShelf speaks, else English."""
    wanted = []
    for part in accept.split(","):
        code, _, quality = part.strip().partition(";q=")
        try:
            wanted.append((-float(quality or 1), code[:2].lower()))
        except ValueError:
            continue
    return next((code for _, code in sorted(wanted, key=lambda item: item[0]) if code in LANGUAGES), "en")


def translate(text: str) -> str:
    """The text in the current language, placeholders untouched."""
    found = catalog(_current).get(text)
    return found if isinstance(found, str) and found else text


def translate_n(one: str, many: str, count: int) -> str:
    found = catalog(_current).get(one)
    if isinstance(found, list):
        one, many = found
    return one if count == 1 else many


def _(text: str, **values) -> str:
    """Translate, then fill in the values. Without values a % stays as it is."""
    text = translate(text)
    return text % _numbers(values) if values else text


def _n(one: str, many: str, count: int, **values) -> str:
    """Like ``_`` for a text with a number: ``_n("%(n)s file", "%(n)s files", 3)``."""
    return translate_n(one, many, count) % _numbers({"n": count, **values})


def N_(text: str) -> str:
    """Marks a constant for the catalog; ``_`` translates it where it is shown."""
    return text


def number(value: int | float | None) -> str:
    """1234567 as 1,234,567 or 1.234.567."""
    text = f"{value or 0:,}"
    return text.translate(str.maketrans(",.", ".,")) if _current == "de" else text


def _numbers(values: dict) -> dict:
    """Whole numbers get their thousands separators."""
    return {key: number(value) if type(value) is int else value for key, value in values.items()}


def decimal(value: float, digits: int = 1) -> str:
    """12345.67 as 12,345.7 or 12.345,7."""
    text = f"{value:,.{digits}f}"
    return text.translate(str.maketrans(",.", ".,")) if _current == "de" else text


MONTHS = (N_("January"), N_("February"), N_("March"), N_("April"), N_("May"), N_("June"), N_("July"), N_("August"),
          N_("September"), N_("October"), N_("November"), N_("December"))
WEEKDAYS = (N_("Monday"), N_("Tuesday"), N_("Wednesday"), N_("Thursday"), N_("Friday"), N_("Saturday"), N_("Sunday"))


def months() -> list[str]:
    """Jan to Dec, or Jan, Feb, Mär ..."""
    return [translate(month)[:3] for month in MONTHS]


def day_month(month: int, day: int) -> str:
    """Jan 23, or 23. Jan."""
    name = months()[month - 1]
    return f"{day}. {name}" if _current == "de" else f"{name} {day}"


def short_day(day: date) -> str:
    """Jan 23, 2026, or 23. Jan 2026."""
    return f"{day_month(day.month, day.day)}{'' if _current == 'de' else ','} {day.year}"


def month_year(day: date) -> str:
    """January 2026, or Januar 2026."""
    return f"{translate(MONTHS[day.month - 1])} {day.year}"


def long_date(moment: datetime) -> str:
    """Friday, 23 January 2026, or Freitag, 23. Januar 2026."""
    dot = "." if _current == "de" else ""
    return (f"{translate(WEEKDAYS[moment.weekday()])}, {moment.day:02d}{dot} {translate(MONTHS[moment.month - 1])} "
            f"{moment.year}")
