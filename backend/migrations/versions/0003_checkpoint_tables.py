"""Create the LangGraph checkpoint tables.

checkpoints, checkpoint_blobs and checkpoint_writes hold each chat thread's graph
state; checkpoint_migrations records which of the library's table migrations ran.

Unlike 0001 and 0002, this is not frozen SQL: langgraph-checkpoint-postgres owns
these tables and versions them itself, and its setup() applies whichever of its
migrations are missing. When an upgrade of that package adds migrations, add a new
revision that calls create_checkpoint_tables again; test_checkpointer.py fails
until one exists.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02
"""

from collections.abc import Sequence

from alembic import op

from app.workflows.checkpointer import create_checkpoint_tables

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECKPOINT_TABLES = (
    "checkpoint_writes",
    "checkpoint_blobs",
    "checkpoints",
    "checkpoint_migrations",
)


def upgrade() -> None:
    # Some of the library's migrations use CREATE INDEX CONCURRENTLY, which cannot run
    # in a transaction: this block commits the migration so far and runs in autocommit.
    with op.get_context().autocommit_block():
        create_checkpoint_tables(op.get_bind().connection.driver_connection)


def downgrade() -> None:
    for table in CHECKPOINT_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")
