"""Audit log: who did what, with what, and what came of it.

Two kinds of event are written to audit_logs, which is append-only:

- `tool_call`: every call to an MCP tool, read-only ones included. The clients the
  endpoints hand to the graph are wrapped (`AuditedAnalyticsClient`,
  `AuditedCrmClient`), so a workflow has no way to call a tool without a record.
- `approval_*`: each step of a ticket change (see app/services/approvals.py):
  requested, cancelled, approved or rejected, a refused attempt to decide, and
  executed or failed.

A tool call's record is written and committed after the call, whether it returned,
was refused, or failed, so it survives a request that goes on to fail. If the
record cannot be written, the error is raised in place of the tool's result: no
result is used without its record. Result rows are not stored, only how many there
were. An approval step's record is committed in the same transaction as the step,
so neither exists without the other.
"""

import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.integrations.mcp_client import (
    ActionRejected,
    AnalyticsClient,
    AnalyticsSchema,
    CrmClient,
    QueryRejected,
    QueryResult,
    TicketResult,
)
from app.models import ApprovalRequest, AuditLog
from app.schemas import CurrentUser, Role

TOOL_CALL = "tool_call"


def record(
    db: Session, actor_id: uuid.UUID | None, event_type: str, details: dict[str, Any]
) -> None:
    """Add an audit event to the session. The caller commits it with the change it
    records."""
    db.add(AuditLog(actor_id=actor_id, event_type=event_type, details=details))


def record_tool_call(
    db: Session,
    actor_id: uuid.UUID | None,
    tool: str,
    arguments: dict[str, Any],
    outcome: str,
    result: dict[str, Any],
    **context: Any,
) -> None:
    """Write and commit the record of one tool call. `context` is added to its details."""
    details = {
        "tool": tool,
        "arguments": arguments,
        # "ok", "rejected" (the tool refused or the database rejected the request),
        # or "failed" (the tool could not be used).
        "outcome": outcome,
        "result": result,
        **context,
    }
    record(db, actor_id, TOOL_CALL, details)
    db.commit()


class AuditedAnalyticsClient:
    """An AnalyticsClient that records every call for one user's request."""

    def __init__(
        self,
        client: AnalyticsClient,
        db: Session,
        user: CurrentUser,
        thread_id: uuid.UUID,
        *,
        model: str,
    ) -> None:
        self._client = client
        self._db = db
        self._user = user
        self._thread_id = thread_id
        self._model = model

    def describe(self, role: Role) -> AnalyticsSchema:
        return self._call(
            "analytics_schema",
            {"role": role},
            lambda: self._client.describe(role),
            lambda schema: {"views": [view.name for view in schema.views]},
        )

    def query(self, sql: str, role: Role) -> QueryResult:
        return self._call(
            "analytics_query",
            {"sql": sql, "role": role},
            lambda: self._client.query(sql, role),
            lambda result: {
                # The statement that ran: the submitted SQL after the tool's checks.
                "sql": result.sql,
                "row_count": result.row_count,
                "truncated": result.truncated,
                "duration_ms": result.duration_ms,
            },
        )

    def _call[T](
        self,
        tool: str,
        arguments: dict[str, Any],
        call: Callable[[], T],
        summarise: Callable[[T], dict[str, Any]],
    ) -> T:
        try:
            result = call()
        except Exception as error:
            outcome = "rejected" if isinstance(error, QueryRejected) else "failed"
            self._record(tool, arguments, outcome, {"reason": str(error)})
            raise
        self._record(tool, arguments, "ok", summarise(result))
        return result

    def _record(
        self, tool: str, arguments: dict[str, Any], outcome: str, result: dict[str, Any]
    ) -> None:
        record_tool_call(
            self._db,
            self._user.id,
            tool,
            arguments,
            outcome,
            result,
            thread_id=str(self._thread_id),
            # The role at the time of the call; the user's role can change later.
            actor_role=self._user.role,
            # The model in use, which wrote the SQL of a query.
            model=self._model,
        )


class AuditedCrmClient:
    """A CrmClient that records every call.

    The actor is the approver of the request being carried out: the person whose
    decision released the write. The requester is in the details. A call for a
    request that does not exist or has no approver is recorded with no actor.
    """

    def __init__(self, client: CrmClient, db: Session) -> None:
        self._client = client
        self._db = db

    def create_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        return self._call("crm_create_ticket", self._client.create_ticket, approval_id, payload)

    def update_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        return self._call("crm_update_ticket", self._client.update_ticket, approval_id, payload)

    def _call(
        self,
        tool: str,
        call: Callable[[uuid.UUID, dict[str, Any]], TicketResult],
        approval_id: uuid.UUID,
        payload: dict[str, Any],
    ) -> TicketResult:
        try:
            result = call(approval_id, payload)
        except Exception as error:
            outcome = "rejected" if isinstance(error, ActionRejected) else "failed"
            self._record(tool, approval_id, payload, outcome, {"reason": str(error)})
            raise
        summary = {
            "ticket_id": result.ticket.id,
            "ticket_version": result.ticket.version,
            "already_applied": result.already_applied,
        }
        self._record(tool, approval_id, payload, "ok", summary)
        return result

    def _record(
        self,
        tool: str,
        approval_id: uuid.UUID,
        payload: dict[str, Any],
        outcome: str,
        result: dict[str, Any],
    ) -> None:
        request = self._db.get(ApprovalRequest, approval_id, populate_existing=True)
        record_tool_call(
            self._db,
            request.approver_id if request else None,
            tool,
            {"approval_id": str(approval_id), "payload": payload},
            outcome,
            result,
            thread_id=str(request.thread_id) if request else None,
            requested_by=str(request.requester_id) if request else None,
        )
