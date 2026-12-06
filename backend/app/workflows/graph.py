"""The chat graph: a router node selects a workflow, which then answers.

    START -> router -> <workflow> -> END

Each registered workflow (app/workflows/registry.py) is one node: its own compiled
subgraph. Compiled with a checkpointer, the graph saves its state after every step
under the run's thread_id. Thread ids are scoped to the user (see `thread_config`),
so one user can never load or continue another user's thread.
"""

import uuid
from collections.abc import Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.schemas import CurrentUser
from app.workflows.base import SHARED_KEYS, Workflow
from app.workflows.registry import WORKFLOWS
from app.workflows.router import make_router, selected_workflow
from app.workflows.state import ChatContext, ChatState

type ChatGraph = CompiledStateGraph[ChatState, ChatContext, ChatState, ChatState]

ROUTER = "router"


def build_chat_graph(
    checkpointer: BaseCheckpointSaver, workflows: Sequence[Workflow] = WORKFLOWS
) -> ChatGraph:
    check_workflows(workflows)
    graph = StateGraph(ChatState, context_schema=ChatContext)
    graph.add_node(ROUTER, make_router(workflows))
    graph.add_edge(START, ROUTER)
    graph.add_conditional_edges(
        ROUTER, selected_workflow, {workflow.name: workflow.name for workflow in workflows}
    )
    for workflow in workflows:
        graph.add_node(workflow.name, workflow.graph.compile())
        graph.add_edge(workflow.name, END)
    return graph.compile(checkpointer=checkpointer)


def check_workflows(workflows: Sequence[Workflow]) -> None:
    """Fails at startup, not on a user's message, if a workflow breaks the contract."""
    if not workflows:
        raise ValueError("The chat graph needs at least one workflow.")
    names = [workflow.name for workflow in workflows]
    if len(set(names)) != len(names) or ROUTER in names:
        raise ValueError(f"Workflow names must be unique and not {ROUTER!r}: {names}")
    for workflow in workflows:
        missing = SHARED_KEYS - set(workflow.graph.state_schema.__annotations__)
        if missing:
            raise ValueError(f"Workflow {workflow.name!r} state lacks {sorted(missing)}.")


def thread_config(user: CurrentUser, thread_id: uuid.UUID) -> RunnableConfig:
    """The run config for `user`'s thread `thread_id`.

    The checkpoint key includes the user's id, taken from the session, so a thread_id
    sent by another user names a different (new) thread instead of this one.
    """
    return {"configurable": {"thread_id": f"{user.id}:{thread_id}"}}
