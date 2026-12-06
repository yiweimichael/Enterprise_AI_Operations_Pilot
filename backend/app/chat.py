"""POST /chat: an answer to the signed-in user's question.

The message runs through the chat graph (app/workflows/graph.py), whose state is
checkpointed per conversation thread. The router sends it to one workflow: a cited
answer from documents, or figures from an analytics query. Non-streaming for now: the
response is sent once the answer is complete and checked. The user's role comes from
the session cookie, so the documents searched and the analytics views queried are
limited to what that role may read.
"""

import functools
import logging
import uuid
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
    UnconfiguredAnalyticsClient,
    get_analytics_client,
)
from app.models import EMBEDDING_DIMENSIONS
from app.schemas import ChatRequest, ChatResponse
from app.services.audit import AuditedAnalyticsClient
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


@functools.cache
def get_chat_analytics() -> AnalyticsClient:
    try:
        return get_analytics_client(get_settings())
    except ValueError as error:
        # Not a failure yet: questions about documents do not need the analytics service.
        return UnconfiguredAnalyticsClient(str(error))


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
    embedder: Annotated[Embedder, Depends(get_chat_embedder)],
    llm: Annotated[LLM, Depends(get_chat_llm)],
    analytics: Annotated[AnalyticsClient, Depends(get_chat_analytics)],
    graph: Annotated[ChatGraph, Depends(get_chat_graph)],
) -> ChatResponse:
    thread_id = body.thread_id or uuid.uuid4()
    try:
        state = graph.invoke(
            new_turn(body.message),
            thread_config(user, thread_id),
            context=ChatContext(
                user=user,
                db=db,
                embedder=embedder,
                llm=llm,
                # Every analytics tool call in this request is written to audit_logs.
                analytics=AuditedAnalyticsClient(analytics, db, user, thread_id),
            ),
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
    reply = state["reply"]
    if reply is None:
        raise RuntimeError("The chat graph finished without a reply.")
    return ChatResponse(**reply.model_dump(), thread_id=thread_id)
