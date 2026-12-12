"""predataba.se's pre times for mid-2014 to 2023 are local wall-clock times stored as UTC.

Found by comparing its dump with nZEDb's daily dumps (2014-06-30 to 2024-05-02), which its
data for these years comes from: nZEDb's IRC bot wrote the time it saw each pre in its own
local time, US East Coast until 28 April 2016 and German time after that, and the dump took
those times over unchanged in the periods below. NGP.re and predb.net confirm the corrected
times. Before June 2014 nothing confirms or refutes them.

``fix`` turns such a time into real UTC. Near a change of period and in the few days the
comparison could not settle, a time stays uncertain by a few hours.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def _ts(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())


# (from, to) as stored in the dump, and the wall clock it holds there; None: real UTC.
PERIODS: list[tuple[int, int, str | None]] = [
    (_ts("2014-06-30"), _ts("2016-04-29"), "America/New_York"),
    (_ts("2016-04-29"), _ts("2021-04-07"), "Europe/Berlin"),
    (_ts("2021-04-07"), _ts("2022-03-09"), None),
    (_ts("2022-03-12"), _ts("2022-11-27"), "Europe/Berlin"),
    (_ts("2022-11-28"), _ts("2022-12-16"), None),
    (_ts("2022-12-17"), _ts("2023-12-12"), "Europe/Berlin"),
    (_ts("2023-12-13"), _ts("2100-01-01"), None),
]
FIRST, LAST = PERIODS[0][0], _ts("2023-12-14")  # the stretch a correction can touch
NO_ANCHOR = (_ts("2012-01-01"), PERIODS[0][0])  # nothing to compare with, and the sources disagree
EDGE = 36 * 3600  # a period's limits are known to the day only
_ZONES = {name: ZoneInfo(name) for _, _, name in PERIODS if name}


def _period(pretime: int) -> tuple[int, int, str | None] | None:
    return next((p for p in PERIODS if p[0] <= pretime < p[1]), None)


def fix(pretime: int | None) -> int | None:
    """The real UTC time of a pre time as predataba.se stores it."""
    if not pretime or not FIRST <= pretime < LAST:
        return pretime
    period = _period(pretime)
    if not period or not period[2]:
        return pretime
    wall = datetime.fromtimestamp(pretime, timezone.utc).replace(tzinfo=_ZONES[period[2]])
    return int(wall.timestamp())


def unsure(pretime: int | None) -> bool:
    """No source can be trusted to the hour here: no anchor, a period change or an unsettled day."""
    if not pretime:
        return False
    if NO_ANCHOR[0] <= pretime < NO_ANCHOR[1]:
        return True
    if not FIRST - EDGE <= pretime < LAST:
        return False
    if _period(pretime) is None:
        return True
    return any(abs(pretime - limit) < EDGE for start, end, _ in PERIODS for limit in (start, end) if limit < LAST)
