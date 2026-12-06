"""Postgres checkpointer: saves each chat thread's graph state after every step.

Checkpoints live in the app's own database, so a thread outlasts a page refresh or
a restart; the CRM approval workflow (Phase 8) relies on this to pause and resume.
The tables are created by migration 0003, never at startup.
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy.engine import make_url

from app.schemas import ChatReply
from app.workflows.base import Workflow
from app.workflows.registry import WORKFLOWS


def checkpoint_serializer(workflows: Sequence[Workflow] = WORKFLOWS) -> JsonPlusSerializer:
    """A serializer that rebuilds only plain data and the classes the state declares.

    By default LangGraph will import and construct any class a checkpoint names, so
    anyone able to write to the checkpoint tables could run code in the backend.
    Nested models (Claim, Citation) are rebuilt by the classes that contain them.
    """
    allowed = {ChatReply}.union(*(workflow.checkpoint_types for workflow in workflows))
    return JsonPlusSerializer(allowed_msgpack_modules=sorted(allowed, key=lambda c: c.__name__))


@contextmanager
def open_checkpointer(database_url: str, max_connections: int = 10) -> Iterator[PostgresSaver]:
    """A checkpointer backed by its own connection pool, closed on exit.

    Opening does not wait for the database, so the app still starts while it is
    down (and /readyz reports it).
    """
    # The SQLAlchemy URL ("postgresql+psycopg://...") without the driver, for libpq.
    conninfo = make_url(database_url).set(drivername="postgresql")
    with ConnectionPool(
        conninfo.render_as_string(hide_password=False),
        min_size=1,
        max_size=max_connections,
        # The settings PostgresSaver expects: it commits each write itself.
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        name="checkpoints",
    ) as pool:
        yield PostgresSaver(pool, serde=checkpoint_serializer())


def create_checkpoint_tables(connection: Connection) -> None:
    """Create the checkpoint tables, or apply the library's newer table migrations.

    `connection` must be in autocommit mode: some of the library's migrations use
    CREATE INDEX CONCURRENTLY, which cannot run inside a transaction.
    """
    PostgresSaver(connection).setup()
