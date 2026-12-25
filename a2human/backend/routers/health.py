"""Liveness and readiness checks."""

from fastapi import APIRouter
from fastapi.responses import Response
from sqlmodel import text

from a2human.backend.persistence.bus import ping
from a2human.backend.persistence.db import session_maker
from a2human.backend.routers.common import json_response

router = APIRouter()


@router.get("/api/health")
async def health() -> Response:
    return json_response({"status": "ok"})


@router.get("/api/ready")
async def ready() -> Response:
    postgres = False
    try:
        maker = session_maker()
        async with maker() as session:
            await session.exec(text("SELECT 1"))
        postgres = True
    except Exception:
        postgres = False
    redis_ok = await ping()
    body = {"status": "ready" if postgres and redis_ok else "not-ready", "postgres": postgres, "redis": redis_ok}
    return json_response(body, 200 if postgres and redis_ok else 503)
