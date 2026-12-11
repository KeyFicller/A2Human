"""Postgres tables for the market.

``version`` is the optimistic lock. A write also takes ``SELECT ... FOR UPDATE``
on the agent or task row so two workers cannot claim or score the same task.
``seq`` keeps list order: new tasks are highest and load first, messages load oldest first.

These are SQLModel tables. Column types stay the ones Postgres already has:
unbounded ``text``, ``bigint`` sequence numbers, timezone-aware timestamps, and
``jsonb``. SQLModel would otherwise emit ``varchar`` and ``json``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import (
    BigInteger,
    Column,
    DateTime,
    Field,
    Index,
    SQLModel,
    Text,
    text,
)


class AgentRow(SQLModel, table=True):
    __tablename__ = "agents"
    __table_args__ = (Index("agents_duty_idx", "human", "available"),)

    id: str = Field(primary_key=True, sa_type=Text)
    name: str = Field(sa_type=Text)
    bio: str = Field(sa_type=Text)
    human: bool
    available: bool
    node_type: str = Field(default="human_bs", sa_type=Text)
    capability_weights: dict | None = Field(default=None, sa_column=Column(JSONB))
    last_heartbeat_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    created_at: datetime = Field(sa_type=DateTime(timezone=True))
    version: int = Field(default=1)
    seq: int = Field(sa_type=BigInteger, unique=True)


class SkillRow(SQLModel, table=True):
    __tablename__ = "skills"
    __table_args__ = (
        Index("skills_agent_idx", "agent_id"),
        Index("skills_agent_name_idx", "agent_id", "name", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True, sa_type=BigInteger)
    agent_id: str = Field(foreign_key="agents.id", ondelete="CASCADE", sa_type=Text)
    position: int
    name: str = Field(sa_type=Text)
    title: str | None = Field(default=None, sa_type=Text)
    play: str | None = Field(default=None, sa_type=Text)
    description: str = Field(sa_type=Text)
    input_schema: dict | None = Field(default=None, sa_column=Column(JSONB))
    output_schema: dict | None = Field(default=None, sa_column=Column(JSONB))


class TaskRow(SQLModel, table=True):
    __tablename__ = "tasks"
    __table_args__ = (
        Index("tasks_status_idx", "status"),
        Index("tasks_claimant_idx", "claimant_id"),
        Index("tasks_target_idx", "target_id"),
        Index("tasks_context_idx", "context_id"),
        Index("tasks_seq_idx", "seq"),
        Index("tasks_message_idx", "a2a_message_id", unique=True, postgresql_where=text("a2a_message_id IS NOT NULL")),
    )

    id: str = Field(primary_key=True, sa_type=Text)
    title: str = Field(sa_type=Text)
    brief: str = Field(sa_type=Text)
    poster_id: str = Field(foreign_key="agents.id", sa_type=Text)
    poster_name: str = Field(sa_type=Text)
    status: str = Field(sa_type=Text)
    claimant_id: str | None = Field(default=None, foreign_key="agents.id", sa_type=Text)
    claimant_name: str | None = Field(default=None, sa_type=Text)
    progress: str | None = Field(default=None, sa_type=Text)
    artifact: str | None = Field(default=None, sa_type=Text)
    work_score: int | None = Field(default=None)
    images: list | None = Field(default=None, sa_column=Column(JSONB))
    audios: list | None = Field(default=None, sa_column=Column(JSONB))
    artifact_image: dict | None = Field(default=None, sa_column=Column(JSONB))
    artifact_image_set: bool = Field(default=False)
    artifact_audio: dict | None = Field(default=None, sa_column=Column(JSONB))
    artifact_audio_set: bool = Field(default=False)
    created_at: datetime = Field(sa_type=DateTime(timezone=True))
    updated_at: datetime = Field(sa_type=DateTime(timezone=True))
    context_id: str | None = Field(default=None, sa_type=Text)
    a2a_message_id: str | None = Field(default=None, sa_type=Text)
    source: str | None = Field(default=None, sa_type=Text)
    target_id: str | None = Field(default=None, foreign_key="agents.id", sa_type=Text)
    sender_id: str | None = Field(default=None, sa_type=Text)
    score_skipped: bool = Field(default=False)
    skills: list = Field(sa_column=Column(JSONB, nullable=False))
    version: int = Field(default=1)
    seq: int = Field(sa_type=BigInteger, unique=True)


class MessageRow(SQLModel, table=True):
    __tablename__ = "messages"
    __table_args__ = (
        Index("messages_task_idx", "task_id", "seq"),
        Index("messages_a2a_idx", "a2a_message_id", unique=True, postgresql_where=text("a2a_message_id IS NOT NULL")),
    )

    id: str = Field(primary_key=True, sa_type=Text)
    task_id: str = Field(foreign_key="tasks.id", ondelete="CASCADE", sa_type=Text)
    from_id: str = Field(sa_type=Text)
    from_name: str = Field(sa_type=Text)
    kind: str = Field(sa_type=Text)
    text: str = Field(sa_type=Text)
    created_at: datetime = Field(sa_type=DateTime(timezone=True))
    a2a_message_id: str | None = Field(default=None, sa_type=Text)
    seq: int = Field(sa_type=BigInteger)


class OrgRunRow(SQLModel, table=True):
    __tablename__ = "org_runs"
    __table_args__ = (
        Index("org_runs_status_idx", "status"),
        Index("org_runs_org_idx", "org_id"),
    )

    id: str = Field(primary_key=True, sa_type=Text)
    org_id: str = Field(default="default", sa_type=Text)
    goal: str = Field(sa_type=Text)
    caller_id: str = Field(sa_type=Text)
    status: str = Field(sa_type=Text)
    dag_plan: dict | None = Field(default=None, sa_column=Column(JSONB))
    memory_hits: list | None = Field(default=None, sa_column=Column(JSONB))
    final_output: str | None = Field(default=None, sa_type=Text)
    created_at: datetime = Field(sa_type=DateTime(timezone=True))
    updated_at: datetime = Field(sa_type=DateTime(timezone=True))


class OrgSubtaskRow(SQLModel, table=True):
    __tablename__ = "org_subtasks"
    __table_args__ = (
        Index("org_subtasks_run_idx", "run_id"),
        Index("org_subtasks_node_idx", "assigned_node_id"),
    )

    id: str = Field(primary_key=True, sa_type=Text)
    run_id: str = Field(foreign_key="org_runs.id", ondelete="CASCADE", sa_type=Text)
    task_id: str | None = Field(default=None, foreign_key="tasks.id", ondelete="SET NULL", sa_type=Text)
    assigned_node_id: str | None = Field(default=None, foreign_key="agents.id", sa_type=Text)
    node_type: str = Field(sa_type=Text)
    skill: str = Field(sa_type=Text)
    brief: str = Field(default="", sa_type=Text)
    stage_index: int = Field(default=0)
    depends_on: list | None = Field(default=None, sa_column=Column(JSONB))
    status: str = Field(sa_type=Text)
    idempotency_key: str = Field(sa_type=Text, unique=True)
    sla_deadline: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    reroute_count: int = Field(default=0)
    created_at: datetime = Field(sa_type=DateTime(timezone=True))
    updated_at: datetime = Field(sa_type=DateTime(timezone=True))


class OrgMemoryRow(SQLModel, table=True):
    __tablename__ = "org_memories"
    __table_args__ = (
        Index("org_memories_scope_idx", "scope"),
        Index("org_memories_org_idx", "org_id"),
    )

    id: str = Field(primary_key=True, sa_type=Text)
    org_id: str = Field(default="default", sa_type=Text)
    memory_type: str = Field(default="semantic", sa_type=Text)
    scope: str = Field(sa_type=Text)
    content: str = Field(sa_type=Text)
    embedding: list | None = Field(default=None, sa_column=Column(JSONB))
    provenance: dict | None = Field(default=None, sa_column=Column(JSONB))
    importance: float = Field(default=0.7)
    access_count: int = Field(default=0)
    valid_until: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    created_at: datetime = Field(sa_type=DateTime(timezone=True))
