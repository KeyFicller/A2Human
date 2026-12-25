"""The catalog of built-in skills."""

from fastapi import APIRouter
from fastapi.responses import Response

from a2human.backend.domain.skill_catalog import skill_catalog
from a2human.backend.routers.common import json_response

router = APIRouter()


@router.get("/api/skill-catalog")
async def get_skill_catalog() -> Response:
    return json_response({"skills": skill_catalog()})
