"""MCP HTTP transport."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from a2human.backend.domain.rules import expire_scores
from a2human.backend.persistence.store import commit_store, update_store
from a2human.backend.protocols.mcp import McpIo, handle_mcp
from a2human.backend.routers.common import PARSE_ERROR, json_response, read_rpc
from a2human.i18n.copy import wire

router = APIRouter()


def _mcp_io() -> McpIo:
    return McpIo(
        read=lambda: commit_store(expire_scores),
        update=lambda fn: update_store(fn),
    )


@router.get("/api/mcp")
async def mcp_get() -> Response:
    return json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": wire("mcp.getOnly")}}, 405)


@router.post("/api/mcp")
async def mcp_post(request: Request) -> Response:
    body = await read_rpc(request)
    if body is PARSE_ERROR:
        return json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": wire("request.body")}}, 400)
    response = await handle_mcp(
        body,
        _mcp_io(),
        {
            "protocolVersion": request.headers.get("mcp-protocol-version"),
            "method": request.headers.get("mcp-method"),
            "name": request.headers.get("mcp-name"),
        },
    )
    if response.get("body") is None:
        return Response(status_code=response["status"])
    return json_response(response["body"], response["status"])
