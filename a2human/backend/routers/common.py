"""Request parsing, JSON responses, and rate limiting for the HTTP API."""

from __future__ import annotations

import json

from fastapi import Request
from fastapi.responses import Response

from a2human.backend.domain.rules import DomainError
from a2human.backend.persistence.bus import allow
from a2human.i18n.copy import wire
from a2human.utils.jsonutil import dumps, loads

PARSE_ERROR = object()


def json_response(data: object, status: int = 200) -> Response:
    body = data if isinstance(data, str) else dumps(data)
    return Response(
        content=body.encode(),
        status_code=status,
        media_type="application/json",
        headers={"cache-control": "no-store"},
    )


def domain_response(error: Exception) -> Response:
    if isinstance(error, DomainError):
        return json_response({"error": str(error)}, 400)
    if isinstance(error, json.JSONDecodeError):
        return json_response({"error": wire("request.body")}, 400)
    raise error


async def read_body(request: Request) -> dict:
    try:
        body = loads((await request.body()).decode() or "")
    except json.JSONDecodeError as error:
        raise error
    if not isinstance(body, dict):
        raise DomainError(wire("request.body"))
    return body


async def read_rpc(request: Request) -> object:
    raw = await request.body()
    try:
        return loads(raw.decode() or "")
    except json.JSONDecodeError:
        return PARSE_ERROR


def _client_address(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "local"


async def limit_clients(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path in {"/api/health", "/api/ready"} or not path.startswith("/api"):
        return await call_next(request)
    if not await allow(_client_address(request)):
        return json_response({"error": wire("rate.limited")}, 429)
    return await call_next(request)
