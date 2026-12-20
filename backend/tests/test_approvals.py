"""Ticket changes end to end: the chat drafts one, a second person decides, and an
approved one is executed once.

The model is scripted. The CRM tool is the MCP server's own code, run on the test's
database connection instead of over HTTP, so every test is rolled back. That needs
the mcp_server package installed alongside this one.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import crm_tool
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import Connection, insert, text
from sqlalchemy.orm import Session

from app import chat
from app.config import get_settings
from app.integrations.llm import FakeLLM
from app.integrations.mcp_client import ActionRejected, CrmUnavailable, TicketResult
from app.main import app
from app.models import User
from app.schemas import CurrentUser
from app.services import approvals
from app.workflows.checkpointer import checkpoint_serializer, open_checkpointer
from app.workflows.graph import build_chat_graph, thread_config
from scripts.seed_analytics import seed_analytics
from tests.test_chat import signed_in

ROUTE = {"workflow": "crm"}
ACCOUNT = "ACC-1027"
CREATE_MESSAGE = f"Create a P2 ticket for {ACCOUNT}: schedule a renewal call"


def draft(action: str | None = "create_ticket", **fields) -> dict:
    """The model's draft: every field null except the ones given."""
    names = (
        "ticket_number",
        "account_id",
        "subject",
        "description",
        "priority",
        "status",
        "assigned_team",
        "missing",
    )
    return {"action": action, **dict.fromkeys(names), **fields}


CREATE_DRAFT = draft(
    account_id=ACCOUNT,
    subject="Schedule a renewal call",
    description="Usage is down over 60 days.",
    priority="P2",
)
CREATE_PAYLOAD = {
    "action": "create_ticket",
    "account_id": ACCOUNT,
    "subject": "Schedule a renewal call",
    "description": "Usage is down over 60 days.",
    "priority": "P2",
    "assigned_team": None,
}


class InProcessCrm:
    """The MCP CRM tool's code on the test's connection, behind the CrmClient interface."""

    def __init__(self, db: Connection) -> None:
        self._connection = db.connection.driver_connection
        self.calls: list[tuple[str, uuid.UUID]] = []
        # When set, the MCP server cannot be reached and nothing is written.
        self.unavailable = False

    def create_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        return self._call(crm_tool.apply_create, approval_id, payload)

    def update_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        return self._call(crm_tool.apply_update, approval_id, payload)

    def _call(self, apply, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        self.calls.append((apply.__name__, approval_id))
        if self.unavailable:
            raise CrmUnavailable("The CRM service could not be reached (ConnectError).")
        try:
            result = apply(self._connection, approval_id, payload)
        except ToolError as error:
            raise ActionRejected(str(error)) from error
        return TicketResult.model_validate(result.model_dump())


class Desk:
    """The chat and approvals API, as whichever user is acting."""

    def __init__(self, client: TestClient, db: Connection, crm: InProcessCrm) -> None:
        self.client, self.db, self.crm = client, db, crm
        self.graph = build_chat_graph(InMemorySaver(serde=checkpoint_serializer()))
        # Rows that were already there, such as tickets made by hand in the app.
        self._tickets_before = self._max_id("crm_tickets")
        self._events_before = self._max_id("audit_logs")

    def _max_id(self, table: str) -> int:
        return self.db.execute(text(f"SELECT coalesce(max(id), 0) FROM {table}")).scalar_one()

    def ask(self, user: CurrentUser, message: str, model_draft: dict, thread_id=None):
        """Send a chat message that the model routes to the CRM workflow and drafts."""
        llm = FakeLLM(replies=[ROUTE, model_draft])
        app.dependency_overrides[chat.get_chat_llm] = lambda: llm
        signed_in(self.client, user=user)
        return self.client.post("/api/chat", json={"message": message, "thread_id": thread_id})

    def request(self, user: CurrentUser, message=CREATE_MESSAGE, model_draft=CREATE_DRAFT) -> dict:
        """Ask for a ticket change and return the chat reply, which holds the request."""
        response = self.ask(user, message, model_draft)
        assert response.status_code == 200, response.text
        assert response.json()["approval"]["status"] == "pending"
        return response.json()

    def decide(self, user: CurrentUser, request_id: str, decision: str = "approve"):
        signed_in(self.client, user=user)
        return self.client.post(f"/api/approvals/{request_id}/{decision}")

    def get(self, user: CurrentUser, path: str = ""):
        signed_in(self.client, user=user)
        return self.client.get(f"/api/approvals{path}")

    def tickets(self) -> list[dict]:
        """The tickets created during this test."""
        rows = self.db.execute(
            text("SELECT * FROM crm_tickets WHERE id > :before ORDER BY id"),
            {"before": self._tickets_before},
        )
        return [dict(row._mapping) for row in rows]

    def events(self) -> list[tuple[str, uuid.UUID | None, dict]]:
        """The audit events written during this test, oldest first."""
        rows = self.db.execute(
            text(
                "SELECT event_type, actor_id, details FROM audit_logs "
                "WHERE id > :before ORDER BY id"
            ),
            {"before": self._events_before},
        )
        return [tuple(row) for row in rows]

    def event_types(self) -> list[str]:
        return [event_type for event_type, _, _ in self.events()]

    def thread_reply(self, user: CurrentUser, thread_id: str):
        """The reply the requester's own thread ended with."""
        config = thread_config(user, uuid.UUID(thread_id))
        return self.graph.get_state(config).values["reply"]


@pytest.fixture
def people(db) -> dict[str, CurrentUser]:
    """Users that exist in the database, by role, plus a second analyst."""
    users = {}
    for name, role in [("analyst", "analyst"), ("manager", "manager"), ("admin", "admin")] + [
        ("other", "analyst")
    ]:
        user = CurrentUser(
            id=uuid.uuid4(),
            email=f"{name}-{uuid.uuid4()}@example.com",
            display_name=name,
            role=role,
        )
        db.execute(insert(User).values(**user.model_dump()))
        users[name] = user
    return users


@pytest.fixture
def desk(client, db) -> Iterator[Desk]:
    # A draft is checked against the customer accounts in the analytics data.
    seed_analytics(db)
    desk = Desk(client, db, InProcessCrm(db))
    overrides = {
        chat.get_chat_embedder: lambda: None,
        chat.get_chat_analytics: lambda: None,
        chat.get_chat_crm: lambda: desk.crm,
        chat.get_chat_graph: lambda: desk.graph,
    }
    app.dependency_overrides.update(overrides)
    yield desk
    for dependency in (*overrides, chat.get_chat_llm):
        app.dependency_overrides.pop(dependency, None)


@pytest.fixture
def ticket(desk, people) -> int:
    """A ticket made the normal way: requested by the analyst, approved by the manager."""
    request = desk.request(people["analyst"])["approval"]
    approved = desk.decide(people["manager"], request["id"]).json()
    return approved["ticket"]["id"]


# --- requesting ---


def test_asking_for_a_ticket_stores_a_request_and_changes_nothing(desk, people):
    reply = desk.request(people["analyst"])

    approval = reply["approval"]
    assert approval["payload"] == CREATE_PAYLOAD
    assert approval["payload_hash"] == approvals.payload_hash(CREATE_PAYLOAD)
    assert (approval["requester"]["display_name"], approval["approver"]) == ("analyst", None)
    assert (approval["ticket"], approval["can_decide"]) == (None, False)
    assert "waiting for a manager or admin other than you" in reply["answer"]
    assert desk.tickets() == []
    assert desk.crm.calls == []


@pytest.mark.parametrize(
    "model_draft, problem",
    [
        (draft(None, missing="Which account is the ticket for?"), "Which account is the ticket"),
        (draft(account_id="ACC-9999", subject="Call", priority="P2"), "no account ACC-9999"),
        (draft(account_id="Pinecrest", subject="Call"), "account_id: String should match"),
        (draft(account_id=ACCOUNT, subject="   "), "subject: String should have at least 1"),
        (draft("update_ticket", ticket_number=999999, priority="P1"), "no ticket CRM-999999"),
        (draft("update_ticket", priority="P1"), "Say which ticket to update"),
    ],
    ids=["model-declines", "unknown-account", "malformed-account", "blank-subject"]
    + ["unknown-ticket", "no-ticket-named"],
)
def test_a_draft_that_is_not_valid_makes_no_request(desk, people, model_draft, problem):
    response = desk.ask(people["analyst"], "Open a ticket", model_draft)

    body = response.json()
    assert response.status_code == 200
    assert problem in body["answer"]
    assert (body["approval"], body["insufficient_evidence"]) == (None, True)
    assert desk.get(people["analyst"]).json() == []


def test_a_create_without_a_priority_defaults_to_p3(desk, people):
    reply = desk.request(people["analyst"], model_draft=draft(account_id=ACCOUNT, subject="Call"))

    assert reply["approval"]["payload"]["priority"] == "P3"


# --- who decides ---


@pytest.mark.parametrize("approver", ["manager", "admin"])
def test_a_manager_or_admin_approves_and_the_ticket_is_created(desk, people, approver):
    reply = desk.request(people["analyst"])

    response = desk.decide(people[approver], reply["approval"]["id"])

    approval = response.json()
    assert response.status_code == 200
    assert (approval["status"], approval["approver"]["display_name"]) == ("executed", approver)
    [created] = desk.tickets()
    assert approval["ticket"]["id"] == created["id"] >= 1001
    assert created["creation_key"] == uuid.UUID(approval["id"])
    assert {key: created[key] for key in CREATE_PAYLOAD if key != "action"} == {
        key: value for key, value in CREATE_PAYLOAD.items() if key != "action"
    }
    # The requester's own thread, paused until now, ends with the outcome.
    answer = desk.thread_reply(people["analyst"], reply["thread_id"]).answer
    assert answer.startswith(f"CRM-{created['id']} was created after {approver} approved")


@pytest.mark.parametrize("requester", ["manager", "admin"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_no_one_can_decide_their_own_request(desk, people, requester, decision):
    request_id = desk.request(people[requester])["approval"]["id"]

    response = desk.decide(people[requester], request_id, decision)

    assert response.status_code == 403
    assert response.json() == {"detail": "You cannot decide your own request."}
    assert desk.get(people[requester], f"/{request_id}").json()["status"] == "pending"
    assert desk.tickets() == []


@pytest.mark.parametrize("who", ["analyst", "other"], ids=["the-requester", "another-analyst"])
def test_an_analyst_cannot_decide_a_request(desk, people, who):
    request_id = desk.request(people["analyst"])["approval"]["id"]

    response = desk.decide(people[who], request_id)

    assert response.status_code == 403
    assert desk.tickets() == []


def test_a_rejected_request_changes_nothing_and_cannot_be_approved_later(desk, people):
    reply = desk.request(people["analyst"])
    request_id = reply["approval"]["id"]

    rejected = desk.decide(people["manager"], request_id, "reject")
    later = desk.decide(people["admin"], request_id)

    assert (rejected.status_code, rejected.json()["status"]) == (200, "rejected")
    assert (later.status_code, later.json()["detail"]) == (409, "This request is already rejected.")
    assert desk.tickets() == []
    answer = desk.thread_reply(people["analyst"], reply["thread_id"]).answer
    assert answer.startswith("manager rejected the request") and "Nothing was changed" in answer


def test_who_can_see_and_decide_a_request(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]

    def listed(name: str, query: str = "") -> list[tuple[str, bool]]:
        return [(a["id"], a["can_decide"]) for a in desk.get(people[name], query).json()]

    # A manager sees every request, so the database's other requests are listed too.
    assert (request_id, True) in listed("manager", "?status=pending")
    assert request_id not in [listed_id for listed_id, _ in listed("manager", "?status=executed")]
    assert listed("analyst") == [(request_id, False)]
    # Another analyst is told nothing, the same as for an id that does not exist.
    assert listed("other") == []
    assert desk.get(people["other"], f"/{request_id}").status_code == 404
    assert desk.get(people["manager"], f"/{uuid.uuid4()}").status_code == 404


# --- executed at most once ---


def test_approving_twice_creates_one_ticket(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]

    first = desk.decide(people["manager"], request_id)
    second = desk.decide(people["admin"], request_id)

    assert (first.status_code, second.status_code) == (200, 409)
    assert second.json() == {"detail": "This request is already executed."}
    assert len(desk.tickets()) == 1
    assert len(desk.crm.calls) == 1


def test_an_approval_can_be_carried_out_later_if_the_crm_was_unavailable(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]
    desk.crm.unavailable = True

    failed = desk.decide(people["manager"], request_id)

    # The decision stands, nothing was written, and the thread is still paused.
    assert failed.status_code == 503
    assert desk.get(people["manager"], f"/{request_id}").json()["status"] == "approved"
    assert desk.tickets() == []

    desk.crm.unavailable = False
    retried = desk.decide(people["admin"], request_id)

    assert (retried.status_code, retried.json()["status"]) == (200, "executed")
    # Still approved by the manager: the retry did not take the decision over.
    assert retried.json()["approver"]["display_name"] == "manager"
    assert len(desk.tickets()) == 1


def test_an_execution_whose_reply_was_lost_is_retried_without_a_second_ticket(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]
    session = Session(bind=desk.db, join_transaction_mode="create_savepoint")
    approvals.decide(session, people["manager"], uuid.UUID(request_id), "approved")
    # The tool wrote the ticket, but the backend never heard: the request is still approved.
    desk.crm.create_ticket(uuid.UUID(request_id), CREATE_PAYLOAD)
    assert len(desk.tickets()) == 1

    retried = desk.decide(people["manager"], request_id)

    assert (retried.status_code, retried.json()["status"]) == (200, "executed")
    assert retried.json()["ticket"]["id"] == desk.tickets()[0]["id"]
    assert len(desk.tickets()) == 1
    assert [name for name, _ in desk.crm.calls] == ["apply_create", "apply_create"]


def test_a_request_that_is_not_approved_cannot_be_executed(desk, people, client):
    reply = desk.request(people["analyst"])
    request_id = uuid.UUID(reply["approval"]["id"])
    session = Session(bind=desk.db, join_transaction_mode="create_savepoint")

    # Not by the service, not by calling the tool directly, and not by resuming the
    # paused thread without a decision.
    with pytest.raises(approvals.NotApproved, match="is pending, not approved"):
        approvals.execute_approved_action(session, desk.crm, request_id)
    with pytest.raises(ActionRejected, match="is pending, not approved"):
        desk.crm.create_ticket(request_id, CREATE_PAYLOAD)
    config = thread_config(people["analyst"], uuid.UUID(reply["thread_id"]))
    services = chat.ChatServices(embedder=None, llm=FakeLLM(), analytics=None, crm=desk.crm)
    context = chat.run_context(services, session, people["analyst"], uuid.UUID(reply["thread_id"]))
    with pytest.raises(RuntimeError, match="has not been decided"):
        desk.graph.invoke(Command(resume={"decision": "approved"}), config, context=context)

    assert desk.tickets() == []
    # The thread is still paused, and a real approval still works.
    assert desk.decide(people["manager"], str(request_id)).json()["status"] == "executed"


def test_a_tampered_payload_is_not_executed(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]
    # The database refuses this change, so the test has to switch its rule off first.
    desk.db.execute(
        text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
    )
    desk.db.execute(
        text(
            "UPDATE approval_requests SET payload = jsonb_set(payload, '{priority}', '\"P1\"') "
            "WHERE id = :id"
        ),
        {"id": request_id},
    )
    desk.db.execute(
        text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
    )

    approval = desk.decide(people["manager"], request_id).json()

    assert approval["status"] == "failed"
    assert approval["failure_reason"] == "The payload is not the one that was approved."
    assert desk.tickets() == []
    assert desk.crm.calls == []


def test_the_tool_itself_refuses_a_payload_that_was_not_approved(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]
    desk.db.execute(
        text(
            "UPDATE approval_requests SET status = 'approved', approver_id = :manager, "
            "decided_at = now() WHERE id = :id"
        ),
        {"manager": people["manager"].id, "id": request_id},
    )

    with pytest.raises(ActionRejected, match="not the one that was approved"):
        desk.crm.create_ticket(uuid.UUID(request_id), {**CREATE_PAYLOAD, "priority": "P1"})

    assert desk.tickets() == []


# --- updates ---


def test_an_approved_update_changes_the_ticket(desk, people, ticket):
    reply = desk.request(
        people["analyst"],
        f"Raise CRM-{ticket} to P1 and assign it to Customer Success",
        # The model repeats the subject; a field that is not changing is left out.
        draft(
            "update_ticket",
            ticket_number=ticket,
            priority="P1",
            assigned_team="Customer Success",
            subject="Schedule a renewal call",
        ),
    )
    approval = reply["approval"]
    assert approval["payload"] == {
        "action": "update_ticket",
        "ticket_id": ticket,
        "expected_version": 1,
        "changes": {"priority": "P1", "assigned_team": "Customer Success"},
    }
    # The approver is shown the ticket as it is now, to compare with the changes.
    assert (approval["ticket"]["priority"], approval["stale"]) == ("P2", False)

    updated = desk.decide(people["admin"], approval["id"]).json()

    assert updated["status"] == "executed"
    assert updated["ticket"]["priority"] == "P1"
    assert (updated["ticket"]["assigned_team"], updated["ticket"]["version"]) == (
        "Customer Success",
        2,
    )
    assert len(desk.tickets()) == 1


def test_an_update_is_refused_if_the_ticket_changed_after_it_was_requested(desk, people, ticket):
    request_id = desk.request(
        people["analyst"],
        f"Raise CRM-{ticket} to P1",
        draft("update_ticket", ticket_number=ticket, priority="P1"),
    )["approval"]["id"]
    desk.db.execute(
        text("UPDATE crm_tickets SET status = 'in_progress' WHERE id = :id"), {"id": ticket}
    )

    assert desk.get(people["manager"], f"/{request_id}").json()["stale"] is True
    approval = desk.decide(people["manager"], request_id).json()

    assert approval["status"] == "failed"
    assert f"CRM-{ticket} has changed since this update was prepared" in approval["failure_reason"]
    assert approval["ticket"]["priority"] == "P2"


def test_an_update_that_changes_nothing_makes_no_request(desk, people, ticket):
    response = desk.ask(
        people["analyst"],
        f"Set CRM-{ticket} to P2",
        draft("update_ticket", ticket_number=ticket, priority="P2"),
    )

    assert f"CRM-{ticket} already has those values" in response.json()["answer"]
    assert response.json()["approval"] is None


# --- a thread that moves on, and a restart ---


def test_a_new_message_in_the_thread_cancels_the_request_that_was_waiting(desk, people):
    first = desk.request(people["analyst"])
    second = desk.ask(
        people["analyst"],
        "Make that P1 instead",
        {**CREATE_DRAFT, "priority": "P1"},
        thread_id=first["thread_id"],
    ).json()

    assert second["approval"]["status"] == "pending"
    assert second["approval"]["id"] != first["approval"]["id"]
    old = desk.decide(people["manager"], first["approval"]["id"])
    assert (old.status_code, old.json()["detail"]) == (409, "This request is already cancelled.")
    assert desk.tickets() == []

    assert desk.decide(people["manager"], second["approval"]["id"]).json()["status"] == "executed"
    assert [ticket["priority"] for ticket in desk.tickets()] == ["P1"]


def test_a_pending_approval_resumes_after_a_restart(desk, people):
    database_url = get_settings().database_url
    thread_key = None
    with open_checkpointer(database_url) as before_restart:
        try:
            desk.graph = build_chat_graph(before_restart)
            reply = desk.request(people["analyst"])
            thread_key = f"{people['analyst'].id}:{reply['thread_id']}"

            # A new pool and graph, as after a restart, find the thread still paused.
            with open_checkpointer(database_url) as after_restart:
                desk.graph = build_chat_graph(after_restart)
                approval = desk.decide(people["manager"], reply["approval"]["id"]).json()
                answer = desk.thread_reply(people["analyst"], reply["thread_id"]).answer
        finally:
            if thread_key:
                before_restart.delete_thread(thread_key)

    assert approval["status"] == "executed"
    assert len(desk.tickets()) == 1
    assert "was created after manager approved" in answer


# --- the audit log ---


def test_every_step_of_an_approved_change_is_audited(desk, people):
    analyst, manager = people["analyst"], people["manager"]
    reply = desk.request(analyst)
    request_id, thread_id = reply["approval"]["id"], reply["thread_id"]
    desk.decide(manager, request_id)
    [ticket] = desk.tickets()

    about = {
        "approval_request_id": request_id,
        "requested_by": str(analyst.id),
        "payload_hash": approvals.payload_hash(CREATE_PAYLOAD),
    }
    assert desk.events() == [
        (
            "approval_requested",
            analyst.id,
            {
                "approval_request_id": request_id,
                "thread_id": thread_id,
                # The exact payload, so the record stands on its own.
                "payload": CREATE_PAYLOAD,
                "payload_hash": about["payload_hash"],
                "model": "fake-llm-v1",
            },
        ),
        ("approval_approved", manager.id, about),
        (
            "tool_call",
            # The approver: the person whose decision released the write.
            manager.id,
            {
                "tool": "crm_create_ticket",
                "arguments": {"approval_id": request_id, "payload": CREATE_PAYLOAD},
                "outcome": "ok",
                "result": {
                    "ticket_id": ticket["id"],
                    "ticket_version": 1,
                    "already_applied": False,
                },
                "thread_id": thread_id,
                "requested_by": str(analyst.id),
            },
        ),
        ("approval_executed", manager.id, about | {"ticket_id": ticket["id"]}),
    ]


def test_a_rejection_is_audited_and_calls_no_tool(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]

    desk.decide(people["admin"], request_id, "reject")

    assert desk.event_types() == ["approval_requested", "approval_rejected"]
    assert desk.events()[-1][1] == people["admin"].id


def test_refused_attempts_to_decide_are_audited(desk, people):
    request_id = desk.request(people["manager"])["approval"]["id"]

    desk.decide(people["manager"], request_id)
    desk.decide(people["analyst"], request_id, "reject")

    refused = [(actor, details) for kind, actor, details in desk.events()[1:]]
    assert desk.event_types() == ["approval_requested"] + ["approval_decision_refused"] * 2
    assert refused == [
        (
            people["manager"].id,
            {
                "approval_request_id": request_id,
                "decision": "approved",
                "reason": "The request is their own.",
            },
        ),
        (
            people["analyst"].id,
            {
                "approval_request_id": request_id,
                "decision": "rejected",
                "reason": "Only a manager or admin can decide.",
            },
        ),
    ]


def test_a_change_the_tool_refuses_is_audited_with_the_reason(desk, people, ticket):
    request_id = desk.request(
        people["analyst"],
        f"Raise CRM-{ticket} to P1",
        draft("update_ticket", ticket_number=ticket, priority="P1"),
    )["approval"]["id"]
    desk.db.execute(
        text("UPDATE crm_tickets SET status = 'in_progress' WHERE id = :id"), {"id": ticket}
    )
    before = len(desk.events())

    desk.decide(people["manager"], request_id)

    kinds = [(kind, details.get("outcome")) for kind, _, details in desk.events()[before:]]
    assert kinds == [
        ("approval_approved", None),
        ("tool_call", "rejected"),
        ("approval_failed", None),
    ]
    reason = desk.events()[-1][2]["reason"]
    assert reason == desk.events()[-2][2]["result"]["reason"]
    assert f"CRM-{ticket} has changed since this update was prepared" in reason


def test_a_tampered_payload_is_audited_as_failed_without_a_tool_call(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]
    desk.db.execute(
        text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
    )
    desk.db.execute(
        text(
            "UPDATE approval_requests SET payload = payload || CAST(:change AS jsonb) "
            "WHERE id = :id"
        ),
        {"id": request_id, "change": '{"priority": "P1"}'},
    )
    desk.db.execute(
        text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
    )

    desk.decide(people["manager"], request_id)

    assert desk.event_types() == ["approval_requested", "approval_approved", "approval_failed"]
    assert desk.events()[-1][2]["reason"] == "The payload is not the one that was approved."


def test_an_unavailable_crm_and_the_retry_are_both_audited(desk, people):
    request_id = desk.request(people["analyst"])["approval"]["id"]
    desk.crm.unavailable = True
    desk.decide(people["manager"], request_id)
    desk.crm.unavailable = False
    desk.decide(people["manager"], request_id)

    calls = [details["outcome"] for kind, _, details in desk.events() if kind == "tool_call"]
    assert calls == ["failed", "ok"]
    # Approved once and executed once, however many times it was tried.
    assert desk.event_types().count("approval_approved") == 1
    assert desk.event_types()[-1] == "approval_executed"


def test_a_cancelled_request_is_audited(desk, people):
    first = desk.request(people["analyst"])

    desk.ask(
        people["analyst"], "Make that P1", {**CREATE_DRAFT, "priority": "P1"}, first["thread_id"]
    )

    assert desk.event_types() == ["approval_requested", "approval_cancelled", "approval_requested"]
    assert desk.events()[1][2]["approval_request_id"] == first["approval"]["id"]


def test_a_draft_that_makes_no_request_writes_no_event(desk, people):
    desk.ask(people["analyst"], "Open a ticket", draft(None, missing="Which account?"))

    assert desk.events() == []
