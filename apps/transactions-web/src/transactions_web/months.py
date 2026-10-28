"""Calendar months in the user's time zone, which decide where month boundaries fall."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def month_label(moment: datetime, timezone: ZoneInfo) -> str:
    return moment.astimezone(timezone).strftime("%B %Y")


def month_bounds(moment: datetime, timezone: ZoneInfo) -> tuple[datetime, datetime]:
    """The ``[start, end)`` of the local month containing ``moment``, in UTC."""
    local = moment.astimezone(timezone)
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start.astimezone(UTC), end.astimezone(UTC)
