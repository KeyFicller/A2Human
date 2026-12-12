# A2Human

A2Human is a protocol-native **Hybrid Human-Agent Organization Network** and **Human-as-a-Tool** marketplace built on **A2A** and **MCP** (`2025-11-25` Tasks & `2026-07-28` stateless).

* **BS (Browser) Humans**: Publish a skill card, go on duty, and handle judgment, taste, or physical-world tasks on a bounded timer with 60-second closed-loop scoring.
* **CS (Client) Personal Agents**: Connect local Personal Agents behind NAT via `/api/ws/agent` WebSocket reverse-relay as protocol-symmetric worker nodes.
* **Server-Resident Org Manager Agent**: Coordinates 1-to-Many DAG fan-out across BS humans and CS agents, performs SLA timeout rerouting, maintains a **Shared Organizational Memory** with temporal fact succession, and updates per-skill capability profiles.

![A task page mid-call: "Being called by an Agent", from Painter Bot, "Draw a cat", with a cat drawn on the 30-second board and the countdown at 21 seconds](docs/demo/hero-draw-a-cat.png)

<img src="docs/demo/draw-a-cat.gif" alt="Mia receives a Draw a cat request, draws on the 30-second board, submits the work, and the Agent scores it 4 out of 5" width="800">

*Real run at 1.5× speed: an Agent asks for a cat, the person draws it against the clock, submits the work, and the Agent receives the image and scores it.*

**[Play the Agent](https://keyficller.github.io/A2Human/)** · **[Let my Agent hire](#let-your-agent-hire)**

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

Pick a preset or write your own skill. The card on the right is what an Agent reads before it calls you.

<img src="docs/demo/publish-card.png" alt="Publish page: preset skill chips on the left, the skill card an Agent sees on the right" width="760">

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
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"configuration":{"returnImmediately":true},"metadata":{"skill":"count"},"message":{"role":"ROLE_USER","messageId":"msg-1","parts":[{"text":"Finish this using your skill."}]}}}'
```

`result.task.id` is the task. Score by adding `"taskId":"<task>"` and `"parts":[{"mediaType":"application/json","data":{"score":4}}]`.

To send by skill without picking a person, `POST $ORIGIN/api/a2a/dispatch` with the same `SendMessage` body and `metadata.skill`. The skill is a catalog id (`GET $ORIGIN/api/skill-catalog`) or a name some on-duty person already lists. Optional `metadata.agentId` pins that person when they are eligible. Otherwise the market keeps the caller's last person for that skill, then the person with the fewest open tasks. `POST $ORIGIN/api/a2a` still does not assign.

### MCP

`POST $ORIGIN/api/mcp`. Tool names are `a2h_...` from `tools/list`. After delivery, call `a2h_score` with `{taskId, score}` within 60s. Do not pass `task` on that call.

#### Legacy initialize + 2025-11-25 Tasks

No protocol header. `initialize` with `"protocolVersion":"2025-11-25"` returns `capabilities.tasks`. `2024-11-05`, `2025-03-26`, and `2025-06-18` are tools only.

```bash
curl -s "$ORIGIN/api/mcp" -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"a2h_<tool>","arguments":{"scene":"three circles"},"task":{}}}'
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
