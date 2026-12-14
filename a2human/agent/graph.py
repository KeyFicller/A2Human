"""LangGraph StateGraph definitions for the Server-Resident Org Manager Agent.

Two explicit, inspectable StateGraphs power the Org Manager lifecycle:
  1. ``start_graph``     : retrieve_memory -> plan_dag -> (finalize_containment | fanout_dispatch)
  2. ``reconcile_graph`` : sync_and_unlock -> (persist_progress | fanin_aggregate -> (spawn_arbitration | score_and_finalize))

Both graphs compile with a LangGraph Checkpointer (``MemorySaver``) and expose
native Mermaid topology through the compiled graph API.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from a2human.agent.guardrails import TokenBudget
from a2human.agent.memory import embed_text_async, search_memories
from a2human.agent.planner import aggregate_results, plan_dag
from a2human.agent.tracing import make_span, now_ms


class OrgStartState(TypedDict, total=False):
    """Carry a request through retrieval, planning and initial dispatch.

    Attributes:
        run_id: Stable identifier shared by the plan and its dispatch keys.
        org_id: Organization used to scope retrieval.
        goal: Request supplied by the caller.
        caller_id: Identity recorded on the run.
        requested_skills: Optional preferences for the offline planner.
        max_tokens: Model budget for the run.
        webhook_url: Optional notification destination.
        now: Time supplied by the host when starting the run.
        on_duty_nodes: Available participants and their skills.
        memory_hits: Evidence and prior answers ranked for this goal.
        procedural_hits: Candidate workflow templates.
        spans: Timings collected by completed nodes.
        plan: Policy checks, memory decision and planned steps.
        budget_dict: Token counts carried into later reconciliation.
        result: Serialized outcome supplied by the terminal node.
    """
    run_id: str
    org_id: str
    goal: str
    caller_id: str
    requested_skills: list[str] | None
    max_tokens: int
    webhook_url: str | None
    now: datetime
    on_duty_nodes: list[dict[str, Any]]
    memory_hits: list[dict[str, Any]]
    procedural_hits: list[dict[str, Any]]
    spans: list[dict[str, Any]]
    plan: dict[str, Any]
    budget_dict: dict[str, int]
    result: dict[str, Any]


class OrgReconcileState(TypedDict, total=False):
    """Carry one reconciliation pass across the host and Agent boundary.

    Attributes:
        run_id: Run to advance.
        max_reroutes: Replacement limit for each step.
        now: Reference time for deadlines and persistence.
        goal: Original request used during synthesis.
        memory_hits: Context retained with the original run.
        snapshot: Host-owned data passed between adapters without ORM objects.
        plan_copy: Working copy of the plan with retry history and metrics.
        webhook_url: Optional destination for progress events.
        all_done: Whether all steps have delivered or timed out.
        delivered_by_stage: Evidence keyed by stage index.
        agg: Combined verdicts, scores and filtering metrics.
        budget_dict: Model token counts after synthesis.
        needs_arbitration: Whether to ask a human to resolve conflicting reviews.
        result: Serialized run returned when this pass ends.
    """
    run_id: str
    max_reroutes: int
    now: datetime
    goal: str
    memory_hits: list[dict[str, Any]]
    snapshot: dict[str, Any]
    plan_copy: dict[str, Any]
    webhook_url: str | None
    all_done: bool
    delivered_by_stage: dict[int, dict[str, Any]]
    agg: dict[str, Any]
    budget_dict: dict[str, int]
    needs_arbitration: bool
    result: dict[str, Any]


class StartPorts(Protocol):
    """External operations required to start a run."""

    async def load_context(self, org_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Load the inputs needed to plan a run.

        Args:
            org_id: Organization whose active memories to retrieve.

        Returns:
            Active memories and the current on-duty roster, in that order.
        """
        ...

    async def reinforce_memory_hits(self, hit_ids: list[str]) -> None:
        """Record access to the memories selected for planning.

        Args:
            hit_ids: Memory identifiers whose access counts should increase.
        """
        ...

    async def finalize_containment(self, state: OrgStartState) -> dict[str, Any]:
        """Complete a run directly from a matching memory.

        Args:
            state: Start state containing a direct answer and its provenance.

        Returns:
            A result update with the completed run and no subtasks.
        """
        ...

    async def fanout_dispatch(self, state: OrgStartState) -> dict[str, Any]:
        """Dispatch ready steps and retain dependent steps for later.

        Args:
            state: Start state containing a verified plan and timing information.

        Returns:
            A result update with the run and its initial subtask assignments.
        """
        ...


class ReconcilePorts(Protocol):
    """The host owns durable state, scheduling and delivery."""

    async def sync_and_unlock(self, state: OrgReconcileState) -> dict[str, Any]:
        """Collect deliveries, reroute failed work and release ready stages.

        Args:
            state: Reconciliation inputs with the run ID, current time and retry limit.

        Returns:
            A terminal result or a state update with the run snapshot, stage deliveries
            and completion flag.
        """
        ...

    async def persist_progress(self, state: OrgReconcileState) -> dict[str, Any]:
        """Save unfinished work for the next reconciliation cycle.

        Args:
            state: Current snapshot and plan with updated routing information.

        Returns:
            A result update containing the pending run and its subtasks.
        """
        ...

    async def spawn_arbitration(self, state: OrgReconcileState) -> dict[str, Any]:
        """Request human review of conflicting results.

        Args:
            state: Run snapshot, delivered evidence and aggregation decision.

        Returns:
            A pending run with an arbitration task, or a cleared arbitration request
            when no reviewer is available.
        """
        ...

    async def score_and_finalize(self, state: OrgReconcileState) -> dict[str, Any]:
        """Apply scores and persist the final run outcome.

        Args:
            state: Snapshot, aggregation result and remaining budget information.

        Returns:
            A result update with the completed or dead-lettered run.
        """
        ...


async def retrieve_context(
    goal: str, org_id: str, active_memories: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Retrieve evidence and workflow templates for planning or replay.

    Args:
        goal: Objective to embed and rank against.
        org_id: Organization whose records may be returned.
        active_memories: Candidate records supplied by the host.

    Returns:
        Two ranked lists containing up to five semantic or episodic records and up to
        three procedural templates, respectively.
    """
    query_embedding = await embed_text_async(goal)
    memory_hits = search_memories(
        active_memories,
        goal,
        top_k=5,
        query_embedding=query_embedding,
        org_id=org_id,
        memory_types={"semantic", "episodic"},
    )
    procedural_hits = search_memories(
        active_memories,
        goal,
        top_k=3,
        query_embedding=query_embedding,
        org_id=org_id,
        memory_types={"procedural"},
    )
    return memory_hits, procedural_hits


async def _node_retrieve_memory(state: OrgStartState, ports: StartPorts) -> dict[str, Any]:
    t_mem = now_ms()
    org_id = state["org_id"]
    goal = state["goal"]
    active_memories, on_duty_nodes = await ports.load_context(org_id)

    memory_hits, procedural_hits = await retrieve_context(goal, org_id, active_memories)
    span = make_span(
        state["run_id"],
        "org.memory.retrieve",
        t_mem,
        attributes={"memoryHits": len(memory_hits), "proceduralHits": len(procedural_hits), "onDutyNodes": len(on_duty_nodes)},
    )
    await ports.reinforce_memory_hits([m["id"] for m in (memory_hits[:2] + procedural_hits[:1])])
    return {
        "on_duty_nodes": on_duty_nodes,
        "memory_hits": memory_hits,
        "procedural_hits": procedural_hits,
        "spans": [span],
    }


async def _node_plan_dag(state: OrgStartState) -> dict[str, Any]:
    t_plan = now_ms()
    budget = TokenBudget(max_tokens=state["max_tokens"])
    plan = await plan_dag(
        state["run_id"],
        state["goal"],
        state["on_duty_nodes"],
        state["memory_hits"],
        requested_skills=state.get("requested_skills"),
        procedural_hits=state["procedural_hits"],
        budget=budget,
    )
    spans = list(state.get("spans") or [])
    spans.append(
        make_span(
            state["run_id"],
            "org.planner.plan_dag",
            t_plan,
            attributes={
                "containedByMemory": bool(plan.get("containedByMemory")),
                "riskTier": (plan.get("policyDecision") or {}).get("riskTier"),
                "subtasksPlanned": len(plan.get("subtasks") or []),
                "usedTokens": budget.used_tokens,
            },
        )
    )
    plan["spans"] = spans
    plan["tokenBudget"] = budget.to_dict()
    if state.get("webhook_url"):
        plan["webhookUrl"] = state["webhook_url"]
    return {"plan": plan, "spans": spans, "budget_dict": budget.to_dict()}


def _route_after_plan(state: OrgStartState) -> str:
    return "finalize_containment" if state["plan"].get("containedByMemory") else "fanout_dispatch"


def _route_after_sync(state: OrgReconcileState) -> str:
    if state.get("result") is not None:
        return END
    return "fanin_aggregate" if state.get("all_done") else "persist_progress"


async def _node_fanin_aggregate(state: OrgReconcileState) -> dict[str, Any]:
    run_id = state["run_id"]
    plan_copy = dict(state["plan_copy"])
    spans_list = list(plan_copy.get("spans") or [])
    subtask_results = list((state.get("delivered_by_stage") or {}).values())
    raw_budget = plan_copy.get("tokenBudget") or {}
    budget = TokenBudget(max_tokens=int(raw_budget.get("maxTokens", 8000)), used_tokens=int(raw_budget.get("usedTokens", 0)))

    t_fanin = now_ms()
    if not subtask_results:
        agg: dict[str, Any] = {
            "finalOutput": "[DEAD_LETTER] All subtasks timed out or failed within SLA.",
            "conflictDetected": False,
            "injectionDetected": False,
            "piiRedacted": 0,
            "scores": {},
        }
    else:
        agg = await aggregate_results(state["goal"], subtask_results, state["memory_hits"], budget=budget)
        spans_list.append(
            make_span(
                run_id,
                "org.fanin.aggregate",
                t_fanin,
                attributes={
                    "deliveredCount": len(subtask_results),
                    "conflictDetected": bool(agg.get("conflictDetected")),
                    "injectionDetected": bool(agg.get("injectionDetected")),
                    "usedTokens": budget.used_tokens,
                },
            )
        )
        plan_copy["spans"] = spans_list
    plan_copy["tokenBudget"] = budget.to_dict()
    # The original verdicts remain in the next pass. Avoid opening a second
    # arbitration task after a reviewer has already been asked to decide.
    needs_arbitration = bool(agg.get("conflictDetected")) and not plan_copy.get("arbitrationAttempted")
    return {"agg": agg, "plan_copy": plan_copy, "budget_dict": budget.to_dict(), "needs_arbitration": needs_arbitration}


def _route_after_fanin(state: OrgReconcileState) -> str:
    return "spawn_arbitration" if state.get("needs_arbitration") else "score_and_finalize"


def _route_after_arbitration(state: OrgReconcileState) -> str:
    return END if state.get("result") is not None else "score_and_finalize"


def build_start_graph(ports: StartPorts):
    """Compile the workflow for starting a run.

    Args:
        ports: Host operations for context loading, memory reinforcement and dispatch.

    Returns:
        A graph that either returns a stored answer or dispatches the planned work. Its
        checkpoints live in process memory.
    """
    async def retrieve_memory(state: OrgStartState) -> dict[str, Any]:
        return await _node_retrieve_memory(state, ports)

    builder = StateGraph(OrgStartState)
    builder.add_node("retrieve_memory", retrieve_memory)
    builder.add_node("plan_dag", _node_plan_dag)
    builder.add_node("finalize_containment", ports.finalize_containment)
    builder.add_node("fanout_dispatch", ports.fanout_dispatch)

    builder.add_edge(START, "retrieve_memory")
    builder.add_edge("retrieve_memory", "plan_dag")
    builder.add_conditional_edges(
        "plan_dag",
        _route_after_plan,
        {"finalize_containment": "finalize_containment", "fanout_dispatch": "fanout_dispatch"},
    )
    builder.add_edge("finalize_containment", END)
    builder.add_edge("fanout_dispatch", END)
    return builder.compile(checkpointer=MemorySaver())


def build_reconcile_graph(ports: ReconcilePorts):
    """Compile the workflow for advancing an existing run.

    Args:
        ports: Host operations for synchronizing tasks and persisting outcomes.

    Returns:
        A graph that saves pending progress, requests arbitration or finalizes the run.
    """
    builder = StateGraph(OrgReconcileState)
    builder.add_node("sync_and_unlock", ports.sync_and_unlock)
    builder.add_node("persist_progress", ports.persist_progress)
    builder.add_node("fanin_aggregate", _node_fanin_aggregate)
    builder.add_node("spawn_arbitration", ports.spawn_arbitration)
    builder.add_node("score_and_finalize", ports.score_and_finalize)

    builder.add_edge(START, "sync_and_unlock")
    builder.add_conditional_edges(
        "sync_and_unlock",
        _route_after_sync,
        {"fanin_aggregate": "fanin_aggregate", "persist_progress": "persist_progress", END: END},
    )
    builder.add_edge("persist_progress", END)
    builder.add_conditional_edges(
        "fanin_aggregate",
        _route_after_fanin,
        {"spawn_arbitration": "spawn_arbitration", "score_and_finalize": "score_and_finalize"},
    )
    builder.add_conditional_edges(
        "spawn_arbitration",
        _route_after_arbitration,
        {END: END, "score_and_finalize": "score_and_finalize"},
    )
    builder.add_edge("score_and_finalize", END)
    return builder.compile(checkpointer=MemorySaver())
