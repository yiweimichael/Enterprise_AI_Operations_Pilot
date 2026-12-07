"""ORM models: users, documents, document chunks, audit logs, CRM tickets, and
approval requests.
"""

import uuid
from datetime import datetime
from typing import Any, get_args

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.schemas import Role

ROLES: tuple[str, ...] = get_args(Role)
EMBEDDING_DIMENSIONS = 1024

_ROLE_LIST = ", ".join(f"'{role}'" for role in ROLES)
_ROLE_ARRAY = f"ARRAY[{_ROLE_LIST}]::text[]"


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(f"role IN ({_ROLE_LIST})", name="ck_users_role"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    # Null for users who sign in through an external identity provider.
    password_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            f"cardinality(allowed_roles) > 0 AND allowed_roles <@ {_ROLE_ARRAY}",
            name="ck_documents_allowed_roles",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    title: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # Source of truth for permissions; database triggers copy it to every chunk.
    allowed_roles: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    chunks: Mapped[list["DocumentChunk"]] = relationship(back_populates="document")


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_document_chunks_position"),
        CheckConstraint(
            "start_char >= 0 AND end_char > start_char", name="ck_document_chunks_char_range"
        ),
        Index(
            "ix_document_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_document_chunks_allowed_roles", "allowed_roles", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # Lets re-ingestion skip chunks whose text has not changed.
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS), nullable=False)
    embedding_model: Mapped[str] = mapped_column(Text, nullable=False)
    # Copied from documents.allowed_roles by a trigger so retrieval can filter
    # permissions in the same query as the vector search. Never set directly.
    allowed_roles: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")
    )
    # Location in the source, used for citations.
    section: Mapped[str | None] = mapped_column(Text)
    page: Mapped[int | None] = mapped_column(Integer)
    start_char: Mapped[int] = mapped_column(Integer, nullable=False)
    end_char: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = _created_at()

    document: Mapped[Document] = relationship(back_populates="chunks")


class AuditLog(Base):
    """Append-only record of requests, tool calls, decisions, and outcomes.

    A database trigger rejects UPDATE, DELETE, and TRUNCATE.
    """

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_occurred_at", "occurred_at"),
        Index("ix_audit_logs_actor_id", "actor_id"),
        Index("ix_audit_logs_event_type", "event_type"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Null for system events. RESTRICT keeps audit history when a user is removed.
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    # Correlates the event with its OpenTelemetry / Langfuse trace.
    trace_id: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


TICKET_PRIORITIES = ("P1", "P2", "P3", "P4")
TICKET_STATUSES = ("open", "in_progress", "resolved", "closed")
APPROVAL_ACTIONS = ("create_ticket", "update_ticket")
APPROVAL_STATUSES = ("pending", "approved", "rejected", "cancelled", "executed", "failed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class CrmTicket(Base):
    """A ticket in the simulated CRM. Written only by an approved, executed request.

    A database trigger raises `version` by one on every update and sets `updated_at`.
    """

    __tablename__ = "crm_tickets"
    __table_args__ = (
        CheckConstraint("btrim(subject) <> ''", name="ck_crm_tickets_subject"),
        CheckConstraint(_in("priority", TICKET_PRIORITIES), name="ck_crm_tickets_priority"),
        CheckConstraint(_in("status", TICKET_STATUSES), name="ck_crm_tickets_status"),
        Index("ix_crm_tickets_account_id", "account_id"),
    )

    # Shown to users as CRM-1001, CRM-1002, ...
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True, start=1001), primary_key=True)
    # A customer account in the analytics data (ACC-1004). Not a foreign key: that
    # data is reloaded from files.
    account_id: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    priority: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="open")
    assigned_team: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    # Idempotency keys of the tool calls that created and last changed the ticket.
    # Unique, so a repeated create call cannot make a second ticket.
    creation_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), unique=True)
    last_change_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()


class ApprovalRequest(Base):
    """A proposed ticket change, waiting for or holding a second person's decision.

    Database rules (migration 0005): a request starts pending; only a manager or
    admin other than the requester can decide it; the action, ticket, payload and
    hash never change; status only moves forward; rows are never deleted.
    """

    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint(_in("action", APPROVAL_ACTIONS), name="ck_approval_requests_action"),
        CheckConstraint(
            "(action = 'update_ticket') = (ticket_id IS NOT NULL)",
            name="ck_approval_requests_ticket",
        ),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_approval_requests_payload"),
        CheckConstraint(
            "payload_hash ~ '^[0-9a-f]{64}$'", name="ck_approval_requests_payload_hash"
        ),
        CheckConstraint(_in("status", APPROVAL_STATUSES), name="ck_approval_requests_status"),
        CheckConstraint(
            "approver_id <> requester_id", name="ck_approval_requests_no_self_approval"
        ),
        CheckConstraint(
            "(approver_id IS NOT NULL) = (status IN ('approved', 'rejected', 'executed', 'failed'))"
            " AND (decided_at IS NOT NULL) = (approver_id IS NOT NULL)",
            name="ck_approval_requests_decision",
        ),
        CheckConstraint(
            "(executed_at IS NOT NULL) = (status IN ('executed', 'failed'))",
            name="ck_approval_requests_execution",
        ),
        CheckConstraint(
            "(failure_reason IS NOT NULL) = (status = 'failed')",
            name="ck_approval_requests_failure",
        ),
        Index("ix_approval_requests_status_created_at", "status", "created_at"),
        Index("ix_approval_requests_requester_id", "requester_id"),
    )

    # Also the idempotency key of the tool call that executes the request.
    id: Mapped[uuid.UUID] = _uuid_pk()
    requester_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    # The requester's chat thread, which is paused until the request is decided.
    thread_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    # The ticket to change. Null for create_ticket: the new ticket is found by its
    # creation_key, which is this request's id.
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("crm_tickets.id"))
    # The exact arguments the tool will be called with, and their SHA-256 (hex).
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    approver_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = _created_at()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the tool call finished, whether it succeeded (executed) or not (failed).
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Why the approved action could not be carried out.
    failure_reason: Mapped[str | None] = mapped_column(Text)
