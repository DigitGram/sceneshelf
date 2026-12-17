"""predataba.se's pre times for mid-2014 to 2023 are local wall-clock times stored as UTC.

Found by comparing its dump with nZEDb's daily dumps (2014-06-30 to 2024-05-02), which its
data for these years comes from: nZEDb's IRC bot wrote the time it saw each pre in its own
local time, US East Coast until 28 April 2016 and German time after that, and the dump took
those times over unchanged in the periods below. NGP.re and predb.net confirm the corrected
times.

The dump holds no pres from 11 January to 28 June 2014. Its times before that gap are real
UTC: predb.net differs from them by exactly the German offset from mid-2013 on, the same
error it shows against nZEDb after the gap, and matches them in 2012.

The pres filed under "MP3/FLAC" (August 2015 to April 2021) are another 8 hours early. Of 290,000
of them that nZEDb also saw, 95% come out within 45 minutes once these are added; NGP.re gave
nZEDb's time to the second wherever it was asked about 2017 and later.

Such a time under "MP3/FLAC" is stored as an estimate (``ESTIMATE`` in ``pre.time_fixed``):
nZEDb's daily lists, if imported, replace it with the time nZEDb saw (``nzedb_utc``).

``fix`` turns a time of the dump into real UTC. Near a change of period and in the few days the
comparison could not settle, a time stays uncertain by a few hours.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def _ts(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())


# (from, to) as stored in the dump, and the wall clock it holds there; None: real UTC.
PERIODS: list[tuple[int, int, str | None]] = [
    (_ts("2014-06-01"), _ts("2016-04-29"), "America/New_York"),  # the dump starts again on 28 June
    (_ts("2016-04-29"), _ts("2021-04-07"), "Europe/Berlin"),
    (_ts("2021-04-07"), _ts("2022-03-09"), None),
    (_ts("2022-03-12"), _ts("2022-11-27"), "Europe/Berlin"),
    (_ts("2022-11-28"), _ts("2022-12-16"), None),
    (_ts("2022-12-17"), _ts("2023-12-12"), "Europe/Berlin"),
    (_ts("2023-12-13"), _ts("2100-01-01"), None),
]
FIRST, LAST = PERIODS[0][0], _ts("2023-12-14")  # the stretch a correction can touch
EDGE = 36 * 3600  # a period's limits are known to the day only (the first one lies in the gap)
COMBINED_LAG = 8 * 3600  # how early the times of the section "MP3/FLAC" are
ESTIMATE = 2  # pre.time_fixed of such a time: the eight hours are right only to some minutes
NZEDB_BERLIN = "2016-04-29"  # nZEDb's bot ran on US East Coast time before this day
_ZONES = {name: ZoneInfo(name) for _, _, name in PERIODS if name}


def _period(pretime: int) -> tuple[int, int, str | None] | None:
    return next((p for p in PERIODS if p[0] <= pretime < p[1]), None)


def _wall(pretime: int) -> datetime | None:
    """The stored time as the local wall-clock time it is, or None where it is real UTC."""
    if not pretime or not FIRST <= pretime < LAST:
        return None
    period = _period(pretime)
    if not period or not period[2]:
        return None
    return datetime.fromtimestamp(pretime, timezone.utc).replace(tzinfo=_ZONES[period[2]])


def fix(pretime: int | None, section: str = "") -> int | None:
    """The real UTC time of a pre time as predataba.se stores it, for a pre it files under ``section``."""
    if pretime and section.upper() == "MP3/FLAC":
        pretime += COMBINED_LAG
    wall = _wall(pretime) if pretime else None
    return int(wall.timestamp()) if wall else pretime


def nzedb_utc(local: str) -> int | None:
    """The real UTC time of a time as nZEDb's daily lists hold it ("2015-06-28 23:55:49")."""
    try:
        wall = datetime.fromisoformat(local)
    except ValueError:
        return None
    zone = ZoneInfo("America/New_York" if local < NZEDB_BERLIN else "Europe/Berlin")
    return int(wall.replace(tzinfo=zone).timestamp())


def unsure(pretime: int | None) -> bool:
    """No source can be trusted to the hour here: a period change or an unsettled day."""
    if not pretime or not FIRST <= pretime < LAST:
        return False
    if _period(pretime) is None:
        return True
    wall = _wall(pretime)
    if wall and wall.utcoffset() != wall.replace(fold=1).utcoffset():
        return True  # the hour the clocks go back happens twice: which one is not stored
    return any(abs(pretime - limit) < EDGE for start, end, _ in PERIODS for limit in (start, end)
               if FIRST < limit < LAST)
