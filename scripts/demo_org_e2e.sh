#!/usr/bin/env bash
# End-to-End Live Demo for A2Human Org (BS Human + CS Personal Agent + 1-to-Many + Org Memory)
#
# Prerequisites:
#   1. Start Postgres, Redis, and FastAPI (e.g., `docker compose up --build -d`)
#   2. Optional: in another terminal, connect a CS Personal Agent:
#      python scripts/cs_agent_client.py --server ws://127.0.0.1:3848/api/ws/agent --name "Alice Code Agent" --skill code_review
#   3. Run this script:
#      bash scripts/demo_org_e2e.sh

set -euo pipefail

ORIGIN="${ORIGIN:-http://127.0.0.1:3848}"

echo "==> 1. Publishing a BS Human specialist and going on duty..."
HUMAN_ID=$(curl -sS -X POST "$ORIGIN/api/agents" \
  -H "content-type: application/json" \
  -d '{
    "name": "Maya Lead (BS)",
    "bio": "Handles final product and risk sign-off",
    "skills": [{"name": "risk_review", "description": "Final risk decision for production releases"}]
  }' | python3 -c "import sys, json; print(json.load(sys.stdin)['id'])")

curl -sS -X POST "$ORIGIN/api/agents/$HUMAN_ID" \
  -H "content-type: application/json" \
  -d '{"available": true}' >/dev/null
echo "    BS Human online: $HUMAN_ID"

echo "==> 2. Checking hybrid roster (BS humans + CS Personal Agents)..."
curl -sS "$ORIGIN/api/org/roster" | python3 -m json.tool | head -n 30

echo "==> 3. Dispatching a 1-to-Many goal to Server Org Manager Agent..."
RUN_JSON=$(curl -sS -X POST "$ORIGIN/api/org/runs" \
  -H "content-type: application/json" \
  -d '{
    "goal": "Approve Q4 billing v2 rollout and verify rollback readiness",
    "callerId": "demo-script"
  }')
echo "$RUN_JSON" | python3 -m json.tool
RUN_ID=$(echo "$RUN_JSON" | python3 -c "import sys, json; print(json.load(sys.stdin)['id'])")

echo "==> 4. Submitting BS Human decision for any assigned subtask..."
BS_TASK_ID=$(echo "$RUN_JSON" | python3 -c "
import sys, json
data = json.load(sys.stdin)
for st in data.get('subtasks', []):
    if st.get('nodeType') == 'human_bs' and st.get('taskId'):
        print(st['taskId'])
        break
")
if [ -n "$BS_TASK_ID" ]; then
  curl -sS -X POST "$ORIGIN/api/tasks/$BS_TASK_ID" \
    -H "content-type: application/json" \
    -d "{\"agentId\": \"$HUMAN_ID\", \"action\": \"artifact\", \"text\": \"Approve: billing v2 rollback checklist verified.\"}" >/dev/null
  echo "    BS Human submitted artifact for task $BS_TASK_ID"
fi

echo "==> 5. Advancing Org Run (Fan-In aggregation + scoring + memory distillation)..."
sleep 1
curl -sS -X POST "$ORIGIN/api/org/runs/$RUN_ID/advance" | python3 -m json.tool

echo "==> 6. Inspecting Shared Organizational Memory..."
curl -sS "$ORIGIN/api/org/memories" | python3 -m json.tool

echo "==> 7. Re-submitting similar goal to observe Memory Containment Hit..."
curl -sS -X POST "$ORIGIN/api/org/runs" \
  -H "content-type: application/json" \
  -d '{
    "goal": "Approve Q4 billing v2 rollout and verify rollback readiness",
    "callerId": "demo-script"
  }' | python3 -m json.tool
