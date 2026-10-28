"""FastAPI dependencies for the per-app objects created in ``create_app``."""

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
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
