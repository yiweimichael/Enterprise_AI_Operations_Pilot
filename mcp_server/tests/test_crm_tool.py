"""The CRM tool against the real database, as the crm_writer role.

Each test runs in one transaction that is rolled back: the database owner sets up
users, tickets and approval requests, then the test switches to crm_writer and calls
the tool's functions on the same connection. It needs the backend package installed
alongside this one, for the database URL and the backend's hash function.
"""

import json
import uuid
from collections.abc import Iterator

import anyio
import psycopg
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

import crm_tool
from server import mcp

backend_config = pytest.importorskip("app.config")
backend_approvals = pytest.importorskip("app.services.approvals")

CREATE = {
    "action": "create_ticket",
    "account_id": "ACC-1027",
    "subject": "Schedule a renewal call",
    "description": "Usage is down 40% over 60 days.",
    "priority": "P2",
    "assigned_team": "Customer Success",
}


@pytest.fixture
def db(settings) -> Iterator[psycopg.Connection]:
    """A connection as the database owner; everything is rolled back after the test."""
    url = backend_config.get_settings().database_url.replace("+psycopg", "")
    with psycopg.connect(url) as connection:
        try:
            yield connection
        finally:
            connection.rollback()


def scalar(db: psycopg.Connection, query: str, *parameters):
    return db.execute(query, parameters).fetchone()[0]


def user(db: psycopg.Connection, role: str) -> uuid.UUID:
    return scalar(
        db,
        "INSERT INTO users (email, display_name, role) VALUES (%s, %s, %s) RETURNING id",
        f"{role}-{uuid.uuid4()}@example.com",
        role,
        role,
    )


def request(db: psycopg.Connection, payload: dict, status: str = "approved") -> uuid.UUID:
    """An approval request for `payload`, moved to `status` by a manager."""
    request_id = scalar(
        db,
        "INSERT INTO approval_requests "
        "(requester_id, thread_id, action, ticket_id, payload, payload_hash) "
        "VALUES (%s, gen_random_uuid(), %s, %s, %s, %s) RETURNING id",
        user(db, "analyst"),
        payload["action"],
        payload.get("ticket_id"),
        json.dumps(payload),
        crm_tool.payload_hash(payload),
    )
    if status != "pending":
        db.execute(
            "UPDATE approval_requests SET status = %s, approver_id = %s, decided_at = now() "
            "WHERE id = %s",
            ["approved" if status == "executed" else status, user(db, "manager"), request_id],
        )
    if status == "executed":
        db.execute(
            "UPDATE approval_requests SET status = 'executed', executed_at = now() WHERE id = %s",
            [request_id],
        )
    return request_id


def as_writer(db: psycopg.Connection) -> psycopg.Connection:
    db.execute("SET LOCAL ROLE crm_writer")
    return db


def ticket_count(db: psycopg.Connection) -> int:
    return scalar(db, "SELECT count(*) FROM crm_tickets")


def update_payload(ticket_id: int, version: int = 1, **changes) -> dict:
    return {
        "action": "update_ticket",
        "ticket_id": ticket_id,
        "expected_version": version,
        "changes": changes or {"priority": "P1"},
    }


@pytest.fixture
def ticket(db) -> int:
    """A ticket created by an approved request."""
    return crm_tool.apply_create(db, request(db, CREATE), CREATE).ticket.id


# --- create ---


def test_an_approved_request_creates_its_ticket(db):
    approval = request(db, CREATE)

    result = crm_tool.apply_create(as_writer(db), approval, CREATE)

    assert not result.already_applied
    assert result.ticket.id >= 1001
    assert (result.ticket.status, result.ticket.version) == ("open", 1)
    assert result.ticket.model_dump(include=set(CREATE) - {"action"}) == {
        key: value for key, value in CREATE.items() if key != "action"
    }


def test_calling_create_again_returns_the_same_ticket_and_writes_nothing(db):
    approval = request(db, CREATE)
    before = ticket_count(db)
    first = crm_tool.apply_create(as_writer(db), approval, CREATE)

    second = crm_tool.apply_create(db, approval, CREATE)

    assert second.already_applied
    assert second.ticket == first.ticket
    assert ticket_count(db) == before + 1


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_a_request_that_is_not_approved_creates_nothing(db, status):
    approval = request(db, CREATE, status)
    before = ticket_count(db)

    with pytest.raises(ToolError, match=f"is {status}, not approved"):
        crm_tool.apply_create(as_writer(db), approval, CREATE)

    assert ticket_count(db) == before


def test_an_unknown_approval_creates_nothing(db):
    with pytest.raises(ToolError, match="There is no approval request"):
        crm_tool.apply_create(as_writer(db), uuid.uuid4(), CREATE)


@pytest.mark.parametrize(
    "change",
    [{"priority": "P1"}, {"subject": "Schedule a renewal call."}, {"account_id": "ACC-1004"}],
    ids=["priority", "subject", "account"],
)
def test_a_payload_that_differs_from_the_approved_one_is_refused(db, change):
    approval = request(db, CREATE)
    before = ticket_count(db)

    with pytest.raises(ToolError, match="not the one that was approved"):
        crm_tool.apply_create(as_writer(db), approval, {**CREATE, **change})

    assert ticket_count(db) == before


def test_an_approval_for_an_update_cannot_be_used_to_create(db, ticket):
    approval = request(db, update_payload(ticket))

    with pytest.raises(ToolError, match="not the one that was approved"):
        crm_tool.apply_create(as_writer(db), approval, CREATE)


@pytest.mark.parametrize(
    "payload, problem",
    [
        ({**CREATE, "priority": "P9"}, "priority"),
        ({**CREATE, "account_id": "1027"}, "account_id"),
        ({**CREATE, "owner": "me"}, "owner"),
        ({key: value for key, value in CREATE.items() if key != "subject"}, "subject"),
    ],
    ids=["unknown-priority", "malformed-account", "extra-field", "missing-subject"],
)
def test_an_invalid_payload_is_refused_before_anything_is_read(db, payload, problem):
    with pytest.raises(ToolError, match=f"The payload is not valid: {problem}"):
        crm_tool.apply_create(as_writer(db), uuid.uuid4(), payload)


# --- update ---


def test_an_approved_update_changes_only_its_fields_and_raises_the_version(db, ticket):
    payload = update_payload(ticket, priority="P1", assigned_team=None)
    approval = request(db, payload)

    result = crm_tool.apply_update(as_writer(db), approval, payload)

    assert not result.already_applied
    assert (result.ticket.priority, result.ticket.assigned_team) == ("P1", None)
    assert (result.ticket.subject, result.ticket.version) == (CREATE["subject"], 2)


def test_calling_update_again_does_not_apply_it_twice(db, ticket):
    payload = update_payload(ticket)
    approval = request(db, payload)
    crm_tool.apply_update(as_writer(db), approval, payload)

    again = crm_tool.apply_update(db, approval, payload)

    assert again.already_applied
    assert again.ticket.version == 2


def test_an_update_prepared_for_an_older_version_is_refused(db, ticket):
    db.execute("UPDATE crm_tickets SET status = 'in_progress' WHERE id = %s", [ticket])
    payload = update_payload(ticket, version=1)
    approval = request(db, payload)

    with pytest.raises(ToolError, match=f"CRM-{ticket} has changed .* version 2, .* version 1"):
        crm_tool.apply_update(as_writer(db), approval, payload)

    assert scalar(db, "SELECT priority FROM crm_tickets WHERE id = %s", ticket) == "P2"


def test_an_update_needs_an_approved_request_for_the_same_payload(db, ticket):
    pending = request(db, update_payload(ticket), "pending")
    approved = request(db, update_payload(ticket))
    as_writer(db)

    with pytest.raises(ToolError, match="is pending, not approved"):
        crm_tool.apply_update(db, pending, update_payload(ticket))
    with pytest.raises(ToolError, match="not the one that was approved"):
        crm_tool.apply_update(db, approved, update_payload(ticket, priority="P1", status="closed"))
    assert scalar(db, "SELECT version FROM crm_tickets WHERE id = %s", ticket) == 1


def test_an_update_of_a_ticket_that_does_not_exist_is_refused(db):
    with pytest.raises(ToolError, match="CRM-999999 does not exist"):
        crm_tool.apply_update(as_writer(db), uuid.uuid4(), update_payload(999999))


@pytest.mark.parametrize(
    "changes, problem",
    [({}, "at least one field"), ({"priority": None}, "priority cannot be set to null")],
    ids=["no-changes", "null-priority"],
)
def test_an_update_must_change_something_valid(db, ticket, changes, problem):
    payload = {**update_payload(ticket), "changes": changes}

    with pytest.raises(ToolError, match=problem):
        crm_tool.apply_update(as_writer(db), uuid.uuid4(), payload)


# --- the role ---


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM crm_tickets",
        "TRUNCATE crm_tickets",
        "UPDATE approval_requests SET status = 'approved'",
        "INSERT INTO approval_requests (requester_id) VALUES (gen_random_uuid())",
        "SELECT payload FROM approval_requests",
        "SELECT requester_id FROM approval_requests",
        "SELECT * FROM users",
        "SELECT * FROM audit_logs",
        "INSERT INTO audit_logs (event_type) VALUES ('forged')",
        "SELECT * FROM analytics.accounts",
        "CREATE TABLE public.scratch (id int)",
    ],
)
def test_the_role_can_do_nothing_but_read_and_write_tickets(db, statement):
    as_writer(db)

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db.execute(statement)


def test_the_tool_signs_in_as_the_role(settings):
    with crm_tool.connect(settings) as connection:
        assert connection.execute("SELECT current_user").fetchone()[0] == "crm_writer"


def test_a_url_for_another_user_is_refused(settings):
    owner_url = settings.crm_writer_url.get_secret_value().replace("crm_writer:", "copilot:")
    wrong = settings.model_copy(update={"crm_writer_url": type(settings.crm_writer_url)(owner_url)})

    with pytest.raises(RuntimeError, match="must sign in as crm_writer"):
        with crm_tool.connect(wrong):
            pass


# --- the server and the backend ---


def test_the_crm_tools_are_registered():
    async def list_tools():
        async with Client(mcp) as client:
            return (await client.list_tools()).tools

    names = {tool.name for tool in anyio.run(list_tools)}

    assert {"crm_create_ticket", "crm_update_ticket"} <= names


@pytest.mark.parametrize("payload", [CREATE, update_payload(1001, 3, assigned_team=None)])
def test_the_tool_and_the_backend_compute_the_same_hash(payload):
    assert crm_tool.payload_hash(payload) == backend_approvals.payload_hash(payload)
