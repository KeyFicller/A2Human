"""Hybrid Human-Agent Organization (A2Human Org) layered backend package.

Directory layout:
  - ``orchestration/`` : multi-stage DAG manager, planner, and market store bridge
  - ``memory/``        : 3-tier org memory algorithms (RRF/decay/consolidation) and Postgres service
  - ``governance/``    : Policy-as-Code, PII redaction, prompt-injection defense, auth, audit dossiers
  - ``observability/`` : OTel-compatible Span tracing and Prometheus metrics exposition
  - ``runtime/``       : event-driven reconciler loop, standalone worker, indexed SQLModel repo, DTOs
"""
