"""SOP 草稿：复用现有蒸馏器生成，复用局部改写器更新已有草稿。"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.skills import SkillDistiller, SkillEditor
from app.skills.skill_schema import (
    SkillCard,
    SkillDistillRequest,
    SkillRewriteRequest,
)

MIN_RAW_CONTENT_CHARS = 12
DEFAULT_TITLE = "新 SOP"


def build_sop_draft(
    raw: dict[str, Any],
    *,
    request: Any,
    context: dict[str, Any],
    model_config: Any,
) -> tuple[dict[str, Any], list[str], list[str]]:
    payload = raw.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    raw_content = _text(payload.get("raw_content"))
    base = _find_base_draft(raw, payload, request.drafts)
    mode = _text(payload.get("mode")).lower()
    is_rewrite = mode == "rewrite" or (
        base is not None and (bool(_text(payload.get("instruction"))) or not raw_content)
    )
    if is_rewrite:
        if base is None:
            return _missing_base(raw, request)
        return _rewrite_sop(base, payload, request, context, model_config)
    return _create_sop(payload, raw_content, raw, request, context, model_config)


def _create_sop(
    payload: dict[str, Any],
    raw_content: str,
    raw: dict[str, Any],
    request: Any,
    context: dict[str, Any],
    model_config: Any,
) -> tuple[dict[str, Any], list[str], list[str]]:
    warnings: list[str] = []
    missing: list[str] = []
    content = raw_content or _fallback_source(request)
    title = (
        _text(payload.get("title"))
        or _text(raw.get("title"))
        or _title_from_message(request.message)
        or DEFAULT_TITLE
    )
    if len(content.strip()) < MIN_RAW_CONTENT_CHARS:
        missing.append("流程说明（做什么、有哪些步骤、按什么条件推进）")
        return _empty_payload(title), warnings, missing
    if model_config is None:
        return (
            _empty_payload(title),
            ["缺少模型配置，无法生成 SOP 草稿。"],
            ["SOP 草稿（模型配置不可用）"],
        )

    distill_request = SkillDistillRequest(
        tenant_id=request.tenant_id,
        agent_id=request.agent_id,
        title=title,
        raw_content=content,
        business_domain=_text(payload.get("business_domain")) or None,
        model_config_id=request.model_config_id,
        available_tools=_list_of_dicts(context.get("available_tools")),
        available_general_skills=_list_of_dicts(context.get("available_general_skills")),
        available_knowledge_bases=_list_of_dicts(context.get("available_knowledge_bases")),
    )
    try:
        response = SkillDistiller().distill(distill_request, model_config)
    except Exception as exc:  # noqa: BLE001 - keep the rest of the draft board usable.
        return _empty_payload(title), [f"SOP 蒸馏失败：{exc}"], ["SOP 草稿（蒸馏未完成，请重试）"]
    warnings.extend(str(item) for item in response.warnings if str(item).strip())
    warnings.extend(_tool_suggestion_warnings(response.tool_suggestions))
    draft = response.draft_skill
    return draft.model_dump(mode="json"), _dedupe(warnings), missing


def _rewrite_sop(
    base: Any,
    payload: dict[str, Any],
    request: Any,
    context: dict[str, Any],
    model_config: Any,
) -> tuple[dict[str, Any], list[str], list[str]]:
    try:
        current_skill = SkillCard.model_validate(base.payload)
    except ValidationError as exc:
        return base.payload, [f"现有 SOP 草稿结构无效，未执行改写：{exc.error_count()} 处校验失败。"], []
    instruction = _text(payload.get("instruction")) or request.message.strip()
    if not instruction:
        return current_skill.model_dump(mode="json"), ["请说明要如何修改这份 SOP 草稿。"], []
    if model_config is None:
        return (
            current_skill.model_dump(mode="json"),
            ["缺少模型配置，无法改写 SOP 草稿。"],
            [],
        )

    conversation = [
        {"role": item.role, "content": item.content[:4000]}
        for item in request.history[-12:]
    ]
    conversation.append({"role": "user", "content": request.message})
    rewrite_request = SkillRewriteRequest(
        tenant_id=request.tenant_id,
        agent_id=request.agent_id,
        current_skill=current_skill,
        instruction=instruction,
        model_config_id=request.model_config_id,
        target_path="all",
        target_paths=["all"],
        target_label="全部",
        conversation=conversation,
        available_tools=_list_of_dicts(context.get("available_tools")),
        available_sops=_available_sops_without(context.get("available_sops"), current_skill.skill_id),
    )
    try:
        response = SkillEditor().rewrite(rewrite_request, model_config)
    except Exception as exc:  # noqa: BLE001 - keep existing draft when rewrite fails.
        return current_skill.model_dump(mode="json"), [f"SOP 局部改写失败，已保留原草稿：{exc}"], []
    warnings = [str(item) for item in response.warnings if str(item).strip()]
    if not response.changed_paths:
        warnings.append("未检测到 SOP 内容变化，可换个说法再试。")
    warnings.extend(_tool_suggestion_warnings(response.tool_suggestions))
    return response.draft_skill.model_dump(mode="json"), _dedupe(warnings), []


def _missing_base(
    raw: dict[str, Any],
    request: Any,
) -> tuple[dict[str, Any], list[str], list[str]]:
    payload = raw.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    title = _text(payload.get("title")) or _text(raw.get("title")) or _title_from_message(
        request.message
    ) or DEFAULT_TITLE
    return (
        _empty_payload(title),
        ["未找到要修改的 SOP 草稿，请先生成一份 SOP 草稿，或说明要新建的流程内容。"],
        ["要修改的 SOP 草稿"],
    )


def _find_base_draft(raw: dict[str, Any], payload: dict[str, Any], drafts: list[Any]) -> Any:
    sop_drafts = [item for item in drafts if item.kind == "sop"]
    if not sop_drafts:
        return None
    for candidate in (_text(payload.get("base_draft_id")), _text(raw.get("id"))):
        if not candidate:
            continue
        match = next((item for item in sop_drafts if item.id == candidate), None)
        if match is not None:
            return match
    skill_id = _text(payload.get("skill_id"))
    if skill_id:
        return next(
            (
                item
                for item in sop_drafts
                if _text(item.payload.get("skill_id")) == skill_id
            ),
            None,
        )
    return None


def _empty_payload(title: str) -> dict[str, Any]:
    return {"skill_id": "", "name": title, "description": ""}


def _fallback_source(request: Any) -> str:
    parts = [request.message.strip()]
    parts.extend(item.content.strip() for item in request.attachments if item.content.strip())
    return "\n\n".join(part for part in parts if part)


def _title_from_message(message: str) -> str:
    line = next((item.strip() for item in message.splitlines() if item.strip()), "")
    return line[:30]


def _tool_suggestion_warnings(suggestions: Any) -> list[str]:
    warnings: list[str] = []
    for item in suggestions or []:
        name = getattr(item, "display_name", None) or getattr(item, "name", "")
        name = str(name or "").strip()
        if name:
            warnings.append(f"流程建议补充工具「{name}」，保存后可到工具页配置并绑定。")
    return warnings


def _available_sops_without(items: Any, skill_id: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in _list_of_dicts(items):
        if _text(item.get("skill_id")) == skill_id:
            continue
        result.append(item)
    return result


def _list_of_dicts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _dedupe(items: list[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()
