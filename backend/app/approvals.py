"""Approvals API: list, read, approve and reject ticket change requests.

A manager or admin sees every request; anyone else sees their own. Only a manager
or admin who is not the requester may decide one. Approving resumes the requester's
paused chat thread, which carries out the change through the MCP CRM tool; rejecting
resumes it too, so the thread ends with the outcome.

The approver never loads the requester's conversation: the backend resumes the
thread itself, as the requester, from the thread id stored on the request.
"""

import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from langgraph.types import Command
from sqlalchemy.orm import Session

from app.auth import CurrentUserDep
from app.chat import ChatServices, get_chat_graph, get_chat_services, run_context
from app.database import get_db
from app.integrations.mcp_client import CrmUnavailable
from app.models import ApprovalRequest, User
from app.schemas import Approval, ApprovalStatus, CurrentUser
from app.services import approvals
from app.services.audit import AuditedCrmClient
from app.workflows.crm import APPROVAL_REQUEST_ID
from app.workflows.graph import ChatGraph, thread_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/approvals", tags=["approvals"])

DbDep = Annotated[Session, Depends(get_db)]

_NOT_FOUND = {404: {"description": "No such request, or it is not yours to see"}}
_DECISION = {
    **_NOT_FOUND,
    403: {"description": "Not a manager or admin, or the request is your own"},
    409: {"description": "The request has already been decided"},
    503: {"description": "Approved, but the CRM is unavailable; approve again to retry"},
}


@router.get("")
def list_approvals(
    user: CurrentUserDep, db: DbDep, status: ApprovalStatus | None = None
) -> list[Approval]:
    """The requests the signed-in user may see, newest first."""
    return [
        approvals.describe(db, request, user)
        for request in approvals.list_requests(db, user, status)
    ]


@router.get("/{request_id}", responses=_NOT_FOUND)
def get_approval(request_id: uuid.UUID, user: CurrentUserDep, db: DbDep) -> Approval:
    try:
        return approvals.describe(db, approvals.get_request(db, user, request_id), user)
    except approvals.ApprovalNotFound as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from None


@router.post("/{request_id}/approve", responses=_DECISION)
def approve(
    request_id: uuid.UUID,
    user: CurrentUserDep,
    db: DbDep,
    services: Annotated[ChatServices, Depends(get_chat_services)],
    graph: Annotated[ChatGraph, Depends(get_chat_graph)],
) -> Approval:
    """Approve the request and carry it out. Returns it as executed or failed."""
    return _decide("approved", request_id, user, db, services, graph)


@router.post("/{request_id}/reject", responses=_DECISION)
def reject(
    request_id: uuid.UUID,
    user: CurrentUserDep,
    db: DbDep,
    services: Annotated[ChatServices, Depends(get_chat_services)],
    graph: Annotated[ChatGraph, Depends(get_chat_graph)],
) -> Approval:
    return _decide("rejected", request_id, user, db, services, graph)


def _decide(
    decision: Literal["approved", "rejected"],
    request_id: uuid.UUID,
    user: CurrentUser,
    db: Session,
    services: ChatServices,
    graph: ChatGraph,
) -> Approval:
    try:
        request = approvals.decide(db, user, request_id, decision)
    except approvals.ApprovalNotFound as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from None
    except approvals.NotAllowed as error:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(error)) from None
    except approvals.AlreadyDecided as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None
    try:
        _resume(graph, services, db, request)
    except CrmUnavailable:
        logger.exception("Approval request %s was approved but not executed", request.id)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The request is approved, but the CRM is unavailable right now. "
            "Approve it again later to carry it out.",
        ) from None
    return approvals.describe(db, approvals.load(db, request.id), user)


def _resume(
    graph: ChatGraph, services: ChatServices, db: Session, request: ApprovalRequest
) -> None:
    """Continue the requester's thread now that its request is decided."""
    owner = db.get(User, request.requester_id)
    requester = CurrentUser(
        id=owner.id, email=owner.email, display_name=owner.display_name, role=owner.role
    )
    config = thread_config(requester, request.thread_id)
    waiting = any(
        interrupt.value.get(APPROVAL_REQUEST_ID) == str(request.id)
        for interrupt in graph.get_state(config).interrupts
    )
    if waiting:
        # The resume value is not used: the workflow reads the decision from the database.
        graph.invoke(
            Command(resume=True),
            config,
            context=run_context(services, db, requester, request.thread_id),
        )
    elif request.status == "approved":
        # The thread is no longer paused on this request, so there is no chat to
        # reply in. What was approved is still carried out.
        approvals.execute_approved_action(db, AuditedCrmClient(services.crm, db), request.id)
