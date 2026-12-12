"""Liveness check for container health checks and uptime monitors."""

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse
from sqlalchemy import text

from ..dependencies import DbSession

router = APIRouter()


@router.get("/healthz", response_class=PlainTextResponse, include_in_schema=False)
def healthz(session: DbSession) -> PlainTextResponse:
    """Needs no login and reveals nothing; fails if the database can't be queried."""
    session.execute(text("SELECT 1"))
    return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})
