"""Server-resident autonomous reconciler loop for A2Human Org.

Listens on Redis Pub/Sub (``task:*``) for immediate artifact wakeups AND ticks on a
short interval to handle SLA timeout rerouting, downstream DAG stage unlocking,
Fan-In synthesis, and stale CS Personal Agent heartbeat reaping without manual triggers.
"""

from __future__ import annotations

import asyncio
import contextlib
import os

from a2human.backend.org.manager import reconcile_active_runs
from a2human.backend.persistence.db import redis_client

_reconciler_task: asyncio.Task[None] | None = None


def _enabled() -> bool:
    if os.environ.get("A2HUMAN_ORG_RECONCILER", "1").strip().lower() in {"0", "false", "no"}:
        return False
    return bool(os.environ.get("DATABASE_URL", "").strip() and os.environ.get("REDIS_URL", "").strip())


def _interval_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("A2HUMAN_RECONCILER_INTERVAL_SEC", "3.0")))
    except ValueError:
        return 3.0


async def _loop() -> None:
    interval = _interval_seconds()
    pubsub = None
    try:
        pubsub = redis_client().pubsub()
        await pubsub.psubscribe("task:*", "org:wakeup")
        while True:
            try:
                # Wake up immediately on any task delivery or CS disconnect event, or tick after interval
                await pubsub.get_message(ignore_subscribe_messages=True, timeout=interval)
                await reconcile_active_runs()
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(interval)
    finally:
        if pubsub is not None:
            with contextlib.suppress(Exception):
                await pubsub.punsubscribe("task:*", "org:wakeup")
                await pubsub.aclose()


def start_reconciler() -> None:
    """Start one background loop if reconciliation is enabled and configured."""
    global _reconciler_task
    if not _enabled() or _reconciler_task is not None:
        return
    _reconciler_task = asyncio.create_task(_loop(), name="org-manager-reconciler")


async def stop_reconciler() -> None:
    """Cancel the current reconciliation loop and wait for cleanup."""
    global _reconciler_task
    task = _reconciler_task
    _reconciler_task = None
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
