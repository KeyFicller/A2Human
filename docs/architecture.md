# Agent and backend boundaries

A2Human runs the Agent and its service adapters in the same Python process. The Agent package can also run by itself. The boundary is a pair of Python protocols defined by the Agent. A separate network service would add a second failure point to every transition, so the current design uses local asynchronous calls.

```mermaid
flowchart LR
  subgraph Backend["a2human/backend"]
    API["FastAPI · A2A · MCP · WebSocket"]
    Manager["Run manager and worker"]
    IO["Workflow adapters"]
    Market["Task market"]
    Storage[("PostgreSQL · Redis")]
    API --> Manager
    API --> Market
    IO --> Market
    Market --> Storage
    IO --> Storage
  end
  subgraph Agent["a2human/agent"]
    Graph["Start and reconcile graphs"]
    Ports["StartPorts · ReconcilePorts"]
    Plan["Planner · policy · aggregation"]
    Memory["Memory retrieval and eligibility"]
    Graph --> Plan
    Graph --> Memory
    Graph --> Ports
  end
  Manager --> Graph
  IO -. implements .-> Ports
```

## Follow a rollout review through the code

1. The [run manager](../a2human/backend/org/manager.py) assigns an ID. [Workflow wiring](../a2human/backend/org/workflows.py) binds the two graph builders to [backend operations](../a2human/backend/org/workflow_io.py).
2. The [start graph](../a2human/agent/graph.py) asks for active memories and available members. [Retrieval](../a2human/agent/memory.py) ranks relevant records. The [policy](../a2human/agent/policy.py) blocks a direct answer from memory for a billing rollout. The [planner](../a2human/agent/planner.py) checks skills and dependencies, then emits a plan. The configured model is optional. The offline fallback selects requested or available skills using deterministic rules.
3. The [market adapter](../a2human/backend/org/market_bridge.py) creates initial tasks and holds dependent reviews until their inputs settle. The backend stores run and task rows. A caller can disconnect while the review is pending.
4. On each advance, the backend acquires a Redis lock and loads the run. The reconcile graph receives plain data. Unfinished work returns through the progress branch. Once the tasks settle, the Agent compares verdicts. A model summary cannot clear a detected approve/reject conflict.
5. The arbitration branch requests a human decision. If nobody is available, the run can finish with an unresolved conflict. The memory eligibility check excludes unresolved conflicts. The [integration test](../tests/test_org_workflow.py) covers a reviewer responding and the caller polling a completed run again.

## What each check demonstrates

Run commands from the repository root with Python 3.12 or later and uv.

| Check | Command | Scope |
| --- | --- | --- |
| Agent replay | `uv run --isolated --locked --only-group agent python -m evals.agent_replay` | Both LangGraph workflows, synthetic roster and verdicts, in-memory adapters |
| Architecture | `uv run --locked --extra dev python -m pytest --noconftest tests/test_agent_boundary.py` | Dependency direction, replay outcome and a conflicting model response |
| Scenario suite | `uv run --locked python -m evals.org_trajectories` | Deterministic component regressions including routing, memory, policy and budgets |
| Service integration | `uv run --locked --extra dev python -m pytest tests/test_org_workflow.py` | Production adapters with temporary PostgreSQL and Redis containers. Requires Docker |

The [CI workflow](../.github/workflows/org-eval.yml) also installs the Agent dependencies alone and uploads replay and scenario JSON. These checks establish control flow on fixed inputs. They do not measure real model accuracy, throughput or human review quality.

## Operational limits

- PostgreSQL stores run progress. LangGraph's in-memory checkpoints are process-local. Each advance reads durable state again.
- A high-risk plan can warn that no human is online. Treat a completed run as a workflow status, not authorization to execute a deployment.
- The illustrative offline evaluator uses scripted inputs. Production planning and synthesis may call the configured model. Keep real credentials and private task data out of evaluation fixtures.

## Internal import migration

The public HTTP endpoints and the commands `a2human.main:app`, `python -m a2human.migrate` and `python -m a2human.org.worker` remain available. Python callers importing internal modules must update their imports.

| Previous location | Current location |
| --- | --- |
| `a2human.org.orchestration.planner` and `a2human.org.memory.engine` | `a2human.agent.planner` and `a2human.agent.memory` |
| `a2human.org.orchestration.graph` | Builders in `a2human.agent.graph`, configured graphs in `a2human.backend.org.workflows` |
| `a2human.org.orchestration.manager` | `a2human.backend.org.manager` |
| `a2human.domain`, `routers`, `protocols`, `persistence` | Corresponding modules under `a2human.backend` |
