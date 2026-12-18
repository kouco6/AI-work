"""数字员工阶段任务执行适配器。

长任务采用「检查点 + 上下文压缩 + 产物分片写入 + 自动续写 + 校验重试」：
状态机依次执行 PREPARE → PLAN → 每个产出物分片生成（独立会话，仅携带精简上下文
与已写结尾）→ 汇总 JSON → 准入校验与修复重试。每次模型调用、分片落盘、校验与
异常都会写入 BPEvent 供流程详情时间线实时展示；进度同时持久化在 BPTaskRun。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlmodel import Session, select

from app.db.models import AgentProfile, ChatSession, TeamTask, User, new_id, utc_now
from itc_platform.process.engine import (
    ProcessError,
    _get_task,
    parse_definition,
    submit_task,
)
from itc_platform.process.models import BPInstance, BPEvent, BPTask, BPTaskRun, BPVersion


logger = logging.getLogger(__name__)

CONTEXT_CHAR_LIMIT = 40000
UPSTREAM_CONTENT_BUDGET = 20000
ARTIFACT_MAX_CHARS = 24000
ARTIFACT_MAX_CHUNKS = 12
MODEL_CALL_ATTEMPTS = 3
FINAL_ATTEMPTS = 3
PLAN_ATTEMPTS = 2
SUBTASK_ATTEMPTS = 2
MEMBER_OUTPUT_LIMIT = 12000
AGGREGATION_OUTPUT_LIMIT = 16000
ARTIFACT_DONE_MARKERS = re.compile(
    r"(<!--\s*ARTIFACT_DONE\s*-->|<<<\s*ARTIFACT_DONE\s*>>>|\[ARTIFACT_DONE\])",
    re.IGNORECASE,
)
COMPLETION_PHRASES = {"已完成", "完成", "[完成]", "（已完成）", "(已完成)"}


class LongTaskError(RuntimeError):
    """长任务在当前预算或重试次数内无法完成，保留检查点等待人工处理。"""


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


def _bind_task_actor(db: Session, task: BPTask, actor_id: str) -> None:
    from staffdeck_harness.runtime.control_auth import provider as ctrl_provider
    from staffdeck_harness.runtime.actors import bind_actor

    if ctrl_provider() is not None:
        from staffdeck_harness.runtime.identity_directory import require_internal_member

        bind_actor(db, require_internal_member(db, task.tenant_id, actor_id, materialize=True))
    else:
        db.info["staffdeck_actor_id"] = actor_id


def _emit_agent_event(
    db: Session,
    task: BPTask,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    actor_agent_id: str | None = None,
) -> None:
    db.add(
        BPEvent(
            tenant_id=task.tenant_id,
            instance_id=task.instance_id,
            task_id=task.id,
            actor_type="agent",
            actor_id=actor_agent_id or task.agent_id,
            event_type=event_type,
            payload_json=dict(payload or {}),
        )
    )
    db.commit()


def _load_or_create_run(db: Session, task: BPTask) -> tuple[BPTaskRun, dict[str, Any]]:
    row = db.exec(select(BPTaskRun).where(BPTaskRun.task_id == task.id)).first()
    if row is not None:
        state = copy.deepcopy(row.state_json or {})
        state.setdefault("version", 1)
        state.setdefault("status", "running")
        state.setdefault("stage", "prepare")
        state.setdefault("artifacts", {})
        state.setdefault("sessions", [])
        state.setdefault("step_calls", 0)
        state.setdefault("started_at", utc_now().isoformat())
        return row, state
    state = {
        "version": 1,
        "status": "running",
        "stage": "prepare",
        "artifacts": {},
        "sessions": [],
        "step_calls": 0,
        "started_at": utc_now().isoformat(),
    }
    row = BPTaskRun(
        tenant_id=task.tenant_id,
        instance_id=task.instance_id,
        task_id=task.id,
        status="running",
        state_json=copy.deepcopy(state),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, state


def _save_run(
    db: Session, run: BPTaskRun, state: dict[str, Any], *, status: str | None = None
) -> None:
    if status is not None:
        state["status"] = status
        run.status = status
    state["updated_at"] = utc_now().isoformat()
    run.state_json = copy.deepcopy(state)
    run.updated_at = utc_now()
    db.add(run)
    db.commit()


def _artifact_preview(content: str, head: int, tail: int = 0) -> str:
    if len(content) <= head + tail:
        return content
    preview = content[:head]
    if tail:
        preview += "\n...[中间内容省略]...\n" + content[-tail:]
    else:
        preview += "\n...[后续内容省略]..."
    return preview


def _upstream_nodes(
    task: BPTask, instance: BPInstance, *, include_content: bool
) -> tuple[dict[str, Any], bool]:
    variables = instance.variables_json or {}
    upstream: dict[str, Any] = {}
    total_content_chars = 0
    for node_id, state in (variables.get("nodes") or {}).items():
        if node_id == task.node_id or not isinstance(state, dict):
            continue
        for artifact in state.get("artifacts") or []:
            if isinstance(artifact, dict) and isinstance(artifact.get("content"), str):
                total_content_chars += len(artifact["content"])
    full_content_allowed = include_content and total_content_chars <= UPSTREAM_CONTENT_BUDGET
    for node_id, state in (variables.get("nodes") or {}).items():
        if node_id == task.node_id or not isinstance(state, dict):
            continue
        artifacts_out: list[dict[str, Any]] = []
        for artifact in state.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            item = {
                key: artifact.get(key)
                for key in ("key", "name", "kind", "file_name", "url")
                if artifact.get(key) is not None
            }
            content = artifact.get("content")
            if isinstance(content, str) and content:
                item["content_length"] = len(content)
                if full_content_allowed:
                    item["content"] = content
                else:
                    item["content_preview"] = _artifact_preview(content, 700, 200)
                    item["context_compacted"] = True
            artifacts_out.append(item)
        upstream[node_id] = {
            "status": state.get("status"),
            "submission": state.get("submission") or {},
            "checks": state.get("checks") or {},
            "artifacts": artifacts_out,
        }
    return upstream, full_content_allowed


def _shrink_context_payload(payload: dict[str, Any]) -> dict[str, Any]:
    clone = copy.deepcopy(payload)
    for stage_data in (clone.get("upstream_nodes") or {}).values():
        for artifact in stage_data.get("artifacts") or []:
            if isinstance(artifact.get("content"), str):
                artifact["content_length"] = len(artifact["content"])
                artifact["content_preview"] = _artifact_preview(artifact["content"], 500, 120)
                artifact.pop("content", None)
                artifact["context_compacted"] = True
    return clone


def _context_json(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, ensure_ascii=False)
    if len(text) <= CONTEXT_CHAR_LIMIT:
        return text
    text = json.dumps(_shrink_context_payload(payload), ensure_ascii=False)
    if len(text) <= CONTEXT_CHAR_LIMIT:
        return text
    return text[:CONTEXT_CHAR_LIMIT] + "\n...[上下文过长已截断]"


def _build_context_payload(
    task: BPTask,
    node: Any,
    instance: BPInstance,
    *,
    include_upstream_content: bool,
) -> dict[str, Any]:
    variables = instance.variables_json or {}
    upstream_nodes, full_content_allowed = _upstream_nodes(
        task, instance, include_content=include_upstream_content
    )
    return {
        "instance_title": instance.title,
        "stage": task.node_name,
        "instruction": task.instruction or getattr(node, "instruction", "") or "",
        "form_fields": task.form_json or [],
        "artifacts_spec": task.artifacts_spec_json or [],
        "checks_spec": task.checks_spec_json or [],
        "form_data": variables.get("form") or {},
        "upstream_nodes": upstream_nodes,
        "upstream_content_compacted": not full_content_allowed,
    }


def _artifact_prompt(
    task: BPTask,
    node: Any,
    spec: dict[str, Any],
    *,
    full_context_json: str,
    compact_context_json: str,
    content: str,
    chunks: int,
    retry_note: str = "",
    orchestration_note: str = "",
) -> str:
    key = str(spec.get("key") or "")
    name = str(spec.get("name") or key)
    kind = str(spec.get("kind") or "text")
    instruction = task.instruction or getattr(node, "instruction", "") or ""
    if not content:
        context_json = full_context_json
        stage_block = (
            f"【阶段说明】\n{instruction}\n\n"
            f"【任务上下文】\n{context_json}\n\n"
            f"【本次产出物】\nkey: {key}\n名称: {name}\n类型: {kind}\n\n"
            "【输出要求】\n"
            "只输出该产出物的正文内容，不要输出 JSON 包装、解释说明或整段 Markdown 代码围栏。\n"
            "该产出物可能较长，采用分片写入并自动续写：本次只输出开头一段（约 1200~1800 字），"
            "保持内容连贯、结构完整；如果还有后续，不要提前收尾，也不要输出结束标记。\n"
            "如果本次已经输出了完整产出物，请在正文最后另起一行单独输出：<!--ARTIFACT_DONE-->。"
        )
    else:
        tail = content[-600:]
        stage_block = (
            f"【阶段说明】\n{instruction}\n\n"
            f"【任务上下文（精简）】\n{compact_context_json}\n\n"
            f"【本次产出物】\nkey: {key}\n名称: {name}\n类型: {kind}\n\n"
            f"【已写进度】\n已写 {len(content)} 字，分为 {chunks} 段。\n"
            f"已写内容结尾摘录（仅用于衔接，不要重复输出）：\n<<<\n{tail}\n>>>\n\n"
            "【输出要求】\n"
            "请紧接着上面的结尾继续撰写下一段（约 1200~1800 字），不要重复已写内容，不要输出前言、"
            "解释或 Markdown 围栏，不要提前收尾。\n"
            "如果本次输出后整份产出物已经完整，请在正文最后另起一行单独输出：<!--ARTIFACT_DONE-->。"
        )
    if orchestration_note:
        stage_block += f"\n\n{orchestration_note}"
    if retry_note:
        stage_block += f"\n\n【重试说明】\n{retry_note}"
    return stage_block


def _final_prompt(
    task: BPTask,
    node: Any,
    *,
    compact_context_json: str,
    staged_summary: list[dict[str, Any]],
    repair_note: str = "",
    orchestration_note: str = "",
) -> str:
    instruction = task.instruction or getattr(node, "instruction", "") or ""
    form_keys = [
        {"key": field.get("key"), "label": field.get("label") or field.get("key"), "required": bool(field.get("required"))}
        for field in (task.form_json or [])
        if isinstance(field, dict) and field.get("key")
    ]
    check_keys = [
        {"key": spec.get("key"), "label": spec.get("label") or spec.get("key")}
        for spec in (task.checks_spec_json or [])
        if isinstance(spec, dict) and spec.get("key")
    ]
    link_specs = [
        spec for spec in (task.artifacts_spec_json or [])
        if isinstance(spec, dict) and str(spec.get("kind") or "") == "link"
    ]
    prompt = (
        f"你正在完成业务流程阶段任务「{task.node_name}」的最终汇总与校验。\n"
        f"【阶段说明】\n{instruction}\n\n"
        f"【任务上下文（精简）】\n{compact_context_json}\n\n"
        + (f"{orchestration_note}\n\n" if orchestration_note else "")
        + f"【本阶段表单字段】\n{json.dumps(form_keys, ensure_ascii=False)}\n"
        f"【准入检查项】\n{json.dumps(check_keys, ensure_ascii=False)}\n"
        f"【系统已保存的产出物】\n{json.dumps(staged_summary, ensure_ascii=False)}\n\n"
        "产出物正文已经分片生成并保存到系统，不要在 JSON 中重复输出完整正文。\n"
        "请只输出一个合法 JSON 对象，格式为："
        '{"submission": {阶段表单字段}, "checks": {检查项key: true/false}, '
        '"artifacts": [], "summary": "一句话总结"}。\n'
        "- submission：填写本阶段表单字段；没有表单字段时可为 {}，并在 summary 中总结阶段结果。\n"
        "- checks：对每个检查项如实判断 true/false，全部通过才能提交流转。\n"
        "- artifacts：仅在需要补充链接或额外交付信息时填写对象（如 {\"key\": \"...\", \"url\": \"...\"}），"
        "已由系统生成的产出物无需在此重复内容。\n"
    )
    if link_specs:
        prompt += (
            "以下链接类产出物必须在 artifacts 中提供 url："
            + json.dumps(
                [{"key": s.get("key"), "name": s.get("name") or s.get("key")} for s in link_specs],
                ensure_ascii=False,
            )
            + "\n"
        )
    if repair_note:
        prompt += f"【修复说明】\n{repair_note}\n"
    prompt += "必须直接输出完整、闭合的合法 JSON，不要输出 JSON 之外的说明。"
    return prompt


def _clean_artifact_chunk(text: str) -> tuple[str, bool]:
    raw = (text or "").strip()
    done = bool(ARTIFACT_DONE_MARKERS.search(raw))
    raw = ARTIFACT_DONE_MARKERS.sub("", raw).strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    if raw.startswith("{") and raw.endswith("}"):
        parsed = _extract_json(raw)
        if isinstance(parsed.get("chunk"), str):
            raw = parsed["chunk"].strip()
            done = done or bool(parsed.get("done"))
    return raw, done


def _strip_overlap(previous: str, chunk: str) -> str:
    max_overlap = min(len(previous), len(chunk), 200)
    for size in range(max_overlap, 15, -1):
        if previous.endswith(chunk[:size]):
            return chunk[size:].lstrip("\n")
    return chunk


def _artifact_looks_complete(key: str, content: str) -> bool:
    stripped = content.rstrip().lower()
    if not stripped:
        return False
    looks_html = "html" in key.lower() or "<html" in stripped or "<!doctype html" in stripped
    return looks_html and stripped.endswith("</html>")


def _run_model_call(
    db: Session,
    *,
    task: BPTask,
    actor_id: str,
    display_name: str,
    prompt: str,
    step: str,
    event_meta: dict[str, Any] | None = None,
    agent_id: str | None = None,
) -> tuple[str, bool, str, str, int]:
    from app.core.agent_loop import AgentLoop
    from app.session.session_schema import ChatTurnRequest
    from staffdeck_harness.runtime.session_binding import bind_session

    effective_agent_id = agent_id or task.agent_id
    meta = dict(event_meta or {})
    session = ChatSession(
        id=new_id("session"),
        tenant_id=task.tenant_id,
        user_id=actor_id,
        agent_id=effective_agent_id,
        title=f"流程阶段：{task.node_name} · {display_name}"[:120],
        status="active",
        channel="web",
    )
    try:
        bind_session(db, session, created=True)
    except Exception:
        pass
    db.add(session)
    db.flush()
    session_id = session.id
    if not task.session_id and effective_agent_id == task.agent_id:
        task.session_id = session_id
        db.add(task)
    db.commit()

    detail = str(meta.get("detail") or display_name)
    _emit_agent_event(
        db,
        task,
        "agent_llm_call_started",
        {
            "label": f"调用模型生成：{display_name}",
            "status": "running",
            "detail": detail,
            "step": step,
            "session_id": session_id,
            **meta,
        },
        actor_agent_id=effective_agent_id,
    )
    started = time.monotonic()
    reply = ""
    failed = False
    error = ""
    try:
        request = ChatTurnRequest(
            tenant_id=task.tenant_id,
            session_id=session_id,
            agent_id=effective_agent_id,
            user_id=actor_id,
            message=prompt,
            channel="web",
            interaction_mode="normal",
        )
        for item in AgentLoop(db).handle_turn_stream(request):
            data = item.get("data") if isinstance(item, dict) else None
            event_name = str(item.get("event") or "") if isinstance(item, dict) else ""
            if isinstance(data, dict):
                if data.get("reply"):
                    reply = str(data["reply"])
                if data.get("runtime_error_code"):
                    failed = True
                    error = str(data.get("reply") or data["runtime_error_code"])
                elif event_name == "error":
                    failed = True
                    error = str(data.get("message") or data.get("code") or "模型调用失败")
    except Exception as exc:  # noqa: BLE001
        failed = True
        error = str(exc)
    duration_ms = int((time.monotonic() - started) * 1000)
    if not reply.strip() and not failed:
        failed = True
        error = "模型未返回内容"
    finished_detail = (
        f"耗时 {duration_ms / 1000:.1f}s · 输出 {len(reply)} 字"
        if not failed
        else f"耗时 {duration_ms / 1000:.1f}s · 失败：{error[:160]}"
    )
    _emit_agent_event(
        db,
        task,
        "agent_llm_call_finished",
        {
            "label": f"{'模型返回' if not failed else '模型调用失败'}：{display_name}",
            "status": "completed" if not failed else "failed",
            "detail": finished_detail,
            "step": step,
            "session_id": session_id,
            "duration_ms": duration_ms,
            "chars": len(reply),
            "error": None if not failed else error[:300],
            **meta,
        },
        actor_agent_id=effective_agent_id,
    )
    return reply, failed, error, session_id, duration_ms


def _generate_artifact(
    db: Session,
    *,
    task: BPTask,
    node: Any,
    run: BPTaskRun,
    state: dict[str, Any],
    spec: dict[str, Any],
    full_context_json: str,
    compact_context_json: str,
    actor_id: str,
    orchestration_note: str = "",
) -> None:
    key = str(spec.get("key") or "").strip()
    if not key:
        return
    kind = str(spec.get("kind") or "text")
    if kind == "link":
        return
    name = str(spec.get("name") or key)
    draft = state["artifacts"].setdefault(
        key, {"content": "", "chunks": 0, "done": False, "sessions": []}
    )
    if draft.get("done") and draft.get("content"):
        return

    while not draft.get("done"):
        content = str(draft.get("content") or "")
        chunks = int(draft.get("chunks") or 0)
        if len(content) >= ARTIFACT_MAX_CHARS:
            raise LongTaskError(
                f"产出物「{name}」超过最大长度 {ARTIFACT_MAX_CHARS} 字，已保存检查点等待人工处理"
            )
        if chunks >= ARTIFACT_MAX_CHUNKS:
            raise LongTaskError(
                f"产出物「{name}」超过最大分片数 {ARTIFACT_MAX_CHUNKS}，已保存检查点等待人工处理"
            )
        chunk_no = chunks + 1
        step = f"artifact:{key}:chunk:{chunk_no}"
        progress = False
        done_now = False
        last_error = ""
        retry_note = ""
        for attempt in range(1, MODEL_CALL_ATTEMPTS + 1):
            prompt = _artifact_prompt(
                task,
                node,
                spec,
                full_context_json=full_context_json,
                compact_context_json=compact_context_json,
                content=content,
                chunks=chunks,
                retry_note=retry_note,
                orchestration_note=orchestration_note,
            )
            reply, failed, error, session_id, _duration = _run_model_call(
                db,
                task=task,
                actor_id=actor_id,
                display_name=f"{name} 第 {chunk_no} 段",
                prompt=prompt,
                step=step,
                event_meta={
                    "artifact_key": key,
                    "artifact_name": name,
                    "chunk_index": chunk_no,
                    "attempt": attempt,
                    "detail": f"产出物「{name}」· 第 {chunk_no} 段 · 已写 {len(content)} 字",
                },
            )
            state["step_calls"] = int(state.get("step_calls") or 0) + 1
            if session_id:
                draft.setdefault("sessions", []).append(session_id)
                state.setdefault("sessions", []).append(session_id)
            if failed:
                last_error = error or "模型调用失败"
                _emit_agent_event(
                    db,
                    task,
                    "agent_retry",
                    {
                        "label": "生成失败，自动重试",
                        "status": "retrying",
                        "detail": f"产出物「{name}」第 {chunk_no} 段：{last_error[:200]}",
                        "artifact_key": key,
                        "chunk_index": chunk_no,
                        "attempt": attempt,
                    },
                )
                _save_run(db, run, state)
                retry_note = "上次模型调用失败或未返回内容，请直接输出该产出物下一段完整正文，不要空响应。"
                continue

            cleaned, marker_done = _clean_artifact_chunk(reply)
            if not cleaned.strip():
                if marker_done:
                    draft["done"] = True
                    progress = True
                    done_now = True
                    break
                last_error = "模型返回空内容"
                _emit_agent_event(
                    db,
                    task,
                    "agent_retry",
                    {
                        "label": "返回内容为空，自动重试",
                        "status": "retrying",
                        "detail": f"产出物「{name}」第 {chunk_no} 段",
                        "artifact_key": key,
                        "chunk_index": chunk_no,
                        "attempt": attempt,
                    },
                )
                _save_run(db, run, state)
                retry_note = "上次响应未包含正文，请直接输出该产出物的下一段正文内容。"
                continue
            if cleaned.strip() in COMPLETION_PHRASES:
                draft["done"] = True
                progress = True
                done_now = True
                break
            deduped = _strip_overlap(content, cleaned)
            if not deduped.strip():
                last_error = "模型重复输出已生成内容"
                _emit_agent_event(
                    db,
                    task,
                    "agent_retry",
                    {
                        "label": "检测到重复内容，自动重试",
                        "status": "retrying",
                        "detail": f"产出物「{name}」第 {chunk_no} 段",
                        "artifact_key": key,
                        "chunk_index": chunk_no,
                        "attempt": attempt,
                    },
                )
                _save_run(db, run, state)
                retry_note = "上次输出与已写结尾重复，请不要重复任何已写内容，直接从结尾下一句继续写。"
                continue

            new_content = content + deduped
            draft["content"] = new_content
            draft["chunks"] = chunk_no
            draft["done"] = bool(marker_done or _artifact_looks_complete(key, new_content))
            progress = True
            done_now = bool(draft["done"])
            state["stage"] = f"artifact:{key}"
            _emit_agent_event(
                db,
                task,
                "agent_artifact_chunk",
                {
                    "label": f"已写入分片：{name} 第 {chunk_no} 段",
                    "status": "completed",
                    "detail": f"本段 {len(deduped)} 字 · 累计 {len(new_content)} 字",
                    "artifact_key": key,
                    "artifact_name": name,
                    "chunk_index": chunk_no,
                    "chars": len(deduped),
                    "total_chars": len(new_content),
                    "done": done_now,
                },
            )
            _save_run(db, run, state)
            break

        if not progress:
            raise LongTaskError(
                f"产出物「{name}」生成失败：{last_error or '模型未返回有效内容'}（已保存检查点）"
            )
        if done_now or draft.get("done"):
            _emit_agent_event(
                db,
                task,
                "agent_artifact_completed",
                {
                    "label": f"产出物完成：{name}",
                    "status": "completed",
                    "detail": f"{len(draft.get('content') or '')} 字 · {draft.get('chunks') or 0} 段",
                    "artifact_key": key,
                    "artifact_name": name,
                    "chars": len(draft.get("content") or ""),
                    "chunks": draft.get("chunks") or 0,
                },
            )
            _save_run(db, run, state)


def _staged_summary(state: dict[str, Any], specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for spec in specs:
        key = str(spec.get("key") or "")
        if not key:
            continue
        name = str(spec.get("name") or key)
        kind = str(spec.get("kind") or "text")
        draft = (state.get("artifacts") or {}).get(key) or {}
        content = str(draft.get("content") or "")
        item: dict[str, Any] = {
            "key": key,
            "name": name,
            "kind": kind,
            "chars": len(content),
            "chunks": int(draft.get("chunks") or 0),
        }
        if content:
            item["preview"] = content[:400]
            if len(content) > 400:
                item["tail"] = content[-150:]
        elif kind == "link":
            item["note"] = "链接类产出物，请在 artifacts 中提供 url"
        summary.append(item)
    return summary


def _assemble_final_payload(
    parsed: dict[str, Any],
    state: dict[str, Any],
    specs: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], str]:
    submission_raw = parsed.get("submission")
    if isinstance(submission_raw, dict):
        submission = dict(submission_raw)
    else:
        extra = {
            key: value
            for key, value in parsed.items()
            if key not in {"submission", "checks", "artifacts", "summary"}
        }
        submission = dict(extra) if extra else {}
    checks_raw = parsed.get("checks")
    checks = dict(checks_raw) if isinstance(checks_raw, dict) else {}
    summary = str(parsed.get("summary") or "")
    if summary:
        submission.setdefault("summary", summary)

    staged_artifacts: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    for spec in specs:
        key = str(spec.get("key") or "").strip()
        if not key:
            continue
        draft = (state.get("artifacts") or {}).get(key) or {}
        content = str(draft.get("content") or "")
        if content:
            item = {
                "key": key,
                "name": str(spec.get("name") or key),
                "kind": str(spec.get("kind") or "text"),
                "content": content,
            }
            staged_artifacts.append(item)
            by_key[key] = item

    parsed_artifacts = parsed.get("artifacts")
    if isinstance(parsed_artifacts, list):
        for extra in parsed_artifacts:
            if not isinstance(extra, dict):
                continue
            key = str(extra.get("key") or "").strip()
            if not key:
                continue
            if key in by_key:
                for field in ("url", "file_name", "storage_path", "file_id", "content_type"):
                    if extra.get(field) not in (None, ""):
                        by_key[key].setdefault(field, extra[field])
                continue
            item = dict(extra)
            item["key"] = key
            item.setdefault("name", key)
            item.setdefault("kind", "text")
            if isinstance(item.get("content"), (dict, list)):
                item["content"] = json.dumps(item["content"], ensure_ascii=False)
            staged_artifacts.append(item)
            by_key[key] = item
    return submission, checks, staged_artifacts, summary


def _finalize_and_submit(
    db: Session,
    *,
    task: BPTask,
    node: Any,
    actor_id: str,
    run: BPTaskRun,
    state: dict[str, Any],
    compact_context_json: str,
    specs: list[dict[str, Any]],
    orchestration_note: str = "",
) -> None:
    staged = _staged_summary(state, specs)
    repair_note = ""
    last_error = ""
    last_reply = ""
    _emit_agent_event(
        db,
        task,
        "agent_finalize_started",
        {
            "label": "开始汇总阶段结果并校验",
            "status": "running",
            "detail": f"产出物 {len(specs)} 项 · 检查项 {len(task.checks_spec_json or [])} 项",
            "step": "finalize",
        },
    )
    for attempt in range(1, FINAL_ATTEMPTS + 1):
        state["stage"] = "finalize"
        prompt = _final_prompt(
            task,
            node,
            compact_context_json=compact_context_json,
            staged_summary=staged,
            repair_note=repair_note,
            orchestration_note=orchestration_note,
        )
        reply, failed, error, session_id, _duration = _run_model_call(
            db,
            task=task,
            actor_id=actor_id,
            display_name="阶段结果汇总",
            prompt=prompt,
            step=f"finalize:{attempt}",
            event_meta={
                "detail": "汇总提交表单、检查项与产出物索引",
                "attempt": attempt,
            },
        )
        state["step_calls"] = int(state.get("step_calls") or 0) + 1
        if session_id:
            state.setdefault("sessions", []).append(session_id)
        last_reply = reply
        if failed:
            last_error = error or "模型未返回阶段结果"
            _emit_agent_event(
                db,
                task,
                "agent_retry",
                {
                    "label": "汇总失败，自动重试",
                    "status": "retrying",
                    "detail": last_error[:200],
                    "attempt": attempt,
                },
            )
            _save_run(db, run, state)
            repair_note = "上次未返回内容，请直接输出一个合法 JSON 对象。"
            continue
        parsed = _extract_json(reply)
        if not parsed:
            last_error = "模型未返回合法 JSON"
            _emit_agent_event(
                db,
                task,
                "agent_retry",
                {
                    "label": "汇总格式无效，自动重试",
                    "status": "retrying",
                    "detail": last_error,
                    "attempt": attempt,
                },
            )
            _save_run(db, run, state)
            repair_note = "上次输出不是合法 JSON，请只输出一个合法 JSON 对象，不要输出其他文字。"
            continue
        submission, checks, artifacts, summary = _assemble_final_payload(parsed, state, specs)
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
            last_error = str(exc)
            state["last_error"] = last_error
            state["submission"] = submission
            state["checks"] = checks
            _emit_agent_event(
                db,
                task,
                "agent_validation_failed",
                {
                    "label": "准入校验未通过，准备修复",
                    "status": "failed",
                    "detail": last_error[:300],
                    "error": last_error[:400],
                    "attempt": attempt,
                },
            )
            _save_run(db, run, state)
            repair_note = (
                f"上次提交未通过准入校验：{last_error}。"
                "请修正 checks 或 submission，并重新输出合法 JSON。"
            )
            continue
        state["status"] = "completed"
        state["stage"] = "submitted"
        state["submission"] = submission
        state["checks"] = checks
        state["summary"] = summary
        state["last_error"] = ""
        state["artifacts_index"] = [
            {
                "key": item.get("key"),
                "name": item.get("name"),
                "kind": item.get("kind"),
                "chars": len(str(item.get("content") or "")),
            }
            for item in artifacts
        ]
        _save_run(db, run, state, status="completed")
        _emit_agent_event(
            db,
            task,
            "agent_task_submitted",
            {
                "label": "已通过准入校验并提交流转",
                "status": "completed",
                "detail": f"表单 {len(submission)} 项 · 检查 {len(checks)} 项 · 产出物 {len(artifacts)} 项",
                "artifacts": len(artifacts),
                "step_calls": state.get("step_calls") or 0,
            },
        )
        return
    raise LongTaskError(last_error or "数字员工未能完成阶段结果校验")


def _mark_waiting_input(
    db: Session,
    *,
    task_id: str,
    run: BPTaskRun,
    state: dict[str, Any],
    error: str,
    reply: str = "",
) -> None:
    state["status"] = "waiting_input"
    state["stage"] = "waiting_input"
    state["last_error"] = error[:1000]
    state["finished_at"] = utc_now().isoformat()
    _save_run(db, run, state, status="waiting_input")
    task = _get_task(db, task_id)
    artifacts_index = [
        {
            "key": key,
            "chars": len(str(item.get("content") or "")),
            "chunks": int(item.get("chunks") or 0),
            "done": bool(item.get("done")),
        }
        for key, item in (state.get("artifacts") or {}).items()
    ]
    task.status = "waiting_input"
    task.submission_json = {
        **(task.submission_json or {}),
        "_error": error[:1000],
        "_reply": reply[:2000],
        "_run_id": run.id,
        "_artifacts": artifacts_index,
    }
    task.updated_at = utc_now()
    db.add(task)
    db.commit()
    _emit_agent_event(
        db,
        task,
        "agent_task_waiting_input",
        {
            "label": "数字员工未完成本阶段，等待人工处理",
            "status": "waiting_input",
            "detail": error[:300],
            "error": error[:500],
            "run_id": run.id,
        },
    )




def _is_auto_execution(node: Any) -> bool:
    executor = getattr(node, "executor", None)
    return bool(
        executor is not None
        and getattr(executor, "mode", "") == "agent_auto"
        and getattr(executor, "selection_mode", "fixed") == "auto"
    )


def _agent_meta(agent: AgentProfile) -> dict[str, Any]:
    meta = agent.metadata_json if isinstance(agent.metadata_json, dict) else {}
    return meta


def _agent_tags(agent: AgentProfile) -> list[str]:
    raw = _agent_meta(agent).get("expertise_tags") or []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [item.strip() for item in re.split(r"[,，;；\s]+", raw) if item.strip()]
    return []


def _is_strategist_agent(agent: AgentProfile) -> bool:
    meta = _agent_meta(agent)
    role = str(meta.get("role_name") or "")
    level = str(meta.get("org_level") or "")
    return level == "strategist" or bool(re.search(r"军师|协调|幕僚", f"{role} {agent.name}"))


def _agent_haystack(agent: AgentProfile) -> str:
    meta = _agent_meta(agent)
    parts = [
        agent.name,
        agent.description or "",
        str(meta.get("role_name") or ""),
        str(meta.get("org_level") or ""),
        " ".join(_agent_tags(agent)),
    ]
    return " ".join(parts).lower()


def _stage_need_tags(task: BPTask, node: Any, agents: list[AgentProfile]) -> list[str]:
    parts = [
        task.node_name or getattr(node, "name", "") or "",
        task.instruction or getattr(node, "instruction", "") or "",
        str(getattr(getattr(node, "executor", None), "instruction", "") or ""),
    ]
    for spec in task.artifacts_spec_json or []:
        if isinstance(spec, dict):
            parts.extend([str(spec.get("key") or ""), str(spec.get("name") or "")])
    for spec in task.checks_spec_json or []:
        if isinstance(spec, dict):
            parts.extend([str(spec.get("key") or ""), str(spec.get("label") or "")])
    stage_text = " ".join(parts).lower()
    need_tags: list[str] = []
    seen: set[str] = set()
    for agent in agents:
        for tag in _agent_tags(agent):
            lowered = tag.lower()
            if lowered in stage_text and lowered not in seen:
                seen.add(lowered)
                need_tags.append(tag)
    return need_tags


def _agent_load(db: Session, tenant_id: str) -> dict[str, int]:
    load: dict[str, int] = {}

    def bump(agent_id: str | None) -> None:
        if agent_id:
            load[agent_id] = load.get(agent_id, 0) + 1

    process_tasks = db.exec(
        select(BPTask).where(
            BPTask.tenant_id == tenant_id,
            BPTask.execution_mode == "agent",
            BPTask.status.in_(("pending", "claimed", "running")),
        )
    ).all()
    for item in process_tasks:
        bump(item.agent_id)

    team_tasks = db.exec(
        select(TeamTask).where(
            TeamTask.tenant_id == tenant_id,
            TeamTask.status.in_(("pending", "bidding", "in_progress", "review", "rework")),
        )
    ).all()
    for item in team_tasks:
        bump(item.assignee_agent_id)

    running_chats = db.exec(
        select(ChatSession).where(
            ChatSession.tenant_id == tenant_id,
            ChatSession.status == "running",
        )
    ).all()
    for item in running_chats:
        bump(item.agent_id)
    return load


def _score_auto_agent(
    agent: AgentProfile, need_tags: list[str], load: dict[str, int]
) -> dict[str, Any]:
    meta = _agent_meta(agent)
    tags = _agent_tags(agent)
    need = {item.strip().lower() for item in need_tags if item and item.strip()}
    have = {item.strip().lower() for item in tags if item and item.strip()}
    capability = 0.5 if not need else len(need & have) / len(need)
    load_n = load.get(agent.id, 0)
    idleness = max(0.0, 1 - load_n / 5)
    success = 0.8
    score = capability * 0.5 + idleness * 0.2 + success * 0.3
    return {
        "agent_id": agent.id,
        "name": agent.name,
        "role_name": str(meta.get("role_name") or ""),
        "org_level": str(meta.get("org_level") or ""),
        "expertise_tags": tags,
        "description": (agent.description or "")[:200],
        "capability": round(capability, 4),
        "idleness": round(idleness, 4),
        "success": round(success, 4),
        "load": load_n,
        "score": round(score, 6),
    }


def _select_auto_resources(
    db: Session, task: BPTask, node: Any, executor: Any
) -> dict[str, Any]:
    agents = db.exec(
        select(AgentProfile).where(
            AgentProfile.tenant_id == task.tenant_id,
            AgentProfile.status == "active",
        )
    ).all()
    active_agents = [agent for agent in agents if not agent.is_overall and agent.status == "active"]
    need_tags = _stage_need_tags(task, node, active_agents)
    load = _agent_load(db, task.tenant_id)

    configured_strategist_id = str(getattr(executor, "strategist_agent_id", "") or "").strip()
    strategist_row: dict[str, Any] | None = None
    if configured_strategist_id:
        configured = next(
            (agent for agent in agents if agent.id == configured_strategist_id), None
        )
        if configured is not None and configured.status == "active" and not configured.is_overall:
            strategist_row = _score_auto_agent(configured, need_tags, load)
    else:
        strategist_rows = [
            _score_auto_agent(agent, need_tags, load)
            for agent in active_agents
            if _is_strategist_agent(agent)
        ]
        strategist_rows.sort(key=lambda row: (-row["score"], row["agent_id"]))
        if strategist_rows:
            strategist_row = strategist_rows[0]

    pool = list(active_agents)
    whitelist_raw = getattr(executor, "candidate_agent_ids", None) or []
    whitelist = [str(item).strip() for item in whitelist_raw if str(item).strip()]
    if whitelist:
        allowed = set(whitelist)
        pool = [agent for agent in pool if agent.id in allowed]
    role_tokens = [
        str(item).strip().lower()
        for item in (getattr(executor, "candidate_roles", None) or [])
        if str(item).strip()
    ]
    if role_tokens:
        pool = [
            agent
            for agent in pool
            if any(token in _agent_haystack(agent) for token in role_tokens)
        ]
    strategist_id = strategist_row["agent_id"] if strategist_row else ""
    if strategist_id and strategist_id not in set(whitelist):
        pool = [agent for agent in pool if agent.id != strategist_id]

    candidate_rows = [_score_auto_agent(agent, need_tags, load) for agent in pool]
    candidate_rows.sort(key=lambda row: (-row["score"], row["agent_id"]))
    return {
        "need_tags": need_tags,
        "strategist": strategist_row,
        "candidates": candidate_rows,
    }


def _plan_prompt(
    task: BPTask,
    node: Any,
    compact_context_json: str,
    pool_rows: list[dict[str, Any]],
    max_subtasks: int,
    repair_note: str = "",
) -> str:
    instruction = task.instruction or getattr(node, "instruction", "") or ""
    pool_brief = [
        {
            "agent_id": row["agent_id"],
            "name": row["name"],
            "role_name": row.get("role_name") or "",
            "org_level": row.get("org_level") or "",
            "expertise_tags": row.get("expertise_tags") or [],
            "description": row.get("description") or "",
        }
        for row in pool_rows[:40]
    ]
    prompt = (
        f"你是军师，需要为业务流程阶段「{task.node_name}」规划任务拆解并指派最合适的数字员工。\n"
        f"【阶段说明】\n{instruction}\n\n"
        f"【任务上下文（精简）】\n{compact_context_json}\n\n"
        f"【候选数字员工池】\n{json.dumps(pool_brief, ensure_ascii=False)}\n\n"
        "【规划要求】\n"
        f"1. 最多拆解 {max_subtasks} 个子任务；可以只安排 1 个，也可以安排多个员工并行完成。\n"
        "2. 每个子任务必须明确：标题 title、职责说明 instruction、职责边界 boundary、验收标准 acceptance，以及指派员工 agent_id。\n"
        "3. agent_id 只能从候选数字员工池中选择；同一员工可承担多个有先后或相关边界的子任务，但不要重复劳动。\n"
        "4. 职责边界要写清「负责什么、不负责什么」，避免子任务之间内容冲突或遗漏。\n"
        "5. 只输出一个合法 JSON 对象，格式为："
        '{"reasoning": "选择与拆解理由", "subtasks": [{"title": "...", "instruction": "...", '
        '"boundary": "负责...；不负责...", "acceptance": "...", "agent_id": "..."}]}\n'
        "不要输出 JSON 之外的任何文字。"
    )
    if repair_note:
        prompt += f"\n【修复说明】\n{repair_note}\n"
    return prompt


def _validate_plan(
    parsed: dict[str, Any], pool_by_id: dict[str, dict[str, Any]], max_subtasks: int
) -> tuple[list[dict[str, Any]], str]:
    raw_subtasks = parsed.get("subtasks")
    if not isinstance(raw_subtasks, list) or not raw_subtasks:
        return [], "缺少非空的 subtasks 数组"
    if len(raw_subtasks) > max_subtasks:
        return [], f"子任务数量 {len(raw_subtasks)} 超过上限 {max_subtasks}"
    plan: list[dict[str, Any]] = []
    for index, item in enumerate(raw_subtasks, start=1):
        if not isinstance(item, dict):
            return [], f"第 {index} 个子任务不是对象"
        agent_id = str(item.get("agent_id") or "").strip()
        if agent_id not in pool_by_id:
            return [], f"第 {index} 个子任务指派了候选池外的数字员工: {agent_id or '空'}"
        instruction = str(item.get("instruction") or "").strip()
        title = str(item.get("title") or "").strip() or instruction[:30]
        if not instruction:
            return [], f"第 {index} 个子任务缺少职责说明 instruction"
        if not title:
            return [], f"第 {index} 个子任务缺少标题 title"
        boundary = str(item.get("boundary") or "").strip()
        acceptance = str(item.get("acceptance") or "").strip()
        pool_row = pool_by_id[agent_id]
        plan.append(
            {
                "id": new_id("sub"),
                "title": title[:120],
                "instruction": instruction,
                "boundary": boundary,
                "acceptance": acceptance,
                "agent_id": agent_id,
                "agent_name": pool_row.get("name") or agent_id,
            }
        )
    return plan, ""


def _track_model_call(state: dict[str, Any], session_id: str | None) -> None:
    state["step_calls"] = int(state.get("step_calls") or 0) + 1
    if session_id:
        state.setdefault("sessions", []).append(session_id)


def _request_plan(
    db: Session,
    *,
    task: BPTask,
    actor_id: str,
    state: dict[str, Any],
    pool_by_id: dict[str, dict[str, Any]],
    max_subtasks: int,
    step: str,
    display_name: str,
    prompt_builder: Any,
    attempts: int = PLAN_ATTEMPTS,
) -> tuple[list[dict[str, Any]], str, str]:
    repair_note = ""
    last_error = ""
    for attempt in range(1, attempts + 1):
        prompt = prompt_builder(repair_note)
        reply, failed, error, session_id, _duration = _run_model_call(
            db,
            task=task,
            actor_id=actor_id,
            display_name=display_name,
            prompt=prompt,
            step=f"{step}:{attempt}",
            event_meta={
                "attempt": attempt,
                "detail": "军师拆解子任务、定义职责边界与验收标准并指派数字员工",
            },
        )
        _track_model_call(state, session_id)
        if failed:
            last_error = error or "军师规划模型调用失败"
            repair_note = "上次模型调用失败，请直接输出合法 JSON 规划。"
            continue
        parsed = _extract_json(reply)
        if not parsed:
            last_error = "军师未返回合法 JSON 规划"
            repair_note = "上次输出不是合法 JSON，请只输出一个合法 JSON 对象。"
            continue
        plan, plan_error = _validate_plan(parsed, pool_by_id, max_subtasks)
        if not plan:
            last_error = plan_error
            repair_note = f"上次规划无效：{plan_error}。请修正后重新输出合法 JSON。"
            continue
        reasoning = str(parsed.get("reasoning") or "")[:1000]
        return plan, reasoning, ""
    return [], "", last_error or "军师未能生成有效规划"


def _subtask_prompt(
    task: BPTask,
    node: Any,
    subtask: dict[str, Any],
    compact_context_json: str,
    round_no: int,
) -> str:
    instruction = task.instruction or getattr(node, "instruction", "") or ""
    boundary = subtask.get("boundary") or "仅完成本子任务，不要越界承担其他子任务"
    acceptance = subtask.get("acceptance") or "给出完整、可直接汇总的结果"
    return (
        f"你是数字员工「{subtask.get('agent_name') or subtask.get('agent_id')}」，"
        f"受军师指派完成业务流程阶段「{task.node_name}」的一项子任务（第 {round_no} 轮）。\n"
        f"【阶段说明】\n{instruction}\n\n"
        f"【子任务】\n标题：{subtask.get('title')}\n职责说明：{subtask.get('instruction')}\n"
        f"职责边界：{boundary}\n验收标准：{acceptance}\n\n"
        f"【任务上下文（精简）】\n{compact_context_json}\n\n"
        "【输出要求】\n"
        "只输出你负责部分的完整工作结果，不要输出 JSON 包装、解释说明或整段 Markdown 代码围栏。\n"
        "严格在职责边界内完成，不要替其他子任务作答；结尾简短列出未覆盖或需其他子任务补充的缺口（如有）。"
    )


def _execute_one_subtask(
    db: Session,
    *,
    task: BPTask,
    actor_id: str,
    subtask: dict[str, Any],
    compact_context_json: str,
    round_no: int,
    seq: int,
    total: int,
) -> dict[str, Any]:
    base = {
        "id": subtask.get("id"),
        "title": subtask.get("title") or "",
        "agent_id": subtask.get("agent_id") or "",
        "agent_name": subtask.get("agent_name") or subtask.get("agent_id") or "",
        "instruction": subtask.get("instruction") or "",
        "boundary": subtask.get("boundary") or "",
        "acceptance": subtask.get("acceptance") or "",
        "round": round_no,
        "seq": seq,
        "total": total,
    }
    _emit_agent_event(
        db,
        task,
        "agent_subtask_started",
        {
            "label": f"子任务开始：{base['title']}",
            "status": "running",
            "detail": f"执行员工：{base['agent_name']} · 职责边界：{(base['boundary'] or '按职责说明执行')[:120]}",
            "subtask_id": base["id"],
            "subtask_title": base["title"],
            "agent_id": base["agent_id"],
            "agent_name": base["agent_name"],
            "boundary": base["boundary"],
            "acceptance": base["acceptance"],
            "round": round_no,
            "seq": seq,
            "total": total,
        },
        actor_agent_id=base["agent_id"],
    )
    last_error = ""
    sessions: list[str] = []
    prompt = _subtask_prompt(task, None, base, compact_context_json, round_no)
    for attempt in range(1, SUBTASK_ATTEMPTS + 1):
        reply, failed, error, session_id, duration_ms = _run_model_call(
            db,
            task=task,
            actor_id=actor_id,
            display_name=f"子任务：{base['title']}",
            prompt=prompt,
            step=f"subtask:{base['id']}:{attempt}",
            event_meta={
                "subtask_id": base["id"],
                "subtask_title": base["title"],
                "agent_id": base["agent_id"],
                "agent_name": base["agent_name"],
                "round": round_no,
                "attempt": attempt,
                "detail": f"{base['agent_name']} 执行子任务「{base['title']}」· 第 {attempt} 次尝试",
            },
            agent_id=base["agent_id"],
        )
        if session_id:
            sessions.append(session_id)
        if not failed and reply.strip():
            output = reply.strip()
            stored = output[:MEMBER_OUTPUT_LIMIT]
            if len(output) > MEMBER_OUTPUT_LIMIT:
                stored += "\n...[子任务输出过长已截断]"
            _emit_agent_event(
                db,
                task,
                "agent_subtask_finished",
                {
                    "label": f"子任务完成：{base['title']}",
                    "status": "completed",
                    "detail": f"{base['agent_name']} · 输出 {len(output)} 字 · 耗时 {duration_ms / 1000:.1f}s",
                    "subtask_id": base["id"],
                    "subtask_title": base["title"],
                    "agent_id": base["agent_id"],
                    "agent_name": base["agent_name"],
                    "round": round_no,
                    "attempt": attempt,
                    "chars": len(output),
                },
                actor_agent_id=base["agent_id"],
            )
            return {
                **base,
                "status": "completed",
                "output": stored,
                "chars": len(output),
                "attempts": attempt,
                "sessions": sessions,
            }
        last_error = error or "模型未返回有效内容"
        if attempt < SUBTASK_ATTEMPTS:
            _emit_agent_event(
                db,
                task,
                "agent_subtask_retry",
                {
                    "label": f"子任务失败重试：{base['title']}",
                    "status": "retrying",
                    "detail": f"{base['agent_name']} · {last_error[:160]}",
                    "subtask_id": base["id"],
                    "subtask_title": base["title"],
                    "agent_id": base["agent_id"],
                    "agent_name": base["agent_name"],
                    "round": round_no,
                    "attempt": attempt,
                },
                actor_agent_id=base["agent_id"],
            )
            prompt += f"\n\n【重试说明】\n上次调用失败：{last_error[:200]}。请直接输出该子任务的完整工作结果。"
    _emit_agent_event(
        db,
        task,
        "agent_subtask_failed",
        {
            "label": f"子任务失败：{base['title']}",
            "status": "failed",
            "detail": f"{base['agent_name']} · {last_error[:200]}",
            "subtask_id": base["id"],
            "subtask_title": base["title"],
            "agent_id": base["agent_id"],
            "agent_name": base["agent_name"],
            "round": round_no,
            "error": last_error[:400],
        },
        actor_agent_id=base["agent_id"],
    )
    return {
        **base,
        "status": "failed",
        "output": "",
        "chars": 0,
        "attempts": SUBTASK_ATTEMPTS,
        "error": last_error,
        "sessions": sessions,
    }


def _run_subtask_batch(
    db: Session,
    *,
    task: BPTask,
    node: Any,
    actor_id: str,
    subtasks: list[dict[str, Any]],
    compact_context_json: str,
    round_no: int,
    max_concurrency: int,
) -> list[dict[str, Any]]:
    if not subtasks:
        return []
    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    workers = max(1, min(int(max_concurrency or 1), len(subtasks)))
    total = len(subtasks)
    results: list[dict[str, Any]] = []

    if workers <= 1 or dialect == "sqlite":
        for index, subtask in enumerate(subtasks):
            prompt_task = task
            prompt_node = node
            result = _execute_one_subtask(
                db,
                task=prompt_task,
                actor_id=actor_id,
                subtask=subtask,
                compact_context_json=compact_context_json,
                round_no=round_no,
                seq=index + 1,
                total=total,
            )
            results.append(result)
        return results

    def worker(index: int, subtask: dict[str, Any]) -> dict[str, Any]:
        with Session(bind) as thread_db:
            thread_task = thread_db.get(BPTask, task.id)
            if thread_task is None:
                return {
                    **subtask,
                    "status": "failed",
                    "output": "",
                    "chars": 0,
                    "attempts": 0,
                    "error": "任务不存在",
                    "sessions": [],
                }
            _bind_task_actor(thread_db, thread_task, actor_id)
            return _execute_one_subtask(
                thread_db,
                task=thread_task,
                actor_id=actor_id,
                subtask=subtask,
                compact_context_json=compact_context_json,
                round_no=round_no,
                seq=index + 1,
                total=total,
            )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, index, subtask) for index, subtask in enumerate(subtasks)]
        for index, future in enumerate(futures):
            subtask = subtasks[index]
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {
                        **subtask,
                        "status": "failed",
                        "output": "",
                        "chars": 0,
                        "attempts": 0,
                        "error": str(exc)[:400],
                        "sessions": [],
                    }
                )
    return results


def _absorb_subtask_results(
    state: dict[str, Any], results: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    stored: list[dict[str, Any]] = []
    for result in results:
        sessions = result.pop("sessions", []) or []
        if sessions:
            state.setdefault("sessions", []).extend(sessions)
        state["step_calls"] = int(state.get("step_calls") or 0) + int(result.get("attempts") or 0)
        stored.append(result)
    return stored


def _replan_prompt(
    task: BPTask,
    node: Any,
    compact_context_json: str,
    completed: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    pool_rows: list[dict[str, Any]],
    max_subtasks: int,
) -> str:
    instruction = task.instruction or getattr(node, "instruction", "") or ""
    pool_brief = [
        {
            "agent_id": row["agent_id"],
            "name": row["name"],
            "role_name": row.get("role_name") or "",
            "expertise_tags": row.get("expertise_tags") or [],
            "description": row.get("description") or "",
        }
        for row in pool_rows[:40]
    ]
    completed_brief = [
        {
            "title": item.get("title"),
            "agent_name": item.get("agent_name"),
            "output_preview": str(item.get("output") or "")[:500],
        }
        for item in completed
    ]
    failed_brief = [
        {"title": item.get("title"), "agent_name": item.get("agent_name"), "error": item.get("error") or "执行失败"}
        for item in failed
    ]
    return (
        f"你是军师。业务流程阶段「{task.node_name}」首轮子任务部分失败，请重新规划剩余子任务。\n"
        f"【阶段说明】\n{instruction}\n\n"
        f"【任务上下文（精简）】\n{compact_context_json}\n\n"
        f"【已完成子任务】\n{json.dumps(completed_brief, ensure_ascii=False)}\n\n"
        f"【失败子任务】\n{json.dumps(failed_brief, ensure_ascii=False)}\n\n"
        f"【候选数字员工池】\n{json.dumps(pool_brief, ensure_ascii=False)}\n\n"
        "【重新规划要求】\n"
        f"1. 只针对未完成/失败的部分重新安排，最多 {max_subtasks} 个子任务，不要重复已完成内容。\n"
        "2. 可调整承担员工或缩小任务边界，让剩余部分尽量可完成；agent_id 只能来自候选池。\n"
        "3. 每个子任务给出 title、instruction、boundary、acceptance、agent_id。\n"
        "4. 只输出一个合法 JSON 对象："
        '{"reasoning": "重规划理由", "subtasks": [{"title": "...", "instruction": "...", '
        '"boundary": "...", "acceptance": "...", "agent_id": "..."}]}\n'
        "不要输出 JSON 之外的任何文字。"
    )


def _aggregate_subtasks(
    db: Session,
    *,
    task: BPTask,
    actor_id: str,
    strategist: dict[str, Any],
    subtasks: list[dict[str, Any]],
    compact_context_json: str,
    state: dict[str, Any],
) -> str:
    completed = [item for item in subtasks if item.get("status") == "completed"]
    failed = [item for item in subtasks if item.get("status") != "completed"]
    _emit_agent_event(
        db,
        task,
        "agent_aggregation_started",
        {
            "label": "军师汇总子任务成果",
            "status": "running",
            "detail": f"军师：{strategist.get('name')} · 完成 {len(completed)} 项 / 共 {len(subtasks)} 项 · 缺口 {len(failed)} 项",
            "agent_id": strategist.get("agent_id"),
            "agent_name": strategist.get("name"),
        },
        actor_agent_id=strategist.get("agent_id"),
    )
    briefs: list[dict[str, Any]] = []
    for item in subtasks:
        briefs.append(
            {
                "title": item.get("title"),
                "agent_name": item.get("agent_name"),
                "status": item.get("status"),
                "boundary": item.get("boundary") or "",
                "acceptance": item.get("acceptance") or "",
                "output": str(item.get("output") or "")[:3000],
                "error": item.get("error") or "",
            }
        )
    prompt = (
        f"你是军师，请汇总业务流程阶段「{task.node_name}」各子任务的执行结果，用于阶段产出物生成与准入校验。\n"
        f"【任务上下文（精简）】\n{compact_context_json}\n\n"
        f"【子任务结果】\n{json.dumps(briefs, ensure_ascii=False)}\n\n"
        "【汇总要求】\n"
        "1. 整合已完成子任务的成果，形成结构清晰、可直接用于阶段交付的汇总。\n"
        "2. 对未完成/失败子任务必须明确标注缺口与影响，不得虚构未提供的内容。\n"
        "3. 直接输出汇总正文，不要输出 JSON 包装。"
    )
    reply, failed_call, error, session_id, _duration = _run_model_call(
        db,
        task=task,
        actor_id=actor_id,
        display_name="军师汇总子任务成果",
        prompt=prompt,
        step="orchestration:aggregate",
        event_meta={
            "agent_id": strategist.get("agent_id"),
            "agent_name": strategist.get("name"),
            "detail": "汇总已完成子任务并标注未完成缺口",
        },
        agent_id=strategist.get("agent_id"),
    )
    _track_model_call(state, session_id)
    if not failed_call and reply.strip():
        aggregation = reply.strip()[:AGGREGATION_OUTPUT_LIMIT]
        status = "completed"
        detail = f"军师汇总完成 · {len(completed)} 项已完成，{len(failed)} 项缺口"
    else:
        parts = [
            f"军师 {strategist.get('name')} 汇总：共 {len(subtasks)} 个子任务，完成 {len(completed)} 项，未完成 {len(failed)} 项。"
        ]
        for item in completed:
            parts.append(
                f"- 已完成「{item.get('title')}」（{item.get('agent_name')}）：{str(item.get('output') or '')[:800]}"
            )
        for item in failed:
            parts.append(
                f"- 未完成「{item.get('title')}」（{item.get('agent_name')}）：{item.get('error') or '执行失败'}"
            )
        if failed:
            parts.append("以上未完成部分为当前阶段缺口，生成产出物时必须如实标注，不得虚构。")
        aggregation = "\n".join(parts)[:AGGREGATION_OUTPUT_LIMIT]
        status = "failed"
        detail = f"军师汇总模型调用失败，已改用结构化拼接并标注缺口：{(error or '')[:120]}"
    _emit_agent_event(
        db,
        task,
        "agent_aggregation_finished",
        {
            "label": "子任务成果汇总完成",
            "status": status,
            "detail": detail,
            "chars": len(aggregation),
            "gaps": len(failed),
            "agent_id": strategist.get("agent_id"),
            "agent_name": strategist.get("name"),
        },
        actor_agent_id=strategist.get("agent_id"),
    )
    return aggregation


def _build_orchestration_note(state: dict[str, Any]) -> str:
    orch = state.get("orchestration") or {}
    if orch.get("status") != "done":
        return ""
    strategist = orch.get("strategist") or {}
    subtasks = orch.get("subtasks") or []
    lines = [
        "【军师协作结果】",
        f"军师：{strategist.get('name') or strategist.get('agent_id') or ''}",
    ]
    aggregation = str(orch.get("aggregation") or "").strip()
    if aggregation:
        lines.append(f"聚合摘要：\n{aggregation}")
    lines.append("子任务完成情况：")
    remaining = 12000
    for item in subtasks:
        if item.get("status") == "completed":
            output = str(item.get("output") or "")
            chunk = output[: min(3000, max(remaining, 0))]
            remaining = max(0, remaining - len(chunk))
            lines.append(
                f"- [完成] {item.get('title')}（{item.get('agent_name')}）：{chunk}"
            )
        else:
            lines.append(
                f"- [未完成] {item.get('title')}（{item.get('agent_name')}）：{item.get('error') or '执行失败'}"
            )
    lines.append("请基于以上已完成成果生成阶段产出物；未完成部分必须如实标注缺口，不得虚构未提供的内容。")
    return "\n".join(lines)


def _active_fallback_agent(
    db: Session, tenant_id: str, fallback_id: str
) -> AgentProfile | None:
    if not fallback_id:
        return None
    agent = db.exec(
        select(AgentProfile).where(
            AgentProfile.tenant_id == tenant_id,
            AgentProfile.id == fallback_id,
        )
    ).first()
    if agent is None or agent.status != "active" or agent.is_overall:
        return None
    return agent


def _run_auto_orchestration(
    db: Session,
    *,
    task: BPTask,
    node: Any,
    executor: Any,
    run: BPTaskRun,
    state: dict[str, Any],
    actor_id: str,
    compact_context_json: str,
) -> tuple[bool, str]:
    orch = state.get("orchestration")
    if isinstance(orch, dict):
        if orch.get("status") == "done" and orch.get("subtasks"):
            return True, ""
        if orch.get("status") == "fallback" and task.agent_id:
            return True, ""

    resources = _select_auto_resources(db, task, node, executor)
    strategist = resources["strategist"]
    candidates = resources["candidates"]
    state["orchestration"] = {
        "status": "resolving",
        "need_tags": resources["need_tags"],
        "candidates": candidates[:20],
    }
    _save_run(db, run, state)

    if strategist is None or not candidates:
        reasons: list[str] = []
        if strategist is None:
            reasons.append("未找到在岗军师")
        if not candidates:
            reasons.append("没有可用候选数字员工")
        reason = "；".join(reasons)
        fallback_id = str(getattr(executor, "fallback_agent_id", "") or "").strip()
        if fallback_id:
            fallback_agent = _active_fallback_agent(db, task.tenant_id, fallback_id)
            if fallback_agent is not None:
                task.agent_id = fallback_agent.id
                db.add(task)
                db.commit()
                state["orchestration"].update(
                    {
                        "status": "fallback",
                        "fallback_agent_id": fallback_agent.id,
                        "fallback_agent_name": fallback_agent.name,
                        "fallback_reason": reason,
                    }
                )
                _save_run(db, run, state)
                _emit_agent_event(
                    db,
                    task,
                    "agent_selection_fallback",
                    {
                        "label": "军师自动选人不可用，切换兜底数字员工",
                        "status": "completed",
                        "detail": f"{reason} · 兜底员工：{fallback_agent.name}",
                        "agent_id": fallback_agent.id,
                        "agent_name": fallback_agent.name,
                        "reason": reason,
                    },
                    actor_agent_id=fallback_agent.id,
                )
                return True, ""
            reasons.append("配置的兜底数字员工不可用")
        else:
            reasons.append("未配置兜底数字员工")
        error = "自动选择数字员工失败：" + "；".join(reasons)
        state["orchestration"].update({"status": "waiting", "error": error})
        _save_run(db, run, state, status="waiting_input")
        _emit_agent_event(
            db,
            task,
            "agent_selection_failed",
            {
                "label": "自动选择数字员工失败",
                "status": "failed",
                "detail": error,
                "error": error[:500],
            },
        )
        return False, error

    strategist_id = strategist["agent_id"]
    task.agent_id = strategist_id
    db.add(task)
    db.commit()
    state["orchestration"]["strategist"] = strategist
    state["orchestration"]["status"] = "planning"
    _save_run(db, run, state)
    _emit_agent_event(
        db,
        task,
        "agent_selection_resolved",
        {
            "label": f"军师开始统筹：{strategist['name']}",
            "status": "completed",
            "detail": (
                f"从 {len(candidates)} 名候选员工中统筹"
                f" · D-17 得分 {strategist.get('score')}"
                f" · 候选池：{'、'.join(row['name'] for row in candidates[:5])}"
            ),
            "agent_id": strategist_id,
            "agent_name": strategist["name"],
            "strategist": strategist,
            "candidates": candidates[:10],
            "need_tags": resources["need_tags"],
        },
        actor_agent_id=strategist_id,
    )

    pool_by_id = {row["agent_id"]: row for row in candidates}
    max_subtasks = max(1, min(int(getattr(executor, "max_subtasks", 5) or 5), 5))
    max_concurrency = max(1, min(int(getattr(executor, "max_concurrency", 3) or 3), 3))

    plan, reasoning, plan_error = _request_plan(
        db,
        task=task,
        actor_id=actor_id,
        state=state,
        pool_by_id=pool_by_id,
        max_subtasks=max_subtasks,
        step="orchestration:plan",
        display_name="军师拆解任务并指派员工",
        prompt_builder=lambda repair_note: _plan_prompt(
            task, node, compact_context_json, candidates, max_subtasks, repair_note
        ),
    )
    if not plan:
        fallback_id = str(getattr(executor, "fallback_agent_id", "") or "").strip()
        chosen: dict[str, Any] | None = None
        if fallback_id:
            fallback_agent = _active_fallback_agent(db, task.tenant_id, fallback_id)
            if fallback_agent is not None:
                chosen = _score_auto_agent(fallback_agent, resources["need_tags"], {})
        if chosen is None:
            chosen = candidates[0]
        task.agent_id = chosen["agent_id"]
        db.add(task)
        db.commit()
        reason = f"军师规划失败：{plan_error or '未返回有效方案'}"
        state["orchestration"].update(
            {
                "status": "fallback",
                "fallback_agent_id": chosen["agent_id"],
                "fallback_agent_name": chosen["name"],
                "fallback_reason": reason,
            }
        )
        _save_run(db, run, state)
        _emit_agent_event(
            db,
            task,
            "agent_selection_fallback",
            {
                "label": "军师规划失败，改为单员工执行",
                "status": "completed",
                "detail": f"{reason} · 执行员工：{chosen['name']}",
                "agent_id": chosen["agent_id"],
                "agent_name": chosen["name"],
                "reason": reason,
            },
            actor_agent_id=chosen["agent_id"],
        )
        return True, ""

    state["orchestration"]["status"] = "orchestrating"
    state["orchestration"]["plan"] = {
        "reasoning": reasoning,
        "subtasks": [
            {
                "id": item["id"],
                "title": item["title"],
                "instruction": item["instruction"],
                "boundary": item["boundary"],
                "acceptance": item["acceptance"],
                "agent_id": item["agent_id"],
                "agent_name": item["agent_name"],
            }
            for item in plan
        ],
    }
    _save_run(db, run, state)
    _emit_agent_event(
        db,
        task,
        "agent_orchestration_plan_ready",
        {
            "label": f"军师完成拆解：{len(plan)} 个子任务",
            "status": "completed",
            "detail": " · ".join(
                f"{item['title']}→{item['agent_name']}" for item in plan[:5]
            ),
            "reasoning": reasoning,
            "subtask_count": len(plan),
            "subtasks": [
                {
                    "id": item["id"],
                    "title": item["title"],
                    "agent_id": item["agent_id"],
                    "agent_name": item["agent_name"],
                    "boundary": item["boundary"],
                    "acceptance": item["acceptance"],
                }
                for item in plan
            ],
            "max_concurrency": max_concurrency,
        },
        actor_agent_id=strategist_id,
    )

    results = _run_subtask_batch(
        db,
        task=task,
        node=node,
        actor_id=actor_id,
        subtasks=plan,
        compact_context_json=compact_context_json,
        round_no=1,
        max_concurrency=max_concurrency,
    )
    stored = _absorb_subtask_results(state, results)
    state["orchestration"]["subtasks"] = stored
    _save_run(db, run, state)

    failed = [item for item in stored if item.get("status") != "completed"]
    if failed:
        completed = [item for item in stored if item.get("status") == "completed"]
        _emit_agent_event(
            db,
            task,
            "agent_replan_started",
            {
                "label": "军师重新规划失败子任务",
                "status": "running",
                "detail": f"失败 {len(failed)} 项：{'、'.join(str(item.get('title')) for item in failed[:5])}",
                "failed_count": len(failed),
            },
            actor_agent_id=strategist_id,
        )
        replan_prompt = _replan_prompt(
            task, node, compact_context_json, completed, failed, candidates, max_subtasks
        )
        replan, replan_reasoning, replan_error = _request_plan(
            db,
            task=task,
            actor_id=actor_id,
            state=state,
            pool_by_id=pool_by_id,
            max_subtasks=max_subtasks,
            step="orchestration:replan",
            display_name="军师重新规划子任务",
            prompt_builder=lambda _repair_note: replan_prompt,
            attempts=1,
        )
        if replan:
            _emit_agent_event(
                db,
                task,
                "agent_replan_finished",
                {
                    "label": f"军师重规划完成：{len(replan)} 个子任务",
                    "status": "completed",
                    "detail": " · ".join(
                        f"{item['title']}→{item['agent_name']}" for item in replan[:5]
                    ),
                    "reasoning": replan_reasoning,
                    "subtasks": [
                        {
                            "id": item["id"],
                            "title": item["title"],
                            "agent_id": item["agent_id"],
                            "agent_name": item["agent_name"],
                            "boundary": item["boundary"],
                            "acceptance": item["acceptance"],
                        }
                        for item in replan
                    ],
                },
                actor_agent_id=strategist_id,
            )
            replan_results = _run_subtask_batch(
                db,
                task=task,
                node=node,
                actor_id=actor_id,
                subtasks=replan,
                compact_context_json=compact_context_json,
                round_no=2,
                max_concurrency=max_concurrency,
            )
            replan_stored = _absorb_subtask_results(state, replan_results)
            state["orchestration"]["subtasks"] = stored + replan_stored
            state["orchestration"]["replan"] = {
                "status": "completed",
                "reasoning": replan_reasoning,
                "subtask_ids": [item["id"] for item in replan],
            }
            _save_run(db, run, state)
        else:
            state["orchestration"]["replan"] = {
                "status": "failed",
                "error": replan_error or replan_reasoning or "未返回有效重规划",
            }
            _save_run(db, run, state)
            _emit_agent_event(
                db,
                task,
                "agent_replan_finished",
                {
                    "label": "军师重规划未生效，保留缺口",
                    "status": "failed",
                    "detail": (replan_error or "未返回有效重规划")[:200],
                    "error": (replan_error or "")[:400],
                },
                actor_agent_id=strategist_id,
            )

    all_subtasks = state["orchestration"].get("subtasks") or []
    aggregation = _aggregate_subtasks(
        db,
        task=task,
        actor_id=actor_id,
        strategist=strategist,
        subtasks=all_subtasks,
        compact_context_json=compact_context_json,
        state=state,
    )
    state["orchestration"]["aggregation"] = aggregation
    state["orchestration"]["status"] = "done"
    _save_run(db, run, state)
    return True, ""


def run_agent_task(db: Session, task: BPTask) -> None:
    """执行数字员工阶段任务，支持长任务检查点、分片续写与校验重试。"""
    task_id = task.id
    instance = db.get(BPInstance, task.instance_id)
    version = db.get(BPVersion, instance.version_id) if instance else None
    if instance is None or version is None:
        raise ProcessError("流程实例或版本不存在")
    definition = parse_definition(version)
    node = definition.node_map().get(task.node_id)
    if node is None:
        raise ProcessError("阶段节点或数字员工配置缺失")
    auto_mode = _is_auto_execution(node)
    if not auto_mode and not task.agent_id:
        raise ProcessError("阶段节点或数字员工配置缺失")

    actor_id = _actor_user_id(db, task.tenant_id, instance)
    if not actor_id:
        raise ProcessError("缺少可用的执行身份")
    _bind_task_actor(db, task, actor_id)

    task = _get_task(db, task_id)
    task.status = "running"
    task.started_at = task.started_at or utc_now()
    task.updated_at = utc_now()
    db.add(task)
    db.commit()

    run, state = _load_or_create_run(db, task)
    resumed = bool(state.get("step_calls")) or any(
        isinstance(item, dict) and item.get("content")
        for item in (state.get("artifacts") or {}).values()
    )
    specs = [
        spec
        for spec in (task.artifacts_spec_json or [])
        if isinstance(spec, dict) and spec.get("key")
    ]
    state["stage"] = "plan"
    state["artifacts_spec"] = [
        {
            "key": str(spec.get("key") or ""),
            "name": str(spec.get("name") or spec.get("key") or ""),
            "kind": str(spec.get("kind") or "text"),
        }
        for spec in specs
    ]
    _save_run(db, run, state, status="running")

    _emit_agent_event(
        db,
        task,
        "agent_task_started",
        {
            "label": "数字员工开始执行" if not resumed else "从检查点恢复数字员工执行",
            "status": "running",
            "detail": f"{instance.title} · {task.node_name}",
            "resumed": resumed,
            "run_id": run.id,
        },
    )
    if resumed:
        _emit_agent_event(
            db,
            task,
            "agent_run_resumed",
            {
                "label": "已加载任务检查点",
                "status": "completed",
                "detail": f"已完成步骤调用 {state.get('step_calls') or 0} 次 · 已有产出物 {len(state.get('artifacts') or {})} 项",
                "run_id": run.id,
            },
        )

    full_context_payload = _build_context_payload(
        task, node, instance, include_upstream_content=True
    )
    full_context_json = _context_json(full_context_payload)
    compact_context_json = _context_json(
        _build_context_payload(task, node, instance, include_upstream_content=False)
    )
    _emit_agent_event(
        db,
        task,
        "agent_plan_ready",
        {
            "label": "已生成长任务执行计划",
            "status": "completed",
            "detail": (
                f"产出物 {len(specs)} 项 · 上下文压缩"
                f"{'已启用' if full_context_payload.get('upstream_content_compacted') else '未触发'}"
                " · 分片生成+自动续写"
            ),
            "artifact_count": len(specs),
            "step_calls": state.get("step_calls") or 0,
        },
    )
    _emit_agent_event(
        db,
        task,
        "agent_context_prepared",
        {
            "label": "已准备并压缩上下文",
            "status": "completed",
            "detail": f"完整上下文 {len(full_context_json)} 字 · 精简上下文 {len(compact_context_json)} 字",
            "context_chars": len(full_context_json),
            "compact_context_chars": len(compact_context_json),
            "session_count": len(state.get("sessions") or []),
        },
    )

    orchestration_note = ""
    if auto_mode:
        should_continue, wait_error = _run_auto_orchestration(
            db,
            task=task,
            node=node,
            executor=node.executor,
            run=run,
            state=state,
            actor_id=actor_id,
            compact_context_json=compact_context_json,
        )
        if not should_continue:
            _mark_waiting_input(
                db,
                task_id=task_id,
                run=run,
                state=state,
                error=wait_error or "自动选择数字员工失败",
            )
            return
        task = _get_task(db, task_id)
        orchestration_note = _build_orchestration_note(state)

    try:
        for spec in specs:
            _generate_artifact(
                db,
                task=task,
                node=node,
                run=run,
                state=state,
                spec=spec,
                full_context_json=full_context_json,
                compact_context_json=compact_context_json,
                actor_id=actor_id,
                orchestration_note=orchestration_note,
            )
        _finalize_and_submit(
            db,
            task=task,
            node=node,
            actor_id=actor_id,
            run=run,
            state=state,
            compact_context_json=compact_context_json,
            specs=specs,
            orchestration_note=orchestration_note,
        )
    except LongTaskError as exc:
        _mark_waiting_input(db, task_id=task_id, run=run, state=state, error=str(exc))
    except ProcessError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("agent task execution failed: %s", task_id)
        _mark_waiting_input(
            db,
            task_id=task_id,
            run=run,
            state=state,
            error=f"数字员工执行异常：{str(exc)[:500]}",
        )
