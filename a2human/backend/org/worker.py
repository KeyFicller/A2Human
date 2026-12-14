"""Standalone enterprise Org Manager Reconciler Worker.

Run this as a dedicated process alongside Gunicorn web workers (with
``A2HUMAN_ORG_RECONCILER=0`` set on web workers) to eliminate multi-worker
reconciler contention:

    python -m a2human.org.worker
"""

from __future__ import annotations

import asyncio
import logging
import signal

from a2human.backend.org.access import emit_audit_event
from a2human.backend.org.reconciler import _loop
from a2human.backend.persistence.db import session_maker, shutdown_resources


async def _run_worker() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    session_maker()
    emit_audit_event("org.worker.started")
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    worker_task = asyncio.create_task(_loop(), name="standalone-org-reconciler")
    stop_task = asyncio.create_task(stop_event.wait(), name="worker-shutdown-signal")
    try:
        await asyncio.wait({worker_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        worker_task.cancel()
        stop_task.cancel()
        await asyncio.gather(worker_task, stop_task, return_exceptions=True)
        await shutdown_resources()
        emit_audit_event("org.worker.stopped")


def main() -> None:
    """Run the standalone reconciliation worker until shutdown."""
    asyncio.run(_run_worker())


if __name__ == "__main__":
    main()
