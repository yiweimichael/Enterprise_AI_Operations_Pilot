"""FastAPI entry point."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response, status
from sqlalchemy import text

from app import approvals, auth, chat
from app.config import get_settings
from app.database import engine
from app.workflows.checkpointer import open_checkpointer
from app.workflows.graph import build_chat_graph


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # One checkpointer, and its connection pool, for the life of the process.
    with open_checkpointer(get_settings().database_url) as checkpointer:
        app.state.chat_graph = build_chat_graph(checkpointer)
        yield


app = FastAPI(title="Enterprise AI Operations Pilot API", lifespan=lifespan)
# The frontend proxies /api/* here (see frontend/next.config.ts).
app.include_router(auth.router, prefix="/api")
app.include_router(chat.router, prefix="/api")
app.include_router(approvals.router, prefix="/api")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness: the process is up."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz(response: Response) -> dict[str, str]:
    """Readiness: the database is reachable."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unavailable"}
    return {"status": "ok"}
