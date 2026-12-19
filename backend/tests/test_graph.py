"""The chat graph's workflow contract: a new workflow plugs in without other changes."""

import uuid
from typing import TypedDict

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from app.integrations.llm import FakeLLM, LLMError
from app.schemas import ChatReply, CurrentUser
from app.workflows import knowledge
from app.workflows.base import Workflow
from app.workflows.checkpointer import checkpoint_serializer
from app.workflows.graph import build_chat_graph, thread_config
from app.workflows.registry import WORKFLOWS
from app.workflows.state import ChatContext, new_turn

USER = CurrentUser(id=uuid.uuid4(), email="a@example.com", display_name="A", role="analyst")


class EchoState(TypedDict):
    question: str
    reply: ChatReply | None


def echo(state: EchoState) -> dict:
    reply = ChatReply(
        answer=f"echo: {state['question']}", claims=[], insufficient_evidence=False, citations=[]
    )
    return {"reply": reply}


def echo_graph(state_schema: type = EchoState) -> StateGraph:
    graph = StateGraph(state_schema)
    graph.add_node("echo", echo)
    graph.add_edge(START, "echo")
    graph.add_edge("echo", END)
    return graph


ECHO = Workflow(name="echo", description="Repeats the message back.", graph=echo_graph())


def run(workflows, llm: FakeLLM, question: str = "Say hello") -> dict:
    graph = build_chat_graph(InMemorySaver(serde=checkpoint_serializer(workflows)), workflows)
    context = ChatContext(
        user=USER,
        db=None,  # type: ignore[arg-type]
        embedder=None,  # type: ignore[arg-type]
        llm=llm,
        analytics=None,  # type: ignore[arg-type]
        crm=None,  # type: ignore[arg-type]
        thread_id=uuid.uuid4(),
    )
    return graph.invoke(new_turn(question), thread_config(USER, uuid.uuid4()), context=context)


def test_the_registered_workflows():
    assert [workflow.name for workflow in WORKFLOWS] == ["knowledge", "analytics", "crm", "report"]


def test_a_registered_workflow_is_routed_to_by_the_model():
    llm = FakeLLM(replies=[{"workflow": "echo"}])

    state = run([knowledge.WORKFLOW, ECHO], llm)

    assert state["workflow"] == "echo"
    assert state["reply"].answer == "echo: Say hello"
    # One model call, to the router, which was offered every workflow by description.
    [(system, messages)] = llm.calls
    assert "- knowledge: Questions answered from company documents" in system
    assert "- echo: Repeats the message back." in system
    assert messages[-1].content == "Say hello"


def test_the_router_cannot_choose_an_unregistered_workflow():
    llm = FakeLLM(replies=[{"workflow": "crm"}])

    with pytest.raises(LLMError):
        run([knowledge.WORKFLOW, ECHO], llm)


def test_a_workflow_without_a_reply_key_is_rejected_when_the_graph_is_built():
    class NoReply(TypedDict):
        question: str

    broken = Workflow(name="broken", description="", graph=echo_graph(NoReply))

    with pytest.raises(ValueError, match="'broken' state lacks \\['reply'\\]"):
        build_chat_graph(InMemorySaver(), [knowledge.WORKFLOW, broken])


@pytest.mark.parametrize("name", ["knowledge", "router"])
def test_workflow_names_must_be_unique_and_not_the_router(name):
    clash = Workflow(name=name, description="", graph=echo_graph())

    with pytest.raises(ValueError, match="must be unique"):
        build_chat_graph(InMemorySaver(), [knowledge.WORKFLOW, clash])
