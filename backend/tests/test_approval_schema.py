"""Database rules for CRM tickets and approval requests (migration 0005), independent
of application code."""

import uuid

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError, IntegrityError

HASH = "a" * 64
DECIDE = "status = :status, approver_id = :approver, decided_at = now()"


def insert_user(db: Connection, role: str) -> uuid.UUID:
    return db.execute(
        text(
            "INSERT INTO users (email, display_name, role) "
            "VALUES (:email, :role, :role) RETURNING id"
        ),
        {"email": f"{role}-{uuid.uuid4()}@example.com", "role": role},
    ).scalar_one()


def insert_ticket(db: Connection, **columns) -> int:
    values = {"account_id": "ACC-1004", "subject": "Renewal call", "priority": "P3", **columns}
    names = ", ".join(values)
    params = ", ".join(f":{name}" for name in values)
    return db.execute(
        text(f"INSERT INTO crm_tickets ({names}) VALUES ({params}) RETURNING id"), values
    ).scalar_one()


def insert_request(db: Connection, requester: uuid.UUID, **columns) -> uuid.UUID:
    values = {
        "requester_id": requester,
        "thread_id": uuid.uuid4(),
        "action": "create_ticket",
        "payload": '{"subject": "Renewal call"}',
        "payload_hash": HASH,
        **columns,
    }
    names = ", ".join(values)
    params = ", ".join(f"CAST(:{n} AS jsonb)" if n == "payload" else f":{n}" for n in values)
    return db.execute(
        text(f"INSERT INTO approval_requests ({names}) VALUES ({params}) RETURNING id"), values
    ).scalar_one()


def decide(db: Connection, request: uuid.UUID, approver: uuid.UUID, status: str = "approved"):
    db.execute(
        text(f"UPDATE approval_requests SET {DECIDE} WHERE id = :id"),
        {"status": status, "approver": approver, "id": request},
    )


def finish(db: Connection, request: uuid.UUID, status: str = "executed"):
    db.execute(
        text(
            "UPDATE approval_requests SET status = :status, executed_at = now(), "
            "failure_reason = :reason WHERE id = :id"
        ),
        {"status": status, "id": request, "reason": "Refused" if status == "failed" else None},
    )


def status_of(db: Connection, request: uuid.UUID) -> str:
    return db.execute(
        text("SELECT status FROM approval_requests WHERE id = :id"), {"id": request}
    ).scalar_one()


@pytest.fixture
def people(db) -> dict[str, uuid.UUID]:
    return {role: insert_user(db, role) for role in ("analyst", "manager", "admin")}


# --- crm_tickets ---


def test_ticket_ids_start_at_1001_and_new_tickets_are_open_at_version_1(db):
    ticket = insert_ticket(db)

    row = db.execute(
        text("SELECT status, version FROM crm_tickets WHERE id = :id"), {"id": ticket}
    ).one()
    assert ticket >= 1001
    assert tuple(row) == ("open", 1)


def test_every_ticket_update_raises_the_version_whatever_the_statement_sets(db):
    ticket = insert_ticket(db)

    db.execute(
        text("UPDATE crm_tickets SET priority = 'P1', version = 1 WHERE id = :id"), {"id": ticket}
    )
    db.execute(
        text("UPDATE crm_tickets SET status = 'resolved', version = 99 WHERE id = :id"),
        {"id": ticket},
    )

    version = db.execute(
        text("SELECT version FROM crm_tickets WHERE id = :id"), {"id": ticket}
    ).scalar_one()
    assert version == 3


def test_a_creation_key_makes_at_most_one_ticket_and_cannot_be_changed(db):
    key = uuid.uuid4()
    ticket = insert_ticket(db, creation_key=key)

    db.execute(
        text("UPDATE crm_tickets SET creation_key = :other WHERE id = :id"),
        {"other": uuid.uuid4(), "id": ticket},
    )

    with pytest.raises(IntegrityError, match="creation_key"):
        insert_ticket(db, creation_key=key)


@pytest.mark.parametrize(
    "columns",
    [{"priority": "P5"}, {"status": "deleted"}, {"subject": "   "}],
    ids=["unknown-priority", "unknown-status", "blank-subject"],
)
def test_tickets_reject_invalid_values(db, columns):
    with pytest.raises(IntegrityError):
        insert_ticket(db, **columns)


# --- approval_requests: who decides ---


def test_a_request_must_start_as_pending(db, people):
    with pytest.raises(DBAPIError, match="must start as pending"):
        insert_request(db, people["analyst"], status="approved", approver_id=people["manager"])


@pytest.mark.parametrize("requester", ["analyst", "manager", "admin"])
@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_no_one_can_decide_their_own_request(db, people, requester, status):
    request = insert_request(db, people[requester])

    with pytest.raises(DBAPIError, match="no_self_approval|only a manager or admin"):
        decide(db, request, people[requester], status)


def test_an_analyst_cannot_decide_someone_elses_request(db, people):
    request = insert_request(db, people["manager"])

    with pytest.raises(DBAPIError, match="only a manager or admin can decide"):
        decide(db, request, people["analyst"])


@pytest.mark.parametrize("approver", ["manager", "admin"])
def test_a_manager_or_admin_can_decide_another_persons_request(db, people, approver):
    request = insert_request(db, people["analyst"])

    decide(db, request, people[approver])

    assert status_of(db, request) == "approved"


def test_a_decision_needs_its_approver_and_time(db, people):
    request = insert_request(db, people["analyst"])

    with pytest.raises(IntegrityError, match="ck_approval_requests_decision"):
        db.execute(
            text("UPDATE approval_requests SET status = 'approved' WHERE id = :id"),
            {"id": request},
        )


# --- approval_requests: what was requested is frozen ---


@pytest.mark.parametrize(
    "change",
    [
        'payload = \'{"subject": "Something else"}\'',
        f"payload_hash = '{'b' * 64}'",
        "action = 'update_ticket', ticket_id = :ticket",
        "requester_id = :other",
        "thread_id = gen_random_uuid()",
        "created_at = now() - interval '1 day'",
    ],
    ids=["payload", "hash", "action-and-ticket", "requester", "thread", "created-at"],
)
@pytest.mark.parametrize("decided", [False, True], ids=["pending", "approved"])
def test_what_was_requested_cannot_be_changed(db, people, change, decided):
    request = insert_request(db, people["analyst"])
    params = {"id": request, "ticket": insert_ticket(db), "other": people["admin"]}
    if decided:
        decide(db, request, people["manager"])

    with pytest.raises(DBAPIError, match="what was requested cannot be changed"):
        db.execute(
            text(f"UPDATE approval_requests SET {change} WHERE id = :id"),
            {name: value for name, value in params.items() if f":{name}" in change or name == "id"},
        )


def test_an_update_request_names_its_ticket_and_a_create_request_does_not(db, people):
    ticket = insert_ticket(db)
    insert_request(db, people["analyst"], action="update_ticket", ticket_id=ticket)

    for columns in ({"action": "update_ticket"}, {"action": "create_ticket", "ticket_id": ticket}):
        with pytest.raises(IntegrityError, match="ck_approval_requests_ticket"), db.begin_nested():
            insert_request(db, people["analyst"], **columns)


@pytest.mark.parametrize(
    "columns",
    [{"payload": "[1, 2]"}, {"payload_hash": "not-a-hash"}, {"action": "delete_ticket"}],
    ids=["payload-not-an-object", "malformed-hash", "unknown-action"],
)
def test_requests_reject_invalid_values(db, people, columns):
    with pytest.raises(IntegrityError):
        insert_request(db, people["analyst"], **columns)


# --- approval_requests: status only moves forward ---


def test_a_request_moves_from_pending_to_approved_to_executed(db, people):
    request = insert_request(db, people["analyst"])

    decide(db, request, people["manager"])
    finish(db, request)

    assert status_of(db, request) == "executed"


def test_a_pending_request_cannot_be_executed(db, people):
    request = insert_request(db, people["analyst"])

    with pytest.raises(DBAPIError, match="status cannot change from pending to executed"):
        db.execute(
            text(f"UPDATE approval_requests SET {DECIDE}, executed_at = now() WHERE id = :id"),
            {"status": "executed", "approver": people["manager"], "id": request},
        )


@pytest.mark.parametrize("decision", ["rejected", "cancelled"])
def test_a_rejected_or_cancelled_request_cannot_be_approved_or_executed(db, people, decision):
    request = insert_request(db, people["analyst"])
    if decision == "cancelled":
        db.execute(
            text("UPDATE approval_requests SET status = 'cancelled' WHERE id = :id"),
            {"id": request},
        )
    else:
        decide(db, request, people["manager"], "rejected")

    with pytest.raises(DBAPIError, match=f"status cannot change from {decision} to approved"):
        with db.begin_nested():
            decide(db, request, people["admin"])
    with pytest.raises(DBAPIError, match=f"status cannot change from {decision} to executed"):
        finish(db, request)


def test_an_executed_request_cannot_be_executed_again(db, people):
    request = insert_request(db, people["analyst"])
    decide(db, request, people["manager"])
    finish(db, request)

    with pytest.raises(DBAPIError, match="status cannot change from executed to executed"):
        finish(db, request)


def test_an_approval_cannot_be_reversed_or_taken_over(db, people):
    request = insert_request(db, people["analyst"])
    decide(db, request, people["manager"])

    with pytest.raises(DBAPIError, match="status cannot change from approved to rejected"):
        with db.begin_nested():
            decide(db, request, people["manager"], "rejected")
    with pytest.raises(DBAPIError, match="a decision cannot be changed"):
        db.execute(
            text(
                "UPDATE approval_requests SET status = 'executed', executed_at = now(), "
                "approver_id = :approver WHERE id = :id"
            ),
            {"approver": people["admin"], "id": request},
        )


@pytest.mark.parametrize(
    "statement", ["DELETE FROM approval_requests", "TRUNCATE approval_requests"]
)
def test_requests_cannot_be_deleted(db, people, statement):
    insert_request(db, people["analyst"])

    with pytest.raises(DBAPIError, match="is not allowed"):
        db.execute(text(statement))
