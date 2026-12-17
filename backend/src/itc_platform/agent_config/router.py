"""「AI配置」API：/api/enterprise/itc/agent-config/*"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlmodel import Session, select

from app.async_jobs import enqueue_async_job
from app.db import engine as db_engine
from app.db import get_session
from app.db.models import ModelConfig, User
from app.llm import LLMClient, LLMError
from app.llm.model_config_resolver import resolve_model_config_for_runtime
from app.security.auth import ensure_current_user_tenant, get_current_user
from app.security.permissions import ensure_agent_scope_manager
from app.security.tenant import ensure_tenant
from app.skills.llm_limits import skill_model_config
from app.skills.stream_jobs import SkillStreamEvent, SkillStreamJob, stream_jobs
from itc_platform.agent_config.context import build_context
from itc_platform.agent_config.engine import AgentConfigEngine
from itc_platform.agent_config.schemas import (
    AgentConfigTurnRequest,
    AgentConfigTurnResult,
    BusinessProcessAssistantRequest,
)

router = APIRouter(prefix="/agent-config", tags=["enterprise:itc:agent-config"])
agent_config_engine = AgentConfigEngine()
PROCESS_PROMPT_PATH = Path(__file__).with_name("business_process_prompt.md")


@router.post("/turns", response_model=AgentConfigTurnResult)
def run_agent_config_turn(
    request: AgentConfigTurnRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> AgentConfigTurnResult:
    _ensure_target_agent(db, request, current_user)
    model_config = _resolve_model(db, request.tenant_id, request.model_config_id)
    context = build_context(db, request.tenant_id, request.agent_id)
    try:
        client = LLMClient(skill_model_config(model_config))
        return agent_config_engine.run_turn(client, request, context, model_config)
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/turns/stream")
def stream_agent_config_turn(
    request: AgentConfigTurnRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    _ensure_target_agent(db, request, current_user)
    job = stream_jobs.create("agent_config.turn", request.tenant_id, current_user.id)
    stream_jobs.append(job.id, "job_started", {"job_id": job.id, "name": job.name})
    enqueue_async_job(
        "agent_config.turn_stream",
        _run_turn_job,
        job.id,
        request.model_dump(mode="json"),
        metadata={"tenant_id": request.tenant_id, "job_id": job.id},
    )
    return StreamingResponse(_stream_job(job.id), media_type="text/event-stream")


@router.post("/business-process/turns/stream")
def stream_business_process_turn(
    request: BusinessProcessAssistantRequest,
    db: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    ensure_current_user_tenant(request.tenant_id, current_user)
    ensure_tenant(db, request.tenant_id)
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可使用内置流程配置助手")
    job = stream_jobs.create("agent_config.business_process", request.tenant_id, current_user.id)
    stream_jobs.append(job.id, "job_started", {"job_id": job.id, "name": job.name})
    enqueue_async_job(
        "agent_config.business_process_stream",
        _run_business_process_job,
        job.id,
        request.model_dump(mode="json"),
        metadata={"tenant_id": request.tenant_id, "job_id": job.id},
    )
    return StreamingResponse(_stream_job(job.id), media_type="text/event-stream")


@router.get("/jobs/{job_id}")
def get_agent_config_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    job = _owned_job(job_id, current_user)
    return {
        "job_id": job.id,
        "name": job.name,
        "status": job.status,
        "error": job.error,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "last_seq": job.events[-1].seq if job.events else 0,
    }


@router.get("/jobs/{job_id}/stream")
def stream_existing_agent_config_job(
    job_id: str,
    after_seq: int = Query(0),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    _owned_job(job_id, current_user)
    return StreamingResponse(_stream_job(job_id, after_seq), media_type="text/event-stream")


@router.post("/jobs/{job_id}/cancel")
def cancel_agent_config_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
) -> dict[str, str]:
    _owned_job(job_id, current_user)
    stream_jobs.cancel(job_id)
    stream_jobs.append(job_id, "status", {"text": "已请求停止生成"})
    return {"status": "cancel_requested", "job_id": job_id}


def _ensure_target_agent(
    db: Session, request: AgentConfigTurnRequest, current_user: User
) -> None:
    ensure_current_user_tenant(request.tenant_id, current_user)
    ensure_tenant(db, request.tenant_id)
    if not request.agent_id:
        raise HTTPException(status_code=400, detail="请先选择目标数字员工")
    agent = ensure_agent_scope_manager(
        db, request.tenant_id, request.agent_id, current_user
    )
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if agent.is_overall:
        raise HTTPException(
            status_code=400,
            detail="配置草稿需保存到具体数字员工的私有范围，请选择一位数字员工",
        )


def _resolve_model(
    db: Session, tenant_id: str, model_config_id: str | None
) -> Any:
    if model_config_id:
        row = db.get(ModelConfig, model_config_id)
        if not row or row.tenant_id != tenant_id or not row.enabled:
            raise HTTPException(status_code=404, detail="Model config not found")
    else:
        row = db.exec(
            select(ModelConfig).where(
                ModelConfig.tenant_id == tenant_id,
                ModelConfig.is_default == True,
                ModelConfig.enabled == True,
            )
        ).first()
        if not row:
            raise HTTPException(status_code=400, detail="尚未配置可用模型，请联系管理员完成模型配置")
    try:
        resolved = resolve_model_config_for_runtime(db, tenant_id, row.id)
    except HTTPException as exc:
        raise HTTPException(
            status_code=409, detail=f"模型配置不可用：{exc.detail}"
        ) from exc
    return skill_model_config(resolved)


def _owned_job(job_id: str, current_user: User) -> SkillStreamJob:
    job = stream_jobs.get(job_id)
    if not job or job.tenant_id != current_user.tenant_id or job.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _run_turn_job(job_id: str, request_data: dict[str, Any]) -> None:
    stream_jobs.start(job_id)
    try:
        request = AgentConfigTurnRequest.model_validate(request_data)
        with Session(db_engine) as db:
            ensure_tenant(db, request.tenant_id)
            model_config = _resolve_model(db, request.tenant_id, request.model_config_id)
            context = build_context(db, request.tenant_id, request.agent_id)
            stream_jobs.append(job_id, "status", {"text": "正在理解需求并分析配置对象"})
            client = LLMClient(skill_model_config(model_config))
            if stream_jobs.is_cancelled(job_id):
                stream_jobs.append(job_id, "status", {"text": "已停止生成"})
                stream_jobs.complete(job_id)
                return
            stream_jobs.append(job_id, "status", {"text": "正在生成并校验配置草稿"})
            result = agent_config_engine.run_turn(client, request, context, model_config)
            stream_jobs.append(job_id, "turn_result", result.model_dump(mode="json"))
        stream_jobs.complete(job_id)
    except Exception as exc:  # noqa: BLE001 - expose stable job failure to UI.
        stream_jobs.fail(job_id, _error_message(exc))


def _run_business_process_job(job_id: str, request_data: dict[str, Any]) -> None:
    stream_jobs.start(job_id)
    try:
        assistant_request = BusinessProcessAssistantRequest.model_validate(request_data)
        request = AgentConfigTurnRequest(
            tenant_id=assistant_request.tenant_id,
            agent_id="",
            message=assistant_request.message,
            history=assistant_request.history,
            drafts=assistant_request.drafts,
            attachments=assistant_request.attachments,
        )
        with Session(db_engine) as db:
            ensure_tenant(db, request.tenant_id)
            model_config = _resolve_model(db, request.tenant_id, None)
            context = build_context(db, request.tenant_id, None)
            stream_jobs.append(job_id, "status", {"text": "正在理解流程需求"})
            client = LLMClient(skill_model_config(model_config))
            if stream_jobs.is_cancelled(job_id):
                stream_jobs.append(job_id, "status", {"text": "已停止生成"})
                stream_jobs.complete(job_id)
                return
            stream_jobs.append(job_id, "status", {"text": "正在生成并校验流程配置"})
            result = agent_config_engine.run_turn(
                client,
                request,
                context,
                model_config,
                prompt_path=PROCESS_PROMPT_PATH,
                allowed_kinds={"business_process"},
            )
            stream_jobs.append(job_id, "turn_result", result.model_dump(mode="json"))
        stream_jobs.complete(job_id)
    except Exception as exc:  # noqa: BLE001 - expose stable job failure to UI.
        stream_jobs.fail(job_id, _error_message(exc))


def _error_message(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    return str(exc)


def _stream_job(job_id: str, after_seq: int = 0) -> Iterator[str]:
    last_seq = max(0, after_seq)
    yield _sse("job_attached", {"job_id": job_id, "after_seq": after_seq})
    last_sent = monotonic()
    while True:
        job, events = stream_jobs.snapshot(job_id, last_seq)
        if not job:
            yield _sse("error", {"message": "Job not found"})
            return
        for event in events:
            last_seq = event.seq
            yield _sse_event(event, job_id)
            last_sent = monotonic()
        if job.status in {"succeeded", "failed"} and not events:
            yield _sse(
                "job_complete",
                {"job_id": job_id, "status": job.status, "error": job.error},
            )
            return
        if monotonic() - last_sent >= 15:
            yield ": keepalive\n\n"
            last_sent = monotonic()
        sleep(0.15)


def _sse_event(event: SkillStreamEvent, job_id: str) -> str:
    data = {"job_id": job_id, "seq": event.seq, **event.data}
    return _sse(event.event, data)


def _sse(event: object, data: object) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"
