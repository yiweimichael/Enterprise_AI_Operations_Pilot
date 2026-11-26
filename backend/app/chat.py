"""POST /chat: a cited answer to the signed-in user's question.

Non-streaming for now: the response is sent once the answer and its citations
have been checked. The user's role comes from the session cookie, so retrieval
and therefore citations are limited to documents that role may read.
"""

import functools
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.auth import CurrentUserDep
from app.config import get_settings
from app.database import get_db
from app.integrations.embeddings import Embedder, get_embedder
from app.integrations.llm import LLM, LLMError, get_llm
from app.models import EMBEDDING_DIMENSIONS
from app.schemas import ChatRequest, ChatResponse, Citation, CitedAnswer, Passage
from app.services.answers import answer_question
from app.services.retrieval import knowledge_search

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


@router.post(
    "/chat",
    responses={
        401: {"description": "Not signed in, or the session has expired"},
        502: {"description": "The model's answer was refused, cut off, or not backed by sources"},
        503: {"description": "The embedding or LLM provider is not configured"},
    },
)
def chat(
    body: ChatRequest,
    user: CurrentUserDep,
    db: Annotated[Session, Depends(get_db)],
    embedder: Annotated[Embedder, Depends(get_chat_embedder)],
    llm: Annotated[LLM, Depends(get_chat_llm)],
) -> ChatResponse:
    passages = knowledge_search(body.message, user, db, embedder)
    try:
        answer = answer_question(body.message, passages, llm)
    except LLMError:
        # Details (which claim failed and why) are for the logs, not the user.
        logger.exception("No supported answer for user %s", user.id)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "The assistant could not produce an answer backed by your documents. "
            "Please try again or rephrase the question.",
        ) from None
    return ChatResponse(**answer.model_dump(), citations=cited_passages(answer, passages))


def cited_passages(answer: CitedAnswer, passages: list[Passage]) -> list[Citation]:
    """The passages `answer` cites, each once, in the order first cited."""
    by_id = {passage.chunk_id: passage for passage in passages}
    cited = dict.fromkeys(chunk_id for claim in answer.claims for chunk_id in claim.chunk_ids)
    return [
        Citation.model_validate(by_id[chunk_id].model_dump(exclude={"similarity"}))
        for chunk_id in cited
    ]
