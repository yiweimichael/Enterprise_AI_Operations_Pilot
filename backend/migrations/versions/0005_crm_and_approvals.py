"""Create crm_tickets and approval_requests.

A ticket is only written after a second person approves the exact change (Phase 8).
The rules that make an approval mean something are enforced here, so they hold
whatever the application code does:

- A request starts pending and is decided by a manager or admin who is not the
  requester. No one approves their own request.
- What was requested (the action, the ticket, the payload and its hash) can never
  change after the request is created. A different change needs a new request.
- Status only moves forward: pending to approved, rejected or cancelled, and
  approved to executed or failed. A decision cannot be reversed or reassigned.
- Requests are never deleted: they are the record of who approved what.
- Every change to a ticket raises its version, so a change approved against an
  older version can be recognised as stale.

The MCP CRM tool writes tickets as its own role, `crm_writer`, which can read and
write crm_tickets and nothing else, apart from reading the four columns of
approval_requests it needs to confirm that a request was approved. Like the
analytics roles (migration 0004), it is created NOLOGIN, only if missing.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CRM_WRITER = "crm_writer"


def _timestamp(name: str, nullable: bool = True) -> sa.Column:
    default = None if nullable else sa.func.now()
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, server_default=default)


def _user(name: str, nullable: bool) -> sa.Column:
    # RESTRICT keeps the record of who requested and who decided.
    return sa.Column(
        name,
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=nullable,
    )


def upgrade() -> None:
    op.create_table(
        "crm_tickets",
        # Shown to users as CRM-1001, CRM-1002, ...
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True, start=1001), primary_key=True),
        # A customer account in the analytics data (ACC-1004). Not a foreign key:
        # that data is reloaded from files.
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("priority", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="open"),
        sa.Column("assigned_team", sa.Text()),
        # Raised by one on every update, by a trigger.
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        # Idempotency keys of the tool calls that created and last changed the ticket.
        # Unique, so a repeated create call cannot make a second ticket.
        sa.Column("creation_key", postgresql.UUID(as_uuid=True), unique=True),
        sa.Column("last_change_key", postgresql.UUID(as_uuid=True)),
        _timestamp("created_at", nullable=False),
        _timestamp("updated_at", nullable=False),
        sa.CheckConstraint("btrim(subject) <> ''", name="ck_crm_tickets_subject"),
        sa.CheckConstraint("priority IN ('P1', 'P2', 'P3', 'P4')", name="ck_crm_tickets_priority"),
        sa.CheckConstraint(
            "status IN ('open', 'in_progress', 'resolved', 'closed')",
            name="ck_crm_tickets_status",
        ),
    )
    op.create_index("ix_crm_tickets_account_id", "crm_tickets", ["account_id"])

    op.create_table(
        "approval_requests",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        _user("requester_id", nullable=False),
        # The requester's chat thread, which is paused until the request is decided.
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        # The ticket to change. Null for create_ticket: the new ticket is found by
        # its creation_key, which is this request's id.
        sa.Column("ticket_id", sa.BigInteger(), sa.ForeignKey("crm_tickets.id")),
        # The exact arguments the tool will be called with, and their SHA-256.
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        _user("approver_id", nullable=True),
        _timestamp("created_at", nullable=False),
        _timestamp("decided_at"),
        # When the tool call finished, whether it succeeded (executed) or not (failed).
        _timestamp("executed_at"),
        # Why the approved action could not be carried out.
        sa.Column("failure_reason", sa.Text()),
        sa.CheckConstraint(
            "action IN ('create_ticket', 'update_ticket')", name="ck_approval_requests_action"
        ),
        sa.CheckConstraint(
            "(action = 'update_ticket') = (ticket_id IS NOT NULL)",
            name="ck_approval_requests_ticket",
        ),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_approval_requests_payload"),
        sa.CheckConstraint(
            "payload_hash ~ '^[0-9a-f]{64}$'", name="ck_approval_requests_payload_hash"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled', 'executed', 'failed')",
            name="ck_approval_requests_status",
        ),
        sa.CheckConstraint(
            "approver_id <> requester_id", name="ck_approval_requests_no_self_approval"
        ),
        # A decided request names who decided it and when; an undecided one does not.
        sa.CheckConstraint(
            "(approver_id IS NOT NULL) = (status IN ('approved', 'rejected', 'executed', 'failed'))"
            " AND (decided_at IS NOT NULL) = (approver_id IS NOT NULL)",
            name="ck_approval_requests_decision",
        ),
        sa.CheckConstraint(
            "(executed_at IS NOT NULL) = (status IN ('executed', 'failed'))",
            name="ck_approval_requests_execution",
        ),
        sa.CheckConstraint(
            "(failure_reason IS NOT NULL) = (status = 'failed')",
            name="ck_approval_requests_failure",
        ),
    )
    op.create_index(
        "ix_approval_requests_status_created_at", "approval_requests", ["status", "created_at"]
    )
    op.create_index("ix_approval_requests_requester_id", "approval_requests", ["requester_id"])

    op.execute(
        """
        CREATE FUNCTION crm_tickets_bump_version() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.id := OLD.id;
            NEW.creation_key := OLD.creation_key;
            NEW.created_at := OLD.created_at;
            NEW.version := OLD.version + 1;
            NEW.updated_at := now();
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_crm_tickets_bump_version
        BEFORE UPDATE ON crm_tickets
        FOR EACH ROW EXECUTE FUNCTION crm_tickets_bump_version();
        """
    )

    op.execute(
        """
        CREATE FUNCTION approval_requests_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'pending' THEN
                    RAISE EXCEPTION 'approval_requests: a request must start as pending';
                END IF;
                RETURN NEW;
            END IF;

            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'approval_requests: % is not allowed', TG_OP;
            END IF;

            IF (NEW.id, NEW.requester_id, NEW.thread_id, NEW.action, NEW.ticket_id,
                NEW.payload, NEW.payload_hash, NEW.created_at)
               IS DISTINCT FROM
               (OLD.id, OLD.requester_id, OLD.thread_id, OLD.action, OLD.ticket_id,
                OLD.payload, OLD.payload_hash, OLD.created_at) THEN
                RAISE EXCEPTION
                    'approval_requests: what was requested cannot be changed; create a new request';
            END IF;

            IF NOT (
                (OLD.status = 'pending' AND NEW.status IN ('approved', 'rejected', 'cancelled'))
                OR (OLD.status = 'approved' AND NEW.status IN ('executed', 'failed'))
            ) THEN
                RAISE EXCEPTION 'approval_requests: status cannot change from % to %',
                    OLD.status, NEW.status;
            END IF;

            IF OLD.approver_id IS NOT NULL THEN
                IF (NEW.approver_id, NEW.decided_at)
                   IS DISTINCT FROM (OLD.approver_id, OLD.decided_at) THEN
                    RAISE EXCEPTION 'approval_requests: a decision cannot be changed';
                END IF;
            ELSIF NEW.approver_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM users
                WHERE id = NEW.approver_id AND role IN ('manager', 'admin')
            ) THEN
                RAISE EXCEPTION
                    'approval_requests: only a manager or admin can decide a request';
            END IF;

            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_approval_requests_guard
        BEFORE INSERT OR UPDATE OR DELETE ON approval_requests
        FOR EACH ROW EXECUTE FUNCTION approval_requests_guard();

        CREATE TRIGGER trg_approval_requests_no_truncate
        BEFORE TRUNCATE ON approval_requests
        FOR EACH STATEMENT EXECUTE FUNCTION approval_requests_guard();
        """
    )

    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{CRM_WRITER}') THEN
                CREATE ROLE {CRM_WRITER} NOLOGIN;
            END IF;
        END
        $$;

        GRANT SELECT, INSERT, UPDATE ON crm_tickets TO {CRM_WRITER};
        GRANT SELECT (id, status, action, payload_hash) ON approval_requests TO {CRM_WRITER};
        """
    )


def downgrade() -> None:
    # A role cannot be dropped while it still holds privileges in this database.
    op.execute(f"DROP OWNED BY {CRM_WRITER}")
    op.execute(f"DROP ROLE {CRM_WRITER}")
    op.drop_table("approval_requests")
    op.drop_table("crm_tickets")
    op.execute("DROP FUNCTION approval_requests_guard()")
    op.execute("DROP FUNCTION crm_tickets_bump_version()")
