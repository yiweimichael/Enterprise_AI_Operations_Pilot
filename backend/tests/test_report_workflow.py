"""The report route of the chat graph, with a scripted model, retrieval and analytics."""

import uuid
from datetime import date

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.integrations.llm import FakeLLM
from app.integrations.mcp_client import (
    AnalyticsSchema,
    AnalyticsView,
    FakeAnalyticsClient,
    QueryRejected,
    QueryResult,
    ResultColumn,
    ViewColumn,
)
from app.schemas import ChatResponse, CurrentUser, ReportStatement
from app.services.answers import CitationError
from app.workflows import knowledge
from app.workflows.analytics import MAX_ATTEMPTS
from app.workflows.checkpointer import checkpoint_serializer
from app.workflows.graph import build_chat_graph, thread_config
from app.workflows.report import (
    FALLBACK_TITLE,
    NO_EVIDENCE,
    NO_FIGURES_NOTE,
    NO_PASSAGES_NOTE,
    NO_QUERY_REASON,
    REFUSED_REASON,
    REMOVED_NOTE,
    REPLACED_NOTE,
    TableFigures,
    label_backed,
    longest_shared_run,
)
from app.workflows.state import ChatContext, new_turn
from tests.test_analytics_workflow import endpoint, manager, tool_calls  # noqa: F401
from tests.test_chat import passage, post_chat

QUESTION = "Write a report on P1 first-response performance against the support policy."
ROUTE = {"workflow": "report"}
SQL = (
    "SELECT priority, count(*) AS tickets, count(*) FILTER (WHERE first_response_sla_met) "
    "AS met, avg(first_response_sla_met::int) AS share_met FROM analytics.v_ticket_facts "
    "WHERE priority = 'P1' GROUP BY priority"
)

SLA = passage(
    "P1 tickets need a first response within 1 hour, at any time of day.",
    title="Ticket Handling Guide",
)
ESCALATION = passage(
    "A P1 ticket without a response after 30 minutes is escalated to the duty manager.",
    title="Ticket Handling Guide",
)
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
        ResultColumn(name="met", type="bigint"),
        ResultColumn(name="share_met", type="numeric"),
    ],
    rows=[["P1", 14, 13, 0.9285714]],
    row_count=1,
    truncated=False,
    duration_ms=9,
)


def cite(p, quote: str) -> dict:
    return {"chunk_id": str(p.chunk_id), "quote": quote}


def statement(text: str, *citations: dict, from_table: bool = False) -> dict:
    return {"text": text, "citations": list(citations), "from_query_result": from_table}


def report(*sections: tuple[str, list[dict]], title: str = "P1 First Response") -> dict:
    return {
        "title": title,
        "sections": [{"heading": heading, "statements": s} for heading, s in sections],
    }


POLICY = statement(
    "P1 tickets need a first response within 1 hour.",
    cite(SLA, "P1 tickets need a first response within 1 hour"),
)
FIGURES = statement("13 of 14 P1 tickets (92.9%) met the target.", from_table=True)
BOTH = statement(
    "Against the 1 hour target, 13 of 14 P1 tickets were answered in time.",
    cite(SLA, "P1 tickets need a first response within 1 hour"),
    from_table=True,
)
GOOD_REPORT = report(("Policy", [POLICY]), ("Performance", [FIGURES, BOTH]))


SEARCHES = ["first response targets by priority", "P1 escalation rules"]
METRIC_QUESTION = "For P1 tickets last quarter: tickets, how many met the target, share met"


def plan(searches: list[str] = SEARCHES, metric_question: str | None = METRIC_QUESTION) -> dict:
    return {"document_searches": searches, "metric_question": metric_question}


PLAN = plan()


def draft(sql: str | None, missing: str | None = None) -> dict:
    return {"sql": sql, "missing": missing}


@pytest.fixture
def search(monkeypatch) -> dict:
    """Retrieval replaced by a stub: set "passages", a list for every query or a dict
    by query. Each call's query and user are recorded."""
    state: dict = {"passages": [SLA, ESCALATION], "users": []}

    def knowledge_search(query, user, db, embedder):
        state["users"].append((query, user))
        passages = state["passages"]
        return passages.get(query, []) if isinstance(passages, dict) else passages

    monkeypatch.setattr(knowledge, "knowledge_search", knowledge_search)
    return state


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


def test_a_report_combines_cited_passages_and_the_query_result(search):
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), GOOD_REPORT])
    analytics = FakeAnalyticsClient(SCHEMA, [RESULT])

    reply = run(llm, analytics)["reply"]

    assert reply.answer == "P1 First Response"
    assert not reply.insufficient_evidence
    assert reply.claims == []
    report = reply.report
    assert [section.heading for section in report.sections] == ["Policy", "Performance"]
    assert [
        (s.text, s.chunk_ids, s.from_table)
        for section in report.sections
        for s in section.statements
    ] == [
        ("P1 tickets need a first response within 1 hour.", [SLA.chunk_id], False),
        ("13 of 14 P1 tickets (92.9%) met the target.", [], True),
        (
            "Against the 1 hour target, 13 of 14 P1 tickets were answered in time.",
            [SLA.chunk_id],
            True,
        ),
    ]
    assert (report.statements_removed, report.notes) == (0, [])
    # Only the cited passage is listed, once; the rows the figures came from are attached.
    assert [citation.chunk_id for citation in reply.citations] == [SLA.chunk_id]
    assert reply.table.sql == RESULT.sql
    assert reply.table.rows == RESULT.rows
    # The model was shown both kinds of evidence and the request.
    report_system, report_messages = llm.calls[-1]
    assert "2026-12-01" in report_system
    request = report_messages[-1].content
    assert f'chunk_id="{SLA.chunk_id}"' in request
    assert '"rows": [["P1", 14, 13, 0.9285714]]' in request
    assert request.endswith(f"Report request: {QUESTION}")


@pytest.mark.parametrize("role", ["analyst", "manager", "admin"])
def test_the_evidence_is_gathered_with_the_signed_in_users_role(search, role):
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), GOOD_REPORT])
    analytics = FakeAnalyticsClient(SCHEMA, [RESULT])

    run(llm, analytics, role)

    # The knowledge workflow's retrieval, once per planned search, and the analytics
    # workflow's tool calls.
    assert [(query, user.role) for query, user in search["users"]] == [
        (search_query, role) for search_query in SEARCHES
    ]
    assert analytics.calls == [("describe", role), ("query", SQL, role)]


def test_the_plan_is_written_for_the_roles_views_and_steers_the_reused_nodes(search):
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), GOOD_REPORT])

    state = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))

    _, (plan_system, plan_messages), (_, sql_messages), _ = llm.calls
    assert "analytics.v_ticket_facts: One row per ticket." in plan_system
    assert plan_messages[-1].content == f"Report request: {QUESTION}"
    # The analytics workflow's write_sql is asked the planned question...
    assert sql_messages[-1].content == f"Question: {METRIC_QUESTION}"
    # ...and the request kept in the thread is the employee's own.
    assert state["question"] == QUESTION


def test_passages_found_by_several_searches_are_listed_once(search):
    search["passages"] = {SEARCHES[0]: [SLA, ESCALATION], SEARCHES[1]: [ESCALATION, SLA]}
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), GOOD_REPORT])

    run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))

    request = llm.calls[-1][1][-1].content
    assert request.count(f'chunk_id="{SLA.chunk_id}"') == 1
    assert request.count(f'chunk_id="{ESCALATION.chunk_id}"') == 1


def test_without_a_planned_search_the_request_is_searched_as_written(search):
    llm = FakeLLM(replies=[ROUTE, plan(searches=["  "]), draft(SQL), GOOD_REPORT])

    run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))

    assert [query for query, _ in search["users"]] == [QUESTION]


def test_no_query_is_written_when_the_plan_needs_no_figures(search):
    llm = FakeLLM(replies=[ROUTE, plan(metric_question=None), report(("Policy", [POLICY]))])
    analytics = FakeAnalyticsClient(SCHEMA)

    reply = run(llm, analytics)["reply"]

    # Route, plan and report: no SQL was asked for.
    assert len(llm.calls) == 3
    assert analytics.calls == [("describe", "manager")]
    assert reply.report.notes == [NO_FIGURES_NOTE.format(reason=NO_QUERY_REASON)]


def test_a_value_the_query_filtered_on_backs_a_statement(search):
    # No priority column: the rows are P1 tickets because the SQL says so.
    filtered = RESULT.model_copy(
        update={
            "sql": "SELECT count(*) AS tickets FROM analytics.v_ticket_facts WHERE priority = 'P1'",
            "columns": [ResultColumn(name="tickets", type="bigint")],
            "rows": [[14]],
        }
    )
    claim = statement("14 P1 tickets were opened.", from_table=True)
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Volume", [claim]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [filtered]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [claim["text"]]


def test_unbacked_statements_are_left_out_and_counted(search):
    unbacked = [
        # A chunk that was not retrieved, as if from a restricted document.
        statement("Discounts need finance approval.", cite(passage("x"), "need finance approval")),
        # A quote that is not in the passage.
        statement("Urgent tickets are answered quickly.", cite(SLA, "answered very quickly")),
        # A figure worked out from the result, not in it.
        statement("7.1% of P1 tickets missed the target.", from_table=True),
        # A figure the quote does not state.
        statement("P1 tickets need a response within 2 hours.", cite(SLA, "need a first response")),
        # Backed by nothing.
        statement("The support team is performing well."),
    ]
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Findings", [POLICY, *unbacked]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    statements = [s.text for section in reply.report.sections for s in section.statements]
    assert statements == [POLICY["text"]]
    assert reply.report.statements_removed == 5
    assert reply.report.notes == [REMOVED_NOTE.format(removed=5, written=6)]


def test_a_section_whose_statements_are_all_left_out_is_dropped(search):
    unbacked = statement("Response times doubled.", from_table=False)
    llm = FakeLLM(
        replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [POLICY]), ("Trend", [unbacked]))]
    )

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert [section.heading for section in reply.report.sections] == ["Policy"]


def test_a_report_without_figures_uses_the_documents_and_says_why(search):
    missing = "The data does not include response times by agent."
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(None, missing), report(("Policy", [POLICY]))])
    analytics = FakeAnalyticsClient(SCHEMA)

    reply = run(llm, analytics)["reply"]

    assert reply.table is None
    assert [s.text for s in reply.report.sections[0].statements] == [POLICY["text"]]
    assert reply.report.notes == [NO_FIGURES_NOTE.format(reason=missing)]
    assert "No query result." in llm.calls[-1][1][-1].content
    assert analytics.calls == [("describe", "manager")]


def test_a_statement_cannot_rest_on_a_query_result_that_does_not_exist(search):
    # No figures, so only the missing result can make it fail.
    reading = statement("Most tickets were answered in time.", from_table=True)
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(None), report(("Findings", [POLICY, reading]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [POLICY["text"]]
    assert reply.report.statements_removed == 1


def test_refused_queries_are_retried_and_their_reasons_are_not_shown(search):
    refusal = "analytics.v_account_health cannot be queried."
    bad = "SELECT * FROM analytics.v_account_health"
    llm = FakeLLM(replies=[ROUTE, PLAN, *[draft(bad)] * MAX_ATTEMPTS, report(("Policy", [POLICY]))])
    analytics = FakeAnalyticsClient(SCHEMA, [QueryRejected(refusal)] * MAX_ATTEMPTS)

    reply = run(llm, analytics, "analyst")["reply"]

    assert len(analytics.calls) == 1 + MAX_ATTEMPTS
    assert reply.report.notes == [NO_FIGURES_NOTE.format(reason=REFUSED_REASON)]
    assert refusal not in reply.model_dump_json()


def test_a_report_without_passages_uses_the_figures_and_says_so(search):
    search["passages"] = []
    llm = FakeLLM(
        replies=[
            ROUTE,
            PLAN,
            draft(SQL),
            report(("Performance", [FIGURES]), title="P1 Performance"),
        ]
    )

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert reply.citations == []
    assert reply.report.notes == [NO_PASSAGES_NOTE]
    assert "No document passages matched." in llm.calls[-1][1][-1].content


def test_with_no_evidence_at_all_the_model_does_not_write_a_report(search):
    search["passages"] = []
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(None)])

    reply = run(llm, FakeAnalyticsClient(SCHEMA))["reply"]

    assert (reply.answer, reply.insufficient_evidence, reply.report) == (NO_EVIDENCE, True, None)
    # Route, plan and SQL, but no report call.
    assert len(llm.calls) == 3


def test_a_report_with_no_statements_is_insufficient_evidence(search):
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(title="Nothing to report")])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    # The model's title is not shown either.
    assert (reply.answer, reply.insufficient_evidence, reply.report) == (NO_EVIDENCE, True, None)


def test_a_report_whose_statements_all_fail_is_rejected(search):
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Findings", [statement("All good.")]))])

    with pytest.raises(CitationError, match="neither a passage nor the query result"):
        run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))


def test_a_document_claim_labelled_as_data_must_cite_its_document(search):
    # Rules from the policy, presented as resting on the query result. "P1" is in
    # the rows, so only the label check stops them.
    uncited = statement(
        "Every P1 ticket must be escalated to the Operations Lead.", from_table=True
    )
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [POLICY, uncited]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [POLICY["text"]]
    assert reply.report.statements_removed == 1


def test_a_cited_statement_takes_only_numeric_values_from_the_result(search):
    dated = RESULT.model_copy(
        update={
            "columns": [*RESULT.columns, ResultColumn(name="last_day", type="date")],
            "rows": [[*RESULT.rows[0], "2026-09-30"]],
        }
    )
    # "30" is only a fragment of a date in the result, not in the quote.
    borrowed = statement(
        "P1 tickets need a first response within 30 minutes.",
        cite(SLA, "P1 tickets need a first response"),
        from_table=True,
    )
    # "13" and "14" are values in the result; "1" and "P1" are in the quote.
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [BOTH, borrowed]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [dated]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [BOTH["text"]]


def test_a_cited_statement_cannot_take_a_code_from_the_result(search):
    # "P1" is in the rows, but this statement cites a passage whose quote lacks it.
    code = statement(
        "13 of 14 P1 tickets met the 1 hour target.",
        cite(SLA, "first response within 1 hour"),
        from_table=True,
    )
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [POLICY, code]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [POLICY["text"]]


def test_a_statement_that_rests_on_the_result_must_state_one_of_its_values(search):
    no_value = statement("Most P1 tickets were answered in time.", from_table=True)
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Performance", [FIGURES, no_value]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [FIGURES["text"]]


def test_policy_text_marked_as_data_must_cite_even_when_its_figure_is_in_the_result(search):
    # 13 is a value in the result, so only the overlap with the passage stops it.
    copied = statement("P1 tickets need a first response within 13 minutes.", from_table=True)
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [POLICY, copied]))])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [POLICY["text"]]
    assert reply.report.statements_removed == 1


def test_an_uncited_statement_may_share_two_consecutive_words_with_a_passage_not_three(
    search,
):
    # The passage begins "P1 tickets need a first response…".
    two = statement("14 P1 tickets were opened.", from_table=True)
    three = statement("14 P1 tickets need review.", from_table=True)
    llm = FakeLLM(
        replies=[ROUTE, PLAN, draft(SQL), report(("Volume", [two, three]), title="P1 Volume")]
    )

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [two["text"]]


@pytest.mark.parametrize(
    ("first", "second", "run"),
    [
        ("p1 tickets need a first response", "all p1 tickets need a reply", 4),
        ("a b c", "c b a", 1),
        ("a b a b c", "a b c", 3),
        ("", "a b", 0),
    ],
)
def test_the_longest_shared_run_of_words(first, second, run):
    assert longest_shared_run(first.split(), second.split()) == run


def test_a_heading_that_says_more_than_its_statements_is_replaced(search):
    llm = FakeLLM(
        replies=[
            ROUTE,
            PLAN,
            draft(SQL),
            report(
                ("Escalation is mandatory", [POLICY]),
                ("P1 targets were missed", [FIGURES]),
                ("Answered against targets", [BOTH]),
            ),
        ]
    )

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert [section.heading for section in reply.report.sections] == [
        "From the documents",
        "From the data",
        # Its words, with "answered" and "targets" stemmed, are in the statement.
        "Answered against targets",
    ]
    assert reply.report.notes == [REPLACED_NOTE.format(labels="2 headings")]


def test_a_heading_may_state_a_figure_only_from_its_own_statements(search):
    llm = FakeLLM(
        replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [POLICY]), ("14 tickets", [FIGURES]))]
    )
    # A figure from another section's statement does not back this heading.
    other = report(("14 tickets", [POLICY]), ("Performance", [FIGURES]))
    llm_other = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), other])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]
    reply_other = run(llm_other, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert reply.report.sections[1].heading == "14 tickets"
    assert reply_other.report.sections[0].heading == "From the documents"


@pytest.mark.parametrize(
    "title", ["P1 met target 99% of the time", "Escalations are rising", "", "  "]
)
def test_a_title_that_says_more_than_the_report_is_replaced(search, title):
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [POLICY]), title=title)])

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"]

    assert (reply.answer, reply.report.title) == (FALLBACK_TITLE, FALLBACK_TITLE)
    assert reply.report.notes[-1] == REPLACED_NOTE.format(labels="the title")


def test_a_title_may_use_words_from_any_statement(search):
    title = "P1 First Response: Policy and Results"
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Policy", [POLICY]), title=title)])

    assert run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))["reply"].answer == title


@pytest.mark.parametrize(
    ("label", "backed"),
    [
        ("Monthly breakdown", True),  # label words only
        ("Overview of P1 tickets", True),
        ("Escalation summary", True),  # "escalation" and "escalated" share a stem
        ("Policies and targets", True),
        ("Escalation is mandatory", False),
        ("P2 tickets", False),  # a code no statement states
        ("Tickets in 2026", False),
        ("", False),
    ],
)
def test_which_labels_their_statements_back(label, backed):
    statements = [
        ReportStatement(
            text="Late P1 tickets are escalated against the target.", chunk_ids=[], from_table=True
        )
    ]

    assert label_backed(label, statements) is backed


def test_a_label_from_a_column_name_backs_only_the_label_as_written(search):
    percentiles = RESULT.model_copy(
        update={
            "columns": [ResultColumn(name="p90_first_response_minutes", type="numeric")],
            "rows": [[62.0]],
        }
    )
    as_written = statement("The P90 first response time was 62.0 minutes.", from_table=True)
    reworded = statement("The 90th percentile was 62.0 minutes.", from_table=True)
    llm = FakeLLM(
        replies=[
            ROUTE,
            PLAN,
            draft(SQL),
            report(("Speed", [as_written, reworded]), title="First Response"),
        ]
    )

    reply = run(llm, FakeAnalyticsClient(SCHEMA, [percentiles]))["reply"]

    assert [s.text for s in reply.report.sections[0].statements] == [as_written["text"]]


@pytest.mark.parametrize(
    ("figure", "backed"),
    [
        ("14", True),
        ("2,673,000", True),  # written with separators
        ("92.9", True),  # a share as a rounded percentage
        ("93", True),
        ("0.93", True),  # a share rounded
        ("13", True),  # 13.4 rounded
        ("13.4", True),
        ("p1", True),  # a text value
        ("2026", True),  # part of a date
        ("1", False),  # 0.93 rounded to a whole number says nothing
        ("7.1", False),  # 100 - 92.9, worked out
        ("27", False),  # 13 + 14, worked out
        ("15.0", False),  # 28.4 - 13.4, worked out
        ("p2", False),
    ],
)
def test_figures_are_backed_only_as_written_or_rounded(figure, backed):
    figures = TableFigures.from_rows(
        [["P1", 14, 13, 0.9285714, "2026-11-01"], [None, True, 2673000, 13.4, 28.4]]
    )

    assert figures.backs(figure) is backed


def test_the_router_is_offered_the_report_workflow(search):
    llm = FakeLLM(replies=[ROUTE, PLAN, draft(SQL), GOOD_REPORT])

    run(llm, FakeAnalyticsClient(SCHEMA, [RESULT]))

    router_system = llm.calls[0][0]
    assert "- report: Requests for a written report" in router_system


def test_the_endpoint_returns_the_report_and_audits_its_tool_calls(
    endpoint,  # noqa: F811
    db,
    manager,  # noqa: F811
    search,
):
    client = endpoint(
        FakeLLM(replies=[ROUTE, PLAN, draft(SQL), GOOD_REPORT]),
        FakeAnalyticsClient(SCHEMA, [RESULT]),
    )

    response = post_chat(client, QUESTION)

    assert response.status_code == 200
    body = ChatResponse.model_validate(response.json())
    assert body.report is not None
    assert [s.from_table for section in body.report.sections for s in section.statements] == [
        False,
        True,
        True,
    ]
    assert [citation.content for citation in body.citations] == [SLA.content]
    calls = [details for actor_id, details in tool_calls(db) if actor_id == manager.id]
    assert [(details["tool"], details["outcome"]) for details in calls] == [
        ("analytics_schema", "ok"),
        ("analytics_query", "ok"),
    ]


def test_the_endpoint_returns_502_when_no_statement_is_backed(endpoint, search):  # noqa: F811
    client = endpoint(
        FakeLLM(replies=[ROUTE, PLAN, draft(SQL), report(("Findings", [statement("All good.")]))]),
        FakeAnalyticsClient(SCHEMA, [RESULT]),
    )

    response = post_chat(client, QUESTION)

    assert response.status_code == 502
