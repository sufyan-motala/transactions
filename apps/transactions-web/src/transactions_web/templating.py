from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from functools import partial
from itertools import groupby
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.responses import Response

from .auth import csrf_token
from .queries import TransactionRow

TEMPLATES_DIR = Path(__file__).parent / "templates"

CURRENCY_SYMBOLS = {"CAD": "$", "USD": "$", "AUD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "INR": "₹"}
"""Currencies shown with a symbol; others are shown with their code."""


def create_templates(timezone: ZoneInfo) -> Jinja2Templates:
    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    templates.env.filters.update(
        money=format_money,
        day=partial(_format_local, timezone=timezone, pattern="%a, %b %d"),
        timestamp=partial(_format_local, timezone=timezone, pattern="%b %d, %I:%M %p"),
    )
    return templates


def render(request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200) -> Response:
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        name,
        {
            "csrf_token": csrf_token(request),
            "flash_error": request.session.pop("flash_error", None),
            **(context or {}),
        },
        status_code=status_code,
    )


def is_htmx(request: Request) -> bool:
    """Whether the request came from HTMX, which expects a fragment rather than a full page."""
    return request.headers.get("HX-Request") == "true"


def flash_error(request: Request, message: str) -> None:
    """Show ``message`` on the next rendered page."""
    request.session["flash_error"] = message


def format_money(amount: Decimal, currency: str) -> str:
    sign = "-" if amount < 0 else ""
    if symbol := CURRENCY_SYMBOLS.get(currency):
        return f"{sign}{symbol}{abs(amount):,.2f}"
    return f"{sign}{abs(amount):,.2f} {currency}"


def month_label(moment: datetime, timezone: ZoneInfo) -> str:
    return moment.astimezone(timezone).strftime("%B %Y")


def group_by_month(rows: Iterable[TransactionRow], timezone: ZoneInfo) -> list[tuple[str, list[TransactionRow]]]:
    """Group rows already sorted by date, preserving order."""
    return [
        (month, list(group))
        for month, group in groupby(rows, key=lambda row: month_label(row.transaction.occurred_at, timezone))
    ]


def _format_local(moment: datetime, timezone: ZoneInfo, pattern: str) -> str:
    return moment.astimezone(timezone).strftime(pattern)
