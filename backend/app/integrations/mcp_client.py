"""Clients for the MCP server's analytics and CRM tools.

The CRM workflow sends an approved ticket change to the CRM tools, with the id of
its approval request; the tools check that approval themselves (see
mcp_server/crm_tool.py).

The analytics workflow asks the model for SQL and sends it here. The MCP server
checks the SQL and runs it as a read-only database role chosen from the `role`
argument, so `role` must always be the signed-in user's role from the session
(CurrentUser.role), never a value the user or the model supplied.

Like the model and the embedder, the tools sit behind a small interface
(AnalyticsClient), so workflows and their tests do not depend on a running server.
Calls are synchronous, to match the rest of the backend: each opens a connection to
the MCP server, makes one tool call, and closes it. Call them from sync code only.
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from typing import Any, Protocol

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.schemas import Role, Ticket


class AnalyticsError(RuntimeError):
    """An analytics tool call did not return a result."""


class QueryRejected(AnalyticsError):
    """The MCP server refused the SQL, or the database rejected or stopped it.

    The message says why in terms of the SQL (for example "Only SELECT statements
    are allowed."), so it can be given back to the model to correct the query.
    """


class AnalyticsUnavailable(AnalyticsError):
    """The MCP server could not be reached, refused the caller, or failed.

    Nothing was wrong with the SQL, so retrying with different SQL will not help.
    """


class ViewColumn(BaseModel):
    name: str
    type: str
    description: str | None


class AnalyticsView(BaseModel):
    # Schema-qualified, as it should be written in SQL.
    name: str
    description: str | None
    columns: list[ViewColumn]


class AnalyticsSchema(BaseModel):
    """The views a role may query, and the dataset's dates."""

    # The date that stands in for today: "last month" is the month before it.
    as_of_date: date
    window_start: date
    views: list[AnalyticsView]


class ResultColumn(BaseModel):
    name: str
    type: str


class QueryResult(BaseModel):
    # The statement the server ran: the submitted SQL after its checks.
    sql: str
    columns: list[ResultColumn]
    # One list per row, in column order. Dates and times are ISO 8601 strings.
    rows: list[list[Any]]
    row_count: int
    # True when the query matched more rows than the server's limit.
    truncated: bool
    duration_ms: int


class AnalyticsClient(Protocol):
    def describe(self, role: Role) -> AnalyticsSchema:
        """The analytics views `role` may query."""
        ...

    def query(self, sql: str, role: Role) -> QueryResult:
        """The rows of one read-only SELECT, run with `role`'s access.

        Raises QueryRejected if the SQL is refused or fails, and AnalyticsUnavailable
        if the server cannot be used.
        """
        ...


class _MCPToolCaller:
    """Calls one tool of the MCP server per connection, over streamable HTTP.

    `server` is the MCP endpoint's URL. Tests may pass an MCPServer instead, which
    is then called in-process with no network and no token.
    """

    # What the service is called in error messages, and the errors to raise.
    _service: str
    _rejected: type[Exception]
    _unavailable: type[Exception]

    def __init__(
        self, server: str | MCPServer, auth_token: str | None = None, timeout_seconds: float = 30.0
    ) -> None:
        self._server = server
        self._auth_token = auth_token
        self._timeout_seconds = timeout_seconds

    def _call[T: BaseModel](self, tool: str, arguments: dict[str, Any], result_type: type[T]) -> T:
        try:
            result = anyio.run(self._call_tool, tool, arguments)
        except Exception as error:
            # Connection refused, a timeout, a 401 for a wrong token, a protocol error.
            raise self._unavailable(
                f"The {self._service} service could not be reached ({_describe(error)})."
            ) from error

        if result.is_error:
            message = "".join(block.text for block in result.content if block.type == "text")
            # The SDK reports a failure the tool raised on purpose as
            # "Error executing tool <name>: <reason>", and a crash as the prefix alone.
            prefix = f"Error executing tool {tool}: "
            if message.startswith(prefix):
                raise self._rejected(message.removeprefix(prefix))
            raise self._unavailable(f"The {self._service} service failed to handle the request.")
        try:
            return result_type.model_validate(result.structured_content)
        except ValidationError as error:
            raise self._unavailable(
                f"The {self._service} service returned an unexpected {tool} result."
            ) from error

    async def _call_tool(self, tool: str, arguments: dict[str, Any]):
        async with self._connect() as client:
            return await client.call_tool(
                tool, arguments, read_timeout_seconds=self._timeout_seconds
            )

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[Client]:
        if isinstance(self._server, MCPServer):
            async with Client(self._server) as client:
                yield client
            return
        headers = {"Authorization": f"Bearer {self._auth_token}"} if self._auth_token else {}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=self._timeout_seconds) as http_client,
            Client(streamable_http_client(self._server, http_client=http_client)) as client,
        ):
            yield client


class MCPAnalyticsClient(_MCPToolCaller):
    """The analytics tools of the MCP server."""

    _service = "analytics"
    _rejected = QueryRejected
    _unavailable = AnalyticsUnavailable

    def describe(self, role: Role) -> AnalyticsSchema:
        return self._call("analytics_schema", {"role": role}, AnalyticsSchema)

    def query(self, sql: str, role: Role) -> QueryResult:
        return self._call("analytics_query", {"sql": sql, "role": role}, QueryResult)


class CrmError(RuntimeError):
    """A CRM tool call did not write a ticket."""


class ActionRejected(CrmError):
    """The CRM tool refused the action: it was not approved, its payload is not the
    approved one, or the ticket has changed since. Trying again will not help."""


class CrmUnavailable(CrmError):
    """The MCP server could not be reached, refused the caller, or failed. The action
    may be tried again: the tool applies an approval at most once."""


class TicketResult(BaseModel):
    ticket: Ticket
    # True when the approval had already been carried out: nothing was written now.
    already_applied: bool


class CrmClient(Protocol):
    def create_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        """Create the ticket approval request `approval_id` was approved for.

        `payload` is the approved payload; the tool checks both for itself. Raises
        ActionRejected if it refuses, and CrmUnavailable if it cannot be used.
        """
        ...

    def update_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        """Apply the ticket update approval request `approval_id` was approved for."""
        ...


class MCPCrmClient(_MCPToolCaller):
    """The CRM tools of the MCP server."""

    _service = "CRM"
    _rejected = ActionRejected
    _unavailable = CrmUnavailable

    def create_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        return self._call("crm_create_ticket", _crm_arguments(approval_id, payload), TicketResult)

    def update_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        return self._call("crm_update_ticket", _crm_arguments(approval_id, payload), TicketResult)


def _crm_arguments(approval_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    return {"approval_id": str(approval_id), "payload": payload}


class UnconfiguredCrmClient:
    """Stands in when the MCP server's settings are missing: every call says so."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def create_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        raise CrmUnavailable(self._reason)

    def update_ticket(self, approval_id: uuid.UUID, payload: dict[str, Any]) -> TicketResult:
        raise CrmUnavailable(self._reason)


class UnconfiguredAnalyticsClient:
    """Stands in when the MCP server's settings are missing: every call says so.

    The chat can then still answer from documents, and only an analytics question fails.
    """

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def describe(self, role: Role) -> AnalyticsSchema:
        raise AnalyticsUnavailable(self._reason)

    def query(self, sql: str, role: Role) -> QueryResult:
        raise AnalyticsUnavailable(self._reason)


class FakeAnalyticsClient:
    """A scripted analytics service for tests: no MCP server, no database.

    `describe` returns `schema`. `query` returns `results` in order, and raises one
    that is an AnalyticsError instead. Every call is kept in `calls` for assertions.
    """

    def __init__(
        self, schema: AnalyticsSchema, results: Sequence[QueryResult | AnalyticsError] = ()
    ) -> None:
        self._schema = schema
        self._results = list(results)
        self.calls: list[tuple[str, ...]] = []

    def describe(self, role: Role) -> AnalyticsSchema:
        self.calls.append(("describe", role))
        return self._schema

    def query(self, sql: str, role: Role) -> QueryResult:
        self.calls.append(("query", sql, role))
        if not self._results:
            raise AssertionError("FakeAnalyticsClient ran out of scripted results.")
        result = self._results.pop(0)
        if isinstance(result, AnalyticsError):
            raise result
        return result


def _describe(error: BaseException) -> str:
    """The type of the underlying error, for the logs.

    The SDK runs its transport in a task group, so the real error usually arrives
    wrapped in an ExceptionGroup. A refused token arrives as a plain MCPError: the
    SDK does not pass the HTTP status on.
    """
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return type(error).__name__


def get_analytics_client(settings: Settings) -> AnalyticsClient:
    # An empty value counts as missing: .env.example ships with `MCP_AUTH_TOKEN=`.
    token = settings.mcp_auth_token.get_secret_value() if settings.mcp_auth_token else ""
    if not token:
        raise ValueError(
            "MCP_AUTH_TOKEN is not set. Add the secret shared with the MCP server to .env."
        )
    return MCPAnalyticsClient(settings.mcp_server_url, token)


def get_crm_client(settings: Settings) -> CrmClient:
    token = settings.mcp_auth_token.get_secret_value() if settings.mcp_auth_token else ""
    if not token:
        raise ValueError(
            "MCP_AUTH_TOKEN is not set. Add the secret shared with the MCP server to .env."
        )
    return MCPCrmClient(settings.mcp_server_url, token)
