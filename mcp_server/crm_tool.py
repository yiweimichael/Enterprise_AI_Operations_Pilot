"""Simulated CRM tool: creates or updates tickets only for approved actions.

Two tools, `crm_create_ticket` and `crm_update_ticket`. Each takes the id of an
approval request and the payload that request was approved for. Before writing, the
tool checks for itself that:

- the approval request exists and its status is `approved`;
- the payload it was sent has the same hash as the one that was approved, so the
  arguments cannot be changed between the approval and the call.

The approval request's id is also the idempotency key. A create records it as the
ticket's `creation_key` (unique in the database), and an update as `last_change_key`,
so a repeated call returns the ticket as it is, with `already_applied` set, and
writes nothing. An update names the ticket version it was prepared for and is
refused if the ticket has changed since.

The tool connects as `crm_writer`, a role that can read and write crm_tickets and
read the four approval_requests columns used here, and nothing else.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal, Self

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from config import Settings, get_settings

logger = logging.getLogger(__name__)

CRM_WRITER = "crm_writer"

Priority = Literal["P1", "P2", "P3", "P4"]
Status = Literal["open", "in_progress", "resolved", "closed"]

TICKET_COLUMNS = (
    "id, account_id, subject, description, priority, status, assigned_team, version, "
    "created_at, updated_at"
)


class NewTicket(BaseModel):
    """The payload of a create_ticket request."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["create_ticket"]
    account_id: str = Field(pattern=r"^ACC-\d{4}$")
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(max_length=4000)
    priority: Priority
    assigned_team: str | None = Field(max_length=100)


class TicketChanges(BaseModel):
    """The fields an update sets. A field that is left out is not changed."""

    model_config = ConfigDict(extra="forbid")

    subject: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    priority: Priority | None = None
    status: Status | None = None
    # May be set to null, which unassigns the ticket.
    assigned_team: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _sets_something_valid(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("An update must change at least one field.")
        for name in self.model_fields_set - {"assigned_team"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be set to null.")
        return self


class TicketUpdate(BaseModel):
    """The payload of an update_ticket request."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["update_ticket"]
    ticket_id: int
    # The ticket's version when the update was prepared.
    expected_version: int
    changes: TicketChanges


class Ticket(BaseModel):
    id: int
    account_id: str
    subject: str
    description: str
    priority: Priority
    status: Status
    assigned_team: str | None
    version: int
    created_at: datetime
    updated_at: datetime


class TicketResult(BaseModel):
    ticket: Ticket
    # True when this approval had already been carried out: nothing was written now.
    already_applied: bool


def payload_hash(payload: dict[str, Any]) -> str:
    """SHA-256 of the payload as canonical JSON. Must match the backend's
    app.services.approvals.payload_hash, which computes the approved hash."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def crm_create_ticket(approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
    """Create the ticket that approval request `approval_id` was approved for.

    `payload` must be exactly the approved payload. Calling again with the same
    approval returns the ticket already created, with `already_applied` true.
    """
    with connect(get_settings()) as connection:
        result = apply_create(connection, approval_id, payload)
    logger.info("Create for approval %s: CRM-%d", approval_id, result.ticket.id)
    return result


def crm_update_ticket(approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
    """Apply the ticket update that approval request `approval_id` was approved for.

    `payload` must be exactly the approved payload. The update is refused if the
    ticket has changed since it was prepared. Calling again with the same approval
    returns the ticket as it is, with `already_applied` true.
    """
    with connect(get_settings()) as connection:
        result = apply_update(connection, approval_id, payload)
    logger.info("Update for approval %s: CRM-%d", approval_id, result.ticket.id)
    return result


def apply_create(
    connection: psycopg.Connection, approval_id: uuid.UUID, payload: dict[str, Any]
) -> TicketResult:
    new = _validated(NewTicket, payload)
    by_key = f"SELECT {TICKET_COLUMNS} FROM crm_tickets WHERE creation_key = %s"
    existing = _one(connection, by_key, [approval_id])
    if existing is not None:
        return TicketResult(ticket=Ticket(**existing), already_applied=True)

    _check_approved(connection, approval_id, payload)
    created = _one(
        connection,
        "INSERT INTO crm_tickets "
        "(account_id, subject, description, priority, assigned_team, "
        "creation_key, last_change_key) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) "
        # A concurrent call with the same approval may have inserted first.
        f"ON CONFLICT (creation_key) DO NOTHING RETURNING {TICKET_COLUMNS}",
        [
            new.account_id,
            new.subject,
            new.description,
            new.priority,
            new.assigned_team,
            approval_id,
            approval_id,
        ],
    )
    if created is None:
        existing = _one(connection, by_key, [approval_id])
        return TicketResult(ticket=Ticket(**existing), already_applied=True)
    return TicketResult(ticket=Ticket(**created), already_applied=False)


def apply_update(
    connection: psycopg.Connection, approval_id: uuid.UUID, payload: dict[str, Any]
) -> TicketResult:
    update = _validated(TicketUpdate, payload)
    name = f"CRM-{update.ticket_id}"
    by_id = f"SELECT {TICKET_COLUMNS}, last_change_key FROM crm_tickets WHERE id = %s"
    current = _one(connection, by_id, [update.ticket_id])
    if current is None:
        raise ToolError(f"{name} does not exist.")
    if current.pop("last_change_key") == approval_id:
        return TicketResult(ticket=Ticket(**current), already_applied=True)

    _check_approved(connection, approval_id, payload)
    changes = update.changes.model_dump(exclude_unset=True)
    # Column names come from TicketChanges' own field names, never from the payload.
    assignments = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(column)) for column in changes
    )
    updated = _one(
        connection,
        sql.SQL(
            "UPDATE crm_tickets SET {}, last_change_key = %s "
            "WHERE id = %s AND version = %s RETURNING " + TICKET_COLUMNS
        ).format(assignments),
        [*changes.values(), approval_id, update.ticket_id, update.expected_version],
    )
    if updated is None:
        raise ToolError(
            f"{name} has changed since this update was prepared: it is at version "
            f"{current['version']}, and the update was approved for version "
            f"{update.expected_version}."
        )
    return TicketResult(ticket=Ticket(**updated), already_applied=False)


def _validated[T: BaseModel](model: type[T], payload: dict[str, Any]) -> T:
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in e['loc']) or 'payload'}: {e['msg']}"
            for e in error.errors()
        )
        raise ToolError(f"The payload is not valid: {problems}") from error


def _check_approved(
    connection: psycopg.Connection, approval_id: uuid.UUID, payload: dict[str, Any]
) -> None:
    """Refuses unless approval request `approval_id` is approved, for this payload."""
    request = _one(
        connection,
        "SELECT status, action, payload_hash FROM approval_requests WHERE id = %s",
        [approval_id],
    )
    if request is None:
        raise ToolError(f"There is no approval request {approval_id}.")
    if request["status"] != "approved":
        raise ToolError(f"Approval request {approval_id} is {request['status']}, not approved.")
    same_action = request["action"] == payload.get("action")
    if not same_action or request["payload_hash"] != payload_hash(payload):
        raise ToolError("The payload is not the one that was approved.")


def _one(connection: psycopg.Connection, query, parameters: list[Any]) -> dict[str, Any] | None:
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, parameters)
        return cursor.fetchone()


@contextmanager
def connect(settings: Settings) -> Iterator[psycopg.Connection]:
    """A connection signed in as crm_writer. Commits on success, rolls back on error."""
    options = f"-c statement_timeout={settings.crm_statement_timeout_ms} -c search_path=public"
    with psycopg.connect(
        _writer_url(settings), options=options, connect_timeout=5, application_name="ops-pilot-crm"
    ) as connection:
        yield connection


def _writer_url(settings: Settings) -> str:
    if settings.crm_writer_url is None:
        raise RuntimeError("CRM_WRITER_URL is not set.")
    url = settings.crm_writer_url.get_secret_value()
    # A URL for another user, such as the database owner, could write anything.
    user = conninfo_to_dict(url).get("user")
    if user != CRM_WRITER:
        raise RuntimeError(f"CRM_WRITER_URL must sign in as {CRM_WRITER}, not {user!r}.")
    return url
