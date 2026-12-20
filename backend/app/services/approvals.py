"""Approval requests: create, decide, and execute approved actions exactly once.

A ticket change is never written when it is asked for. It becomes an approval
request holding the exact payload and its hash, and waits for a second person: a
manager or admin who is not the requester. Only an approved request is executed,
through the MCP CRM tool, and at most once:

- the stored payload is hashed again and compared with the approved hash;
- the request's id is the tool's idempotency key, so a repeated call writes nothing;
- the status moves on with a conditional update (`WHERE status = 'approved'`), so
  two executions cannot both record the result.

The database enforces the same rules (migration 0005), and the CRM tool checks the
approval for itself, so neither depends on this module being called correctly.

Every step writes an audit event in the same transaction as the step: requested,
cancelled, approved or rejected, executed or failed, and an attempt to decide that
was refused. The tool call itself is recorded by AuditedCrmClient.
"""

import hashlib
import json
import uuid
from typing import Any, Literal

from pydantic import TypeAdapter
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.integrations.mcp_client import ActionRejected, CrmClient
from app.models import ApprovalRequest, CrmTicket, User
from app.schemas import (
    Approval,
    ApprovalStatus,
    ChatReply,
    CurrentUser,
    Ticket,
    TicketAction,
    UpdateTicketAction,
    UserSummary,
)
from app.services import audit

APPROVER_ROLES = ("manager", "admin")

_ACTION = TypeAdapter(TicketAction)


class ApprovalError(Exception):
    """An approval request could not be read, decided or executed."""


class ApprovalNotFound(ApprovalError):
    """There is no such request, or the user may not see it."""


class NotAllowed(ApprovalError):
    """The user may not decide this request."""


class AlreadyDecided(ApprovalError):
    """The request is no longer pending."""


class NotApproved(ApprovalError):
    """The request has not been approved, so it cannot be executed."""


def payload_hash(payload: dict[str, Any]) -> str:
    """SHA-256 of the payload as canonical JSON. Must match crm_tool.payload_hash in
    the MCP server, which checks the hash before it writes."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def action_payload(action: TicketAction) -> dict[str, Any]:
    """The JSON that is approved, stored, and later sent to the CRM tool."""
    if isinstance(action, UpdateTicketAction):
        payload = action.model_dump(mode="json", exclude={"changes"})
        # Only the fields being changed: a field left out is not touched.
        payload["changes"] = action.changes.model_dump(mode="json", exclude_unset=True)
        return payload
    return action.model_dump(mode="json")


def request_approval(
    db: Session,
    request_id: uuid.UUID,
    requester: CurrentUser,
    thread_id: uuid.UUID,
    payload: dict[str, Any],
    model: str,
) -> None:
    """Store a pending request for `payload`, drafted by `model`. Calling again with the
    same id does nothing, so a graph node that is run again does not create a second
    request."""
    action = _ACTION.validate_python(payload)
    payload = action_payload(action)
    created = db.execute(
        insert(ApprovalRequest)
        .values(
            id=request_id,
            requester_id=requester.id,
            thread_id=thread_id,
            action=action.action,
            ticket_id=getattr(action, "ticket_id", None),
            payload=payload,
            payload_hash=payload_hash(payload),
        )
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(ApprovalRequest.id)
    ).first()
    if created is not None:
        audit.record(
            db,
            requester.id,
            "approval_requested",
            {
                "approval_request_id": str(request_id),
                "thread_id": str(thread_id),
                "payload": payload,
                "payload_hash": payload_hash(payload),
                # The model that drafted the payload from the requester's message.
                "model": model,
            },
        )
    db.commit()


def cancel_pending(db: Session, requester_id: uuid.UUID, thread_id: uuid.UUID) -> list[uuid.UUID]:
    """Cancel the requests still waiting in a thread, because a new message replaces them."""
    cancelled = db.scalars(
        update(ApprovalRequest)
        .where(
            ApprovalRequest.requester_id == requester_id,
            ApprovalRequest.thread_id == thread_id,
            ApprovalRequest.status == "pending",
        )
        .values(status="cancelled")
        .returning(ApprovalRequest.id)
    ).all()
    for request_id in cancelled:
        audit.record(
            db,
            requester_id,
            "approval_cancelled",
            {
                "approval_request_id": str(request_id),
                "thread_id": str(thread_id),
                "reason": "A new message in the thread replaced it.",
            },
        )
    db.commit()
    return list(cancelled)


def load(db: Session, request_id: uuid.UUID) -> ApprovalRequest:
    request = db.get(ApprovalRequest, request_id, populate_existing=True)
    if request is None:
        raise ApprovalNotFound("There is no such approval request.")
    return request


def can_see(viewer: CurrentUser, request: ApprovalRequest) -> bool:
    return viewer.role in APPROVER_ROLES or viewer.id == request.requester_id


def can_decide(viewer: CurrentUser, request: ApprovalRequest) -> bool:
    return viewer.role in APPROVER_ROLES and viewer.id != request.requester_id


def get_request(db: Session, viewer: CurrentUser, request_id: uuid.UUID) -> ApprovalRequest:
    request = load(db, request_id)
    if not can_see(viewer, request):
        # The same answer as for an id that does not exist.
        raise ApprovalNotFound("There is no such approval request.")
    return request


def list_requests(
    db: Session, viewer: CurrentUser, status: ApprovalStatus | None = None
) -> list[ApprovalRequest]:
    """Requests `viewer` may see, newest first: every request for a manager or
    admin, and their own for anyone else."""
    query = select(ApprovalRequest).order_by(ApprovalRequest.created_at.desc())
    if viewer.role not in APPROVER_ROLES:
        query = query.where(ApprovalRequest.requester_id == viewer.id)
    if status is not None:
        query = query.where(ApprovalRequest.status == status)
    return list(db.scalars(query.execution_options(populate_existing=True)))


def decide(
    db: Session,
    approver: CurrentUser,
    request_id: uuid.UUID,
    decision: Literal["approved", "rejected"],
) -> ApprovalRequest:
    """Record `approver`'s decision on a pending request.

    Approving a request that is already approved is allowed and changes nothing:
    it lets an execution that did not finish be tried again.
    """
    if approver.role not in APPROVER_ROLES:
        _refuse(db, approver, request_id, decision, "Only a manager or admin can decide.")
        raise NotAllowed("Only a manager or admin can decide an approval request.")
    request = get_request(db, approver, request_id)
    if approver.id == request.requester_id:
        _refuse(db, approver, request_id, decision, "The request is their own.")
        raise NotAllowed("You cannot decide your own request.")
    decided = db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id == request_id, ApprovalRequest.status == "pending")
        .values(status=decision, approver_id=approver.id, decided_at=func.now())
    ).rowcount
    if decided:
        audit.record(db, approver.id, f"approval_{decision}", _event(request))
    db.commit()
    db.refresh(request)
    if not decided and not (decision == "approved" and request.status == "approved"):
        raise AlreadyDecided(f"This request is already {request.status}.")
    return request


def execute_approved_action(db: Session, crm: CrmClient, request_id: uuid.UUID) -> ApprovalRequest:
    """Carry out an approved request through the CRM tool, and record the outcome.

    Returns the request, now `executed` or `failed`. Raises NotApproved for a
    request in any other state than approved, and CrmUnavailable if the tool cannot
    be reached, in which case the request stays approved and can be tried again.
    """
    request = load(db, request_id)
    if request.status in ("executed", "failed"):
        return request
    if request.status != "approved":
        raise NotApproved(f"This request is {request.status}, not approved.")
    if payload_hash(request.payload) != request.payload_hash:
        return _finish(db, request, "failed", "The payload is not the one that was approved.")
    call = crm.create_ticket if request.action == "create_ticket" else crm.update_ticket
    try:
        result = call(request.id, request.payload)
    except ActionRejected as error:
        return _finish(db, request, "failed", str(error))
    return _finish(db, request, "executed", None, ticket_id=result.ticket.id)


def _finish(
    db: Session,
    request: ApprovalRequest,
    status: str,
    failure_reason: str | None,
    ticket_id: int | None = None,
) -> ApprovalRequest:
    # Conditional: if another execution already recorded the outcome, this changes nothing.
    finished = db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id == request.id, ApprovalRequest.status == "approved")
        .values(status=status, executed_at=func.now(), failure_reason=failure_reason)
    ).rowcount
    if finished:
        outcome = {"ticket_id": ticket_id} if status == "executed" else {"reason": failure_reason}
        # The actor is the approver, whose decision this outcome follows from.
        audit.record(db, request.approver_id, f"approval_{status}", _event(request) | outcome)
    db.commit()
    db.refresh(request)
    return request


def _event(request: ApprovalRequest) -> dict[str, Any]:
    """What every audit event about a request says about it."""
    return {
        "approval_request_id": str(request.id),
        "requested_by": str(request.requester_id),
        "payload_hash": request.payload_hash,
    }


def _refuse(
    db: Session, user: CurrentUser, request_id: uuid.UUID, decision: str, reason: str
) -> None:
    """Record an attempt to decide a request by someone who may not."""
    audit.record(
        db,
        user.id,
        "approval_decision_refused",
        {"approval_request_id": str(request_id), "decision": decision, "reason": reason},
    )
    db.commit()


def describe(db: Session, request: ApprovalRequest, viewer: CurrentUser) -> Approval:
    """The request as the API returns it to `viewer`."""
    people = {
        user.id: UserSummary.model_validate(user)
        for user in db.scalars(
            select(User).where(User.id.in_([request.requester_id, request.approver_id]))
        )
    }
    ticket = _ticket(db, request)
    stale = (
        request.action == "update_ticket"
        and request.status in ("pending", "approved")
        and ticket is not None
        and ticket.version != request.payload["expected_version"]
    )
    return Approval(
        id=request.id,
        action=request.action,
        status=request.status,
        payload=request.payload,
        payload_hash=request.payload_hash,
        requester=people[request.requester_id],
        approver=people.get(request.approver_id),
        created_at=request.created_at,
        decided_at=request.decided_at,
        executed_at=request.executed_at,
        failure_reason=request.failure_reason,
        ticket=ticket,
        stale=stale,
        can_decide=request.status == "pending" and can_decide(viewer, request),
    )


def _ticket(db: Session, request: ApprovalRequest) -> Ticket | None:
    """The ticket an update names, or the one an executed create made."""
    query = select(CrmTicket).execution_options(populate_existing=True)
    if request.action == "update_ticket":
        query = query.where(CrmTicket.id == request.ticket_id)
    elif request.status == "executed":
        query = query.where(CrmTicket.creation_key == request.id)
    else:
        return None
    ticket = db.scalars(query).one_or_none()
    return None if ticket is None else Ticket.model_validate(ticket)


def reply_for(db: Session, request: ApprovalRequest, viewer: CurrentUser) -> ChatReply:
    """The chat message about a request, for its current status."""
    approval = describe(db, request, viewer)
    what = _summary(approval.payload)
    approver = approval.approver.display_name if approval.approver else "The approver"
    ticket = f"CRM-{approval.ticket.id}" if approval.ticket else "The ticket"
    if approval.status == "pending":
        answer = (
            f"I drafted a request to {what}. It is waiting for a manager or admin other "
            "than you to approve it. Nothing has been changed yet."
        )
    elif approval.status == "executed":
        done = "created" if approval.action == "create_ticket" else "updated"
        answer = f"{ticket} was {done} after {approver} approved the request to {what}."
    elif approval.status == "failed":
        answer = (
            f"{approver} approved the request to {what}, but it could not be carried "
            f"out: {approval.failure_reason}"
        )
    elif approval.status == "rejected":
        answer = f"{approver} rejected the request to {what}. Nothing was changed."
    else:
        answer = f"The request to {what} is {approval.status}."
    return ChatReply(
        answer=answer, claims=[], insufficient_evidence=False, citations=[], approval=approval
    )


def _summary(payload: dict[str, Any]) -> str:
    if payload["action"] == "create_ticket":
        return (
            f"create a {payload['priority']} ticket for {payload['account_id']} "
            f'("{payload["subject"]}")'
        )
    changes = ", ".join(
        f"{field.replace('_', ' ')} to {'none' if value is None else value}"
        for field, value in payload["changes"].items()
    )
    return f"update CRM-{payload['ticket_id']} (set {changes})"
