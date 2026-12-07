"""The Postgres checkpointer: its tables, and threads that outlast the process."""

import uuid

from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import text

from app.config import get_settings
from app.integrations.llm import FakeLLM
from app.schemas import ChatReply, CurrentUser, Passage
from app.workflows import knowledge
from app.workflows.checkpointer import open_checkpointer
from app.workflows.graph import build_chat_graph, thread_config
from app.workflows.state import ChatContext, new_turn

HOTEL = Passage(
    chunk_id=uuid.uuid4(),
    document_id=uuid.uuid4(),
    document_title="Travel and Expense Policy",
    source="travel-and-expense-policy.md",
    section="Daily limits",
    page=None,
    start_char=10,
    end_char=56,
    content="- Hotel: up to $250 per night in major cities.",
    similarity=0.7,
)


def test_migrations_applied_every_checkpoint_table_migration(db):
    latest = db.execute(text("SELECT max(v) FROM checkpoint_migrations")).scalar_one()

    assert latest == len(PostgresSaver.MIGRATIONS) - 1, (
        "langgraph-checkpoint-postgres has new table migrations: add an Alembic revision "
        "that calls create_checkpoint_tables (see migration 0003)."
    )


def test_a_thread_is_still_there_after_a_restart(monkeypatch):
    monkeypatch.setattr(knowledge, "knowledge_search", lambda query, user, db, embedder: [HOTEL])
    llm = FakeLLM(
        replies=[
            # The router's choice, then the knowledge workflow's answer.
            {"workflow": "knowledge"},
            {
                "answer": "Hotels are capped at $250 a night.",
                "claims": [
                    {
                        "text": "Hotels are capped at $250 a night.",
                        "citations": [
                            {"chunk_id": str(HOTEL.chunk_id), "quote": "up to $250 per night"}
                        ],
                    }
                ],
            },
        ]
    )
    user = CurrentUser(id=uuid.uuid4(), email="a@example.com", display_name="A", role="analyst")
    config = thread_config(user, uuid.uuid4())
    database_url = get_settings().database_url

    with open_checkpointer(database_url) as checkpointer:
        try:
            graph = build_chat_graph(checkpointer)
            context = ChatContext(
                user=user,
                db=None,  # type: ignore[arg-type]
                embedder=None,  # type: ignore[arg-type]
                llm=llm,
                analytics=None,  # type: ignore[arg-type]
                crm=None,  # type: ignore[arg-type]
                thread_id=uuid.uuid4(),
            )
            reply = graph.invoke(new_turn("What is the hotel limit?"), config, context=context)[
                "reply"
            ]

            # A new pool and graph, as after a restart, read the thread back from Postgres.
            with open_checkpointer(database_url) as restarted:
                saved = build_chat_graph(restarted).get_state(config).values
                # The workflow's own state, under its checkpoint namespace "knowledge:<id>".
                workflow_states = [
                    saved_checkpoint.checkpoint["channel_values"]
                    for saved_checkpoint in restarted.list(config)
                    if saved_checkpoint.config["configurable"]["checkpoint_ns"].startswith(
                        "knowledge:"
                    )
                ]
        finally:
            checkpointer.delete_thread(config["configurable"]["thread_id"])

    # Loaded as the state's own types, not plain dicts.
    assert isinstance(saved["reply"], ChatReply)
    assert saved["reply"] == reply
    # Retrieved passages stay in the workflow's checkpoints, out of the chat state.
    assert "passages" not in saved
    assert [HOTEL] in [values.get("passages") for values in workflow_states]
