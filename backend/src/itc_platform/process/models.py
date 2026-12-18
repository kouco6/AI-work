"""业务流程数据模型。表名前缀 itc_bp_，随 itc_platform.models 一起登记。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, Column, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.db.models import new_id, utc_now

JSON_TYPE = JSON().with_variant(JSONB, "postgresql")


def _json_col() -> Column:
    return Column(JSON_TYPE)


class BPDefinition(SQLModel, table=True):
    __tablename__ = "itc_bp_definitions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "key", name="uq_itc_bp_definition_key"),
    )

    id: str = Field(default_factory=lambda: new_id("bpdef"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    key: str = Field(max_length=128)
    name: str = Field(max_length=200)
    description: str = Field(default="", max_length=1000)
    category: str = Field(default="custom", max_length=64)
    status: str = Field(default="draft", index=True, max_length=32)
    current_version_id: Optional[str] = Field(default=None, max_length=64)
    created_by: Optional[str] = Field(default=None, max_length=64)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class BPVersion(SQLModel, table=True):
    __tablename__ = "itc_bp_versions"
    __table_args__ = (
        UniqueConstraint("definition_id", "version_no", name="uq_itc_bp_version_no"),
    )

    id: str = Field(default_factory=lambda: new_id("bpver"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    definition_id: str = Field(index=True, max_length=64)
    version_no: int = Field(default=1)
    schema_version: int = Field(default=1)
    definition_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    changelog: str = Field(default="", max_length=1000)
    status: str = Field(default="draft", index=True, max_length=32)
    created_by: Optional[str] = Field(default=None, max_length=64)
    created_at: datetime = Field(default_factory=utc_now)
    published_by: Optional[str] = Field(default=None, max_length=64)
    published_at: Optional[datetime] = Field(default=None)


class BPGrant(SQLModel, table=True):
    __tablename__ = "itc_bp_grants"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "definition_id", "subject_type", "subject_id", "action",
            name="uq_itc_bp_grant",
        ),
    )

    id: str = Field(default_factory=lambda: new_id("bpgrant"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    definition_id: str = Field(index=True, max_length=64)
    subject_type: str = Field(max_length=32)  # dept | role | agent
    subject_id: str = Field(max_length=128)
    action: str = Field(default="start", max_length=32)  # start | use | manage
    created_at: datetime = Field(default_factory=utc_now)


class BPInstance(SQLModel, table=True):
    __tablename__ = "itc_bp_instances"
    __table_args__ = (
        UniqueConstraint("tenant_id", "definition_id", "biz_key", name="uq_itc_bp_instance_biz_key"),
    )

    id: str = Field(default_factory=lambda: new_id("bpinst"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    definition_id: str = Field(index=True, max_length=64)
    version_id: str = Field(index=True, max_length=64)
    title: str = Field(max_length=500)
    biz_key: Optional[str] = Field(default=None, max_length=200)
    status: str = Field(default="running", index=True, max_length=32)
    current_node_ids: list[str] = Field(default_factory=list, sa_column=_json_col())
    variables_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    initiator_user_id: Optional[str] = Field(default=None, index=True, max_length=64)
    parent_instance_id: Optional[str] = Field(default=None, index=True, max_length=64)
    parent_task_id: Optional[str] = Field(default=None, index=True, max_length=64)
    row_version: int = Field(default=0)
    started_at: datetime = Field(default_factory=utc_now)
    ended_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class BPTask(SQLModel, table=True):
    __tablename__ = "itc_bp_tasks"

    id: str = Field(default_factory=lambda: new_id("bptask"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    instance_id: str = Field(index=True, max_length=64)
    node_id: str = Field(max_length=128)
    node_type: str = Field(default="human", max_length=32)
    node_name: str = Field(default="", max_length=200)
    execution_mode: str = Field(default="human", max_length=16)  # human | agent | sop
    assignee_type: Optional[str] = Field(default=None, max_length=16)  # role | dept
    assignee_ref: Optional[str] = Field(default=None, max_length=128)
    assign_mode: str = Field(default="any", max_length=16)  # any | all
    status: str = Field(default="pending", index=True, max_length=32)
    agent_id: Optional[str] = Field(default=None, max_length=64)
    sop_skill_id: Optional[str] = Field(default=None, max_length=128)
    session_id: Optional[str] = Field(default=None, max_length=64)
    instruction: str = Field(default="", sa_column=Column(Text))
    form_json: list[dict[str, Any]] = Field(default_factory=list, sa_column=_json_col())
    artifacts_spec_json: list[dict[str, Any]] = Field(default_factory=list, sa_column=_json_col())
    checks_spec_json: list[dict[str, Any]] = Field(default_factory=list, sa_column=_json_col())
    admission_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    submission_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    artifacts_json: list[dict[str, Any]] = Field(default_factory=list, sa_column=_json_col())
    checks_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    approval_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    due_at: Optional[datetime] = Field(default=None, index=True)
    sla_policy_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    escalation_level: int = Field(default=0)
    claimed_by_user_id: Optional[str] = Field(default=None, max_length=64)
    started_at: Optional[datetime] = Field(default=None)
    finished_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class BPTaskParticipant(SQLModel, table=True):
    __tablename__ = "itc_bp_task_participants"
    __table_args__ = (
        UniqueConstraint("task_id", "user_id", name="uq_itc_bp_task_participant"),
    )

    id: str = Field(default_factory=lambda: new_id("bppart"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    task_id: str = Field(index=True, max_length=64)
    user_id: str = Field(index=True, max_length=64)
    status: str = Field(default="pending", max_length=32)  # pending | submitted | approved | rejected
    submission_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    decided_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)


class BPArtifact(SQLModel, table=True):
    __tablename__ = "itc_bp_artifacts"

    id: str = Field(default_factory=lambda: new_id("bpart"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    instance_id: str = Field(index=True, max_length=64)
    task_id: Optional[str] = Field(default=None, index=True, max_length=64)
    kind: str = Field(default="text", max_length=16)  # file | text | link
    name: str = Field(default="", max_length=300)
    content_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    itc_artifact_id: Optional[int] = Field(default=None)
    uploaded_by: Optional[str] = Field(default=None, max_length=64)
    created_at: datetime = Field(default_factory=utc_now)


class BPEvent(SQLModel, table=True):
    __tablename__ = "itc_bp_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    instance_id: str = Field(index=True, max_length=64)
    task_id: Optional[str] = Field(default=None, index=True, max_length=64)
    actor_type: str = Field(default="user", max_length=16)  # user | agent | system
    actor_id: Optional[str] = Field(default=None, max_length=64)
    event_type: str = Field(max_length=64)
    payload_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    created_at: datetime = Field(default_factory=utc_now)


class BPTaskRun(SQLModel, table=True):
    """数字员工长任务运行检查点：记录分片进度与状态，中断后可恢复。"""

    __tablename__ = "itc_bp_task_runs"

    id: str = Field(default_factory=lambda: new_id("bprun"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    instance_id: str = Field(index=True, max_length=64)
    task_id: str = Field(index=True, max_length=64)
    status: str = Field(default="running", max_length=24)
    state_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class BPTrigger(SQLModel, table=True):
    __tablename__ = "itc_bp_triggers"

    id: str = Field(default_factory=lambda: new_id("bptrig"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    definition_id: str = Field(index=True, max_length=64)
    version_id: str = Field(index=True, max_length=64)
    type: str = Field(max_length=16)  # schedule | webhook | event
    name: str = Field(default="", max_length=200)
    config_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    token_hash: Optional[str] = Field(default=None, max_length=128)
    enabled: bool = Field(default=True)
    next_run_at: Optional[datetime] = Field(default=None, index=True)
    last_run_at: Optional[datetime] = Field(default=None)
    last_status: Optional[str] = Field(default=None, max_length=64)
    lease_owner: Optional[str] = Field(default=None, max_length=128)
    lease_until: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class BPTimer(SQLModel, table=True):
    __tablename__ = "itc_bp_timers"

    id: str = Field(default_factory=lambda: new_id("bptimer"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    instance_id: str = Field(index=True, max_length=64)
    task_id: Optional[str] = Field(default=None, index=True, max_length=64)
    kind: str = Field(default="timeout", max_length=16)  # timeout | remind | escalate
    fire_at: datetime = Field(index=True)
    status: str = Field(default="pending", index=True, max_length=16)
    attempts: int = Field(default=0)
    payload_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    lease_owner: Optional[str] = Field(default=None, max_length=128)
    lease_until: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class BPNotification(SQLModel, table=True):
    __tablename__ = "itc_bp_notifications"

    id: str = Field(default_factory=lambda: new_id("bpnote"), primary_key=True)
    tenant_id: str = Field(index=True, max_length=64)
    user_id: str = Field(index=True, max_length=64)
    instance_id: str = Field(index=True, max_length=64)
    task_id: Optional[str] = Field(default=None, max_length=64)
    kind: str = Field(default="todo", max_length=32)
    title: str = Field(default="", max_length=300)
    body: str = Field(default="", max_length=2000)
    channels_json: list[str] = Field(default_factory=list, sa_column=_json_col())
    status: str = Field(default="unread", index=True, max_length=16)
    read_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=utc_now)


class BPTemplate(SQLModel, table=True):
    __tablename__ = "itc_bp_templates"

    id: str = Field(default_factory=lambda: new_id("bptpl"), primary_key=True)
    tenant_id: Optional[str] = Field(default=None, index=True, max_length=64)
    key: str = Field(max_length=128)
    name: str = Field(max_length=200)
    category: str = Field(default="custom", max_length=64)
    description: str = Field(default="", max_length=1000)
    definition_json: dict[str, Any] = Field(default_factory=dict, sa_column=_json_col())
    builtin: bool = Field(default=False)
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=utc_now)
