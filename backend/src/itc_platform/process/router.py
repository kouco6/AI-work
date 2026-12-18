"""业务流程 API：/api/enterprise/itc/business-processes/*"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field, ValidationError
from sqlmodel import Session, select

from app.db import get_session
from app.db.models import User
from app.security.auth import require_current_tenant
from itc_platform.process import engine as svc
from itc_platform.process.engine import ProcessError
from itc_platform.process.models import (
    BPDefinition,
    BPEvent,
    BPGrant,
    BPInstance,
    BPNotification,
    BPTask,
    BPTaskParticipant,
    BPTemplate,
    BPTrigger,
    BPVersion,
)
from itc_platform.process.schema import ProcessDefinition

router = APIRouter(prefix="/business-processes", tags=["enterprise:itc:business-process"])


class DefinitionBody(BaseModel):
    definition: dict[str, Any] | None = None
    changelog: str = ""
    name: str | None = None
    key: str | None = None
    description: str | None = None
    category: str | None = None


class InstanceStartBody(BaseModel):
    definition_key: str | None = None
    definition_id: str | None = None
    agent_id: str | None = None
    title: str | None = None
    form: dict[str, Any] = Field(default_factory=dict)
    variables: dict[str, Any] = Field(default_factory=dict)
    biz_key: str | None = None
    version_id: str | None = None


class TaskActionBody(BaseModel):
    decision: str = "submit"
    submission: dict[str, Any] = Field(default_factory=dict)
    checks: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    comment: str = ""


class GrantBody(BaseModel):
    subject_type: str
    subject_id: str
    action: str = "start"


class MigrateBody(BaseModel):
    version_id: str


class TransferBody(BaseModel):
    user_id: str
    comment: str = ""


class PublishBody(BaseModel):
    version_id: str | None = None


class TerminateBody(BaseModel):
    reason: str = ""


class TriggerEnabledBody(BaseModel):
    enabled: bool


def _require_admin(user: User) -> None:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可执行该操作")


def _parse_definition(body: Any) -> ProcessDefinition:
    raw = body.definition if isinstance(body, DefinitionBody) else body
    if isinstance(body, DefinitionBody):
        data = dict(body.definition or {})
    else:
        data = dict(raw or {})
    if isinstance(body, DefinitionBody):
        if body.key:
            data.setdefault("process_id", body.key)
        if body.name:
            data.setdefault("name", body.name)
        if body.description:
            data.setdefault("description", body.description)
        if body.category:
            data.setdefault("category", body.category)
    try:
        return ProcessDefinition.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.errors()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _handle_process_error(exc: ProcessError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _version_dict(row: BPVersion) -> dict[str, Any]:
    return {
        "id": row.id,
        "definition_id": row.definition_id,
        "version_no": row.version_no,
        "schema_version": row.schema_version,
        "status": row.status,
        "changelog": row.changelog,
        "definition": row.definition_json,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "published_at": row.published_at.isoformat() if row.published_at else None,
    }


def _definition_dict(db: Session, row: BPDefinition) -> dict[str, Any]:
    versions = db.exec(
        select(BPVersion)
        .where(BPVersion.definition_id == row.id)
        .order_by(BPVersion.version_no.desc())
    ).all()
    current = next((v for v in versions if v.id == row.current_version_id), None)
    draft = next((v for v in versions if v.status == "draft"), None)
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "key": row.key,
        "name": row.name,
        "description": row.description,
        "category": row.category,
        "status": row.status,
        "current_version_id": row.current_version_id,
        "current_version_no": current.version_no if current else None,
        "draft_version_id": draft.id if draft else None,
        "versions": [_version_dict(v) for v in versions],
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _instance_dict(db: Session, row: BPInstance) -> dict[str, Any]:
    definition = db.get(BPDefinition, row.definition_id)
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "definition_id": row.definition_id,
        "definition_key": definition.key if definition else None,
        "definition_name": definition.name if definition else None,
        "version_id": row.version_id,
        "title": row.title,
        "biz_key": row.biz_key,
        "status": row.status,
        "current_node_ids": row.current_node_ids or [],
        "variables": row.variables_json or {},
        "initiator_user_id": row.initiator_user_id,
        "parent_instance_id": row.parent_instance_id,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _task_dict(db: Session, row: BPTask) -> dict[str, Any]:
    participants = db.exec(
        select(BPTaskParticipant).where(BPTaskParticipant.task_id == row.id)
    ).all()
    instance = db.get(BPInstance, row.instance_id)
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "instance_id": row.instance_id,
        "instance_title": instance.title if instance else "",
        "node_id": row.node_id,
        "node_type": row.node_type,
        "node_name": row.node_name,
        "execution_mode": row.execution_mode,
        "assignee_type": row.assignee_type,
        "assignee_ref": row.assignee_ref,
        "assign_mode": row.assign_mode,
        "status": row.status,
        "agent_id": row.agent_id,
        "sop_skill_id": row.sop_skill_id,
        "session_id": row.session_id,
        "instruction": row.instruction,
        "form": row.form_json or [],
        "artifacts_spec": row.artifacts_spec_json or [],
        "checks_spec": row.checks_spec_json or [],
        "admission": row.admission_json or {},
        "submission": row.submission_json or {},
        "checks": row.checks_json or {},
        "artifacts": row.artifacts_json or [],
        "approval": row.approval_json or {},
        "due_at": row.due_at.isoformat() if row.due_at else None,
        "sla_policy": row.sla_policy_json or {},
        "escalation_level": row.escalation_level,
        "claimed_by_user_id": row.claimed_by_user_id,
        "participants": [
            {
                "user_id": p.user_id,
                "status": p.status,
                "decided_at": p.decided_at.isoformat() if p.decided_at else None,
            }
            for p in participants
        ],
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _event_dict(row: BPEvent) -> dict[str, Any]:
    return {
        "id": row.id,
        "instance_id": row.instance_id,
        "task_id": row.task_id,
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
        "event_type": row.event_type,
        "payload": row.payload_json or {},
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ── 定义与版本 ────────────────────────────────────────────────


@router.post("/validate")
def validate_definition(body: DefinitionBody) -> dict[str, Any]:
    definition = _parse_definition(body)
    return {"valid": True, "definition": definition.model_dump(mode="json")}


@router.get("/definitions")
def list_definitions(
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    rows = db.exec(
        select(BPDefinition)
        .where(BPDefinition.tenant_id == tenant_id)
        .order_by(BPDefinition.updated_at.desc())
    ).all()
    return [_definition_dict(db, row) for row in rows]


@router.post("/definitions")
def create_definition(
    body: DefinitionBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    definition = _parse_definition(body)
    try:
        row = svc.create_definition(
            db,
            tenant_id=tenant_id,
            user_id=current_user.id,
            definition=definition,
            category=body.category,
            changelog=body.changelog,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _definition_dict(db, row)


@router.get("/definitions/{definition_id}")
def get_definition(
    definition_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    row = db.get(BPDefinition, definition_id)
    if row is None or row.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="流程定义不存在")
    return _definition_dict(db, row)


@router.put("/definitions/{definition_id}")
def update_definition(
    definition_id: str,
    body: DefinitionBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    definition = _parse_definition(body)
    try:
        row = svc.update_draft(
            db,
            tenant_id=tenant_id,
            definition_id=definition_id,
            user_id=current_user.id,
            definition=definition,
            changelog=body.changelog,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _definition_dict(db, row)


@router.post("/definitions/{definition_id}/publish")
def publish_definition(
    definition_id: str,
    body: PublishBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    try:
        row, version, impact = svc.publish_version(
            db,
            tenant_id=tenant_id,
            definition_id=definition_id,
            user_id=current_user.id,
            version_id=body.version_id,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return {
        "definition": _definition_dict(db, row),
        "version": _version_dict(version),
        "impact_running_instances": impact,
    }


@router.post("/definitions/{definition_id}/migrate")
def migrate_definition_instances(
    definition_id: str,
    body: MigrateBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    try:
        return svc.migrate_instances(
            db, tenant_id=tenant_id, definition_id=definition_id, version_id=body.version_id
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc


@router.get("/definitions/{definition_id}/grants")
def list_grants(
    definition_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    rows = db.exec(
        select(BPGrant).where(
            BPGrant.tenant_id == tenant_id, BPGrant.definition_id == definition_id
        )
    ).all()
    return [
        {
            "id": row.id,
            "definition_id": row.definition_id,
            "subject_type": row.subject_type,
            "subject_id": row.subject_id,
            "action": row.action,
        }
        for row in rows
    ]


@router.post("/definitions/{definition_id}/grants")
def add_grant(
    definition_id: str,
    body: GrantBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    definition = db.get(BPDefinition, definition_id)
    if definition is None or definition.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="流程定义不存在")
    existing = db.exec(
        select(BPGrant).where(
            BPGrant.tenant_id == tenant_id,
            BPGrant.definition_id == definition_id,
            BPGrant.subject_type == body.subject_type,
            BPGrant.subject_id == body.subject_id,
            BPGrant.action == body.action,
        )
    ).first()
    if existing is not None:
        return {"id": existing.id, "subject_type": existing.subject_type, "subject_id": existing.subject_id, "action": existing.action}
    row = BPGrant(
        tenant_id=tenant_id,
        definition_id=definition_id,
        subject_type=body.subject_type,
        subject_id=body.subject_id,
        action=body.action,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "subject_type": row.subject_type, "subject_id": row.subject_id, "action": row.action}


@router.delete("/definitions/{definition_id}/grants/{grant_id}")
def delete_grant(
    definition_id: str,
    grant_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    row = db.get(BPGrant, grant_id)
    if row is None or row.tenant_id != tenant_id or row.definition_id != definition_id:
        raise HTTPException(status_code=404, detail="授权记录不存在")
    db.delete(row)
    db.commit()
    return {"ok": True}


# ── 模板 ──────────────────────────────────────────────────────


@router.get("/templates")
def list_templates(
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    svc.seed_builtin_templates(db)
    rows = db.exec(
        select(BPTemplate).where(
            BPTemplate.enabled == True,  # noqa: E712
            (BPTemplate.builtin == True) | (BPTemplate.tenant_id == tenant_id),  # noqa: E712
        )
    ).all()
    return [
        {
            "id": row.id,
            "key": row.key,
            "name": row.name,
            "category": row.category,
            "description": row.description,
            "builtin": row.builtin,
            "definition": row.definition_json,
        }
        for row in rows
    ]


@router.post("/templates/{template_key}/use")
def use_template(
    template_key: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    svc.seed_builtin_templates(db)
    template = db.exec(select(BPTemplate).where(BPTemplate.key == template_key)).first()
    if template is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    data = dict(template.definition_json or {})
    base_key = str(data.get("process_id") or template_key)
    import time as _time

    data["process_id"] = f"{base_key}-{int(_time.time())}"
    data["name"] = f"{template.name}（副本）"
    definition = ProcessDefinition.model_validate(data)
    try:
        row = svc.create_definition(
            db,
            tenant_id=tenant_id,
            user_id=current_user.id,
            definition=definition,
            category=template.category,
            changelog=f"由模板 {template.key} 创建",
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _definition_dict(db, row)


# ── 实例 ──────────────────────────────────────────────────────


@router.post("/instances")
def start_instance(
    body: InstanceStartBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        row = svc.start_instance(
            db,
            tenant_id=tenant_id,
            user_id=current_user.id,
            definition_key=body.definition_key,
            definition_id=body.definition_id,
            agent_id=body.agent_id,
            title=body.title,
            form=body.form,
            variables=body.variables,
            biz_key=body.biz_key,
            version_id=body.version_id,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _instance_dict(db, row)


@router.get("/instances")
def list_instances(
    tenant_id: str = Query(...),
    definition_id: str | None = Query(None),
    status: str | None = Query(None),
    mine: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    rows = svc.list_instances(
        db,
        tenant_id,
        definition_id=definition_id,
        status=status,
        initiator_user_id=current_user.id if mine else None,
        limit=limit,
    )
    return [_instance_dict(db, row) for row in rows]


@router.get("/instances/{instance_id}")
def get_instance(
    instance_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    row = db.get(BPInstance, instance_id)
    if row is None or row.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="流程实例不存在")
    detail = svc.instance_detail(db, instance_id)
    from itc_platform.process.packaging import latest_package

    package = latest_package(db, row)
    return {
        "instance": _instance_dict(db, row),
        "definition": (
            detail["definition"].model_dump(mode="json") if detail["definition"] else None
        ),
        "tasks": [_task_dict(db, task) for task in detail["tasks"]],
        "events": [_event_dict(event) for event in detail["events"]],
        "package": (
            {
                "id": str(package.id),
                "name": package.name,
                "version": package.version,
                "size": package.size,
                "created_at": package.created_at.isoformat() if package.created_at else None,
            }
            if package
            else None
        ),
    }


@router.post("/instances/{instance_id}/package")
def repackage_instance(
    instance_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    row = db.get(BPInstance, instance_id)
    if row is None or row.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="流程实例不存在")
    if row.status != "completed":
        raise HTTPException(status_code=400, detail="流程尚未完成，无法生成成果包")
    from itc_platform.process.packaging import package_instance

    artifact = package_instance(db, row, actor_id=current_user.id)
    db.commit()
    return {
        "id": str(artifact.id),
        "name": artifact.name,
        "version": artifact.version,
        "size": artifact.size,
        "storage_path": artifact.storage_path,
        "source": artifact.source,
        "task_id": artifact.task_id or "",
    }


@router.post("/instances/{instance_id}/withdraw")
def withdraw_instance(
    instance_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        row = svc.withdraw_instance(db, instance_id, current_user)
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _instance_dict(db, row)


@router.post("/instances/{instance_id}/suspend")
def suspend_instance(
    instance_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    try:
        row = svc.suspend_instance(db, instance_id, current_user)
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _instance_dict(db, row)


@router.post("/instances/{instance_id}/resume")
def resume_instance(
    instance_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    try:
        row = svc.resume_instance(db, instance_id, current_user)
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _instance_dict(db, row)


@router.post("/instances/{instance_id}/terminate")
def terminate_instance(
    instance_id: str,
    body: TerminateBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    try:
        row = svc.terminate_instance(db, instance_id, current_user, reason=body.reason)
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _instance_dict(db, row)


# ── 任务 ──────────────────────────────────────────────────────


@router.get("/my-todos")
def my_todos(
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    return [_task_dict(db, task) for task in svc.my_todo_tasks(db, current_user)]


@router.get("/tasks/{task_id}")
def get_task(
    task_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    task = db.get(BPTask, task_id)
    if task is None or task.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="任务不存在")
    return _task_dict(db, task)


MAX_ARTIFACT_UPLOAD_BYTES = 50 * 1024 * 1024


@router.post("/tasks/{task_id}/artifacts/upload")
async def upload_task_artifact(
    task_id: str,
    tenant_id: str = Query(...),
    spec_key: str = Form(...),
    file: UploadFile = File(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    """阶段产出物（文件类）真实上传；返回可写入任务 artifacts 的元数据。"""
    task = db.get(BPTask, task_id)
    if task is None or task.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status in {"completed", "skipped", "cancelled"}:
        raise HTTPException(status_code=400, detail="任务已结束，无法上传产出物")
    if not svc._user_can_act(db, task, current_user, current_user.id):
        raise HTTPException(status_code=403, detail="无权上传该阶段的产出物")
    spec = next(
        (item for item in (task.artifacts_spec_json or []) if str(item.get("key") or "") == spec_key),
        None,
    )
    if spec is None:
        raise HTTPException(status_code=404, detail="产出物定义不存在")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > MAX_ARTIFACT_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 50 MB 上限")
    from itc_platform.artifacts.service import store_artifact_bytes

    filename = file.filename or str(spec.get("name") or spec_key)
    storage_path, size = store_artifact_bytes(
        tenant_id=tenant_id,
        category=f"process/{task.instance_id}/{task.id}",
        filename=filename,
        data=data,
    )
    return {
        "key": spec_key,
        "name": str(spec.get("name") or spec_key),
        "file_name": filename,
        "kind": "file",
        "storage_path": storage_path,
        "size": size,
        "content_type": file.content_type or "",
    }


@router.post("/tasks/{task_id}/claim")
def claim_task(
    task_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        return _task_dict(db, svc.claim_task(db, task_id, current_user))
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc


@router.post("/tasks/{task_id}/submit")
def submit_task(
    task_id: str,
    body: TaskActionBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        task = svc.submit_task(
            db,
            task_id=task_id,
            user=current_user,
            user_id=current_user.id,
            decision="submit" if body.decision == "submit" else body.decision,
            submission=body.submission,
            checks=body.checks,
            artifacts=body.artifacts,
            comment=body.comment,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _task_dict(db, task)


@router.post("/tasks/{task_id}/approve")
def approve_task(
    task_id: str,
    body: TaskActionBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        task = svc.submit_task(
            db,
            task_id=task_id,
            user=current_user,
            user_id=current_user.id,
            decision="approve",
            submission=body.submission,
            checks=body.checks,
            artifacts=body.artifacts,
            comment=body.comment,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _task_dict(db, task)


@router.post("/tasks/{task_id}/reject")
def reject_task(
    task_id: str,
    body: TaskActionBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        task = svc.submit_task(
            db,
            task_id=task_id,
            user=current_user,
            user_id=current_user.id,
            decision="reject",
            submission=body.submission,
            comment=body.comment,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _task_dict(db, task)


@router.post("/tasks/{task_id}/transfer")
def transfer_task(
    task_id: str,
    body: TransferBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        return _task_dict(
            db, svc.transfer_task(db, task_id=task_id, actor=current_user, target_user_id=body.user_id, comment=body.comment)
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc


@router.post("/tasks/{task_id}/force")
def force_task(
    task_id: str,
    body: TaskActionBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    try:
        return _task_dict(
            db, svc.force_task(db, task_id=task_id, actor=current_user, decision=body.decision, comment=body.comment)
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc


# ── 通知与统计 ────────────────────────────────────────────────


@router.get("/notifications")
def list_notifications(
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    rows = db.exec(
        select(BPNotification)
        .where(
            BPNotification.tenant_id == tenant_id,
            BPNotification.user_id == current_user.id,
        )
        .order_by(BPNotification.created_at.desc())
        .limit(200)
    ).all()
    return [
        {
            "id": row.id,
            "instance_id": row.instance_id,
            "task_id": row.task_id,
            "kind": row.kind,
            "title": row.title,
            "body": row.body,
            "channels": row.channels_json or [],
            "status": row.status,
            "read": row.status == "read",
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@router.post("/notifications/{notification_id}/read")
def read_notification(
    notification_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    row = db.get(BPNotification, notification_id)
    if row is None or row.tenant_id != tenant_id or row.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="通知不存在")
    row.status = "read"
    row.read_at = svc._now()  # noqa: SLF001
    db.add(row)
    db.commit()
    return {"ok": True}


@router.get("/stats")
def process_stats(
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    return svc.process_stats(db, tenant_id)


# ── 触发（定时手动触发 / webhook / 平台事件） ─────────────────


def _trigger_dict(row: BPTrigger) -> dict[str, Any]:
    return {
        "id": row.id,
        "definition_id": row.definition_id,
        "version_id": row.version_id,
        "type": row.type,
        "name": row.name,
        "config": row.config_json or {},
        "enabled": row.enabled,
        "next_run_at": row.next_run_at.isoformat() if row.next_run_at else None,
        "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
        "last_status": row.last_status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/triggers")
def list_triggers(
    tenant_id: str = Query(...),
    definition_id: str | None = Query(None),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    query = select(BPTrigger).where(BPTrigger.tenant_id == tenant_id)
    if definition_id:
        query = query.where(BPTrigger.definition_id == definition_id)
    rows = db.exec(query.order_by(BPTrigger.created_at.asc())).all()
    return [_trigger_dict(row) for row in rows]


@router.patch("/triggers/{trigger_id}")
def update_trigger_enabled(
    trigger_id: str,
    body: TriggerEnabledBody,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    trigger = db.get(BPTrigger, trigger_id)
    if trigger is None or trigger.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="触发器不存在")
    try:
        updated = svc.set_trigger_enabled(
            db, tenant_id=tenant_id, trigger_id=trigger_id, enabled=body.enabled
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _trigger_dict(updated)


@router.post("/triggers/{trigger_id}/run")
def run_trigger(
    trigger_id: str,
    tenant_id: str = Query(...),
    current_user: User = Depends(require_current_tenant),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    _require_admin(current_user)
    trigger = db.get(BPTrigger, trigger_id)
    if trigger is None or trigger.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="触发器不存在")
    try:
        instance = svc.run_trigger_now(
            db,
            tenant_id=tenant_id,
            trigger_id=trigger_id,
            user_id=current_user.id,
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    return _instance_dict(db, instance)


@router.post("/hooks/{definition_key}/{trigger_id}")
def process_webhook(
    definition_key: str,
    trigger_id: str,
    payload: dict[str, Any],
    tenant_id: str | None = Query(None),
    token: str | None = Query(None),
    db: Session = Depends(get_session),
) -> dict[str, Any]:
    definition = db.exec(
        select(BPDefinition).where(BPDefinition.key == definition_key)
    ).first()
    if definition is None or (tenant_id and definition.tenant_id != tenant_id):
        raise HTTPException(status_code=404, detail="流程定义不存在")
    trigger = db.get(BPTrigger, trigger_id)
    if (
        trigger is None
        or trigger.definition_id != definition.id
        or trigger.type != "webhook"
        or not trigger.enabled
    ):
        raise HTTPException(status_code=404, detail="触发器不存在或已停用")
    expected = str((trigger.config_json or {}).get("token") or "")
    if expected and token != expected:
        raise HTTPException(status_code=403, detail="Webhook 校验失败")
    biz_key = payload.get("biz_key")
    try:
        instance = svc.start_instance(
            db,
            tenant_id=definition.tenant_id,
            user_id=str((trigger.config_json or {}).get("user_id") or "") or None,
            definition_id=definition.id,
            version_id=trigger.version_id,
            title=payload.get("title") or (trigger.config_json or {}).get("title"),
            form=payload.get("form") if isinstance(payload.get("form"), dict) else payload,
            biz_key=str(biz_key) if biz_key else None,
            actor_type="system",
        )
    except ProcessError as exc:
        raise _handle_process_error(exc) from exc
    trigger.last_run_at = svc._now()  # noqa: SLF001
    trigger.last_status = "started"
    db.add(trigger)
    db.commit()
    return _instance_dict(db, instance)
