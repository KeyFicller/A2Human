"""Enforce the dependency direction and exercise the graph with no service adapters."""

import ast
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from a2human.agent import planner

ROOT = Path(__file__).resolve().parents[1]


def test_agent_imports_no_application_or_storage_modules():
    forbidden = {"fastapi", "starlette", "redis", "sqlalchemy", "sqlmodel", "asyncpg", "alembic"}
    violations = []
    for path in (ROOT / "a2human/agent").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    if node.level > len(path.relative_to(ROOT / "a2human/agent").parts):
                        violations.append(f"{path.name}:{node.lineno} relative import leaves agent package")
                    continue
                names = [node.module or ""]
            else:
                continue
            for name in names:
                root = name.partition(".")[0]
                if root in forbidden or (root == "a2human" and name.split(".")[1:2] != ["agent"]):
                    violations.append(f"{path.name}:{node.lineno} imports {name}")
    assert not violations, violations


def test_offline_replay_in_clean_interpreter():
    result = subprocess.run(
        [sys.executable, "-m", "evals.agent_replay"], cwd=ROOT, check=True, capture_output=True, text=True,
        env={"ORG_LLM_BASE_URL": "", "PYTHONUTF8": "1"},
    )
    report = json.loads(result.stdout)
    assert report["risk"] == "high"
    assert report["steps"] == [
        {"skill": "code_review", "preferredNodeType": "agent_cs", "dependsOn": []},
        {"skill": "risk_review", "preferredNodeType": "human_bs", "dependsOn": [0]},
    ]
    assert report["conflictDetected"] is True
    assert report["action"] == "request_human_arbitration"


async def test_model_cannot_clear_a_detected_conflict(monkeypatch):
    reply = {"finalOutput": "Consensus", "conflictDetected": False}
    monkeypatch.setattr(planner, "_call_llm_json", AsyncMock(return_value=reply))
    result = await planner.aggregate_results("Review change", [
        {"subtaskId": "a", "artifact": '{"verdict":"approve"}'},
        {"subtaskId": "b", "artifact": '{"verdict":"reject"}'},
    ], [])
    assert result["conflictDetected"] is True
