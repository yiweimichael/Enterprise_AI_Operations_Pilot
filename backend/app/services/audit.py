"""Audit log of tool calls: who called which tool, with what, and what came of it.

Every tool call is recorded, read-only ones included. `AuditedAnalyticsClient` wraps
the analytics client the chat endpoint hands to the graph, so a workflow has no way
to call the tool without a record being written.

A record is written and committed after the call, whether it returned, was refused,
or failed, so it survives a request that goes on to fail. If the record cannot be
written, the error is raised in place of the tool's result: no result is used
without its record. Result rows are not stored, only how many there were.
"""

import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.integrations.mcp_client import (
    AnalyticsClient,
    AnalyticsSchema,
    QueryRejected,
    QueryResult,
)
from app.models import AuditLog
from app.schemas import CurrentUser, Role

TOOL_CALL = "tool_call"


def record_tool_call(
    db: Session,
    user: CurrentUser,
    thread_id: uuid.UUID,
    tool: str,
    arguments: dict[str, Any],
    outcome: str,
    result: dict[str, Any],
) -> None:
    details = {
        "tool": tool,
        "arguments": arguments,
        # "ok", "rejected" (the tool refused or the database rejected the request),
        # or "failed" (the tool could not be used).
        "outcome": outcome,
        "result": result,
        "thread_id": str(thread_id),
        # The role at the time of the call; the user's role can change later.
        "actor_role": user.role,
    }
    db.add(AuditLog(actor_id=user.id, event_type=TOOL_CALL, details=details))
    db.commit()


class AuditedAnalyticsClient:
    """An AnalyticsClient that records every call for one user's request."""

    def __init__(
        self, client: AnalyticsClient, db: Session, user: CurrentUser, thread_id: uuid.UUID
    ) -> None:
        self._client = client
        self._db = db
        self._user = user
        self._thread_id = thread_id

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
        record_tool_call(self._db, self._user, self._thread_id, tool, arguments, outcome, result)
