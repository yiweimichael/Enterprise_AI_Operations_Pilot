"""Knowledge research workflow: permission-aware retrieval and cited answers.

Two nodes: `retrieve` finds passages the signed-in user's role may read, and
`answer` writes a cited reply from them and checks every citation (see
app/services/answers.py). An answer that fails the checks raises LLMError.
"""

import uuid
from collections.abc import Iterable
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.schemas import ChatReply, Citation, Passage
from app.services.answers import answer_question
from app.services.retrieval import knowledge_search
from app.workflows.base import Workflow
from app.workflows.state import ChatContext


class KnowledgeState(TypedDict):
    question: str
    # What retrieval found; kept in this workflow's checkpoints only.
    passages: list[Passage]
    reply: ChatReply | None


def retrieve(state: KnowledgeState, runtime: Runtime[ChatContext]) -> dict:
    context = runtime.context
    passages = knowledge_search(state["question"], context.user, context.db, context.embedder)
    return {"passages": passages}


def answer(state: KnowledgeState, runtime: Runtime[ChatContext]) -> dict:
    passages = state["passages"]
    cited = answer_question(state["question"], passages, runtime.context.llm)
    chunk_ids = (chunk_id for claim in cited.claims for chunk_id in claim.chunk_ids)
    citations = cited_passages(chunk_ids, passages)
    return {"reply": ChatReply(**cited.model_dump(), citations=citations)}


def cited_passages(chunk_ids: Iterable[uuid.UUID], passages: list[Passage]) -> list[Citation]:
    """The passages `chunk_ids` name, each once, in the order first named."""
    by_id = {passage.chunk_id: passage for passage in passages}
    cited = dict.fromkeys(chunk_ids)
    return [
        Citation.model_validate(by_id[chunk_id].model_dump(exclude={"similarity"}))
        for chunk_id in cited
    ]


def _graph() -> StateGraph:
    graph = StateGraph(KnowledgeState, context_schema=ChatContext)
    graph.add_node("retrieve", retrieve)
    graph.add_node("answer", answer)
    graph.add_edge(START, "retrieve")
    graph.add_edge("retrieve", "answer")
    graph.add_edge("answer", END)
    return graph


WORKFLOW = Workflow(
    name="knowledge",
    description=(
        "Questions answered from company documents: policies, procedures, product "
        "facts, and how things are done."
    ),
    graph=_graph(),
    checkpoint_types=(Passage, ChatReply),
)
