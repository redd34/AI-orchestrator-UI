"""Zero-parameter graph factories for LangGraph Studio / `langgraph dev`.

`langgraph.json` points here rather than at `graph.py` / `work_item.py` directly.

Why this module exists: the API server classifies a graph factory by counting its
*parameters* and ignoring their defaults (`_factory_utils._classify_factory`), accepting
only 0, 1 or 2. `build_run_graph` and `build_work_item_graph` each take three
(`checkpointer`, `runner_factory`, `store`) — all defaulted, so they are zero-*argument*
callable, but that is not the test applied. Attempting to load them directly fails with:

    ValueError: Graph factory must take 0, 1, or 2 arguments.
    Got 3 parameters: ['checkpointer', 'runner_factory', 'store']

Wrapping is preferable to collapsing the builders' signatures, which would churn the
interface every other module and test already depends on.

The server supplies its own checkpointer, so these deliberately pass none. Registry
writes are skipped here (`store=None`) — Studio is for driving and inspecting graphs,
while the CLI owns the persistent run registry.
"""

from __future__ import annotations

from orchestra.graph import build_run_graph
from orchestra.work_item import build_work_item_graph


def run_graph():
    """The orchestrator: decide on work items, then drive one child thread per item."""
    return build_run_graph()


def work_item_graph():
    """A single work item in isolation — both review loops and its own gates."""
    return build_work_item_graph()
