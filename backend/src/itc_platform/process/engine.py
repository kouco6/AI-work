"""业务流程引擎：定义发布、实例推进、任务处置、并行/会签/子流程。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlmodel import Session, select

from app.db.models import User, new_id, utc_now
from itc_platform.process.models import (
    BPArtifact,
    BPDefinition,
    BPEvent,
    BPGrant,
    BPInstance,
    BPNotification,
    BPTask,
    BPTaskParticipant,
    BPTemplate,
    BPTimer,
    BPTrigger,
    BPVersion,
)
from itc_platform.process.schema import (
    ProcessDefinition,
    ProcessEdge,
    ProcessNode,
    validate_condition,
)
from itc_platform.process.schedule import (
    compute_next_run,
    default_form_values,
    expand_title_template,
    missing_required_defaults,
    validate_schedule_config,
)

logger = logging.getLogger(__name__)

TERMINAL_TASK_STATUSES = {"completed", "rejected", "skipped", "cancelled"}
ACTIVE_TASK_STATUSES = {"pending", "claimed", "running", "waiting_input"}
ACTIVE_INSTANCE_STATUSES = {"running", "suspended"}
TERMINAL_INSTANCE_STATUSES = {"completed", "rejected", "cancelled", "terminated"}


class ProcessError(ValueError):
    """业务校验失败（HTTP 400 映射）。"""


def _now() -> datetime:
    return utc_now()


def _get_definition(db: Session, tenant_id: str, definition_id: str) -> BPDefinition:
    row = db.get(BPDefinition, definition_id)
    if row is None or row.tenant_id != tenant_id:
        raise ProcessError("流程定义不存在")
    return row


def parse_definition(version: BPVersion) -> ProcessDefinition:
    return ProcessDefinition.model_validate(version.definition_json or {})


def latest_draft_version(db: Session, definition_id: str) -> BPVersion | None:
    return db.exec(
        select(BPVersion)
        .where(BPVersion.definition_id == definition_id, BPVersion.status == "draft")
        .order_by(BPVersion.version_no.desc())
    ).first()


def create_definition(
    db: Session,
    *,
    tenant_id: str,
    user_id: str | None,
    definition: ProcessDefinition,
    category: str | None = None,
    changelog: str = "",
) -> BPDefinition:
    existing = db.exec(
        select(BPDefinition).where(
            BPDefinition.tenant_id == tenant_id, BPDefinition.key == definition.process_id
        )
    ).first()
    if existing is not None:
        raise ProcessError(f"流程标识已存在: {definition.process_id}")
    row = BPDefinition(
        tenant_id=tenant_id,
        key=definition.process_id,
        name=definition.name,
        description=definition.description,
        category=category or definition.category or "custom",
        status="draft",
        created_by=user_id,
    )
    db.add(row)
    db.flush()
    _save_version(db, row, definition, user_id=user_id, changelog=changelog)
    db.commit()
    db.refresh(row)
    return row


def _save_version(
    db: Session,
    definition_row: BPDefinition,
    definition: ProcessDefinition,
    *,
    user_id: str | None,
    changelog: str = "",
) -> BPVersion:
    last = db.exec(
        select(BPVersion)
        .where(BPVersion.definition_id == definition_row.id)
        .order_by(BPVersion.version_no.desc())
    ).first()
    version = BPVersion(
        tenant_id=definition_row.tenant_id,
        definition_id=definition_row.id,
        version_no=(last.version_no + 1) if last else 1,
        schema_version=1,
        definition_json=definition.model_dump(mode="json"),
        changelog=changelog,
        status="draft",
        created_by=user_id,
    )
    db.add(version)
    db.flush()
    definition_row.name = definition.name
    definition_row.description = definition.description
    definition_row.category = definition.category or definition_row.category
    definition_row.updated_at = _now()
    db.add(definition_row)
    return version


def update_draft(
    db: Session,
    *,
    tenant_id: str,
    definition_id: str,
    user_id: str | None,
    definition: ProcessDefinition,
    changelog: str = "",
) -> BPDefinition:
    row = _get_definition(db, tenant_id, definition_id)
    draft = latest_draft_version(db, row.id)
    if draft is not None:
        draft.definition_json = definition.model_dump(mode="json")
        draft.changelog = changelog
        draft.created_by = user_id or draft.created_by
        db.add(draft)
        row.name = definition.name
        row.description = definition.description
        row.category = definition.category or row.category
        row.updated_at = _now()
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    _save_version(db, row, definition, user_id=user_id, changelog=changelog)
    db.commit()
    db.refresh(row)
    return row


def validate_definition_payload(payload: dict[str, Any]) -> ProcessDefinition:
    return ProcessDefinition.model_validate(payload)


def publish_version(
    db: Session,
    *,
    tenant_id: str,
    definition_id: str,
    user_id: str | None,
    version_id: str | None = None,
) -> tuple[BPDefinition, BPVersion, int]:
    row = _get_definition(db, tenant_id, definition_id)
    version = (
        db.get(BPVersion, version_id)
        if version_id
        else latest_draft_version(db, row.id)
    )
    if version is None or version.definition_id != row.id:
        raise ProcessError("未找到可发布的流程版本")
    definition = parse_definition(version)
    definition.validate_graph() if hasattr(definition, "validate_graph") else None

    for old in db.exec(
        select(BPVersion).where(
            BPVersion.definition_id == row.id, BPVersion.status == "published"
        )
    ).all():
        old.status = "disabled"
        db.add(old)

    now = _now()
    version.status = "published"
    version.published_at = now
    version.published_by = user_id
    db.add(version)
    row.current_version_id = version.id
    row.status = "published"
    row.updated_at = now
    db.add(row)

    _sync_triggers(db, row, version, definition, user_id=user_id)
    impact = db.exec(
        select(BPInstance).where(
            BPInstance.tenant_id == tenant_id,
            BPInstance.definition_id == row.id,
            BPInstance.status.in_(tuple(ACTIVE_INSTANCE_STATUSES)),
            BPInstance.version_id != version.id,
        )
    ).all()
    db.commit()
    db.refresh(row)
    db.refresh(version)
    return row, version, len(impact)


def _sync_triggers(
    db: Session,
    row: BPDefinition,
    version: BPVersion,
    definition: ProcessDefinition,
    *,
    user_id: str | None,
) -> None:
    now = _now()
    for old in db.exec(
        select(BPTrigger).where(
            BPTrigger.definition_id == row.id, BPTrigger.version_id != version.id
        )
    ).all():
        old.enabled = False
        db.add(old)
    for index, spec in enumerate(definition.triggers):
        token_hash = None
        label = spec.name or f"trigger-{index + 1}"
        next_run_at = None
        if spec.type == "schedule":
            try:
                validate_schedule_config(spec.config)
            except ValueError as exc:
                raise ProcessError(f"定时触发「{label}」配置无效: {exc}") from exc
            if spec.enabled:
                missing = missing_required_defaults(definition, spec.config)
                if missing:
                    raise ProcessError(
                        f"定时触发「{label}」缺少发起表单必填项默认值: {', '.join(missing)}"
                    )
                try:
                    next_run_at = compute_next_run(dict(spec.config), now=now)
                except ValueError as exc:
                    raise ProcessError(f"定时触发「{label}」配置无效: {exc}") from exc
                if next_run_at is None:
                    raise ProcessError(f"定时触发「{label}」的执行时间已过，请调整后再发布")
        db.add(
            BPTrigger(
                tenant_id=row.tenant_id,
                definition_id=row.id,
                version_id=version.id,
                type=spec.type,
                name=label,
                config_json=dict(spec.config),
                token_hash=token_hash,
                enabled=spec.enabled,
                next_run_at=next_run_at,
            )
        )


def migrate_instances(
    db: Session, *, tenant_id: str, definition_id: str, version_id: str
) -> dict[str, Any]:
    row = _get_definition(db, tenant_id, definition_id)
    target = db.get(BPVersion, version_id)
    if target is None or target.definition_id != row.id:
        raise ProcessError("目标版本不存在")
    target_def = parse_definition(target)
    target_nodes = target_def.node_map()
    migrated: list[str] = []
    skipped: list[dict[str, str]] = []
    for instance in db.exec(
        select(BPInstance).where(
            BPInstance.tenant_id == tenant_id,
            BPInstance.definition_id == row.id,
            BPInstance.status.in_(tuple(ACTIVE_INSTANCE_STATUSES)),
        )
    ).all():
        if instance.version_id == target.id:
            continue
        missing = [nid for nid in instance.current_node_ids if nid not in target_nodes]
        if missing:
            skipped.append({"instance_id": instance.id, "reason": f"节点不存在: {', '.join(missing)}"})
            continue
        instance.version_id = target.id
        instance.row_version += 1
        instance.updated_at = _now()
        db.add(instance)
        migrated.append(instance.id)
    db.commit()
    return {"migrated": migrated, "skipped": skipped}


# ── 运行时 ──────────────────────────────────────────────────────


def _bump_instance(instance: BPInstance) -> None:
    instance.row_version += 1
    instance.updated_at = _now()


def _event(
    db: Session,
    instance: BPInstance,
    event_type: str,
    *,
    task_id: str | None = None,
    actor_type: str = "system",
    actor_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    db.add(
        BPEvent(
            tenant_id=instance.tenant_id,
            instance_id=instance.id,
            task_id=task_id,
            actor_type=actor_type,
            actor_id=actor_id,
            event_type=event_type,
            payload_json=payload or {},
        )
    )


def _notify(
    db: Session,
    *,
    tenant_id: str,
    user_id: str,
    instance_id: str,
    task_id: str | None,
    kind: str,
    title: str,
    body: str,
    channels: list[str] | None = None,
) -> None:
    db.add(
        BPNotification(
            tenant_id=tenant_id,
            user_id=user_id,
            instance_id=instance_id,
            task_id=task_id,
            kind=kind,
            title=title[:300],
            body=body[:2000],
            channels_json=channels or ["web"],
        )
    )


def resolve_assignees(db: Session, tenant_id: str, assignee_type: str, ref: str) -> list[str]:
    ref = (ref or "").strip()
    if not ref:
        return []
    if assignee_type == "dept":
        from itc_platform.models import Dept, DeptMember

        dept = db.get(Dept, int(ref)) if ref.isdigit() else db.exec(
            select(Dept).where(Dept.tenant_id == tenant_id, Dept.name == ref)
        ).first()
        if dept is None:
            return []
        members = db.exec(
            select(DeptMember).where(DeptMember.tenant_id == tenant_id, DeptMember.dept_id == dept.id)
        ).all()
        user_ids = [m.user_id for m in members]
        if not user_ids and dept.leader_user_id:
            user_ids = [dept.leader_user_id]
        return list(dict.fromkeys(user_ids))
    # role
    from itc_platform.models import Role, RoleBinding

    role = db.exec(select(Role).where(Role.key == ref)).first()
    user_ids: list[str] = []
    if role is not None:
        bindings = db.exec(select(RoleBinding).where(RoleBinding.role_id == role.id)).all()
        user_ids = [b.user_id for b in bindings]
    if not user_ids:
        users = db.exec(
            select(User).where(User.tenant_id == tenant_id, User.role == ref)
        ).all()
        user_ids = [u.id for u in users]
    return list(dict.fromkeys(user_ids))


def _user_can_start(
    db: Session, row: BPDefinition, user: User, *, agent_id: str | None = None
) -> bool:
    from itc_platform.models import DeptMember, Role, RoleBinding

    if user.role == "admin":
        return True
    grants = db.exec(
        select(BPGrant).where(
            BPGrant.tenant_id == row.tenant_id,
            BPGrant.definition_id == row.id,
            BPGrant.action.in_(("start", "use", "all")),
        )
    ).all()
    if not grants:
        return True
    role_keys = {user.role}
    for binding in db.exec(
        select(RoleBinding).where(RoleBinding.user_id == user.id)
    ).all():
        role = db.get(Role, binding.role_id)
        if role is not None and role.key:
            role_keys.add(role.key)
    dept_ids = {
        str(member.dept_id)
        for member in db.exec(
            select(DeptMember).where(DeptMember.user_id == user.id)
        ).all()
    }
    for grant in grants:
        if grant.subject_type == "role" and grant.subject_id in role_keys:
            return True
        if grant.subject_type == "dept" and str(grant.subject_id) in dept_ids:
            return True
        if grant.subject_type == "agent" and agent_id and grant.subject_id == agent_id:
            return True
    return False


def _resolve_context(instance: BPInstance) -> dict[str, Any]:
    variables = instance.variables_json or {}
    ctx = dict(variables)
    ctx.setdefault("form", variables.get("form", {}))
    ctx.setdefault("nodes", variables.get("nodes", {}))
    return ctx


def resolve_path(context: dict[str, Any], path: str) -> Any:
    current: Any = context
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None
    return current


def evaluate_condition(condition: dict[str, Any] | None, context: dict[str, Any]) -> bool:
    if condition is None:
        return True
    if not isinstance(condition, dict):
        return False
    if "all" in condition:
        return all(evaluate_condition(item, context) for item in condition["all"])
    if "any" in condition:
        return any(evaluate_condition(item, context) for item in condition["any"])
    if "not" in condition:
        return not evaluate_condition(condition["not"], context)
    actual = resolve_path(context, str(condition.get("field") or ""))
    op = condition.get("op")
    expected = condition.get("value")
    try:
        if op == "eq":
            return actual == expected
        if op == "neq":
            return actual != expected
        if op == "in":
            return actual in (expected or [])
        if op == "not_in":
            return actual not in (expected or [])
        if op == "gt":
            return actual is not None and float(actual) > float(expected)
        if op == "gte":
            return actual is not None and float(actual) >= float(expected)
        if op == "lt":
            return actual is not None and float(actual) < float(expected)
        if op == "lte":
            return actual is not None and float(actual) <= float(expected)
        if op == "contains":
            return actual is not None and expected in actual
        if op == "is_empty":
            return actual in (None, "", [], {})
        if op == "is_not_empty":
            return actual not in (None, "", [], {})
        if op == "exists":
            return actual is not None
    except (TypeError, ValueError):
        return False
    return False


def _validate_start_form(definition: ProcessDefinition, variables: dict[str, Any]) -> None:
    form = variables.get("form") if isinstance(variables, dict) else None
    form = form if isinstance(form, dict) else {}
    missing = [
        field.label or field.key
        for field in definition.start_form
        if field.required and form.get(field.key) in (None, "", [])
    ]
    if missing:
        raise ProcessError(f"发起表单必填项缺失: {', '.join(missing)}")


def start_instance(
    db: Session,
    *,
    tenant_id: str,
    user_id: str | None,
    definition_key: str | None = None,
    definition_id: str | None = None,
    title: str | None = None,
    form: dict[str, Any] | None = None,
    variables: dict[str, Any] | None = None,
    biz_key: str | None = None,
    version_id: str | None = None,
    parent_instance_id: str | None = None,
    parent_task_id: str | None = None,
    actor_type: str = "user",
    agent_id: str | None = None,
) -> BPInstance:
    row = None
    if definition_id:
        row = _get_definition(db, tenant_id, definition_id)
    elif definition_key:
        row = db.exec(
            select(BPDefinition).where(
                BPDefinition.tenant_id == tenant_id, BPDefinition.key == definition_key
            )
        ).first()
    if row is None or row.status != "published" or not row.current_version_id:
        raise ProcessError("流程未发布或不存在")
    if actor_type == "user" and not parent_instance_id:
        initiator = db.get(User, user_id) if user_id else None
        if initiator is not None and not _user_can_start(db, row, initiator, agent_id=agent_id):
            raise ProcessError("你无权发起该业务流程")
    version = db.get(BPVersion, version_id or row.current_version_id)
    if version is None:
        raise ProcessError("流程版本不存在")
    definition = parse_definition(version)
    if biz_key:
        existing = db.exec(
            select(BPInstance).where(
                BPInstance.tenant_id == tenant_id,
                BPInstance.definition_id == row.id,
                BPInstance.biz_key == biz_key,
            )
        ).first()
        if existing is not None:
            return existing
    data = dict(variables or {})
    data["form"] = dict(form or data.get("form") or {})
    data.setdefault("nodes", {})
    data.setdefault("completed_nodes", [])
    _validate_start_form(definition, data)
    instance = BPInstance(
        tenant_id=tenant_id,
        definition_id=row.id,
        version_id=version.id,
        title=(title or f"{definition.name} - {_now().strftime('%m-%d %H:%M')}")[:500],
        biz_key=biz_key,
        status="running",
        current_node_ids=[],
        variables_json=data,
        initiator_user_id=user_id,
        parent_instance_id=parent_instance_id,
        parent_task_id=parent_task_id,
    )
    db.add(instance)
    db.flush()
    _event(db, instance, "instance_started", actor_type=actor_type, actor_id=user_id)
    _enter_nodes(db, instance, definition, [definition.start_node_id], actor_id=user_id)
    db.commit()
    db.refresh(instance)
    return instance


def _enter_nodes(
    db: Session,
    instance: BPInstance,
    definition: ProcessDefinition,
    node_ids: list[str],
    *,
    actor_id: str | None = None,
) -> None:
    node_map = definition.node_map()
    active = set(instance.current_node_ids or [])
    variables = dict(instance.variables_json or {})
    variables["nodes"] = dict(variables.get("nodes") or {})
    variables.setdefault("completed_nodes", [])
    completed = variables["completed_nodes"]
    worklist = [nid for nid in node_ids if nid in node_map]
    guard = 0
    while worklist and guard < 500:
        guard += 1
        node_id = worklist.pop(0)
        node = node_map[node_id]
        if node.type == "end":
            active.discard(node_id)
            continue
        if node.type == "branch":
            targets = _matching_targets(instance, definition, node)
            worklist.extend(targets)
            continue
        if node.type == "parallel":
            edges = sorted(
                [e for e in definition.edges if e.source == node_id],
                key=lambda e: e.priority,
            )
            worklist.extend(edge.target for edge in edges)
            continue
        if node.type == "join":
            incoming = [
                edge.source
                for edge in definition.edges
                if edge.target == node_id and not (edge.label or "").startswith("reject")
            ]
            satisfied = (
                any(s in completed for s in incoming)
                if node.join_policy == "any"
                else all(s in completed for s in incoming)
            )
            if not satisfied:
                active.add(node_id)
                continue
            active.discard(node_id)
            targets = _matching_targets(instance, definition, node)
            worklist.extend(targets)
            continue
        if node.type == "subprocess":
            active.add(node_id)
            _start_subprocess(db, instance, definition, node, actor_id=actor_id)
            continue
        active.add(node_id)
        _create_task(db, instance, definition, node, actor_id=actor_id)
    instance.current_node_ids = sorted(active)
    instance.variables_json = variables
    _bump_instance(instance)
    db.add(instance)
    _finalize_if_done(db, instance)


def _matching_targets(
    instance: BPInstance, definition: ProcessDefinition, node: ProcessNode
) -> list[str]:
    context = _resolve_context(instance)
    edges = sorted(
        [edge for edge in definition.edges if edge.source == node.node_id],
        key=lambda edge: edge.priority,
    )
    fallback: list[str] = []
    for edge in edges:
        if edge.condition is None:
            fallback.append(edge.target)
            continue
        if evaluate_condition(edge.condition, context):
            return [edge.target]
    return fallback[:1]


def _create_task(
    db: Session,
    instance: BPInstance,
    definition: ProcessDefinition,
    node: ProcessNode,
    *,
    actor_id: str | None = None,
) -> BPTask:
    existing = db.exec(
        select(BPTask).where(
            BPTask.instance_id == instance.id,
            BPTask.node_id == node.node_id,
            BPTask.status.in_(tuple(ACTIVE_TASK_STATUSES)),
        )
    ).first()
    if existing is not None:
        return existing
    mode = "human"
    agent_id = None
    sop_skill_id = None
    assignee_type = None
    assignee_ref = None
    assign_mode = "any"
    if node.executor is not None:
        if node.executor.mode == "agent_auto":
            mode, agent_id = "agent", node.executor.agent_id
        else:
            mode, agent_id, sop_skill_id = "sop", node.executor.agent_id or None, node.executor.sop_skill_id
        if node.assignee is not None:
            assignee_type, assignee_ref, assign_mode = node.assignee.type, node.assignee.ref, node.assignee.mode
    elif node.assignee is not None:
        assignee_type, assignee_ref, assign_mode = node.assignee.type, node.assignee.ref, node.assignee.mode

    due_at = None
    sla = {}
    if node.sla and node.sla.duration_seconds > 0:
        due_at = _now() + timedelta(seconds=node.sla.duration_seconds)
        sla = node.sla.model_dump(mode="json")

    task = BPTask(
        tenant_id=instance.tenant_id,
        instance_id=instance.id,
        node_id=node.node_id,
        node_type=node.type,
        node_name=node.name,
        execution_mode=mode,
        assignee_type=assignee_type,
        assignee_ref=assignee_ref,
        assign_mode=assign_mode,
        status="pending" if mode == "agent" else ("waiting_input" if mode == "sop" else "pending"),
        agent_id=agent_id,
        sop_skill_id=sop_skill_id,
        instruction=node.instruction or (node.executor.instruction if node.executor else ""),
        form_json=[field.model_dump(mode="json") for field in node.form],
        artifacts_spec_json=[item.model_dump(mode="json") for item in node.artifacts],
        checks_spec_json=[item.model_dump(mode="json") for item in node.checks],
        admission_json=node.admission.model_dump(mode="json"),
        due_at=due_at,
        sla_policy_json=sla,
        started_at=_now(),
    )
    db.add(task)
    db.flush()
    _event(
        db, instance, "node_entered", task_id=task.id, actor_type="system",
        actor_id=actor_id, payload={"node_id": node.node_id, "node_name": node.name, "mode": mode},
    )

    if mode == "sop" and agent_id:
        task.session_id = _ensure_sop_session(db, instance, task, node, agent_id)

    recipients: list[str] = []
    if assignee_type and assignee_ref:
        recipients = resolve_assignees(db, instance.tenant_id, assignee_type, assignee_ref)
        for user_id in recipients:
            db.add(
                BPTaskParticipant(
                    tenant_id=instance.tenant_id,
                    task_id=task.id,
                    user_id=user_id,
                )
            )
        # 会签模式也按参与者收集通知对象
        if recipients:
            _event(
                db, instance, "assignees_resolved", task_id=task.id,
                payload={"assignee_type": assignee_type, "assignee_ref": assignee_ref, "user_ids": recipients},
            )
    if mode in {"agent", "sop"} and not recipients and instance.initiator_user_id:
        recipients = [instance.initiator_user_id]
    for user_id in recipients:
        _notify(
            db,
            tenant_id=instance.tenant_id,
            user_id=user_id,
            instance_id=instance.id,
            task_id=task.id,
            kind="todo",
            title=f"待办：{node.name}",
            body=f"流程「{instance.title}」进入阶段「{node.name}」",
        )
    if due_at and node.sla:
        db.add(
            BPTimer(
                tenant_id=instance.tenant_id,
                instance_id=instance.id,
                task_id=task.id,
                kind="timeout",
                fire_at=due_at,
                payload_json={
                    "escalate_to": node.sla.escalate_to,
                    "escalate_ref": node.sla.escalate_ref,
                },
            )
        )
    if mode == "agent":
        _enqueue_agent_task(db, task)
    return task


def _ensure_sop_session(
    db: Session, instance: BPInstance, task: BPTask, node: ProcessNode, agent_id: str
) -> str:
    from app.db.models import ChatSession

    session_id = new_id("session")
    session = ChatSession(
        id=session_id,
        tenant_id=instance.tenant_id,
        user_id=instance.initiator_user_id,
        agent_id=agent_id,
        title=f"业务流程：{node.name}"[:120],
        active_skill_id=node.executor.sop_skill_id if node.executor else None,
        status="active",
        channel="web",
    )
    db.add(session)
    return session_id


def _enqueue_agent_task(db: Session, task: BPTask) -> None:
    """事务提交后再派发数字员工任务，避免后台线程读不到尚未落库的任务行。"""
    task_id = task.id
    pending = db.info.setdefault("_bp_agent_task_ids", [])
    if task_id not in pending:
        pending.append(task_id)
    if db.info.get("_bp_agent_hook_installed"):
        return
    db.info["_bp_agent_hook_installed"] = True
    from sqlalchemy import event

    @event.listens_for(db, "after_commit")
    def _dispatch_after_commit(session: Session) -> None:
        for item in session.info.pop("_bp_agent_task_ids", []):
            _dispatch_agent_task(item)

    @event.listens_for(db, "after_rollback")
    def _clear_after_rollback(session: Session) -> None:
        session.info.pop("_bp_agent_task_ids", None)


def _dispatch_agent_task(task_id: str) -> None:
    try:
        from staffdeck_harness.runtime.jobs import enqueue_runtime_job

        enqueue_runtime_job(f"itc-bp-task-{task_id}", _run_agent_task_entry, task_id)
    except Exception:  # noqa: BLE001
        logger.exception("enqueue agent task failed: %s", task_id)


def _run_agent_task_entry(task_id: str) -> None:
    from app.db import engine as app_engine

    with Session(app_engine) as db:
        task = db.get(BPTask, task_id)
        if task is None or task.status != "pending" or task.execution_mode != "agent":
            return
        task.status = "running"
        task.started_at = task.started_at or _now()
        task.updated_at = _now()
        db.add(task)
        db.commit()
        try:
            from itc_platform.process.executors import run_agent_task

            run_agent_task(db, task)
        except Exception as exc:  # noqa: BLE001
            task = db.get(BPTask, task_id)
            if task is not None and task.status not in TERMINAL_TASK_STATUSES:
                task.status = "waiting_input"
                task.submission_json = {**(task.submission_json or {}), "_error": str(exc)[:500]}
                task.updated_at = _now()
                db.add(task)
                db.commit()


def _start_subprocess(
    db: Session,
    parent: BPInstance,
    definition: ProcessDefinition,
    node: ProcessNode,
    *,
    actor_id: str | None,
) -> None:
    existing_task = db.exec(
        select(BPTask).where(
            BPTask.instance_id == parent.id,
            BPTask.node_id == node.node_id,
            BPTask.status.in_(tuple(ACTIVE_TASK_STATUSES)),
        )
    ).first()
    if existing_task is not None:
        return
    spec = node.subprocess
    assert spec is not None
    task = BPTask(
        tenant_id=parent.tenant_id,
        instance_id=parent.id,
        node_id=node.node_id,
        node_type="subprocess",
        node_name=node.name,
        execution_mode="subprocess",
        status="running",
        started_at=_now(),
    )
    db.add(task)
    db.flush()
    variables = dict(parent.variables_json or {})
    variables["child_instances"] = dict(variables.get("child_instances") or {})
    mapping = spec.input_mapping or {}
    child_form = {
        target: resolve_path(_resolve_context(parent), source)
        for target, source in mapping.items()
    }
    try:
        child = start_instance(
            db,
            tenant_id=parent.tenant_id,
            user_id=parent.initiator_user_id,
            definition_key=spec.definition_key,
            title=f"{parent.title} / {node.name}",
            form=child_form,
            parent_instance_id=parent.id,
            parent_task_id=task.id,
        )
    except ProcessError as exc:
        db.add(
            BPEvent(
                tenant_id=parent.tenant_id,
                instance_id=parent.id,
                task_id=task.id,
                event_type="subprocess_failed",
                payload_json={"error": str(exc)},
            )
        )
        task.status = "waiting_input"
        task.submission_json = {"_error": str(exc)}
        db.add(task)
        return
    variables["child_instances"] = dict(variables.get("child_instances") or {})
    variables["child_instances"][node.node_id] = child.id
    parent.variables_json = variables
    _event(
        db, parent, "subprocess_started", task_id=task.id,
        payload={"node_id": node.node_id, "child_instance_id": child.id},
    )


def _finalize_if_done(db: Session, instance: BPInstance) -> None:
    if instance.status not in ACTIVE_INSTANCE_STATUSES:
        return
    pending_tasks = db.exec(
        select(BPTask).where(
            BPTask.instance_id == instance.id,
            BPTask.status.in_(tuple(ACTIVE_TASK_STATUSES)),
        )
    ).all()
    if pending_tasks:
        return
    # 仍有等待中的 join 节点时不算结束
    definition = parse_definition(db.get(BPVersion, instance.version_id))
    node_map = definition.node_map()
    waiting_join = any(
        nid in node_map and node_map[nid].type == "join" for nid in instance.current_node_ids or []
    )
    if waiting_join:
        return
    instance.status = "completed"
    instance.ended_at = _now()
    instance.current_node_ids = []
    _bump_instance(instance)
    db.add(instance)
    _event(db, instance, "instance_completed")
    try:
        from itc_platform.process.packaging import package_instance

        with db.begin_nested():
            package_instance(db, instance)
    except Exception as exc:  # noqa: BLE001 - 成果包失败不应阻断流程完成
        logger.exception("流程实例成果包生成失败: %s", instance.id)
        _event(db, instance, "instance_package_failed", payload={"error": str(exc)[:500]})
    if instance.parent_task_id:
        _complete_parent_subprocess(db, instance)


def _complete_parent_subprocess(db: Session, child: BPInstance) -> None:
    parent_task = db.get(BPTask, child.parent_task_id)
    if parent_task is None or parent_task.status in TERMINAL_TASK_STATUSES:
        return
    parent = db.get(BPInstance, child.parent_instance_id)
    if parent is None:
        return
    parent_task.status = "completed"
    parent_task.finished_at = _now()
    parent_task.updated_at = _now()
    db.add(parent_task)
    _complete_node(db, parent, parent_task, decision="submitted")


def _get_task(db: Session, task_id: str) -> BPTask:
    task = db.get(BPTask, task_id)
    if task is None:
        raise ProcessError("任务不存在")
    return task


def _get_instance(db: Session, instance_id: str) -> BPInstance:
    instance = db.get(BPInstance, instance_id)
    if instance is None:
        raise ProcessError("流程实例不存在")
    return instance


def _user_can_act(db: Session, task: BPTask, user: User | None, user_id: str | None) -> bool:
    if user_id is None:
        return False
    if user is not None and user.role == "admin":
        return True
    participants = db.exec(
        select(BPTaskParticipant).where(
            BPTaskParticipant.task_id == task.id, BPTaskParticipant.user_id == user_id
        )
    ).all()
    if participants:
        return True
    if task.assignee_type == "user":
        return task.assignee_ref == user_id
    if task.assignee_type in {"role", "dept"} and task.assignee_ref:
        return user_id in resolve_assignees(db, task.tenant_id, task.assignee_type, task.assignee_ref)
    instance = db.get(BPInstance, task.instance_id)
    return instance is not None and instance.initiator_user_id == user_id


def _ensure_participant(db: Session, task: BPTask, user_id: str) -> BPTaskParticipant:
    row = db.exec(
        select(BPTaskParticipant).where(
            BPTaskParticipant.task_id == task.id, BPTaskParticipant.user_id == user_id
        )
    ).first()
    if row is None:
        row = BPTaskParticipant(tenant_id=task.tenant_id, task_id=task.id, user_id=user_id)
        db.add(row)
        db.flush()
    return row


def validate_admission(
    task: BPTask,
    submission: dict[str, Any] | None,
    checks: dict[str, Any] | None,
    artifacts: list[dict[str, Any]] | None,
    *,
    decision: str,
) -> None:
    admission = task.admission_json or {}
    submission = submission or {}
    checks = checks or {}
    artifacts = artifacts or []
    missing_fields = []
    for field in task.form_json or []:
        if field.get("required") and submission.get(field.get("key")) in (None, "", []):
            missing_fields.append(field.get("label") or field.get("key"))
    if missing_fields:
        raise ProcessError(f"阶段表单必填项缺失: {', '.join(str(x) for x in missing_fields)}")
    if admission.get("require_artifacts", True):
        by_key = {str(item.get("key") or ""): item for item in artifacts}
        existing = list(task.artifacts_json or [])
        existing_by_key = {str(item.get("key") or ""): item for item in existing}
        missing_artifacts = []
        for spec in task.artifacts_spec_json or []:
            if not spec.get("required", True):
                continue
            key = str(spec.get("key") or "")
            item = by_key.get(key) or existing_by_key.get(key)
            has_value = bool(item) and any(
                item.get(field) not in (None, "", [])
                for field in ("content", "url", "storage_path", "file_id")
            )
            if not has_value:
                missing_artifacts.append(spec.get("name") or key)
        if missing_artifacts:
            raise ProcessError(f"缺少必填产出物: {', '.join(str(x) for x in missing_artifacts)}")
    if admission.get("require_checks", True):
        missing_checks = [
            spec.get("label") or spec.get("key")
            for spec in task.checks_spec_json or []
            if spec.get("required", True) and not checks.get(str(spec.get("key") or ""))
        ]
        if missing_checks:
            raise ProcessError(f"准入检查项未通过: {', '.join(str(x) for x in missing_checks)}")
    if task.node_type == "approval" or admission.get("require_approval"):
        if decision != "approve":
            raise ProcessError("该阶段需要审批通过（decision=approve）")


def submit_task(
    db: Session,
    *,
    task_id: str,
    user: User | None,
    user_id: str | None,
    decision: str = "submit",
    submission: dict[str, Any] | None = None,
    checks: dict[str, Any] | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    comment: str = "",
) -> BPTask:
    task = _get_task(db, task_id)
    if user is not None and task.tenant_id != user.tenant_id:
        raise ProcessError("租户不匹配")
    if task.status in TERMINAL_TASK_STATUSES:
        raise ProcessError("任务已结束")
    instance = _get_instance(db, task.instance_id)
    if instance.status not in ACTIVE_INSTANCE_STATUSES:
        raise ProcessError("流程实例当前不可处理")
    if not _user_can_act(db, task, user, user_id):
        raise ProcessError("无权处理该任务")
    if decision not in {"submit", "approve", "reject"}:
        raise ProcessError("无效的处理动作")

    participant = _ensure_participant(db, task, user_id or task.claimed_by_user_id or "")
    if task.assign_mode == "all" and participant.status in {"submitted", "approved"}:
        raise ProcessError("你已完成本阶段会签，请等待其他参与人处理")
    if decision == "reject":
        participant.status = "rejected"
        participant.submission_json = {"comment": comment}
        participant.decided_at = _now()
        db.add(participant)
        task.status = "rejected"
        task.approval_json = {"decision": "reject", "by": user_id, "comment": comment}
        task.submission_json = submission or {}
        task.finished_at = _now()
        task.updated_at = _now()
        db.add(task)
        _event(
            db, instance, "task_rejected", task_id=task.id, actor_type="user",
            actor_id=user_id, payload={"comment": comment},
        )
        _cancel_timers(db, task.id)
        _handle_reject_flow(db, instance, task, actor_id=user_id)
        db.commit()
        db.refresh(task)
        return task

    validate_admission(task, submission, checks, artifacts, decision=decision)
    participant.status = "approved" if decision == "approve" else "submitted"
    participant.submission_json = submission or {}
    participant.decided_at = _now()
    db.add(participant)
    task.submission_json = submission or {}
    task.checks_json = checks or {}
    if artifacts:
        task.artifacts_json = artifacts
        for item in artifacts:
            db.add(
                BPArtifact(
                    tenant_id=task.tenant_id,
                    instance_id=task.instance_id,
                    task_id=task.id,
                    kind=str(item.get("kind") or "text"),
                    name=str(item.get("name") or item.get("key") or ""),
                    content_json=dict(item),
                    uploaded_by=user_id,
                )
            )
    if decision == "approve":
        task.approval_json = {"decision": "approve", "by": user_id, "comment": comment}
    if task.assign_mode == "all":
        participants = db.exec(
            select(BPTaskParticipant).where(BPTaskParticipant.task_id == task.id)
        ).all()
        if not participants or any(
            p.status not in {"submitted", "approved"} for p in participants
        ):
            task.updated_at = _now()
            db.add(task)
            _event(
                db, instance, "task_participant_acted", task_id=task.id, actor_type="user",
                actor_id=user_id, payload={"decision": decision},
            )
            db.commit()
            db.refresh(task)
            return task
    task.status = "completed"
    task.finished_at = _now()
    task.updated_at = _now()
    db.add(task)
    _cancel_timers(db, task.id)
    _event(
        db, instance, "task_completed", task_id=task.id, actor_type="user",
        actor_id=user_id, payload={"decision": decision},
    )
    _complete_node(db, instance, task, decision=decision)
    db.commit()
    db.refresh(task)
    return task


def _cancel_timers(db: Session, task_id: str) -> None:
    for timer in db.exec(
        select(BPTimer).where(BPTimer.task_id == task_id, BPTimer.status == "pending")
    ).all():
        timer.status = "cancelled"
        timer.updated_at = _now()
        db.add(timer)


def _complete_node(
    db: Session, instance: BPInstance, task: BPTask, *, decision: str
) -> None:
    definition = parse_definition(db.get(BPVersion, instance.version_id))
    node_map = definition.node_map()
    variables = dict(instance.variables_json or {})
    variables["nodes"] = dict(variables.get("nodes") or {})
    variables["completed_nodes"] = list(variables.get("completed_nodes") or [])
    variables["nodes"][task.node_id] = {
        "status": "completed",
        "submission": task.submission_json or {},
        "checks": task.checks_json or {},
        "artifacts": task.artifacts_json or [],
        "approval": task.approval_json or {},
        "task_id": task.id,
    }
    if task.node_id not in variables["completed_nodes"]:
        variables["completed_nodes"].append(task.node_id)
    instance.variables_json = variables
    active = set(instance.current_node_ids or [])
    active.discard(task.node_id)
    instance.current_node_ids = sorted(active)
    _bump_instance(instance)
    db.add(instance)
    node = node_map.get(task.node_id)
    targets = _matching_targets(instance, definition, node) if node is not None else []
    join_waiting = [
        nid for nid in active if nid in node_map and node_map[nid].type == "join"
    ]
    next_ids = [*targets, *join_waiting]
    if next_ids:
        _enter_nodes(db, instance, definition, next_ids)
    else:
        _finalize_if_done(db, instance)


def _handle_reject_flow(
    db: Session, instance: BPInstance, task: BPTask, *, actor_id: str | None
) -> None:
    definition = parse_definition(db.get(BPVersion, instance.version_id))
    node = definition.node_map().get(task.node_id)
    variables = dict(instance.variables_json or {})
    variables["nodes"] = dict(variables.get("nodes") or {})
    variables["completed_nodes"] = list(variables.get("completed_nodes") or [])
    variables["nodes"][task.node_id] = {
        "status": "rejected",
        "submission": task.submission_json or {},
        "task_id": task.id,
    }
    active = set(instance.current_node_ids or [])
    active.discard(task.node_id)
    instance.current_node_ids = sorted(active)
    instance.variables_json = variables
    _bump_instance(instance)
    db.add(instance)
    if node is not None and node.reject_to and node.reject_to in definition.node_map():
        _event(
            db, instance, "instance_rolled_back", actor_type="user", actor_id=actor_id,
            payload={"from": task.node_id, "to": node.reject_to},
        )
        # 重新进入驳回目标前清理目标旧的完成标记
        for key in (node.reject_to,):
            if key in variables["completed_nodes"]:
                variables["completed_nodes"].remove(key)
        instance.variables_json = variables
        db.add(instance)
        _enter_nodes(db, instance, definition, [node.reject_to], actor_id=actor_id)
        return
    instance.status = "rejected"
    instance.ended_at = _now()
    db.add(instance)
    _event(db, instance, "instance_rejected", task_id=task.id, actor_type="user", actor_id=actor_id)
    for pending in db.exec(
        select(BPTask).where(
            BPTask.instance_id == instance.id, BPTask.status.in_(tuple(ACTIVE_TASK_STATUSES))
        )
    ).all():
        pending.status = "cancelled"
        pending.finished_at = _now()
        db.add(pending)
        _cancel_timers(db, pending.id)


# ── 实例/任务管理操作 ──────────────────────────────────────────


def claim_task(db: Session, task_id: str, user: User) -> BPTask:
    task = _get_task(db, task_id)
    if task.tenant_id != user.tenant_id:
        raise ProcessError("租户不匹配")
    if task.status not in {"pending", "waiting_input"}:
        raise ProcessError("任务当前不可认领")
    if not _user_can_act(db, task, user, user.id):
        raise ProcessError("无权认领该任务")
    task.status = "claimed"
    task.claimed_by_user_id = user.id
    task.updated_at = _now()
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def transfer_task(
    db: Session, *, task_id: str, actor: User, target_user_id: str, comment: str = ""
) -> BPTask:
    task = _get_task(db, task_id)
    if task.tenant_id != actor.tenant_id:
        raise ProcessError("租户不匹配")
    if task.status in TERMINAL_TASK_STATUSES:
        raise ProcessError("任务已结束")
    if actor.role != "admin" and task.claimed_by_user_id != actor.id:
        raise ProcessError("只有管理员或当前处理人可转交")
    task.assignee_type = "user"
    task.assignee_ref = target_user_id
    task.assign_mode = "any"
    task.status = "pending"
    task.claimed_by_user_id = None
    task.updated_at = _now()
    db.add(task)
    for old in db.exec(select(BPTaskParticipant).where(BPTaskParticipant.task_id == task.id)).all():
        db.delete(old)
    db.add(BPTaskParticipant(tenant_id=task.tenant_id, task_id=task.id, user_id=target_user_id))
    instance = _get_instance(db, task.instance_id)
    _event(
        db, instance, "task_transferred", task_id=task.id, actor_type="user",
        actor_id=actor.id, payload={"to": target_user_id, "comment": comment},
    )
    _notify(
        db, tenant_id=task.tenant_id, user_id=target_user_id, instance_id=instance.id,
        task_id=task.id, kind="todo", title=f"待办：{task.node_name}",
        body=f"流程「{instance.title}」的「{task.node_name}」已转交给你",
    )
    db.commit()
    db.refresh(task)
    return task


def force_task(
    db: Session, *, task_id: str, actor: User, decision: str = "approve", comment: str = ""
) -> BPTask:
    task = _get_task(db, task_id)
    if task.tenant_id != actor.tenant_id or actor.role != "admin":
        raise ProcessError("只有管理员可强制流转")
    if task.status in TERMINAL_TASK_STATUSES:
        raise ProcessError("任务已结束")
    instance = _get_instance(db, task.instance_id)
    if decision == "reject":
        task.status = "rejected"
        task.approval_json = {"decision": "reject", "by": actor.id, "forced": True, "comment": comment}
        task.finished_at = _now()
        db.add(task)
        _cancel_timers(db, task.id)
        _event(
            db, instance, "task_force_rejected", task_id=task.id, actor_type="user",
            actor_id=actor.id, payload={"comment": comment},
        )
        _handle_reject_flow(db, instance, task, actor_id=actor.id)
    else:
        task.submission_json = {**(task.submission_json or {}), "_forced": True, "_comment": comment}
        task.approval_json = {"decision": "approve", "by": actor.id, "forced": True, "comment": comment}
        task.status = "completed"
        task.finished_at = _now()
        db.add(task)
        _cancel_timers(db, task.id)
        _event(
            db, instance, "task_force_completed", task_id=task.id, actor_type="user",
            actor_id=actor.id, payload={"comment": comment},
        )
        _complete_node(db, instance, task, decision="approve")
    db.commit()
    db.refresh(task)
    return task


def suspend_instance(db: Session, instance_id: str, actor: User) -> BPInstance:
    instance = _get_instance(db, instance_id)
    if instance.tenant_id != actor.tenant_id:
        raise ProcessError("租户不匹配")
    if instance.status != "running":
        raise ProcessError("只有运行中的流程可挂起")
    instance.status = "suspended"
    _bump_instance(instance)
    db.add(instance)
    _event(db, instance, "instance_suspended", actor_type="user", actor_id=actor.id)
    db.commit()
    db.refresh(instance)
    return instance


def resume_instance(db: Session, instance_id: str, actor: User) -> BPInstance:
    instance = _get_instance(db, instance_id)
    if instance.tenant_id != actor.tenant_id:
        raise ProcessError("租户不匹配")
    if instance.status != "suspended":
        raise ProcessError("只有已挂起的流程可恢复")
    instance.status = "running"
    _bump_instance(instance)
    db.add(instance)
    _event(db, instance, "instance_resumed", actor_type="user", actor_id=actor.id)
    db.commit()
    db.refresh(instance)
    return instance


def terminate_instance(db: Session, instance_id: str, actor: User, reason: str = "") -> BPInstance:
    instance = _get_instance(db, instance_id)
    if instance.tenant_id != actor.tenant_id:
        raise ProcessError("租户不匹配")
    if instance.status not in ACTIVE_INSTANCE_STATUSES:
        raise ProcessError("流程已结束")
    instance.status = "terminated"
    instance.ended_at = _now()
    instance.current_node_ids = []
    _bump_instance(instance)
    db.add(instance)
    for task in db.exec(
        select(BPTask).where(
            BPTask.instance_id == instance.id, BPTask.status.in_(tuple(ACTIVE_TASK_STATUSES))
        )
    ).all():
        task.status = "cancelled"
        task.finished_at = _now()
        db.add(task)
        _cancel_timers(db, task.id)
    _event(db, instance, "instance_terminated", actor_type="user", actor_id=actor.id, payload={"reason": reason})
    db.commit()
    db.refresh(instance)
    return instance


def withdraw_instance(db: Session, instance_id: str, actor: User) -> BPInstance:
    instance = _get_instance(db, instance_id)
    if instance.tenant_id != actor.tenant_id:
        raise ProcessError("租户不匹配")
    if instance.status not in ACTIVE_INSTANCE_STATUSES:
        raise ProcessError("流程已结束")
    if actor.role != "admin" and instance.initiator_user_id != actor.id:
        raise ProcessError("只有发起人或管理员可撤回")
    instance.status = "cancelled"
    instance.ended_at = _now()
    instance.current_node_ids = []
    _bump_instance(instance)
    db.add(instance)
    for task in db.exec(
        select(BPTask).where(
            BPTask.instance_id == instance.id, BPTask.status.in_(tuple(ACTIVE_TASK_STATUSES))
        )
    ).all():
        task.status = "cancelled"
        task.finished_at = _now()
        db.add(task)
        _cancel_timers(db, task.id)
    _event(db, instance, "instance_withdrawn", actor_type="user", actor_id=actor.id)
    db.commit()
    db.refresh(instance)
    return instance


# ── 查询 ────────────────────────────────────────────────────────


def instance_detail(db: Session, instance_id: str) -> dict[str, Any]:
    instance = _get_instance(db, instance_id)
    version = db.get(BPVersion, instance.version_id)
    tasks = db.exec(
        select(BPTask).where(BPTask.instance_id == instance.id).order_by(BPTask.created_at)
    ).all()
    events = db.exec(
        select(BPEvent).where(BPEvent.instance_id == instance.id).order_by(BPEvent.id)
    ).all()
    definition = parse_definition(version) if version else None
    return {
        "instance": instance,
        "version": version,
        "definition": definition,
        "tasks": tasks,
        "events": events,
    }


def my_todo_tasks(db: Session, user: User, limit: int = 100) -> list[BPTask]:
    participants = db.exec(
        select(BPTaskParticipant).where(
            BPTaskParticipant.tenant_id == user.tenant_id, BPTaskParticipant.user_id == user.id
        )
    ).all()
    task_ids = [p.task_id for p in participants if p.status == "pending"]
    rows = list(
        db.exec(
            select(BPTask).where(
                BPTask.tenant_id == user.tenant_id,
                BPTask.status.in_(("pending", "claimed", "waiting_input")),
            )
        ).all()
    )
    todo: list[BPTask] = []
    for task in rows:
        if task.id in task_ids or task.claimed_by_user_id == user.id or (
            task.assignee_type == "user" and task.assignee_ref == user.id
        ):
            todo.append(task)
            continue
        if task.assignee_type in {"role", "dept"} and task.assignee_ref and (
            user.id in resolve_assignees(db, user.tenant_id, task.assignee_type, task.assignee_ref)
        ):
            todo.append(task)
        elif user.role == "admin":
            todo.append(task)
    todo.sort(key=lambda item: item.created_at, reverse=True)
    return todo[:limit]


def list_instances(
    db: Session,
    tenant_id: str,
    *,
    definition_id: str | None = None,
    status: str | None = None,
    initiator_user_id: str | None = None,
    limit: int = 100,
) -> list[BPInstance]:
    query = select(BPInstance).where(BPInstance.tenant_id == tenant_id)
    if definition_id:
        query = query.where(BPInstance.definition_id == definition_id)
    if status:
        query = query.where(BPInstance.status == status)
    if initiator_user_id:
        query = query.where(BPInstance.initiator_user_id == initiator_user_id)
    return list(
        db.exec(query.order_by(BPInstance.created_at.desc()).limit(limit)).all()
    )


def process_stats(db: Session, tenant_id: str) -> dict[str, Any]:
    instances = db.exec(
        select(BPInstance).where(BPInstance.tenant_id == tenant_id)
    ).all()
    tasks = db.exec(
        select(BPTask).where(BPTask.tenant_id == tenant_id)
    ).all()
    total = len(instances)
    completed = sum(1 for item in instances if item.status == "completed")
    terminated = sum(1 for item in instances if item.status in {"cancelled", "rejected", "terminated"})
    by_status: dict[str, int] = {}
    for item in instances:
        by_status[item.status] = by_status.get(item.status, 0) + 1
    durations = []
    for item in instances:
        if item.status == "completed" and item.ended_at and item.started_at:
            durations.append((item.ended_at - item.started_at).total_seconds())
    node_stays: dict[str, dict[str, float]] = {}
    for task in tasks:
        if task.started_at and task.finished_at:
            seconds = (task.finished_at - task.started_at).total_seconds()
            entry = node_stays.setdefault(task.node_name or task.node_id, {"count": 0, "total_seconds": 0})
            entry["count"] += 1
            entry["total_seconds"] += seconds
    on_time = sum(1 for task in tasks if not task.due_at or not task.finished_at or task.finished_at <= task.due_at)
    timed = sum(1 for task in tasks if task.due_at and task.finished_at)
    return {
        "total_instances": total,
        "completed_instances": completed,
        "closed_instances": terminated,
        "completion_rate": round(completed / total, 4) if total else 0.0,
        "avg_duration_seconds": round(sum(durations) / len(durations), 2) if durations else 0.0,
        "by_status": by_status,
        "node_avg_stay_seconds": {
            name: {"count": value["count"], "avg_seconds": round(value["total_seconds"] / value["count"], 2)}
            for name, value in node_stays.items()
        },
        "sla_on_time_rate": round(on_time / len(tasks), 4) if tasks else 1.0,
        "sla_timed_tasks": timed,
    }


def process_due_timers(db: Session, *, now: datetime | None = None) -> int:
    current = now or _now()
    timers = db.exec(
        select(BPTimer).where(BPTimer.status == "pending", BPTimer.fire_at <= current)
    ).all()
    fired = 0
    for timer in timers:
        timer.status = "fired"
        timer.attempts += 1
        timer.updated_at = current
        db.add(timer)
        task = db.get(BPTask, timer.task_id) if timer.task_id else None
        instance = db.get(BPInstance, timer.instance_id)
        if (
            task is None or instance is None or task.status in TERMINAL_TASK_STATUSES
            or instance.status not in ACTIVE_INSTANCE_STATUSES
        ):
            continue
        fired += 1
        task.escalation_level = (task.escalation_level or 0) + 1
        task.updated_at = current
        db.add(task)
        policy = timer.payload_json or task.sla_policy_json or {}
        recipients = [p.user_id for p in db.exec(
            select(BPTaskParticipant).where(BPTaskParticipant.task_id == task.id)
        ).all()]
        if not recipients and task.assignee_type and task.assignee_ref:
            recipients = resolve_assignees(db, task.tenant_id, task.assignee_type, task.assignee_ref)
        recipients = list(dict.fromkeys(recipients))
        for user_id in recipients:
            _notify(
                db,
                tenant_id=task.tenant_id,
                user_id=user_id,
                instance_id=instance.id,
                task_id=task.id,
                kind="timeout",
                title=f"超时提醒：{task.node_name}",
                body=f"流程「{instance.title}」的「{task.node_name}」已超时，请尽快处理",
                channels=["web", "external"],
            )
        escalate_to = policy.get("escalate_to")
        if escalate_to and task.escalation_level >= 1:
            if escalate_to == "admin":
                admins = db.exec(
                    select(User).where(User.tenant_id == task.tenant_id, User.role == "admin")
                ).all()
                escalated = [u.id for u in admins]
            else:
                escalated = resolve_assignees(
                    db, task.tenant_id, escalate_to, str(policy.get("escalate_ref") or "")
                )
            for user_id in escalated:
                if user_id in recipients:
                    continue
                _notify(
                    db,
                    tenant_id=task.tenant_id,
                    user_id=user_id,
                    instance_id=instance.id,
                    task_id=task.id,
                    kind="escalate",
                    title=f"升级催办：{task.node_name}",
                    body=f"流程「{instance.title}」的「{task.node_name}」超时未处理，已升级给你",
                    channels=["web", "external"],
                )
        _event(
            db, instance, "task_timeout", task_id=task.id, payload={"escalation_level": task.escalation_level}
        )
    db.commit()
    return fired


def _start_trigger_instance(
    db: Session,
    trigger: BPTrigger,
    *,
    user_id: str | None,
    now: datetime,
) -> BPInstance:
    config = trigger.config_json or {}
    return start_instance(
        db,
        tenant_id=trigger.tenant_id,
        user_id=user_id or config.get("user_id"),
        definition_id=trigger.definition_id,
        version_id=trigger.version_id,
        title=expand_title_template(config.get("title"), now=now, config=config),
        form=default_form_values(config),
        actor_type="system",
    )


def set_trigger_enabled(
    db: Session,
    *,
    tenant_id: str,
    trigger_id: str,
    enabled: bool,
    now: datetime | None = None,
) -> BPTrigger:
    trigger = db.get(BPTrigger, trigger_id)
    if trigger is None or trigger.tenant_id != tenant_id:
        raise ProcessError("触发器不存在")
    current = now or _now()
    if trigger.type == "schedule":
        if enabled:
            config = trigger.config_json or {}
            try:
                validate_schedule_config(config)
            except ValueError as exc:
                raise ProcessError(f"定时触发配置无效: {exc}") from exc
            version = db.get(BPVersion, trigger.version_id)
            if version is None:
                raise ProcessError("触发所属流程版本不存在")
            definition = parse_definition(version)
            missing = missing_required_defaults(definition, config)
            if missing:
                raise ProcessError(f"缺少发起表单必填项默认值: {', '.join(missing)}")
            next_run = compute_next_run(dict(config), now=current)
            if next_run is None:
                raise ProcessError("仅一次触发时间已过，请修改触发配置后重新发布")
            trigger.next_run_at = next_run
        else:
            trigger.next_run_at = None
    trigger.enabled = enabled
    trigger.updated_at = current
    db.add(trigger)
    db.commit()
    db.refresh(trigger)
    return trigger


def run_trigger_now(
    db: Session,
    *,
    tenant_id: str,
    trigger_id: str,
    user_id: str | None,
    now: datetime | None = None,
) -> BPInstance:
    trigger = db.get(BPTrigger, trigger_id)
    if trigger is None or trigger.tenant_id != tenant_id:
        raise ProcessError("触发器不存在")
    current = now or _now()
    config = trigger.config_json or {}
    try:
        instance = start_instance(
            db,
            tenant_id=trigger.tenant_id,
            user_id=user_id,
            definition_id=trigger.definition_id,
            version_id=trigger.version_id,
            title=expand_title_template(config.get("title"), now=current, config=config),
            form=default_form_values(config),
            actor_type="user",
        )
    except ProcessError as exc:
        trigger.last_run_at = current
        trigger.last_status = f"failed: {exc}"[:64]
        trigger.updated_at = current
        db.add(trigger)
        db.commit()
        raise
    trigger.last_run_at = current
    trigger.last_status = "started"
    trigger.updated_at = current
    db.add(trigger)
    db.commit()
    return instance


def process_due_triggers(db: Session, *, now: datetime | None = None) -> int:
    current = now or _now()
    triggers = db.exec(
        select(BPTrigger).where(
            BPTrigger.enabled == True,  # noqa: E712
            BPTrigger.type == "schedule",
            BPTrigger.next_run_at != None,  # noqa: E711
            BPTrigger.next_run_at <= current,
        )
    ).all()
    started = 0
    for trigger in triggers:
        config = trigger.config_json or {}
        try:
            _start_trigger_instance(db, trigger, user_id=None, now=current)
            trigger.last_status = "started"
            started += 1
        except Exception as exc:  # noqa: BLE001
            trigger.last_status = f"failed: {str(exc)}"[:64]
        trigger.last_run_at = current
        try:
            next_run = compute_next_run(dict(config), now=current)
        except ValueError as exc:
            next_run = None
            if not (trigger.last_status or "").startswith("failed"):
                trigger.last_status = f"failed: {exc}"[:64]
        trigger.next_run_at = next_run
        if next_run is None:
            trigger.enabled = False
        trigger.updated_at = current
        db.add(trigger)
    db.commit()
    return started


def seed_builtin_templates(db: Session) -> None:
    from itc_platform.process.templates import BUILTIN_TEMPLATES

    for spec in BUILTIN_TEMPLATES:
        existing = db.exec(
            select(BPTemplate).where(BPTemplate.key == spec["key"], BPTemplate.builtin == True)  # noqa: E712
        ).first()
        if existing is not None:
            continue
        db.add(
            BPTemplate(
                tenant_id=None,
                key=spec["key"],
                name=spec["name"],
                category=spec.get("category", "custom"),
                description=spec.get("description", ""),
                definition_json=spec["definition"],
                builtin=True,
                enabled=True,
            )
        )
    db.commit()
