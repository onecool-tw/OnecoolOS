"""TWSE session calendar used by Taiwan producers and readiness gates.

The calendar is intentionally local and deterministic: scheduled workflows must
not depend on the holiday web page being reachable at run time.  Dates come
from the official TWSE annual market holiday schedule and verified exceptional
closure notices. Missing provider data alone never establishes a closure.
"""

from __future__ import annotations

from datetime import date, timedelta


TWSE_HOLIDAY_SOURCE = "https://www.twse.com.tw/holidaySchedule/holidaySchedule?response=html"

# Official ROC year 115 / calendar year 2026 non-trading weekdays.  Weekend
# entries from the source schedule are omitted because they are already closed.
_TWSE_HOLIDAYS = {
    date(2026, 1, 1),
    date(2026, 2, 12),
    date(2026, 2, 13),
    date(2026, 2, 16),
    date(2026, 2, 17),
    date(2026, 2, 18),
    date(2026, 2, 19),
    date(2026, 2, 20),
    date(2026, 2, 27),
    date(2026, 4, 3),
    date(2026, 4, 6),
    date(2026, 5, 1),
    date(2026, 6, 19),
    date(2026, 9, 25),
    date(2026, 9, 28),
    date(2026, 10, 9),
    date(2026, 10, 26),
    date(2026, 12, 25),
    # Official ROC year 116, including settlement-only days.
    date(2027, 1, 1),
    date(2027, 2, 2),
    date(2027, 2, 3),
    date(2027, 2, 4),
    date(2027, 2, 5),
    date(2027, 2, 8),
    date(2027, 2, 9),
    date(2027, 2, 10),
    date(2027, 3, 1),
    date(2027, 4, 5),
    date(2027, 4, 6),
    date(2027, 4, 30),
    date(2027, 6, 9),
    date(2027, 9, 15),
    date(2027, 9, 28),
    date(2027, 10, 11),
    date(2027, 10, 25),
    date(2027, 12, 24),
    date(2027, 12, 31),
}

# Reviewed exceptional closures, kept in the same calendar used by producers,
# CTA session cutoffs, readiness and health. Never infer these from an empty API.
TWSE_UNSCHEDULED_CLOSURES = {
    date(2026, 10, 23): {
        "reason": "TYPHOON_CHAMPI",
        "source": "https://eshop.twse.com.tw/zh/",
        "notice_title": "115.10.23颱風假休市公告",
        "corroboration": "https://www.taifex.com.tw/cht/11/announcement",
        "announced_on": "2026-10-22",
    },
}


def is_twse_session(day: date) -> bool:
    """Return whether *day* is a scheduled TWSE trading session."""

    return (day.weekday() < 5 and day not in _TWSE_HOLIDAYS
            and day not in TWSE_UNSCHEDULED_CLOSURES)


def latest_twse_session(day: date) -> date:
    """Return *day* when open, otherwise the preceding TWSE session."""

    while not is_twse_session(day):
        day -= timedelta(days=1)
    return day


def twse_session_lag(observed: date, expected: date) -> int:
    """Count scheduled TWSE sessions after *observed* through *expected*."""

    if observed >= expected:
        return 0
    cursor = observed + timedelta(days=1)
    lag = 0
    while cursor <= expected:
        if is_twse_session(cursor):
            lag += 1
        cursor += timedelta(days=1)
    return lag
