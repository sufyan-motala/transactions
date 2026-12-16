"""Calendar months in the user's time zone, which decide where month boundaries fall.

A month runs from the first local midnight of its 1st to the next month's. When clocks fall
back across that midnight, the repeated wall-clock hour still reads as the last day of the
previous month but comes after the month's start, so it belongs to the new month. Both
functions follow that ``[start, next start)`` definition.
"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def month_label(moment: datetime, timezone: ZoneInfo) -> str:
    local = moment.astimezone(timezone)
    if local.fold:  # A repeated wall-clock time, which may come after the next month's start.
        local = month_bounds(moment, timezone)[0].astimezone(timezone)
    return local.strftime("%B %Y")


def month_bounds(moment: datetime, timezone: ZoneInfo) -> tuple[datetime, datetime]:
    """The ``[start, end)`` of the local month containing ``moment``, in UTC."""
    local = moment.astimezone(timezone)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0, fold=0)
    end = _next_month(start)
    if moment >= end.astimezone(UTC):  # The repeated hour after clocks fall back across midnight on the 1st.
        start, end = end, _next_month(end)
    return start.astimezone(UTC), end.astimezone(UTC)


def _next_month(start: datetime) -> datetime:
    return start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
