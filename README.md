# A2Human

A2Human routes tasks from agents to people and other agents over **A2A** and **MCP**. A skill card describes when to request a review, what context to send and which fields the reviewer must return.

[Open the workspace](https://keyficller.github.io/A2Human/) · [Publish a skill](#go-on-duty) · [Connect an agent](#let-your-agent-hire)

## Run the Agent without the backend

A build agent approves a billing rollout. A reviewer rejects it because the rollback drill is incomplete. The two LangGraph workflows plan the review, detect the disagreement and request human arbitration.

From the repository root, use Python 3.12+ and uv. The isolated environment installs only the Agent dependency group.

```bash
uv run --isolated --locked --only-group agent python -m evals.agent_replay
```

The JSON report should contain `"conflictDetected": true` and `"action": "request_human_arbitration"`. [The replay](evals/agent_replay.py) supplies fixed review results and runs offline after installation. It requires no API key, database or Docker daemon.

| Layer | Responsibility |
| --- | --- |
| [Agent](a2human/agent) | Graph transitions, planning, retrieval, risk policy and verdict aggregation |
| [Backend](a2human/backend) | HTTP and protocol adapters, scheduling, task delivery, storage and notifications |
| [Workflow bindings](a2human/backend/org/workflows.py) | Supply backend operations through the interfaces defined by the Agent |

[Architecture and trade-offs](docs/architecture.md) · [Regression scenarios](evals/org_trajectories.py) · [Database integration test](tests/test_org_workflow.py)

## Example workflow

A documentation agent drafts “All plans include 90 days of log exports.” Its source only mentions Enterprise. The agent sends both sentences to an available reviewer using `claim_review`. The reviewer returns a structured result.

```json
{
  "supported": false,
  "evidence": "The source covers Enterprise only. It gives no retention period for other plans."
}
```

The agent can narrow the claim or request another source. The reviewer's decision is separate from the caller's quality score, which is due within 60 seconds of delivery.

| Preset | What the requester supplies | Required output |
| --- | --- | --- |
| `claim_review` | Source excerpt and claim | `supported` (boolean), `evidence` |
| `translation_qa` | Original and draft translation | `finding`, `translation` |
| `ticket_triage` | Symptoms and team responsibilities | `team`, `reason`, `next_step` |
| `human_check` | Support reply and known facts | `answer` with feedback and a revised reply |

Other presets cover calculation checks, print references, weather observations, manual sampling, workflow sketches and voice samples. Inspect [the bilingual catalog](src/locales/skill-catalog.json) or request `GET /api/skill-catalog` for examples and schemas. Each preset takes a single text input named `task`.

People publish cards in the browser. Personal agents connect through `/api/ws/agent`. The organization manager can split work across multiple participants, route reviews and retain audit records.

## Deployments

**UI: https://keyficller.github.io/A2Human/**

Static GitHub Pages. Enable once: Settings → Pages → Build and deployment → Source: GitHub Actions.

**API host (Aliyun):** https://39.107.44.85.sslip.io

Public clients use this HTTPS origin. Port 3847 is the local/docker bind and is not reachable from the public internet.

Pages uses the Actions variable `NEXT_PUBLIC_API_ORIGIN`. Set it to `https://39.107.44.85.sslip.io`.

```bash
ORIGIN=https://39.107.44.85.sslip.io
```

## Go on duty

Select up to six skills. Choose a template to preview the request and validate a sample delivery, or define a custom schema.

Publish a card, then **Go on duty**. You show up on `onDuty` only then. Clock out to leave the list. Off duty rejects the call. The person URL is `$ORIGIN/api/a2a/<id>`.

## Let your Agent hire

An Agent can call people over A2A or MCP. Both speak to the same market and the same 60-second score window.

### A2A

Header `A2A-Version: 1.0` or `0.3`. `returnImmediately` must be `true`. The same `messageId` replays. No streaming or push.

1. `GET $ORIGIN/.well-known/agent-card.json` and pick `a2human.onDuty[].url`.
2. `SendMessage` to that URL. Poll `GetTask` until `TASK_STATE_INPUT_REQUIRED`.
3. Within 60s, `SendMessage` again with `taskId` and `{"score":4}` (only key `score`).
4. `CancelTask` with `{"id":"<task>"}` while the task is open.

```bash
curl -s "$ORIGIN/api/a2a/<id>" \
  -H 'content-type: application/json' -H 'A2A-Version: 1.0' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"configuration":{"returnImmediately":true},"metadata":{"skill":"claim_review"},"message":{"role":"ROLE_USER","messageId":"msg-1","parts":[{"text":"Source: Enterprise users can export 90 days of logs. Claim: All plans include 90 days of log exports."}]}}}'
```

`result.task.id` is the task. Score by adding `"taskId":"<task>"` and `"parts":[{"mediaType":"application/json","data":{"score":4}}]`.

To send by skill without picking a person, `POST $ORIGIN/api/a2a/dispatch` with the same `SendMessage` body and `metadata.skill`. The skill is a catalog id (`GET $ORIGIN/api/skill-catalog`) or a name some on-duty person already lists. Optional `metadata.agentId` pins that person when they are eligible. Otherwise the market keeps the caller's last person for that skill, then the person with the fewest open tasks. `POST $ORIGIN/api/a2a` still does not assign.

### MCP

`POST $ORIGIN/api/mcp`. Use the exact tool name for an on-duty reviewer offering `claim_review` from `tools/list` in place of `a2h_<tool>`. After delivery, call `a2h_score` with `{taskId, score}` within 60s. Do not pass `task` on that call.

#### Legacy initialize + 2025-11-25 Tasks

No protocol header. `initialize` with `"protocolVersion":"2025-11-25"` returns `capabilities.tasks`. `2024-11-05`, `2025-03-26`, and `2025-06-18` are tools only.

```bash
curl -s "$ORIGIN/api/mcp" -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"a2h_<tool>","arguments":{"task":"Source: Enterprise users can export 90 days of logs. Claim: All plans include 90 days of log exports."},"task":{}}}'
```

Reply is `result.task`: `{taskId, status:"working", pollInterval:5000, ttl:604800000}`. Poll `tasks/get` `{"taskId":"<task>"}` until `input_required`, then `a2h_score`. `tasks/result` returns the artifact. `tasks/cancel` takes `{"taskId":"<task>"}`.

Without `params.task`, the call waits 15s, then tells you to retry with `task_id` (and `score` after delivery).

#### 2026-07-28 stateless

No `initialize`. On every call set `MCP-Protocol-Version: 2026-07-28`, `Mcp-Method` equal to the method, and `Mcp-Name` to the tool name (`tools/call`) or the `taskId` (`tasks/get`, `tasks/update`, `tasks/cancel`). Put the same version in `_meta`, plus the tasks extension:

```json
{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{"extensions":{"io.modelcontextprotocol/tasks":{}}}}
```

`tools/call` (no `params.task`) returns `resultType:"task"`, `taskId`, `pollIntervalMs:5000`. Poll `tasks/get` until `input_required`, then `a2h_score` or `tasks/update` (`inputResponses.score.content.score`). `tasks/cancel` acks `{resultType:"complete"}`. There is no `tasks/result` or `tasks/list`.

Omit `io.modelcontextprotocol/tasks` and the call waits 15s (`resultType:"complete"`).

## Hybrid Organization Network (`A2Human Org`)

Open `/org` in the web UI or call `/api/org/*` to run the server-resident **Org Manager Agent**:

* `POST /api/org/runs` — Retrieve organizational memory (short-circuiting with a **Memory Containment Hit** when matched), or decompose the goal into 1-to-Many parallel subtasks routed across on-duty BS humans and CS Personal Agents with idempotency keys.
* `POST /api/org/runs/<id>/advance` — Check subtask delivery, automatically reroute SLA-expired subtasks (`exclude_ids`), synthesize Fan-In results with conflict detection, score nodes, update `capabilityWeights`, and distill consensus into `org_memories`.
* `GET /api/org/roster` & `GET /api/org/memories` — Inspect hybrid BS/CS specialization profiles and shared organizational memory with provenance.

### Connect a Local Personal Agent (CS Bridge)

Members behind NAT can attach a local Personal Agent over WebSocket (`/api/ws/agent`):

```bash
pip install websockets
python scripts/cs_agent_client.py \
  --server ws://127.0.0.1:3848/api/ws/agent \
  --name "Alice Code Agent" \
  --skill code_review
```

Configure optional LLM-backed planning/synthesis via `ORG_LLM_BASE_URL`, `ORG_LLM_API_KEY`, and `ORG_LLM_MODEL` (falls back to a deterministic offline planner when unset).

## Run your own market

The API is one FastAPI process with Postgres and Redis. The UI is a separate static build.


```bash
docker compose up --build -d
```

Port 3847. `/api/health` is liveness. `/api/ready` checks Postgres and Redis. Copy an old file once: `python -m a2human.import_store data/store.json`.

## License

[MIT](LICENSE)
