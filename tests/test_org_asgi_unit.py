"""ASGI integration tests for FastAPI /api/org/* auth, DLQ, and Prometheus metrics."""

from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any

import httpx

import a2human.backend.routers.org as org_router
from a2human.main import app


def test_org_api_enforces_bearer_auth_and_exposes_prometheus_metrics(monkeypatch: Any) -> None:
    prev = os.environ.get("A2HUMAN_ORG_API_KEYS")
    os.environ["A2HUMAN_ORG_API_KEYS"] = "acme:secret-acme"

    @contextlib.asynccontextmanager
    async def _fake_session():
        yield object()

    async def _fake_stats(_session: Any, org_id: str | None = None) -> dict[str, Any]:
        return {
            "runsByStatus": {"completed": 4, "dispatching": 1, "dead_letter": 1},
            "activeMemories": 3,
            "memoryContainedTotal": 2,
            "reroutesTotal": 1,
            "injectionsBlockedTotal": 1,
            "piiRedactedTotal": 5,
            "activeNodes": {"human_bs": 2, "agent_cs": 3},
        }

    # Bypass Redis rate limiter in unit ASGI test
    import a2human.backend.routers.common as common_router

    async def _allow_all(_client: str) -> bool:
        return True

    monkeypatch.setattr(common_router, "allow", _allow_all)
    monkeypatch.setattr(org_router, "session_maker", lambda: _fake_session)
    monkeypatch.setattr(org_router, "collect_org_db_stats", _fake_stats)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Missing token -> 401
            unauth = await client.get("/api/org/metrics")
            assert unauth.status_code == 401

            # 2. Cross-tenant header mismatch -> 401
            wrong_tenant = await client.get(
                "/api/org/metrics",
                headers={"Authorization": "Bearer secret-acme", "X-Org-Id": "beta"},
            )
            assert wrong_tenant.status_code == 401

            # 3. Valid token -> Prometheus 0.0.4 exposition text
            ok_prom = await client.get(
                "/api/org/metrics",
                headers={"Authorization": "Bearer secret-acme"},
            )
            assert ok_prom.status_code == 200
            assert 'a2human_org_runs_total{status="completed"} 4' in ok_prom.text
            assert 'a2human_org_runs_total{status="dead_letter"} 1' in ok_prom.text
            assert "a2human_org_injection_blocked_total 1" in ok_prom.text
            assert 'a2human_org_active_nodes{node_type="agent_cs"} 3' in ok_prom.text

            # 4. JSON format support
            ok_json = await client.get(
                "/api/org/metrics?format=json",
                headers={"Authorization": "Bearer secret-acme"},
            )
            assert ok_json.status_code == 200
            assert ok_json.json()["memoryContainedTotal"] == 2

            # 5. DLQ replay requires auth
            dlq_unauth = await client.post("/api/org/dlq/run-x/replay")
            assert dlq_unauth.status_code == 401

    try:
        asyncio.run(_run())
    finally:
        if prev is None:
            os.environ.pop("A2HUMAN_ORG_API_KEYS", None)
        else:
            os.environ["A2HUMAN_ORG_API_KEYS"] = prev
