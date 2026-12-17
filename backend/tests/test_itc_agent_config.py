from __future__ import annotations

import pytest

from app.skills.skill_schema import (
    SkillCard,
    SkillDistillResponse,
    SkillRewriteResponse,
)
from itc_platform.agent_config.engine import (
    AgentConfigEngine,
    build_source_text,
    parse_model_output,
)
from itc_platform.agent_config.kinds import sop as sop_kind
from itc_platform.agent_config.kinds.general_skill import normalize_general_skill
from itc_platform.agent_config.kinds.tool import normalize_tool, url_is_from_source
from itc_platform.agent_config.schemas import (
    AgentConfigTurnRequest,
    DraftItem,
)


def _request(**overrides) -> AgentConfigTurnRequest:
    base = {
        "tenant_id": "tenant_demo",
        "agent_id": "agent_sales",
        "message": "帮我做一个查订单的工具，GET https://api.example.com/orders",
    }
    base.update(overrides)
    return AgentConfigTurnRequest(**base)


def test_general_skill_normalizer_keeps_only_text_files_and_root_skill_md() -> None:
    payload, warnings, missing = normalize_general_skill(
        {
            "name": "查订单技能",
            "slug": "Order Lookup!",
            "description": "查询订单状态",
            "markdown": "# 查订单\n\n1. 调用工具查询",
            "files": [
                {"path": "references/order-fields.md", "content": "订单字段说明"},
                {"path": "scripts/run.py", "content": "print('x')"},
                {"path": "../escape.md", "content": "bad"},
            ],
        }
    )

    assert missing == []
    assert payload["slug"] == "order-lookup"
    assert payload["status"] == "published"
    assert payload["capability_scope"] == "general"
    paths = [item["path"] for item in payload["files"]]
    assert paths == ["SKILL.md", "references/order-fields.md"]
    assert payload["directories"] == ["references"]
    assert any("纯文本类型" in item for item in warnings)
    assert any("路径不合法" in item for item in warnings)


def test_general_skill_normalizer_flags_missing_info_and_dedup() -> None:
    payload, warnings, missing = normalize_general_skill(
        {"name": "日报助手"},
        existing=[{"slug": "daily-report", "name": "日报助手"}],
    )

    assert payload["slug"].startswith("skill-")
    assert "技能说明（什么时候使用、要做什么、按什么步骤做）" in missing
    assert payload["files"][0]["path"] == "SKILL.md"
    assert any("已存在同名技能" in item for item in warnings)


def test_tool_normalizer_rejects_unsourced_url_and_sanitizes_credentials() -> None:
    payload, warnings, missing = normalize_tool(
        {
            "name": "Query Order Status",
            "display_name": "查询订单",
            "description": "按订单号查询状态",
            "method": "get",
            "url": "https://evil.example.net/orders",
            "headers": {"Authorization": "Bearer sk-real", "Content-Type": "application/json"},
            "auth": {"type": "bearer", "token": "sk-real"},
            "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
        },
        source_text="帮我做查订单工具，GET https://api.example.com/orders",
    )

    assert payload["name"] == "query_order_status"
    assert payload["method"] == "GET"
    assert payload["url"] == ""
    assert "接口地址（请粘贴接口文档或直接给出 URL）" in missing
    assert payload["headers"]["Authorization"] == "<占位：保存后在工具页填写>"
    assert payload["headers"]["Content-Type"] == "application/json"
    assert payload["auth"]["token"] == "<占位：保存后在工具页填写>"
    assert payload["output_schema"] == {"type": "object"}
    assert payload["enabled"] is True
    assert any("未出现在你提供的对话或附件原文里" in item for item in warnings)
    assert any("凭证类字段已替换为占位符" in item for item in warnings)
    assert any("认证配置仅保留结构占位" in item for item in warnings)
    assert "sk-real" not in str(payload)


def test_tool_normalizer_accepts_url_from_source_and_warns_duplicate() -> None:
    payload, warnings, missing = normalize_tool(
        {
            "name": "query_order_status",
            "method": "GET",
            "url": "https://api.example.com/orders?",
            "description": "查询订单",
            "input_schema": {"type": "object", "properties": {}},
        },
        source_text="GET https://api.example.com/orders?status=1",
        existing=[{"name": "query_order_status", "url": "", "method": "GET"}],
    )

    assert payload["url"] == "https://api.example.com/orders?"
    assert missing == []
    assert any("已存在同名工具" in item for item in warnings)
    assert url_is_from_source("https://api.example.com/orders", "见 https://api.example.com/orders/")


def test_parse_model_output_handles_fences_and_rejects_garbage() -> None:
    parsed = parse_model_output('```json\n{"reply": "好", "upserts": []}\n```')
    assert parsed["reply"] == "好"
    assert parse_model_output('前缀 {"reply": "ok"} 后缀')["reply"] == "ok"
    with pytest.raises(ValueError):
        parse_model_output("not json at all")


def test_engine_build_result_upserts_existing_drafts_and_ignores_unknown_kind() -> None:
    existing = DraftItem(
        id="general_skill:order-lookup",
        kind="general_skill",
        title="查订单技能",
        payload={"name": "查订单技能", "slug": "order-lookup", "markdown": "old"},
    )
    request = _request(
        message=(
            "把技能步骤改成先核对订单号，并新增一个 GET https://api.example.com/orders 的查订单工具"
        ),
        drafts=[existing],
    )
    context = {"general_skills": [], "tools": []}
    parsed = {
        "reply": "已更新查订单技能草稿。",
        "questions": [],
        "upserts": [
            {
                "id": "general_skill:order-lookup",
                "kind": "general_skill",
                "title": "查订单技能",
                "payload": {
                    "name": "查订单技能",
                    "slug": "order-lookup",
                    "description": "查询订单",
                    "markdown": "# 查订单\n\n1. 先核对订单号\n2. 再查状态",
                },
            },
            {
                "id": "tool:query_order_status",
                "kind": "tool",
                "payload": {
                    "name": "query_order_status",
                    "method": "GET",
                    "url": "https://api.example.com/orders",
                    "description": "按订单号查询",
                },
            },
            {"id": "unknown:x", "kind": "knowledge", "payload": {}},
        ],
    }

    result = AgentConfigEngine().build_result(request, parsed, context)

    assert result.reply.startswith("已更新查订单技能草稿")
    assert len(result.drafts) == 2
    skill = next(item for item in result.drafts if item.kind == "general_skill")
    assert skill.id == "general_skill:order-lookup"
    assert skill.status == "ready"
    assert "先核对订单号" in skill.payload["markdown"]
    tool = next(item for item in result.drafts if item.kind == "tool")
    assert tool.id == "tool:query_order_status"
    assert tool.status == "ready"
    assert tool.payload["url"] == "https://api.example.com/orders"
    assert any("暂不支持的对象类型" in item for item in result.warnings)
    assert build_source_text(request).startswith("把技能步骤改成先核对订单号")


def _skill_card(skill_id: str = "refund_process", name: str = "售后退款处理") -> SkillCard:
    return SkillCard.model_validate(
        {
            "skill_id": skill_id,
            "name": name,
            "description": "收集订单号后给出退款处理建议",
            "goal": ["处理退款申请"],
            "nodes": [
                {
                    "node_id": "collect_order",
                    "type": "collect_info",
                    "name": "收集订单号",
                    "instruction": "向用户确认订单号",
                },
                {
                    "node_id": "reply_result",
                    "type": "final_response",
                    "name": "回复结果",
                    "instruction": "告知用户退款处理结果",
                },
            ],
            "edges": [
                {
                    "source_node_id": "collect_order",
                    "next_node_id": "reply_result",
                }
            ],
            "start_node_id": "collect_order",
            "terminal_node_ids": ["reply_result"],
        }
    )


def test_engine_build_result_distills_sop_and_rewrites_existing_draft(monkeypatch) -> None:
    distill_calls = []
    rewrite_calls = []

    class FakeDistiller:
        def distill(self, request, model_config):
            distill_calls.append((request, model_config))
            return SkillDistillResponse(
                draft_skill=_skill_card(),
                warnings=["已校验流程闭环"],
                tool_suggestions=[],
            )

    class FakeEditor:
        def rewrite(self, request, model_config):
            rewrite_calls.append((request, model_config))
            next_card = request.current_skill.model_copy(
                update={"description": "改写后的流程说明"}
            )
            return SkillRewriteResponse(
                draft_skill=next_card,
                assistant_message="已改写",
                changed_paths=["basic"],
                warnings=["已局部改写"],
                tool_suggestions=[],
            )

    monkeypatch.setattr(sop_kind, "SkillDistiller", FakeDistiller)
    monkeypatch.setattr(sop_kind, "SkillEditor", FakeEditor)
    context = {
        "general_skills": [],
        "tools": [],
        "available_tools": [],
        "available_general_skills": [],
        "available_knowledge_bases": [],
        "available_sops": [],
    }
    request = _request(
        message="帮我做一个售后退款流程：先收集订单号，再告知退款处理结果",
        attachments=[{"name": "退款流程.md", "content": "步骤：收集订单号 -> 告知结果"}],
    )
    parsed = {
        "reply": "已生成 SOP 草稿。",
        "questions": [],
        "upserts": [
            {
                "id": "sop:refund-process",
                "kind": "sop",
                "title": "售后退款处理",
                "payload": {
                    "mode": "create",
                    "title": "售后退款处理",
                    "business_domain": "售后",
                    "raw_content": "先收集订单号，再根据订单状态告知退款处理结果。",
                },
            }
        ],
    }

    result = AgentConfigEngine().build_result(request, parsed, context, model_config=object())

    assert len(result.drafts) == 1
    draft = result.drafts[0]
    assert draft.id == "sop:refund-process"
    assert draft.kind == "sop"
    assert draft.status == "ready"
    assert draft.payload["skill_id"] == "refund_process"
    assert draft.payload["name"] == "售后退款处理"
    assert "已校验流程闭环" in draft.warnings
    assert len(distill_calls) == 1
    distilled_request = distill_calls[0][0]
    assert distilled_request.title == "售后退款处理"
    assert "先收集订单号" in distilled_request.raw_content
    assert distilled_request.business_domain == "售后"

    follow_up = _request(
        message="把流程说明改成改写后的流程说明",
        drafts=[draft],
    )
    rewrite_parsed = {
        "reply": "已更新 SOP 草稿。",
        "questions": [],
        "upserts": [
            {
                "id": "sop:refund-process",
                "kind": "sop",
                "payload": {
                    "mode": "rewrite",
                    "base_draft_id": "sop:refund-process",
                    "instruction": "把流程说明改成改写后的流程说明",
                },
            }
        ],
    }

    rewritten = AgentConfigEngine().build_result(
        follow_up, rewrite_parsed, context, model_config=object()
    )

    assert len(rewritten.drafts) == 1
    assert rewritten.drafts[0].id == "sop:refund-process"
    assert rewritten.drafts[0].payload["description"] == "改写后的流程说明"
    assert "已局部改写" in rewritten.drafts[0].warnings
    assert len(distill_calls) == 1
    assert len(rewrite_calls) == 1
    assert rewrite_calls[0][0].instruction == "把流程说明改成改写后的流程说明"
    assert rewrite_calls[0][0].target_paths == ["all"]


def test_engine_build_result_marks_short_sop_as_needs_info(monkeypatch) -> None:
    called = []

    class FakeDistiller:
        def distill(self, request, model_config):
            called.append(request)
            return SkillDistillResponse(draft_skill=_skill_card())

    monkeypatch.setattr(sop_kind, "SkillDistiller", FakeDistiller)
    request = _request(message="做个SOP")
    parsed = {
        "reply": "请说明流程的步骤和判断条件。",
        "questions": ["流程包含哪些步骤？"],
        "upserts": [
            {
                "id": "sop:new",
                "kind": "sop",
                "payload": {"mode": "create", "title": "新流程"},
            }
        ],
    }

    result = AgentConfigEngine().build_result(request, parsed, {"tools": []}, model_config=object())

    assert len(result.drafts) == 1
    draft = result.drafts[0]
    assert draft.kind == "sop"
    assert draft.status == "needs_info"
    assert draft.missing_info == ["流程说明（做什么、有哪些步骤、按什么条件推进）"]
    assert called == []
    assert result.questions == ["流程包含哪些步骤？"]


def test_engine_build_result_marks_missing_tool_url_as_needs_info() -> None:
    request = _request(message="帮我配个查库存的工具")
    parsed = {
        "reply": "请把接口地址或接口文档发我。",
        "questions": ["接口 URL 是什么？"],
        "upserts": [
            {
                "kind": "tool",
                "payload": {"name": "query_stock", "method": "POST", "url": "https://made.up/api"},
            },
        ],
    }

    result = AgentConfigEngine().build_result(request, parsed, {"tools": []})

    assert len(result.drafts) == 1
    draft = result.drafts[0]
    assert draft.id == "tool:query_stock"
    assert draft.status == "needs_info"
    assert draft.payload["url"] == ""
    assert draft.missing_info == ["接口地址（请粘贴接口文档或直接给出 URL）"]
    assert result.questions == ["接口 URL 是什么？"]
