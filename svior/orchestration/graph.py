"""The svior task workflow as a real LangGraph StateGraph.

Topology::

    START -> planner -> executor -> verify -> reviewer -> finish -> END
                 ^         |          |          |
                 |         +-- failure routing --+
                 +------------- rework <---------+

``planner``/``executor``/``reviewer`` invoke the injected runtime executor
once per attempt; ``verify`` performs independent artifact validation;
``rework`` starts the next bounded attempt; ``finish`` records the terminal
outcome in the graph state. Conditional edges decide the successor — no
hand-rolled phase machine.

Durability split: LangGraph checkpoints (one per completed node, via
AsyncSqliteSaver) are the workflow's durable execution state; svior's
Storage holds the domain projection (Task/Run rows, events, stage records).
A checkpoint is written only *after* a node completes, so resuming a thread
would replay an interrupted node from its start. The orchestrator's durable
stage records make that replay safe: completed stages are restored without
re-invoking the role, and a stage found mid-run escalates to human takeover
instead of replaying possibly-uncertain external effects.
"""
from __future__ import annotations

from typing import Any, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph


class GraphState(TypedDict, total=False):
    """Workflow state, checkpointed after every completed node."""

    task_id: str
    mode: str             # "direct" (executor -> finish) | "verified" (planner -> executor -> verify -> reviewer)
    attempt: int            # 0-based attempt index (bounded rework)
    max_rework: int
    run_id: str             # Run row for the current attempt
    started_at: float       # freshness anchor for artifact validation
    plan: dict
    planner_result: dict
    executor_result: dict
    evidence: list[dict]    # independently validated Artifact dicts
    evidence_ok: bool
    reviewer_result: dict
    verdict: dict
    review_accepted: bool
    failure: dict           # {"reason": str, "run_state": "error"|"done"}
    outcome: dict           # terminal projection payload set by finish


class WorkflowHarness(Protocol):
    """Node implementations supplied by the orchestrator."""

    async def planner_node(self, state: GraphState) -> dict: ...
    async def executor_node(self, state: GraphState) -> dict: ...
    async def verify_node(self, state: GraphState) -> dict: ...
    async def reviewer_node(self, state: GraphState) -> dict: ...
    async def rework_node(self, state: GraphState) -> dict: ...
    async def finish_node(self, state: GraphState) -> dict: ...


def route_start(state: GraphState) -> str:
    return "executor" if state.get("mode") == "direct" else "planner"


def route_after_planner(state: GraphState) -> str:
    if (state.get("planner_result") or {}).get("ok"):
        return "executor"
    return _route_failure(state)


def route_after_executor(state: GraphState) -> str:
    if (state.get("executor_result") or {}).get("ok"):
        return "finish" if state.get("mode") == "direct" else "verify"
    return _route_failure(state)


def route_after_verify(state: GraphState) -> str:
    return "reviewer" if state.get("evidence_ok") else _route_failure(state)


def route_after_reviewer(state: GraphState) -> str:
    return "finish" if state.get("review_accepted") else _route_failure(state)


def route_after_rework(state: GraphState) -> str:
    return "executor" if state.get("mode") == "direct" else "planner"


def _route_failure(state: GraphState) -> str:
    failures = int(state.get("attempt", 0)) + 1
    return "rework" if failures <= int(state.get("max_rework", 1)) else "finish"


def build_graph(harness: WorkflowHarness, checkpointer: Any = None):
    """Compile the direct/verified orchestration StateGraph."""
    graph = StateGraph(GraphState)
    graph.add_node("planner", harness.planner_node)
    graph.add_node("executor", harness.executor_node)
    graph.add_node("verify", harness.verify_node)
    graph.add_node("reviewer", harness.reviewer_node)
    graph.add_node("rework", harness.rework_node)
    graph.add_node("finish", harness.finish_node)
    graph.add_conditional_edges(START, route_start,
                                {"planner": "planner", "executor": "executor"})
    for source, router in (("planner", route_after_planner),
                           ("executor", route_after_executor),
                           ("verify", route_after_verify),
                           ("reviewer", route_after_reviewer)):
        graph.add_conditional_edges(source, router,
            {"executor": "executor", "verify": "verify", "reviewer": "reviewer",
             "rework": "rework", "finish": "finish"})
    graph.add_conditional_edges("rework", route_after_rework,
                                {"planner": "planner", "executor": "executor"})
    graph.add_edge("finish", END)
    return graph.compile(checkpointer=checkpointer)
