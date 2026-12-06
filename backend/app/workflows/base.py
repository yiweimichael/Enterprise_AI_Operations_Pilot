"""The workflow contract: a self-contained subgraph the chat graph can route to.

To add a workflow, write a module that defines a `Workflow` and add it to
`WORKFLOWS` in app/workflows/registry.py. Nothing else changes: the chat graph adds
the workflow's subgraph as a node, and the router offers it to the model by its
description.

A workflow's subgraph:

- reads `question` and must set `reply`, the two keys it shares with the chat
  graph's state (ChatState);
- keeps everything else in its own state schema. That state is checkpointed in the
  workflow's own namespace and starts empty on every run, so workflows cannot see
  or overwrite each other's data;
- gets the signed-in user, the database session, and the model clients from
  `runtime.context` (ChatContext), never from its state.
"""

from dataclasses import dataclass, field

from langgraph.graph import StateGraph

# The state keys every workflow shares with the chat graph.
SHARED_KEYS = frozenset({"question", "reply"})


@dataclass(frozen=True)
class Workflow:
    # The router's label for it, and its node name in the chat graph.
    name: str
    # Which requests it handles. The router shows this to the model to choose a workflow.
    description: str
    # Uncompiled: the chat graph compiles it as a subgraph with the shared checkpointer.
    graph: StateGraph
    # Pydantic classes the workflow's state holds, so its checkpoints can be loaded.
    checkpoint_types: tuple[type, ...] = field(default=())
