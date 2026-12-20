"""The analytics route of the chat graph, with a scripted model and analytics service."""

import uuid
from datetime import date

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import insert, select

from app import chat
from app.integrations.llm import FakeLLM
from app.integrations.mcp_client import (
    AnalyticsSchema,
    AnalyticsUnavailable,
    AnalyticsView,
    FakeAnalyticsClient,
    QueryRejected,
    QueryResult,
    ResultColumn,
    UnconfiguredAnalyticsClient,
    ViewColumn,
)
from app.main import app
from app.models import AuditLog, User
from app.schemas import ChatResponse, CurrentUser
from app.services import audit
from app.workflows import knowledge
from app.workflows.analytics import MAX_ATTEMPTS, NO_ANSWER
from app.workflows.checkpointer import checkpoint_serializer
from app.workflows.graph import build_chat_graph, thread_config
from app.workflows.state import ChatContext, new_turn
from tests.test_chat import post_chat, signed_in

QUESTION = "How many tickets were opened last month, by priority?"
SQL = "SELECT priority, count(*) AS tickets FROM analytics.v_ticket_facts GROUP BY priority"
ROUTE = {"workflow": "analytics"}

SCHEMA = AnalyticsSchema(
    as_of_date=date(2026, 12, 1),
    window_start=date(2025, 12, 1),
    views=[
        AnalyticsView(
            name="analytics.v_ticket_facts",
            description="One row per ticket.",
            columns=[ViewColumn(name="priority", type="text", description="P1 to P4.")],
        )
    ],
)
RESULT = QueryResult(
    sql=SQL + "\nLIMIT 200",
    columns=[
        ResultColumn(name="priority", type="text"),
        ResultColumn(name="tickets", type="bigint"),
    ],
    rows=[["P1", 2], ["P2", 23]],
    row_count=2,
    truncated=False,
    duration_ms=12,
)


def draft(sql: str | None, missing: str | None = None) -> dict:
    return {"sql": sql, "missing": missing}


def run(llm: FakeLLM, analytics, role: str = "manager") -> dict:
    user = CurrentUser(id=uuid.uuid4(), email="m@example.com", display_name="M", role=role)
    graph = build_chat_graph(InMemorySaver(serde=checkpoint_serializer()))
    context = ChatContext(
        user=user,
        db=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        llm=llm,
        analytics=analytics,
        crm=None,  # type: ignore[arg-type]
        thread_id=uuid.uuid4(),
    )
    return graph.invoke(new_turn(QUESTION), thread_config(user, uuid.uuid4()), context=context)


def test_a_metric_question_is_answered_with_the_rows_and_the_sql_that_ran():
    llm = FakeLLM(replies=[ROUTE, draft(SQL), "Two P1 and 23 P2 tickets were opened."])
    analytics = FakeAnalyticsClient(SCHEMA, [RESULT])

    reply = run(llm, analytics)["reply"]

    assert reply.answer == "Two P1 and 23 P2 tickets were opened."
    assert not reply.insufficient_evidence
    assert (reply.claims, reply.citations) == ([], [])
    # The SQL shown is what the tool ran, not what the model sent.
    assert reply.table.sql == RESULT.sql
    assert [(column.name, column.type) for column in reply.table.columns] == [
        ("priority", "text"),
        ("tickets", "bigint"),
    ]
    assert reply.table.rows == [["P1", 2], ["P2", 23]]
    # The model was shown the role's views and the data's date, then the rows.
    _, (sql_prompt, sql_messages), (_, summary_messages) = llm.calls
    assert "analytics.v_ticket_facts: One row per ticket." in sql_prompt
    assert "- priority (text): P1 to P4." in sql_prompt
    assert "2026-12-01 stands in for today" in sql_prompt
    assert sql_messages[-1].content == f"Question: {QUESTION}"
    assert '"rows": [["P1", 2], ["P2", 23]]' in summary_messages[-1].content


@pytest.mark.parametrize("role", ["analyst", "manager", "admin"])
def test_the_query_runs_with_the_signed_in_users_role(role):
    llm = FakeLLM(replies=[ROUTE, draft(SQL), "Done."])
    analytics = FakeAnalyticsClient(SCHEMA, [RESULT])

    run(llm, analytics, role)

    assert analytics.calls == [("describe", role), ("query", SQL, role)]


def test_a_refused_query_goes_back_to_the_model_with_the_reason():
    llm = FakeLLM(replies=[ROUTE, draft("SELECT now()"), draft(SQL), "Done."])
    refusal = QueryRejected("The function now is not allowed.")
    analytics = FakeAnalyticsClient(SCHEMA, [refusal, RESULT])

    reply = run(llm, analytics)["reply"]

    assert reply.table.rows == RESULT.rows
    retry = llm.calls[2][1][-1].content
    assert "SELECT now()" in retry
    assert "Refused: The function now is not allowed." in retry
    assert [call[1] for call in analytics.calls[1:]] == ["SELECT now()", SQL]


def test_the_model_gets_a_limited_number_of_attempts():
    bad = "SELECT * FROM analytics.v_account_health"
    refusal = "analytics.v_account_health cannot be queried."
    llm = FakeLLM(replies=[ROUTE, *[draft(bad)] * MAX_ATTEMPTS])
    analytics = FakeAnalyticsClient(SCHEMA, [QueryRejected(refusal)] * MAX_ATTEMPTS)

    reply = run(llm, analytics, "analyst")["reply"]

    # No rows, no summary call, and the tool's reason is not shown to the user.
    assert (reply.answer, reply.insufficient_evidence, reply.table) == (NO_ANSWER, True, None)
    assert len(llm.calls) == 1 + MAX_ATTEMPTS


def test_no_query_runs_when_the_model_says_the_views_cannot_answer():
    missing = "The data does not include account revenue."
    llm = FakeLLM(replies=[ROUTE, draft(None, missing)])
    analytics = FakeAnalyticsClient(SCHEMA)

    reply = run(llm, analytics, "analyst")["reply"]

    assert (reply.answer, reply.insufficient_evidence, reply.table) == (missing, True, None)
    assert analytics.calls == [("describe", "analyst")]


@pytest.fixture
def manager(db) -> CurrentUser:
    """A user that exists in the database, as audit records refer to their actor."""
    user = CurrentUser(
        id=uuid.uuid4(), email="audited@example.com", display_name="Audited", role="manager"
    )
    db.execute(insert(User).values(**user.model_dump()))
    return user


@pytest.fixture
def endpoint(client, manager):
    """POST /chat as `manager`, with the full graph and a scripted model and analytics
    service. `client` gives each request the test's database connection."""
    scripted = (
        chat.get_chat_embedder,
        chat.get_chat_llm,
        chat.get_chat_analytics,
        chat.get_chat_graph,
    )

    def configure(llm: FakeLLM, analytics) -> TestClient:
        graph = build_chat_graph(InMemorySaver(serde=checkpoint_serializer()))
        app.dependency_overrides.update(
            {
                chat.get_chat_embedder: lambda: None,
                chat.get_chat_llm: lambda: llm,
                chat.get_chat_analytics: lambda: analytics,
                chat.get_chat_graph: lambda: graph,
            }
        )
        return signed_in(client, user=manager)

    yield configure
    for dependency in scripted:
        app.dependency_overrides.pop(dependency, None)


def tool_calls(db) -> list[tuple[uuid.UUID, dict]]:
    """The audited tool calls, oldest first, as (actor id, details)."""
    rows = db.execute(
        select(AuditLog.actor_id, AuditLog.details)
        .where(AuditLog.event_type == "tool_call")
        .order_by(AuditLog.id)
    )
    return [(actor_id, details) for actor_id, details in rows]


def test_the_endpoint_returns_the_table(endpoint):
    client = endpoint(
        FakeLLM(replies=[ROUTE, draft(SQL), "Two P1 and 23 P2."]),
        FakeAnalyticsClient(SCHEMA, [RESULT]),
    )

    response = post_chat(client, QUESTION)

    assert response.status_code == 200
    body = ChatResponse.model_validate(response.json())
    assert body.answer == "Two P1 and 23 P2."
    assert response.json()["table"] == {
        "sql": RESULT.sql,
        "columns": [{"name": "priority", "type": "text"}, {"name": "tickets", "type": "bigint"}],
        "rows": [["P1", 2], ["P2", 23]],
        "truncated": False,
    }


@pytest.mark.parametrize(
    "analytics",
    [
        FakeAnalyticsClient(SCHEMA, [AnalyticsUnavailable("connection refused to 10.0.0.5")]),
        UnconfiguredAnalyticsClient("MCP_AUTH_TOKEN is not set."),
    ],
    ids=["server-down", "not-configured"],
)
def test_an_unavailable_analytics_service_returns_503_without_its_details(endpoint, analytics):
    client = endpoint(FakeLLM(replies=[ROUTE, draft(SQL)]), analytics)

    response = post_chat(client, QUESTION)

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Analytics is unavailable right now. Please try again later."
    }


def test_every_tool_call_is_written_to_the_audit_log(endpoint, db, manager):
    client = endpoint(
        FakeLLM(replies=[ROUTE, draft("SELECT now()"), draft(SQL), "Done."]),
        FakeAnalyticsClient(SCHEMA, [QueryRejected("The function now is not allowed."), RESULT]),
    )
    before = len(tool_calls(db))

    thread_id = post_chat(client, QUESTION).json()["thread_id"]

    calls = tool_calls(db)[before:]
    assert [actor_id for actor_id, _ in calls] == [manager.id] * 3
    assert [details for _, details in calls] == [
        {
            "tool": "analytics_schema",
            "arguments": {"role": "manager"},
            "outcome": "ok",
            "result": {"views": ["analytics.v_ticket_facts"]},
            "thread_id": thread_id,
            "actor_role": "manager",
            "model": "fake-llm-v1",
        },
        {
            "tool": "analytics_query",
            "arguments": {"sql": "SELECT now()", "role": "manager"},
            "outcome": "rejected",
            "result": {"reason": "The function now is not allowed."},
            "thread_id": thread_id,
            "actor_role": "manager",
            "model": "fake-llm-v1",
        },
        {
            "tool": "analytics_query",
            "arguments": {"sql": SQL, "role": "manager"},
            "outcome": "ok",
            # What ran and how much came back, but not the rows.
            "result": {"sql": RESULT.sql, "row_count": 2, "truncated": False, "duration_ms": 12},
            "thread_id": thread_id,
            "actor_role": "manager",
            "model": "fake-llm-v1",
        },
    ]


def test_a_failed_tool_call_is_recorded_even_though_the_request_fails(endpoint, db, manager):
    unavailable = AnalyticsUnavailable("The analytics service could not be reached.")
    client = endpoint(
        FakeLLM(replies=[ROUTE, draft(SQL)]), FakeAnalyticsClient(SCHEMA, [unavailable])
    )

    assert post_chat(client, QUESTION).status_code == 503

    calls = [details for actor_id, details in tool_calls(db) if actor_id == manager.id]
    assert [(details["tool"], details["outcome"]) for details in calls] == [
        ("analytics_schema", "ok"),
        ("analytics_query", "failed"),
    ]
    assert calls[-1]["result"] == {"reason": "The analytics service could not be reached."}


def test_no_result_is_used_when_its_audit_record_cannot_be_written(endpoint, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("audit_logs is unavailable")

    monkeypatch.setattr(audit, "record_tool_call", fail)
    llm = FakeLLM(replies=[ROUTE, draft(SQL), "Done."])
    client = endpoint(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))

    with pytest.raises(RuntimeError, match="audit_logs is unavailable"):
        post_chat(client, QUESTION)

    # Only the router ran: the workflow stopped at its first unrecorded call.
    assert len(llm.calls) == 1


def test_a_question_about_documents_writes_no_tool_call(endpoint, db, manager, monkeypatch):
    monkeypatch.setattr(knowledge, "knowledge_search", lambda query, user, db, embedder: [])
    client = endpoint(FakeLLM(replies=[{"workflow": "knowledge"}]), FakeAnalyticsClient(SCHEMA))

    assert post_chat(client, "What is the hotel limit?").status_code == 200

    assert [actor_id for actor_id, _ in tool_calls(db) if actor_id == manager.id] == []
