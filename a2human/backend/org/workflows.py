"""Bind the two LangGraph workflows to the service adapters at startup."""

from a2human.agent.graph import build_reconcile_graph, build_start_graph
from a2human.backend.org import workflow_io

start_graph = build_start_graph(workflow_io)
reconcile_graph = build_reconcile_graph(workflow_io)


def get_graph_topologies() -> dict[str, str]:
    """Return Mermaid diagrams generated from the two bound workflows."""
    return {
        "engine": "langgraph",
        "startGraphMermaid": start_graph.get_graph().draw_mermaid(),
        "reconcileGraphMermaid": reconcile_graph.get_graph().draw_mermaid(),
    }
