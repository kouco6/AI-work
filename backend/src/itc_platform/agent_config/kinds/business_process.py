"""业务流程草稿归一化：把模型输出的简化流程整理成可校验的 ProcessDefinition。"""

from __future__ import annotations

import re
from typing import Any

from pydantic import ValidationError

from itc_platform.process.schema import ProcessDefinition

DEFAULT_ASSIGNEE_REF = "member"
SLUG_PATTERN = re.compile(r"[^a-z0-9]+")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _slug(value: str) -> str:
    slug = SLUG_PATTERN.sub("-", value.lower()).strip("-")
    return slug[:60] or "process"


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _normalize_fields(raw: Any) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for index, item in enumerate(_as_list(raw)):
        if not isinstance(item, dict):
            continue
        key = _text(item.get("key") or item.get("name") or f"field_{index + 1}")
        label = _text(item.get("label") or item.get("name") or key)
        field_type = _text(item.get("type")) or "text"
        if field_type not in {"text", "textarea", "number", "date", "select", "multiselect", "user", "attachment"}:
            field_type = "text"
        entry: dict[str, Any] = {
            "key": key,
            "label": label,
            "type": field_type,
            "required": bool(item.get("required", False)),
        }
        options = item.get("options")
        if isinstance(options, list):
            entry["options"] = [_text(option) for option in options if _text(option)]
        fields.append(entry)
    return fields


def _normalize_artifacts(raw: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, item in enumerate(_as_list(raw)):
        if isinstance(item, str):
            item = {"key": item, "name": item, "required": True}
        if not isinstance(item, dict):
            continue
        key = _text(item.get("key") or item.get("name") or f"artifact_{index + 1}")
        kind = _text(item.get("kind")) or "text"
        if kind not in {"file", "text", "link"}:
            kind = "text"
        result.append(
            {
                "key": key,
                "name": _text(item.get("name") or key),
                "required": bool(item.get("required", True)),
                "kind": kind,
            }
        )
    return result


def _normalize_checks(raw: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, item in enumerate(_as_list(raw)):
        if isinstance(item, str):
            item = {"key": item, "label": item}
        if not isinstance(item, dict):
            continue
        key = _text(item.get("key") or f"check_{index + 1}")
        result.append(
            {
                "key": key,
                "label": _text(item.get("label") or key),
                "required": bool(item.get("required", True)),
            }
        )
    return result


def _normalize_condition(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        return raw
    return None


def _build_definition_from_payload(payload: dict[str, Any], existing_count: int = 0) -> dict[str, Any]:
    if isinstance(payload.get("definition"), dict):
        return dict(payload["definition"])
    name = _text(payload.get("name") or payload.get("title")) or "新业务流程"
    process_id = _text(payload.get("process_id") or payload.get("key") or payload.get("slug")) or (
        _slug(name) if re.search(r"[a-zA-Z]", name) else f"process-{existing_count + 1}"
    )
    raw_nodes = [item for item in _as_list(payload.get("nodes") or payload.get("steps")) if isinstance(item, dict)]
    nodes: list[dict[str, Any]] = []
    id_map: dict[str, str] = {}
    for index, item in enumerate(raw_nodes):
        node_id = _text(item.get("node_id") or item.get("id") or item.get("key")) or f"n_{index + 1}"
        id_map[_text(item.get("node_id") or item.get("id") or item.get("key"))] = node_id
        raw_type = _text(item.get("type")) or "human"
        type_map = {
            "人": "human", "human": "human", "approval": "approval", "审批": "approval",
            "agent": "agent", "数字员工": "agent", "sop": "sop", "branch": "branch",
            "条件": "branch", "parallel": "parallel", "join": "join", "end": "end",
            "子流程": "subprocess", "subprocess": "subprocess",
        }
        node_type = type_map.get(raw_type, "human")
        node: dict[str, Any] = {
            "node_id": node_id,
            "type": node_type,
            "name": _text(item.get("name") or item.get("title")) or f"步骤 {index + 1}",
            "instruction": _text(item.get("instruction") or item.get("description")),
            "form": _normalize_fields(item.get("form") or item.get("form_fields") or item.get("fields")),
            "artifacts": _normalize_artifacts(item.get("artifacts") or item.get("outputs")),
            "checks": _normalize_checks(item.get("checks") or item.get("checklist")),
        }
        admission = item.get("admission")
        if isinstance(admission, dict):
            node["admission"] = {
                "require_artifacts": bool(admission.get("require_artifacts", True)),
                "require_checks": bool(admission.get("require_checks", True)),
                "require_approval": bool(admission.get("require_approval", node_type == "approval")),
            }
        elif node_type == "approval":
            node["admission"] = {
                "require_artifacts": bool(node["artifacts"]),
                "require_checks": bool(node["checks"]),
                "require_approval": True,
            }
        if node_type in {"human", "approval"}:
            raw_assignee = item.get("assignee") if isinstance(item.get("assignee"), dict) else {}
            assignee_type = _text(raw_assignee.get("type") or item.get("assignee_type")) or "role"
            if assignee_type not in {"role", "dept"}:
                assignee_type = "role"
            assignee_ref = _text(
                raw_assignee.get("ref") or item.get("assignee_ref") or item.get("role")
            ) or ("admin" if node_type == "approval" else DEFAULT_ASSIGNEE_REF)
            mode = _text(raw_assignee.get("mode") or item.get("assign_mode")) or "any"
            node["assignee"] = {
                "type": assignee_type,
                "ref": assignee_ref,
                "mode": "all" if mode == "all" else "any",
            }
        if node_type in {"agent", "sop"}:
            executor = item.get("executor") if isinstance(item.get("executor"), dict) else {}
            if node_type == "agent":
                node["executor"] = {
                    "mode": "agent_auto",
                    "agent_id": _text(executor.get("agent_id") or item.get("agent_id")),
                    "instruction": node["instruction"],
                }
            else:
                node["executor"] = {
                    "mode": "sop_session",
                    "agent_id": _text(executor.get("agent_id") or item.get("agent_id")),
                    "sop_skill_id": _text(executor.get("sop_skill_id") or item.get("sop_skill_id")),
                    "instruction": node["instruction"],
                }
        if item.get("reject_to"):
            reject_to = _text(item.get("reject_to"))
            node["reject_to"] = id_map.get(reject_to, reject_to)
        sla = item.get("sla")
        if isinstance(sla, dict) and int(sla.get("duration_seconds") or 0) > 0:
            node["sla"] = {
                "duration_seconds": int(sla.get("duration_seconds") or 0),
                "escalate_to": _text(sla.get("escalate_to")) or "admin",
                "escalate_ref": _text(sla.get("escalate_ref")),
            }
        if node_type == "subprocess":
            sub = item.get("subprocess") if isinstance(item.get("subprocess"), dict) else {}
            node["subprocess"] = {
                "definition_key": _text(sub.get("definition_key") or item.get("subprocess_key")),
                "version": _text(sub.get("version")) or "latest",
                "input_mapping": sub.get("input_mapping") if isinstance(sub.get("input_mapping"), dict) else {},
                "output_mapping": sub.get("output_mapping") if isinstance(sub.get("output_mapping"), dict) else {},
            }
        nodes.append(node)

    if nodes and not any(node["type"] == "end" for node in nodes):
        nodes.append({"node_id": "n_end", "type": "end", "name": "结束"})
    raw_edges = [item for item in _as_list(payload.get("edges")) if isinstance(item, dict)]
    edges: list[dict[str, Any]] = []
    if raw_edges:
        for edge in raw_edges:
            source = _text(edge.get("source") or edge.get("source_node_id"))
            target = _text(edge.get("target") or edge.get("next_node_id"))
            edges.append(
                {
                    "source": id_map.get(source, source),
                    "target": id_map.get(target, target),
                    "condition": _normalize_condition(edge.get("condition")),
                    "priority": int(edge.get("priority") or 0),
                    "label": _text(edge.get("label")),
                }
            )
    else:
        for index in range(len(nodes) - 1):
            edges.append(
                {
                    "source": nodes[index]["node_id"],
                    "target": nodes[index + 1]["node_id"],
                    "condition": None,
                    "priority": 0,
                    "label": "",
                }
            )
    start_form = _normalize_fields(payload.get("start_form") or payload.get("form"))
    if not start_form:
        start_form = [
            {"key": "title", "label": "标题", "type": "text", "required": True},
            {"key": "description", "label": "说明", "type": "textarea", "required": False},
        ]
    return {
        "process_id": process_id,
        "name": name,
        "description": _text(payload.get("description")),
        "category": _text(payload.get("category")) or "custom",
        "start_form": start_form,
        "triggers": [item for item in _as_list(payload.get("triggers")) if isinstance(item, dict)],
        "nodes": nodes,
        "edges": edges,
        "start_node_id": _text(payload.get("start_node_id")) or (nodes[0]["node_id"] if nodes else ""),
    }


def build_business_process_draft(
    raw: dict[str, Any],
    *,
    request: Any,
    context: dict[str, Any],
    model_config: Any = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    payload = raw.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    warnings: list[str] = []
    missing: list[str] = []
    combined = dict(payload)
    if not combined.get("name"):
        combined["name"] = _text(raw.get("title"))
    existing = context.get("existing_business_processes") or []
    data = _build_definition_from_payload(combined, existing_count=len(existing))
    if not data.get("nodes"):
        missing.append("流程步骤（至少一个阶段）")
        return {"process_id": _text(combined.get("process_id")) or "new-process", "name": combined["name"], "description": combined.get("description", "")}, warnings, missing
    try:
        definition = ProcessDefinition.model_validate(data)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err.get('loc', []))}: {err.get('msg', '')}"
            for err in exc.errors()[:5]
        )
        warnings.append(f"业务流程草稿校验未通过：{details}")
        missing.append("流程配置（请补充或修正节点、角色、连线等信息）")
        return {
            "process_id": data.get("process_id", "new-process"),
            "name": data.get("name", "新业务流程"),
            "description": data.get("description", ""),
            "raw": data,
        }, warnings, missing
    result = definition.model_dump(mode="json")
    existing_keys = {str(item.get("key") or "") for item in existing if isinstance(item, dict)}
    draft_keys = {
        str(item.payload.get("process_id") or item.payload.get("key") or "")
        for item in getattr(request, "drafts", [])
        if getattr(item, "kind", "") == "business_process" and isinstance(item.payload, dict)
    }
    if result["process_id"] in existing_keys and result["process_id"] not in draft_keys:
        warnings.append(
            f"已存在同标识流程「{result['process_id']}」，保存前请更换 process_id 或使用改写。"
        )
    if not any(node["type"] in {"agent", "sop"} for node in result["nodes"]):
        warnings.append("当前流程全部由真人处理；如需数字员工自动执行，可在画布中把阶段执行方式改为数字员工或 SOP。")
    return result, warnings, missing
