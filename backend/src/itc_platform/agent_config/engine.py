"""固定配置管线：对象识别/草稿生成 → 归一化校验 → 合并草稿板。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.llm import LLMClient, LLMError
from itc_platform.agent_config.kinds.business_process import build_business_process_draft
from itc_platform.agent_config.kinds.general_skill import normalize_general_skill
from itc_platform.agent_config.kinds.sop import build_sop_draft
from itc_platform.agent_config.kinds.tool import normalize_tool
from itc_platform.agent_config.schemas import (
    AgentConfigTurnRequest,
    AgentConfigTurnResult,
    DraftItem,
)

PROMPT_PATH = Path(__file__).with_name("prompt.md")
REPAIR_PROMPT = (
    "你上一轮输出的内容不是合法的 JSON。请把它修正为唯一一个合法 JSON 对象并直接输出，"
    "不要代码块、不要解释。保持原有字段与内容不变，只修复 JSON 语法（引号、逗号、括号）。"
)
MODEL_REPAIR_ATTEMPTS = 2
HISTORY_LIMIT = 12
ATTACHMENT_CHAR_LIMIT = 12000
DRAFT_ID_PATTERN = re.compile(r"[^a-zA-Z0-9_:-]+")
SUPPORTED_KINDS = {"general_skill", "tool", "sop", "business_process"}


class AgentConfigEngine:
    def __init__(self, sop_builder: Any = None) -> None:
        self._sop_builder = sop_builder or build_sop_draft

    def run_turn(
        self,
        client: LLMClient,
        request: AgentConfigTurnRequest,
        context: dict[str, Any],
        model_config: Any = None,
        *,
        prompt_path: Path | None = None,
        allowed_kinds: set[str] | None = None,
    ) -> AgentConfigTurnResult:
        text = self._generate(client, request, context, prompt_path)
        try:
            parsed = parse_model_output(text)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise LLMError(f"模型未返回可解析的配置草稿：{exc}") from exc
        return self.build_result(
            request, parsed, context, model_config, allowed_kinds=allowed_kinds
        )

    def build_result(
        self,
        request: AgentConfigTurnRequest,
        parsed: dict[str, Any],
        context: dict[str, Any],
        model_config: Any = None,
        *,
        allowed_kinds: set[str] | None = None,
    ) -> AgentConfigTurnResult:
        warnings: list[str] = []
        raw_upserts = parsed.get("upserts")
        upserts = [item for item in raw_upserts if isinstance(item, dict)] if isinstance(
            raw_upserts, list
        ) else []
        reply = str(parsed.get("reply") or "").strip()
        raw_questions = parsed.get("questions")
        questions = (
            [str(item).strip() for item in raw_questions if str(item).strip()][:3]
            if isinstance(raw_questions, list)
            else []
        )
        if not reply:
            reply = (
                "已更新配置草稿，请在右侧核对；确认无误后点击「确认保存」。"
                if upserts
                else "请再补充一些信息，我才能整理出配置草稿。"
            )
        board: dict[str, DraftItem] = {item.id: item for item in request.drafts}
        source_text = build_source_text(request)
        for raw in upserts:
            kind = str(raw.get("kind") or "").strip()
            if kind not in SUPPORTED_KINDS:
                warnings.append(f"暂不支持的对象类型「{kind or '未知'}」，已忽略。")
                continue
            if allowed_kinds is not None and kind not in allowed_kinds:
                warnings.append("当前配置场景仅处理业务流程，其他类型草稿已忽略。")
                continue
            payload = raw.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            if kind == "general_skill":
                normalized, item_warnings, missing = normalize_general_skill(
                    payload, existing=context.get("general_skills")
                )
            elif kind == "tool":
                normalized, item_warnings, missing = normalize_tool(
                    payload,
                    source_text=source_text,
                    existing=context.get("tools"),
                )
            elif kind == "business_process":
                normalized, item_warnings, missing = build_business_process_draft(
                    raw,
                    request=request,
                    context=context,
                    model_config=model_config,
                )
            else:
                normalized, item_warnings, missing = self._sop_builder(
                    raw,
                    request=request,
                    context=context,
                    model_config=model_config,
                )
            draft_id = _resolve_draft_id(raw, kind, normalized, request)
            title = (
                str(raw.get("title") or "").strip()
                or str(normalized.get("display_name") or normalized.get("name") or "")
            )
            summary = str(raw.get("summary") or "").strip() or str(
                normalized.get("description") or ""
            )
            board[draft_id] = DraftItem(
                id=draft_id,
                kind=kind,  # type: ignore[arg-type]
                title=title[:120],
                summary=summary[:300],
                status="needs_info" if missing else "ready",
                payload=normalized,
                warnings=item_warnings,
                missing_info=missing,
            )
        result_warnings = warnings
        for draft in board.values():
            for warning in draft.warnings:
                if warning not in result_warnings:
                    result_warnings.append(warning)
        return AgentConfigTurnResult(
            reply=reply,
            questions=questions,
            drafts=list(board.values()),
            warnings=result_warnings,
        )

    def _generate(
        self,
        client: LLMClient,
        request: AgentConfigTurnRequest,
        context: dict[str, Any],
        prompt_path: Path | None = None,
    ) -> str:
        payload = build_model_input(request, context)
        prompt = (prompt_path or PROMPT_PATH).read_text(encoding="utf-8")
        text = client.generate_text(prompt, payload)
        last_error: Exception | None = None
        for _ in range(MODEL_REPAIR_ATTEMPTS + 1):
            try:
                parse_model_output(text)
                return text
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                last_error = exc
                text = client.generate_text(
                    REPAIR_PROMPT,
                    {"raw_output": text[:24000], "parse_error": str(exc)},
                )
        raise LLMError(f"模型输出无法修复为合法 JSON：{last_error}")


def build_model_input(
    request: AgentConfigTurnRequest, context: dict[str, Any]
) -> dict[str, Any]:
    return {
        "user_message": request.message,
        "history": [
            {"role": item.role, "content": item.content[:4000]}
            for item in request.history[-HISTORY_LIMIT:]
        ],
        "current_drafts": [item.model_dump(mode="json") for item in request.drafts],
        "attachments": [
            {"name": item.name, "content": item.content[:ATTACHMENT_CHAR_LIMIT]}
            for item in request.attachments
        ],
        "existing_general_skills": context.get("general_skills", []),
        "existing_tools": context.get("tools", []),
        "existing_sops": context.get("existing_sops", []),
        "existing_business_processes": context.get("existing_business_processes", []),
        "supported_kinds": sorted(SUPPORTED_KINDS),
    }


def build_source_text(request: AgentConfigTurnRequest) -> str:
    parts: list[str] = [item.content for item in request.history]
    parts.append(request.message)
    parts.extend(item.content for item in request.attachments)
    parts.extend(
        str(item.payload.get("url") or "")
        for item in request.drafts
        if item.kind == "tool"
    )
    return "\n".join(parts)


def parse_model_output(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("未找到 JSON 对象")
        parsed = json.loads(cleaned[start : end + 1])
    if not isinstance(parsed, dict):
        raise TypeError("JSON 顶层必须是对象")
    return parsed


def _draft_id(raw_id: Any, kind: str, payload: dict[str, Any]) -> str:
    text = DRAFT_ID_PATTERN.sub("-", str(raw_id or "").strip()).strip("-:")[:80]
    if text:
        return text
    key = str(payload.get("skill_id") or payload.get("slug") or payload.get("name") or "draft")
    return f"{kind}:{key}"[:80]


def _resolve_draft_id(
    raw: dict[str, Any],
    kind: str,
    payload: dict[str, Any],
    request: AgentConfigTurnRequest,
) -> str:
    if kind in {"sop", "business_process"}:
        sop_drafts = [item for item in request.drafts if item.kind == kind]
        for candidate in (str(raw.get("id") or "").strip(), str(payload.get("base_draft_id") or "").strip()):
            if candidate and any(item.id == candidate for item in sop_drafts):
                return candidate
        skill_id = str(payload.get("skill_id") or "").strip()
        if skill_id:
            match = next(
                (
                    item
                    for item in sop_drafts
                    if str(item.payload.get("skill_id") or "") == skill_id
                ),
                None,
            )
            if match is not None:
                return match.id
    return _draft_id(raw.get("id"), kind, payload)

