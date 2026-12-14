"""Assemble the FastAPI application behind the Next.js proxy."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from a2human.backend.org.reconciler import start_reconciler, stop_reconciler
from a2human.backend.persistence.db import session_maker, shutdown_resources
from a2human.backend.routers import a2a, agents, health, mcp, org, skills, tasks, ws
from a2human.backend.routers.common import limit_clients


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Touch the pools on this worker's loop, then close them when the worker stops.
    session_maker()
    start_reconciler()
    yield
    await stop_reconciler()
    await shutdown_resources()


app = FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
    lifespan=lifespan,
)
app.include_router(health.router)
app.include_router(agents.router)
app.include_router(tasks.router)
app.include_router(skills.router)
app.include_router(a2a.router)
app.include_router(mcp.router)
app.include_router(org.router)
app.include_router(ws.router)

app.middleware("http")(limit_clients)


# Pages calls this API from another origin. A same-origin UI keeps using the Next proxy.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://keyficller.github.io"],
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)
