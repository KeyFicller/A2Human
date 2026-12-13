"""Enterprise 3-Tier Organizational Memory (Episodic / Semantic / Procedural).

Features:
  - Hybrid Retrieval: Vector Cosine + Lexical Overlap fused via Reciprocal Rank Fusion (RRF)
  - Exponential Recency Decay + Importance / Access-Frequency Reinforcement
  - Temporal Fact Succession (closing validUntil on superseded consensus)
  - Memory Consolidation ("Dreaming"): merges clusters of episodic runs into semantic rules
  - Procedural Memory: distills high-scoring DAG plans so the Planner reuses proven templates
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from a2human.org.governance.guardrails import redact_pii

_TOKEN_RE = re.compile(r"[a-z0-9_.\-]+|[\u4e00-\u9fff]")
EMBEDDING_DIM = 64
RECENCY_HALF_LIFE_DAYS = 30.0


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def embed_text(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Compute a normalized token + bigram + char-trigram hashed embedding."""
    tokens = _tokenize(text)
    if not tokens:
        return [0.0] * dim
    features = list(tokens)
    features.extend(f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1))
    for tok in tokens:
        if len(tok) >= 4 and tok.isascii():
            features.extend(f"tri:{tok[i:i + 3]}" for i in range(len(tok) - 2))
    vec = [0.0] * dim
    for feat in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [round(v / norm, 6) for v in vec]


async def embed_text_async(text: str) -> list[float]:
    """Call an OpenAI-compatible /embeddings endpoint when configured, else fallback locally."""
    base_url = os.environ.get("ORG_LLM_BASE_URL", "").strip().rstrip("/")
    api_key = os.environ.get("ORG_LLM_API_KEY", "").strip()
    embed_model = os.environ.get("ORG_EMBED_MODEL", "").strip()
    if base_url and api_key and embed_model:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{base_url}/embeddings",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": embed_model, "input": text},
                )
                resp.raise_for_status()
                data = resp.json()["data"][0]["embedding"]
                if isinstance(data, list) and data:
                    return [float(x) for x in data]
        except Exception:
            pass
    return embed_text(text)


def cosine_similarity(a: list[float] | None, b: list[float] | None) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def lexical_overlap_score(query: str, document: str) -> float:
    """BM25-inspired exact token recall score (captures error codes, IDs, service names)."""
    q_tokens = set(_tokenize(query))
    if not q_tokens:
        return 0.0
    d_tokens = set(_tokenize(document))
    if not d_tokens:
        return 0.0
    matched = q_tokens & d_tokens
    if not matched:
        return 0.0
    # Reward exact recall of query terms + mild Jaccard precision term
    recall = len(matched) / len(q_tokens)
    jaccard = len(matched) / len(q_tokens | d_tokens)
    return round(0.75 * recall + 0.25 * jaccard, 4)


def recency_decay(created_at: str | datetime | None, now: datetime) -> float:
    """Exponential time decay with 30-day half-life (bounded in [0.25, 1.0])."""
    if created_at is None:
        return 1.0
    dt: datetime | None = None
    if isinstance(created_at, datetime):
        dt = created_at
    elif isinstance(created_at, str):
        try:
            dt = datetime.fromisoformat(created_at)
        except ValueError:
            return 1.0
    if dt is None:
        return 1.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
    decayed = math.exp(-math.log(2) * age_days / RECENCY_HALF_LIFE_DAYS)
    return max(0.25, min(1.0, decayed))


def search_memories(
    memories: list[dict[str, Any]],
    query: str,
    scope: str | None = None,
    top_k: int = 5,
    min_score: float = 0.25,
    now: datetime | None = None,
    query_embedding: list[float] | None = None,
    org_id: str | None = None,
    memory_types: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Hybrid retrieval: Vector Cosine + Lexical Recall fused via RRF, Recency Decay & Importance."""
    current = now or _now_utc()
    query_vec = query_embedding if query_embedding is not None else embed_text(query)

    candidates: list[dict[str, Any]] = []
    for item in memories:
        if org_id is not None and (item.get("orgId") or "default") != org_id:
            continue
        if scope and item.get("scope") != scope:
            continue
        mtype = item.get("memoryType") or "semantic"
        if memory_types is not None and mtype not in memory_types:
            continue
        valid_until = item.get("validUntil")
        if isinstance(valid_until, datetime) and valid_until <= current:
            continue
        if isinstance(valid_until, str):
            try:
                if datetime.fromisoformat(valid_until) <= current:
                    continue
            except ValueError:
                pass
        content = item.get("content", "")
        emb = item.get("embedding") or embed_text(content)
        vec_sim = cosine_similarity(query_vec, emb)
        lex_sim = lexical_overlap_score(query, content)
        # Also compare against the Goal line alone so long consensus text doesn't dilute repeat-goal recall
        first_line = content.splitlines()[0] if content else ""
        if first_line.startswith("Goal:"):
            goal_part = first_line[len("Goal:"):].strip()
            goal_sim = max(
                cosine_similarity(query_vec, embed_text(goal_part)),
                lexical_overlap_score(query, goal_part),
            )
            vec_sim = max(vec_sim, goal_sim)
            lex_sim = max(lex_sim, lexical_overlap_score(query, goal_part))
        hybrid_sim = max(vec_sim, 0.6 * vec_sim + 0.4 * lex_sim)
        if hybrid_sim >= min_score:
            candidates.append({
                "item": item,
                "vecSim": vec_sim,
                "lexSim": lex_sim,
                "hybridSim": hybrid_sim,
            })

    if not candidates:
        return []

    # Compute Reciprocal Rank Fusion (RRF, k=60) across vector and lexical rankings
    vec_order = sorted(range(len(candidates)), key=lambda i: candidates[i]["vecSim"], reverse=True)
    lex_order = sorted(range(len(candidates)), key=lambda i: candidates[i]["lexSim"], reverse=True)
    vec_rank = {idx: rank + 1 for rank, idx in enumerate(vec_order)}
    lex_rank = {idx: rank + 1 for rank, idx in enumerate(lex_order)}

    ranked: list[dict[str, Any]] = []
    for idx, entry in enumerate(candidates):
        item = entry["item"]
        rrf = (1.0 / (60.0 + vec_rank[idx])) + (1.0 / (60.0 + lex_rank[idx]))
        decay = recency_decay(item.get("createdAt"), current)
        importance = float(item.get("importance", 0.7))
        access_boost = 1.0 + 0.08 * math.log1p(max(0, int(item.get("accessCount", 0))))
        composite = round(rrf * decay * (0.5 + 0.5 * importance) * access_boost * 100.0, 4)
        ranked.append({
            **item,
            "similarity": round(entry["hybridSim"], 4),
            "vectorSimilarity": round(entry["vecSim"], 4),
            "lexicalSimilarity": round(entry["lexSim"], 4),
            "rankScore": composite,
        })

    ranked.sort(key=lambda m: (m["rankScore"], m["similarity"]), reverse=True)
    return ranked[:top_k]


def distill_memory(
    run_id: str,
    goal: str,
    final_output: str,
    participants: list[dict[str, Any]],
    avg_score: float | None,
    scope: str = "org",
    existing_memories: list[dict[str, Any]] | None = None,
    supersede_threshold: float = 0.85,
    now: datetime | None = None,
    content_embedding: list[float] | None = None,
    org_id: str = "default",
    memory_type: str = "semantic",
) -> tuple[dict[str, Any], list[str]]:
    """Create a new distilled organizational memory (PII-redacted) and return superseded IDs."""
    current = now or _now_utc()
    clean_goal, _ = redact_pii(goal.strip())
    clean_output, _ = redact_pii(final_output.strip())
    content = f"Goal: {clean_goal}\nConsensus: {clean_output}"
    vec = content_embedding if content_embedding is not None else embed_text(content)
    superseded_ids: list[str] = []
    for old in existing_memories or []:
        if (old.get("orgId") or "default") != org_id:
            continue
        if (old.get("memoryType") or "semantic") != memory_type:
            continue
        if old.get("scope") != scope or old.get("validUntil") is not None:
            continue
        old_vec = old.get("embedding") or embed_text(old.get("content", ""))
        if cosine_similarity(vec, old_vec) >= supersede_threshold:
            superseded_ids.append(old["id"])

    importance = round(min(1.0, max(0.4, (avg_score or 4.0) / 5.0)), 3)
    record = {
        "id": str(uuid.uuid4()),
        "orgId": org_id,
        "memoryType": memory_type,
        "scope": scope,
        "content": content,
        "embedding": vec,
        "provenance": {
            "runId": run_id,
            "participants": participants,
            "avgScore": avg_score,
        },
        "importance": importance,
        "accessCount": 0,
        "validUntil": None,
        "createdAt": current.isoformat(),
    }
    return record, superseded_ids


def distill_procedural_memory(
    run_id: str,
    goal: str,
    subtasks: list[dict[str, Any]],
    avg_score: float | None,
    org_id: str = "default",
    now: datetime | None = None,
    approved: bool = False,
) -> dict[str, Any]:
    """Store a proven DAG execution template as procedural memory (requires approval before auto-reuse)."""
    current = now or _now_utc()
    clean_goal, _ = redact_pii(goal.strip())
    template_steps = [
        {
            "index": st.get("stageIndex", st.get("index", idx)),
            "skill": st["skill"],
            "nodeType": st.get("nodeType") or st.get("preferredNodeType") or "human_bs",
            "dependsOn": st.get("dependsOn") or [],
        }
        for idx, st in enumerate(subtasks)
    ]
    summary = " -> ".join(f"{s['nodeType']}:{s['skill']}" for s in template_steps)
    content = f"Procedural Plan for: {clean_goal}\nPipeline: {summary}"
    return {
        "id": str(uuid.uuid4()),
        "orgId": org_id,
        "memoryType": "procedural",
        "scope": "org:plan",
        "content": content,
        "embedding": embed_text(clean_goal),
        "provenance": {
            "runId": run_id,
            "avgScore": avg_score,
            "templateSteps": template_steps,
            "approved": approved,
        },
        "importance": round(min(1.0, max(0.5, (avg_score or 4.0) / 5.0)), 3),
        "accessCount": 0,
        "validUntil": None,
        "createdAt": current.isoformat(),
    }


def consolidate_memories(
    memories: list[dict[str, Any]],
    org_id: str = "default",
    min_cluster_size: int = 2,
    similarity_threshold: float = 0.55,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Background Memory Consolidation ('Dreaming'): merge similar episodic memories into semantic rules."""
    current = now or _now_utc()
    episodics = [
        m
        for m in memories
        if (m.get("orgId") or "default") == org_id
        and (m.get("memoryType") or "semantic") == "episodic"
        and m.get("validUntil") is None
    ]
    used: set[str] = set()
    consolidated: list[dict[str, Any]] = []
    archived_ids: list[str] = []

    for i, seed in enumerate(episodics):
        if seed["id"] in used:
            continue
        seed_vec = seed.get("embedding") or embed_text(seed.get("content", ""))
        cluster = [seed]
        for other in episodics[i + 1 :]:
            if other["id"] in used:
                continue
            other_vec = other.get("embedding") or embed_text(other.get("content", ""))
            sim = max(
                cosine_similarity(seed_vec, other_vec),
                lexical_overlap_score(seed.get("content", ""), other.get("content", "")),
            )
            if sim >= similarity_threshold:
                cluster.append(other)
        if len(cluster) < min_cluster_size:
            continue
        for item in cluster:
            used.add(item["id"])
            archived_ids.append(item["id"])
        merged_lines = [f"- {item.get('content', '').strip()}" for item in cluster]
        merged_content = "Consolidated Org Knowledge:\n" + "\n".join(merged_lines)
        scores = [
            float((item.get("provenance") or {}).get("avgScore"))
            for item in cluster
            if isinstance((item.get("provenance") or {}).get("avgScore"), (int, float))
        ]
        avg_score = round(sum(scores) / len(scores), 2) if scores else 4.5
        consolidated.append({
            "id": str(uuid.uuid4()),
            "orgId": org_id,
            "memoryType": "semantic",
            "scope": seed.get("scope") or "org",
            "content": merged_content,
            "embedding": embed_text(merged_content),
            "provenance": {
                "consolidatedFrom": [item["id"] for item in cluster],
                "clusterSize": len(cluster),
                "avgScore": avg_score,
            },
            "importance": min(1.0, round(0.75 + 0.05 * len(cluster), 3)),
            "accessCount": sum(int(item.get("accessCount", 0)) for item in cluster),
            "validUntil": None,
            "createdAt": current.isoformat(),
        })

    return consolidated, archived_ids


def should_distill_memory(
    delivered_count: int,
    total_subtasks: int,
    avg_score: float | None,
    conflict_detected: bool,
    arbitrated_by_human: bool,
    injection_detected: bool = False,
) -> bool:
    """Memory Poisoning Guard: block poisoned, unresolved, or low-confidence runs from org memory."""
    if injection_detected:
        return False
    if delivered_count <= 0 or total_subtasks <= 0:
        return False
    if (delivered_count / total_subtasks) < 0.5:
        return False
    if conflict_detected and not arbitrated_by_human:
        return False
    if avg_score is not None and avg_score < 3.5:
        return False
    return True


def update_capability_weight(
    weights: dict[str, float] | None,
    skill: str,
    score: int,
    alpha: float = 0.35,
) -> dict[str, float]:
    """Update a node's skill specialization score (0.0..1.0) via EMA."""
    updated = dict(weights or {})
    normalized = max(0.0, min(1.0, float(score) / 5.0))
    prev = updated.get(skill)
    if prev is None:
        updated[skill] = round(normalized, 4)
    else:
        updated[skill] = round(alpha * normalized + (1.0 - alpha) * float(prev), 4)
    return updated


def reap_stale_cs_agents(
    store: dict[str, Any],
    timeout_seconds: int = 45,
    now: datetime | None = None,
) -> list[str]:
    """Mark CS Personal Agents whose heartbeat has expired as off-duty."""
    current = now or _now_utc()
    cutoff = current - timedelta(seconds=timeout_seconds)
    reaped: list[str] = []
    for agent in store["agents"]:
        if agent.get("nodeType") != "agent_cs" or not agent.get("available"):
            continue
        raw_hb = agent.get("lastHeartbeatAt")
        if not isinstance(raw_hb, str):
            agent["available"] = False
            reaped.append(agent["id"])
            continue
        try:
            hb = datetime.fromisoformat(raw_hb)
            if hb.tzinfo is None:
                hb = hb.replace(tzinfo=timezone.utc)
        except ValueError:
            agent["available"] = False
            reaped.append(agent["id"])
            continue
        if hb < cutoff:
            agent["available"] = False
            reaped.append(agent["id"])
    return reaped
