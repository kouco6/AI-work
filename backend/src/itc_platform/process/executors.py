"""数字员工阶段任务执行适配器。"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlmodel import Session, select

from app.db.models import AgentProfile, ChatSession, User, new_id, utc_now
from itc_platform.process.engine import (
    ProcessError,
    _get_task,
    parse_definition,
    submit_task,
)
from itc_platform.process.models import BPInstance, BPTask, BPVersion


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _actor_user_id(db: Session, tenant_id: str, instance: BPInstance | None) -> str | None:
    if instance is not None and instance.initiator_user_id:
        return instance.initiator_user_id
    admin = db.exec(
        select(User).where(User.tenant_id == tenant_id, User.role == "admin")
    ).first()
    return admin.id if admin else None


def _build_prompt(task: BPTask, node: Any, instance: BPInstance) -> str:
    context = {
        "instance_title": instance.title,
        "stage": task.node_name,
        "instruction": task.instruction or node.instruction,
        "form_fields": task.form_json,
        "artifacts": task.artifacts_spec_json,
        "checks": task.checks_spec_json,
        "variables": instance.variables_json or {},
    }
    return (
        "你正在执行业务流程中的一个阶段任务。请根据阶段说明完成工作，并只输出一个 JSON 对象，"
        "格式为：{\"submission\": {阶段表单字段}, \"checks\": {检查项key: true/false}, "
        "\"artifacts\": [{\"key\": \"产出物key\", \"name\": \"名称\", \"kind\": \"text\", "
        "\"content\": \"内容\"}], \"summary\": \"一句话总结\"}。\n"
        f"任务上下文：\n{json.dumps(context, ensure_ascii=False)[:12000]}"
    )


def run_agent_task(db: Session, task: BPTask) -> None:
    """执行数字员工阶段任务：调用现有 AgentLoop，解析结构化结果并提交准入校验。"""
    from app.core.agent_loop import AgentLoop
    from app.session.session_schema import ChatTurnRequest

    instance = db.get(BPInstance, task.instance_id)
    version = db.get(BPVersion, instance.version_id) if instance else None
    if instance is None or version is None:
        raise ProcessError("流程实例或版本不存在")
    definition = parse_definition(version)
    node = definition.node_map().get(task.node_id)
    if node is None or not task.agent_id:
        raise ProcessError("阶段节点或数字员工配置缺失")

    actor_id = _actor_user_id(db, task.tenant_id, instance)
    if not actor_id:
        raise ProcessError("缺少可用的执行身份")
    if task.assignee_type and task.assignee_ref:
        pass
    from staffdeck_harness.runtime.control_auth import provider as ctrl_provider
    from staffdeck_harness.runtime.actors import bind_actor
    from staffdeck_harness.runtime.session_binding import bind_session

    if ctrl_provider() is not None:
        from staffdeck_harness.runtime.identity_directory import require_internal_member

        bind_actor(db, require_internal_member(db, task.tenant_id, actor_id, materialize=True))
    else:
        db.info["staffdeck_actor_id"] = actor_id

    session = ChatSession(
        id=new_id("session"),
        tenant_id=task.tenant_id,
        user_id=actor_id,
        agent_id=task.agent_id,
        title=f"流程阶段：{task.node_name}"[:120],
        status="active",
        channel="web",
    )
    try:
        bind_session(db, session, created=True)
    except Exception:
        pass
    db.add(session)
    db.flush()
    task.session_id = session.id
    task.status = "running"
    task.started_at = task.started_at or utc_now()
    task.updated_at = utc_now()
    db.add(task)
    db.commit()

    request = ChatTurnRequest(
        tenant_id=task.tenant_id,
        session_id=session.id,
        agent_id=task.agent_id,
        user_id=actor_id,
        message=_build_prompt(task, node, instance),
        channel="web",
        interaction_mode="normal",
    )
    reply = ""
    failed = False
    error = ""
    try:
        for item in AgentLoop(db).handle_turn_stream(request):
            data = item.get("data") if isinstance(item, dict) else None
            if isinstance(data, dict):
                if data.get("reply"):
                    reply = str(data["reply"])
                if data.get("runtime_error_code"):
                    failed = True
                    error = str(data.get("reply") or data["runtime_error_code"])
    except Exception as exc:  # noqa: BLE001
        failed = True
        error = str(exc)

    task = _get_task(db, task.id)
    if failed or not reply.strip():
        task.status = "waiting_input"
        task.submission_json = {"_error": error or "数字员工未返回结果", "_reply": reply[:2000]}
        task.updated_at = utc_now()
        db.add(task)
        db.commit()
        return

    parsed = _extract_json(reply)
    submission = parsed.get("submission") if isinstance(parsed.get("submission"), dict) else {}
    checks = parsed.get("checks") if isinstance(parsed.get("checks"), dict) else {}
    artifacts = parsed.get("artifacts") if isinstance(parsed.get("artifacts"), list) else []
    if not submission:
        submission = {"result": reply[:4000]}
    summary = str(parsed.get("summary") or "")
    if summary:
        submission.setdefault("summary", summary)
    try:
        submit_task(
            db,
            task_id=task.id,
            user=None,
            user_id=actor_id,
            decision="submit",
            submission=submission,
            checks=checks,
            artifacts=artifacts,
            comment="数字员工自动提交",
        )
    except ProcessError as exc:
        task = _get_task(db, task.id)
        task.status = "waiting_input"
        task.submission_json = {
            **(task.submission_json or {}),
            "_error": str(exc),
            "_reply": reply[:4000],
            "_parsed": {"submission": submission, "checks": checks, "artifacts": artifacts},
        }
        task.updated_at = utc_now()
        db.add(task)
        db.commit()
