"""State and run context of the chat graph.

State is what the checkpointer saves after every step, per thread. The chat graph's
own state is only what the router and every workflow share; each workflow keeps the
rest in its own schema (see app/workflows/base.py).

Context is what one run needs but must never be saved or come from the model: the
signed-in user (from the session cookie), the request's database session, and the
model and tool clients. Keeping the user in context means a resumed thread always runs with
the role of whoever is signed in now, never a role saved in an old checkpoint.
"""

import uuid
from dataclasses import dataclass
from typing import TypedDict

from sqlalchemy.orm import Session

from app.integrations.embeddings import Embedder
from app.integrations.llm import LLM
from app.integrations.mcp_client import AnalyticsClient, CrmClient
from app.schemas import ChatReply, CurrentUser


class ChatState(TypedDict):
    question: str
    # The name of the workflow the router chose.
    workflow: str | None
    # Set by the workflow: what the endpoint returns.
    reply: ChatReply | None


def new_turn(question: str) -> ChatState:
    """The graph input for one message.

    A thread's state carries over between messages, so every per-turn field is
    reset here: a reply from the previous message can never be returned for this one.
    """
    return ChatState(question=question, workflow=None, reply=None)


@dataclass(frozen=True)
class ChatContext:
    user: CurrentUser
    db: Session
    embedder: Embedder
    llm: LLM
    analytics: AnalyticsClient
    crm: CrmClient
    # The conversation this run belongs to, without the user id the checkpoint key adds.
    thread_id: uuid.UUID
