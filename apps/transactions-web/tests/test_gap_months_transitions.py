"""Month grouping where a DST transition falls exactly on local midnight of the 1st.

Existing tests cover zones whose transitions happen at 2-3am. Some zones (Paraguay, historically
Newfoundland) switch at midnight, so the first instant of a month either does not exist on the
wall clock or happens twice.
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from transactions_web.months import month_bounds, month_label

ASUNCION = ZoneInfo("America/Asuncion")
ST_JOHNS = ZoneInfo("America/St_Johns")
SECOND = timedelta(seconds=1)


def test_month_starting_in_a_spring_forward_gap_begins_at_the_transition():
    # 2023-10-01 00:00 -04 never happened in Asuncion: clocks jumped to 01:00 -03 at 04:00 UTC.
    transition = datetime(2023, 10, 1, 4, 0, tzinfo=UTC)

    assert month_label(transition - SECOND, ASUNCION) == "September 2023"
    assert month_label(transition, ASUNCION) == "October 2023"
    assert month_bounds(transition, ASUNCION)[0] == transition
    assert month_bounds(transition - SECOND, ASUNCION)[1] == transition


@pytest.mark.parametrize("offset", [timedelta(0), timedelta(minutes=30), timedelta(days=15)])
def test_instants_after_a_spring_forward_month_start_are_inside_their_bounds(offset):
    moment = datetime(2023, 10, 1, 4, 0, tzinfo=UTC) + offset
    start, end = month_bounds(moment, ASUNCION)
    assert start <= moment < end
    assert month_label(start, ASUNCION) == month_label(moment, ASUNCION) == "October 2023"


def test_year_boundary_in_a_negative_offset_zone():
    new_year = datetime(2024, 1, 1, 3, 0, tzinfo=UTC)  # midnight -03 in Asuncion (summer time)
    assert month_label(new_year - SECOND, ASUNCION) == "December 2023"
    assert month_label(new_year, ASUNCION) == "January 2024"
    assert month_bounds(new_year - SECOND, ASUNCION) == (datetime(2023, 12, 1, 3, 0, tzinfo=UTC), new_year)


def test_st_johns_2009_fall_back_repeats_local_midnight():
    """Pins the tz data the next test relies on: 00:01 -02:30 became 23:01 -03:30 at 02:31 UTC on 2009-11-01."""
    assert datetime(2009, 11, 1, 2, 30, 30, tzinfo=UTC).astimezone(ST_JOHNS).date().isoformat() == "2009-11-01"
    assert datetime(2009, 11, 1, 3, 10, tzinfo=UTC).astimezone(ST_JOHNS).date().isoformat() == "2009-10-31"


@pytest.mark.xfail(
    strict=True,
    reason="Bug (historical zones only): when clocks fall back across local midnight on the 1st (St John's, "
    "2009-11-01 00:01 -02:30 -> 23:01 -03:30), month_bounds puts November's start at the first midnight (02:30 UTC), "
    "but month_label calls the repeated hour (02:31-03:30 UTC) October. spent_by_month queries by bounds and keys by "
    "label, and group_by_month emits November, October, November headers for consecutive rows.",
)
def test_every_instant_inside_a_months_bounds_carries_that_months_label():
    start, end = month_bounds(datetime(2009, 11, 15, tzinfo=UTC), ST_JOHNS)
    assert start == datetime(2009, 11, 1, 2, 30, tzinfo=UTC)

    moment = start
    while moment < start + timedelta(hours=2):
        assert month_label(moment, ST_JOHNS) == "November 2009", moment
        moment += timedelta(minutes=10)
