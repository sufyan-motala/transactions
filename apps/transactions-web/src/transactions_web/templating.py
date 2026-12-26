import re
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
from markupsafe import Markup
from starlette.responses import Response

from transactions_core import format_amount

from .auth import csrf_token
from .months import month_label
from .queries import Totals, TransactionRow

TEMPLATES_DIR = Path(__file__).parent / "templates"

CURRENCY_SYMBOLS = {"CAD": "$", "USD": "$", "AUD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "INR": "₹"}
"""Currencies shown with a symbol; others are shown with their code."""

_LONG_CODE = re.compile(r"(?<!\S)((?=\S*[^\W\d_])\S{4,})")
"""A word with a letter in it (so not an amount) that is longer than an ISO currency code."""


def create_templates(timezone: ZoneInfo) -> Jinja2Templates:
    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    templates.env.filters.update(
        money=format_money,
        money_totals=format_totals,
        breakable_codes=breakable_codes,
        day=partial(_format_local, timezone=timezone, pattern="%a, %b %d"),
        iso_day=partial(_format_local, timezone=timezone, pattern="%Y-%m-%d"),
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
    digits = format_amount(amount.copy_abs(), currency)
    if symbol := CURRENCY_SYMBOLS.get(currency):
        return f"{sign}{symbol}{digits}"
    return f"{sign}{digits} {currency}"


def format_totals(totals: Totals) -> str:
    """Totals in one currency as plain money; several are each labelled, since symbols like $ are shared."""
    if not totals:
        return "0.00"
    if len(totals) == 1:
        [(currency, amount)] = totals.items()
        return format_money(amount, currency)
    return " · ".join(_labelled_money(amount, currency) for currency, amount in sorted(totals.items()))


def _labelled_money(amount: Decimal, currency: str) -> str:
    """Money that names its currency even when shown with a shared symbol like $."""
    money = format_money(amount, currency)
    return f"{money} {currency}" if currency in CURRENCY_SYMBOLS else money


def breakable_codes(money: str) -> Markup:
    """Formatted money whose long currency codes (SimpleFIN allows URLs) may wrap anywhere, but never its amounts."""
    code = Markup('<span class="[overflow-wrap:anywhere]">{}</span>')
    # Splitting on a pattern with one group puts the codes at the odd positions.
    parts = _LONG_CODE.split(money)
    return Markup("").join(code.format(part) if i % 2 else part for i, part in enumerate(parts))


def group_by_month(rows: Iterable[TransactionRow], timezone: ZoneInfo) -> list[tuple[str, list[TransactionRow]]]:
    """Group rows already sorted by date, preserving order."""
    return [
        (month, list(group))
        for month, group in groupby(rows, key=lambda row: month_label(row.transaction.occurred_at, timezone))
    ]


def _format_local(moment: datetime, timezone: ZoneInfo, pattern: str) -> str:
    return moment.astimezone(timezone).strftime(pattern)
