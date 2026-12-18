"""业务流程定义 JSON 的结构与校验。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from itc_platform.process.schedule import validate_schedule_config

FormFieldType = Literal[
    "text", "textarea", "number", "date", "select", "multiselect", "user", "attachment"
]
NodeType = Literal[
    "human", "agent", "sop", "approval", "branch", "parallel", "join", "subprocess", "end"
]
ALLOWED_OPS = {
    "eq", "neq", "in", "not_in", "gt", "gte", "lt", "lte",
    "contains", "is_empty", "is_not_empty", "exists",
}


class FormField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str = ""
    type: FormFieldType = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list)


class ArtifactSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    name: str = ""
    required: bool = True
    kind: Literal["file", "text", "link"] = "text"


class CheckSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str = ""
    required: bool = True


class AdmissionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    require_artifacts: bool = True
    require_checks: bool = True
    require_approval: bool = False


class ExecutorSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["agent_auto", "sop_session"]
    selection_mode: Literal["fixed", "auto"] = "fixed"
    agent_id: str = ""
    sop_skill_id: str = ""
    instruction: str = ""
    strategist_agent_id: str = ""
    fallback_agent_id: str = ""
    candidate_agent_ids: list[str] = Field(default_factory=list)
    candidate_roles: list[str] = Field(default_factory=list)
    max_subtasks: int = Field(default=5, ge=1, le=5)
    max_concurrency: int = Field(default=3, ge=1, le=3)


class AssigneeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["role", "dept"] = "role"
    ref: str = ""
    mode: Literal["any", "all"] = "any"


class SLASpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    duration_seconds: int = Field(default=0, ge=0)
    escalate_to: Literal["role", "dept", "admin"] = "admin"
    escalate_ref: str = ""


class SubprocessSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    definition_key: str
    version: Literal["latest", "pinned"] = "latest"
    pinned_version_id: str = ""
    input_mapping: dict[str, str] = Field(default_factory=dict)
    output_mapping: dict[str, str] = Field(default_factory=dict)


class NodePosition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float = Field(ge=0)
    y: float = Field(ge=0)


class ProcessNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    type: NodeType = "human"
    name: str
    instruction: str = ""
    executor: ExecutorSpec | None = None
    assignee: AssigneeSpec | None = None
    form: list[FormField] = Field(default_factory=list)
    artifacts: list[ArtifactSpec] = Field(default_factory=list)
    checks: list[CheckSpec] = Field(default_factory=list)
    admission: AdmissionSpec = Field(default_factory=AdmissionSpec)
    sla: SLASpec | None = None
    subprocess: SubprocessSpec | None = None
    join_policy: Literal["all", "any"] = "all"
    reject_to: str | None = None
    position: NodePosition | None = None


class ProcessEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    target: str
    condition: dict[str, Any] | None = None
    priority: int = 0
    label: str = ""


class TriggerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["schedule", "webhook", "event"]
    name: str = ""
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True

    @model_validator(mode="after")
    def validate_schedule(self) -> "TriggerSpec":
        if self.type == "schedule":
            try:
                validate_schedule_config(self.config)
            except ValueError as exc:
                label = self.name or "未命名定时触发"
                raise ValueError(f"定时触发「{label}」配置无效: {exc}") from exc
        return self


class ProcessDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    process_id: str
    name: str
    description: str = ""
    category: str = "custom"
    start_form: list[FormField] = Field(default_factory=list)
    triggers: list[TriggerSpec] = Field(default_factory=list)
    nodes: list[ProcessNode] = Field(default_factory=list)
    edges: list[ProcessEdge] = Field(default_factory=list)
    start_node_id: str = ""

    @model_validator(mode="after")
    def validate_graph(self) -> "ProcessDefinition":
        if not self.process_id.strip():
            raise ValueError("process_id 不能为空")
        if not self.nodes:
            raise ValueError("流程至少需要一个节点")
        node_ids = [node.node_id for node in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("节点 node_id 不能重复")
        node_set = set(node_ids)
        if not self.start_node_id:
            self.start_node_id = node_ids[0]
        if self.start_node_id not in node_set:
            raise ValueError("start_node_id 必须指向已有节点")
        if not any(node.type == "end" for node in self.nodes):
            raise ValueError("流程至少需要一个结束节点")
        for edge in self.edges:
            if edge.source not in node_set:
                raise ValueError(f"连线 source 引用了不存在的节点: {edge.source}")
            if edge.target not in node_set:
                raise ValueError(f"连线 target 引用了不存在的节点: {edge.target}")
            validate_condition(edge.condition)
        for node in self.nodes:
            if node.type in {"agent", "sop"}:
                if node.executor is None:
                    raise ValueError(f"{node.node_id} 需要配置 executor")
                if node.executor.mode == "agent_auto" and node.executor.selection_mode == "fixed" and not node.executor.agent_id:
                    raise ValueError(f"{node.node_id} 数字员工执行需要 agent_id")
                if node.executor.mode == "sop_session" and node.executor.selection_mode == "auto":
                    raise ValueError(f"{node.node_id} SOP 执行不支持自动选人")
                if node.executor.mode == "sop_session" and not node.executor.sop_skill_id:
                    raise ValueError(f"{node.node_id} SOP 执行需要 sop_skill_id")
            if node.type in {"human", "approval"}:
                if node.assignee is None or not node.assignee.ref.strip():
                    raise ValueError(f"{node.node_id} 需要指定角色或部门")
            if node.type == "subprocess":
                if node.subprocess is None or not node.subprocess.definition_key.strip():
                    raise ValueError(f"{node.node_id} 子流程节点需要 subprocess.definition_key")
            if node.reject_to and node.reject_to not in node_set:
                raise ValueError(f"{node.node_id} reject_to 引用了不存在的节点")
        return self

    def node_map(self) -> dict[str, ProcessNode]:
        return {node.node_id: node for node in self.nodes}

    def outgoing(self, node_id: str, *, include_reject: bool = False) -> list[ProcessEdge]:
        edges = [edge for edge in self.edges if edge.source == node_id]
        if not include_reject:
            edges = [edge for edge in edges if not edge.label.startswith("reject")]
        return sorted(edges, key=lambda edge: edge.priority)


def validate_condition(condition: dict[str, Any] | None, *, depth: int = 0) -> None:
    if condition is None:
        return
    if not isinstance(condition, dict):
        raise ValueError("条件必须是对象")
    if depth > 8:
        raise ValueError("条件嵌套过深")
    if "all" in condition or "any" in condition:
        key = "all" if "all" in condition else "any"
        items = condition.get(key)
        if not isinstance(items, list) or not items:
            raise ValueError(f"条件 {key} 必须是非空数组")
        for item in items:
            validate_condition(item, depth=depth + 1)
        return
    if "not" in condition:
        validate_condition(condition["not"], depth=depth + 1)
        return
    field = condition.get("field")
    op = condition.get("op")
    if not isinstance(field, str) or not field.strip():
        raise ValueError("条件缺少 field")
    if op not in ALLOWED_OPS:
        raise ValueError(f"不支持的条件操作符: {op}")
