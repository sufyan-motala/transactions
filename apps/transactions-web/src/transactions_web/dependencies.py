"""FastAPI dependencies for the per-app objects created in ``create_app``."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Request
from pydantic import AfterValidator, AwareDatetime, Field
from sqlalchemy.orm import Session

from .config import Settings
from .sync import SyncService


def get_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as session:
        yield session


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_sync_service(request: Request) -> SyncService:
    return request.app.state.sync


DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]
Sync = Annotated[SyncService, Depends(get_sync_service)]

RowId = Annotated[int, Field(ge=1, le=2**63 - 1)]
"""A database id from a URL. SQLite's integers are 64-bit, and a larger one makes the query raise."""


def _utc_with_margin(value: datetime) -> datetime:
    """``value`` in UTC, if a day's margin keeps it inside ``datetime``'s range in every time zone."""
    if not datetime.min.year < value.year < datetime.max.year:  # Before converting, which may overflow.
        raise ValueError("datetime is out of range")
    value = value.astimezone(UTC)
    if not datetime.min.year < value.year < datetime.max.year:
        raise ValueError("datetime is out of range")
    return value


UrlDatetime = Annotated[AwareDatetime, AfterValidator(_utc_with_margin)]
"""A timezone-aware datetime from a URL, in UTC. Years 1 and 9999 are refused: shifting them into the
user's time zone, as month labels do, would overflow ``datetime`` and fail the request."""
