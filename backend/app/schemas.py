"""Pydantic request and response models shared with the frontend via OpenAPI."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Role = Literal["analyst", "manager", "admin"]
# The models the chat offers. The browser sends one of these names, never a model ID;
# app/chat.py maps each to its model.
ModelChoice = Literal["opus", "sonnet", "haiku"]


class LoginRequest(BaseModel):
    email: str
    # Bounded so a huge password cannot make hashing expensive.
    password: str = Field(max_length=256)


class CurrentUser(BaseModel):
    """The signed-in user, as carried in the session token."""

    id: uuid.UUID
    email: str
    display_name: str
    role: Role


class Citation(BaseModel):
    """A cited document chunk and its exact location in the source file."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    source: str
    section: str | None
    page: int | None
    # Character offsets into the source file: file_text[start_char:end_char] == content.
    start_char: int
    end_char: int
    content: str


class Passage(Citation):
    """A retrieved document chunk, with how closely it matched the query."""

    # Cosine similarity to the query, from -1 to 1; higher is closer.
    similarity: float


class Claim(BaseModel):
    """One statement in an answer and the retrieved passages that support it."""

    text: str
    # Every id is a chunk that was retrieved for this question and readable by the user.
    chunk_ids: list[uuid.UUID]


class CitedAnswer(BaseModel):
    answer: str
    claims: list[Claim]
    # True when no authorized passage supports an answer; `claims` is then empty.
    insufficient_evidence: bool


class ChatRequest(BaseModel):
    # Bounded so one request cannot send an arbitrarily large prompt to the model.
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    # The conversation to continue, from an earlier ChatResponse; omit it to start one.
    # Threads belong to the signed-in user: another user's thread_id starts a new thread.
    thread_id: uuid.UUID | None = None
    # The model that answers this message; omit it for the configured default
    # (LLM_MODEL). Each message may use a different one.
    model: ModelChoice | None = None


class TableColumn(BaseModel):
    name: str
    # The PostgreSQL type, for example "bigint", "numeric", "date" or "text[]".
    type: str


class ResultTable(BaseModel):
    """The rows an analytics answer was written from, and the query that returned them."""

    # The statement that ran, after the analytics tool's checks.
    sql: str
    columns: list[TableColumn]
    # One list per row, in column order. A value is a string, number, boolean, null,
    # or a list of those; dates and times are ISO 8601 strings.
    rows: list[list[Any]]
    # True when the query matched more rows than were returned.
    truncated: bool


TicketPriority = Literal["P1", "P2", "P3", "P4"]
TicketStatus = Literal["open", "in_progress", "resolved", "closed"]
ApprovalStatus = Literal["pending", "approved", "rejected", "cancelled", "executed", "failed"]

_Subject = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
_Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
_Team = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class CreateTicketAction(BaseModel):
    """A proposed new CRM ticket. Its JSON form is the payload that is approved."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["create_ticket"] = "create_ticket"
    # A customer account id, as shown in analytics results.
    account_id: Annotated[str, StringConstraints(pattern=r"^ACC-\d{4}$")]
    subject: _Subject
    description: _Description = ""
    priority: TicketPriority
    assigned_team: _Team | None = None


class TicketChanges(BaseModel):
    """The fields an update sets. A field that is left out is not changed."""

    model_config = ConfigDict(extra="forbid")

    subject: _Subject | None = None
    description: _Description | None = None
    priority: TicketPriority | None = None
    status: TicketStatus | None = None
    # May be set to null, which unassigns the ticket.
    assigned_team: _Team | None = None

    @model_validator(mode="after")
    def _sets_something_valid(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("An update must change at least one field.")
        for name in self.model_fields_set - {"assigned_team"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be set to null.")
        return self


class UpdateTicketAction(BaseModel):
    """A proposed change to an existing CRM ticket."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["update_ticket"] = "update_ticket"
    ticket_id: int
    # The ticket's version when the change was drafted. The update is refused if the
    # ticket has changed since, because the approver saw a different "before".
    expected_version: int
    changes: TicketChanges


TicketAction = CreateTicketAction | UpdateTicketAction


class Ticket(BaseModel):
    """A ticket in the simulated CRM, shown to users as CRM-<id>."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: str
    subject: str
    description: str
    priority: TicketPriority
    status: TicketStatus
    assigned_team: str | None
    version: int
    created_at: datetime
    updated_at: datetime


class UserSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    display_name: str
    role: Role


class Approval(BaseModel):
    """An approval request: a proposed ticket change and what was decided about it."""

    id: uuid.UUID
    action: Literal["create_ticket", "update_ticket"]
    status: ApprovalStatus
    # Exactly what will be, or was, sent to the CRM tool. It never changes.
    payload: dict[str, Any]
    payload_hash: str
    requester: UserSummary
    approver: UserSummary | None
    created_at: datetime
    decided_at: datetime | None
    executed_at: datetime | None
    failure_reason: str | None
    # For an update: the ticket as it is now. For a create that ran: the new ticket.
    ticket: Ticket | None
    # True for an undecided or unexecuted update whose ticket has changed since the
    # request was made. It would be refused if executed.
    stale: bool
    # Whether the signed-in user may approve or reject it: a manager or admin, and
    # not the requester.
    can_decide: bool


class ReportStatement(BaseModel):
    """One checked statement in a report."""

    text: str
    # Passages that support it, each retrieved for this report and readable by the user.
    chunk_ids: list[uuid.UUID]
    # True when its figures come from the report's query result (the reply's `table`).
    # Each figure it states was found in that result, or in its quotes.
    from_table: bool


class ReportSection(BaseModel):
    heading: str
    statements: list[ReportStatement]


class Report(BaseModel):
    """A stakeholder report: sections of statements, each backed by cited passages,
    the query result, or both."""

    # The title and each heading use only words of the statements under them, plus
    # plain label words; the backend replaces one that says more with a plain label.
    title: str
    sections: list[ReportSection]
    # Statements the model wrote that were left out because nothing backed them.
    statements_removed: int
    # What the report could not draw on, what was left out, and which labels were
    # replaced, written by the backend.
    notes: list[str]


class ChatReply(CitedAnswer):
    """An answer with what backs it: cited passages, the rows of a query, a report,
    or an approval request."""

    # The chunks the claims, or the report's statements, cite, each once, in the
    # order first cited.
    citations: list[Citation]
    # Set for an analytics answer, and for a report that used figures. For an
    # analytics answer, `claims` and `citations` are then empty.
    table: ResultTable | None = None
    # Set for a report. `answer` is then its title, and `claims` is empty: the
    # statements and their citations are in the report.
    report: Report | None = None
    # Set when the message asked for a ticket change: the request as it stood when
    # this reply was written. Load /approvals/{id} for its current status.
    approval: Approval | None = None


class ChatResponse(ChatReply):
    # Send this back with the next message to continue the same conversation.
    thread_id: uuid.UUID
    # The ID of the model that wrote this reply, for example "claude-sonnet-5-5".
    model: str
