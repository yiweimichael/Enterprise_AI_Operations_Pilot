"""POST /chat: an answer to the signed-in user's question.

The message runs through the chat graph (app/workflows/graph.py), whose state is
checkpointed per conversation thread. The router sends it to one workflow: a cited
answer from documents, figures from an analytics query, a stakeholder report that
combines both, or a ticket change that is drafted and then waits for approval (see
app/approvals.py). Non-streaming for now: the
response is sent once the answer is complete and checked. The user's role comes from
the session cookie, so the documents searched and the analytics views queried are
limited to what that role may read. A message may choose the model that answers it
(Opus, Sonnet or Haiku); the reply says which model wrote it.
"""

import functools
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth import CurrentUserDep
from app.config import get_settings
from app.database import get_db
from app.integrations.embeddings import Embedder, get_embedder
from app.integrations.llm import LLM, LLMError, get_llm
from app.integrations.mcp_client import (
    AnalyticsClient,
    AnalyticsUnavailable,
    CrmClient,
    UnconfiguredAnalyticsClient,
    UnconfiguredCrmClient,
    get_analytics_client,
    get_crm_client,
)
from app.models import EMBEDDING_DIMENSIONS
from app.schemas import ChatRequest, ChatResponse, CurrentUser, ModelChoice
from app.services import approvals
from app.services.audit import AuditedAnalyticsClient, AuditedCrmClient
from app.workflows.crm import APPROVAL_REQUEST_ID
from app.workflows.graph import ChatGraph, thread_config
from app.workflows.state import ChatContext, new_turn

logger = logging.getLogger(__name__)

router = APIRouter(tags=["chat"])


def _not_configured(error: ValueError) -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(error))


# Cached so every request reuses one API client and its connection pool.
@functools.cache
def get_chat_embedder() -> Embedder:
    try:
        return get_embedder(get_settings(), EMBEDDING_DIMENSIONS)
    except ValueError as error:
        raise _not_configured(error) from None


@functools.cache
def get_chat_llm() -> LLM:
    try:
        return get_llm(get_settings())
    except ValueError as error:
        raise _not_configured(error) from None


# The models a message may ask for. The browser sends one of these names, never a model
# ID, so a request can only run on a model listed here.
CHAT_MODELS: dict[ModelChoice, str] = {
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
}

ModelPicker = Callable[[ModelChoice], LLM]


# One client per model, each reused like the default one.
@functools.cache
def _llm_for_model(model: str) -> LLM:
    try:
        return get_llm(get_settings(), model)
    except ValueError as error:
        raise _not_configured(error) from None


def get_model_picker() -> ModelPicker:
    """The client for a model chosen in the chat. A dependency, so tests can replace it."""
    return lambda choice: _llm_for_model(CHAT_MODELS[choice])


@functools.cache
def get_chat_analytics() -> AnalyticsClient:
    try:
        return get_analytics_client(get_settings())
    except ValueError as error:
        # Not a failure yet: questions about documents do not need the analytics service.
        return UnconfiguredAnalyticsClient(str(error))


@functools.cache
def get_chat_crm() -> CrmClient:
    try:
        return get_crm_client(get_settings())
    except ValueError as error:
        return UnconfiguredCrmClient(str(error))


@dataclass(frozen=True)
class ChatServices:
    """The model and tool clients a run of the chat graph needs."""

    embedder: Embedder
    llm: LLM
    analytics: AnalyticsClient
    crm: CrmClient


def get_chat_services(
    embedder: Annotated[Embedder, Depends(get_chat_embedder)],
    llm: Annotated[LLM, Depends(get_chat_llm)],
    analytics: Annotated[AnalyticsClient, Depends(get_chat_analytics)],
    crm: Annotated[CrmClient, Depends(get_chat_crm)],
) -> ChatServices:
    return ChatServices(embedder=embedder, llm=llm, analytics=analytics, crm=crm)


def run_context(
    services: ChatServices, db: Session, user: CurrentUser, thread_id: uuid.UUID
) -> ChatContext:
    """The context for one run of `user`'s thread, whether a new message or a resume."""
    return ChatContext(
        user=user,
        db=db,
        embedder=services.embedder,
        llm=services.llm,
        # Every analytics tool call in this run is written to audit_logs, with the
        # model that wrote its SQL.
        analytics=AuditedAnalyticsClient(
            services.analytics, db, user, thread_id, model=services.llm.model
        ),
        # Likewise every CRM tool call.
        crm=AuditedCrmClient(services.crm, db),
        thread_id=thread_id,
    )


def get_chat_graph(request: Request) -> ChatGraph:
    """The graph compiled at startup with the Postgres checkpointer (see app.main)."""
    return request.app.state.chat_graph


@router.post(
    "/chat",
    responses={
        401: {"description": "Not signed in, or the session has expired"},
        502: {"description": "The model's answer was refused, cut off, or not backed by sources"},
        503: {
            "description": (
                "The embedding or LLM provider is not configured, or the analytics "
                "service is unavailable"
            )
        },
    },
)
def chat(
    body: ChatRequest,
    user: CurrentUserDep,
    db: Annotated[Session, Depends(get_db)],
    services: Annotated[ChatServices, Depends(get_chat_services)],
    graph: Annotated[ChatGraph, Depends(get_chat_graph)],
    pick_model: Annotated[ModelPicker, Depends(get_model_picker)],
) -> ChatResponse:
    if body.model is not None:
        # Every model call in this run (routing included) uses the chosen model.
        services = replace(services, llm=pick_model(body.model))
    thread_id = body.thread_id or uuid.uuid4()
    if body.thread_id is not None:
        # A new message replaces a ticket change still waiting for approval in this
        # thread: it is cancelled, and can no longer be approved.
        approvals.cancel_pending(db, user.id, thread_id)
    try:
        state = graph.invoke(
            new_turn(body.message),
            thread_config(user, thread_id),
            context=run_context(services, db, user, thread_id),
        )
    except LLMError:
        # Details (which claim failed and why) are for the logs, not the user.
        logger.exception("No supported answer for user %s", user.id)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "The assistant could not produce an answer backed by your documents. "
            "Please try again or rephrase the question.",
        ) from None
    except AnalyticsUnavailable:
        logger.exception("The analytics service failed for user %s", user.id)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Analytics is unavailable right now. Please try again later.",
        ) from None
    interrupts = state.get("__interrupt__")
    if interrupts:
        # The CRM workflow paused for approval: reply with the request it stored.
        request_id = uuid.UUID(interrupts[0].value[APPROVAL_REQUEST_ID])
        reply = approvals.reply_for(db, approvals.load(db, request_id), user)
    else:
        reply = state["reply"]
    if reply is None:
        raise RuntimeError("The chat graph finished without a reply.")
    return ChatResponse(**reply.model_dump(), thread_id=thread_id, model=services.llm.model)
