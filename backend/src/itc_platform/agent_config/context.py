"""只读上下文：现有技能 / 工具 / SOP 清单，供模型去重、蒸馏与用户核对。"""

from __future__ import annotations

from typing import Any

from sqlmodel import Session, select

from app.agents.branching import (
    visible_knowledge_base_versions,
    visible_skill_rows,
    visible_tool_rows,
)
from app.db.models import GeneralSkill, Tool
from app.skills.nesting import nested_sop_ids, sop_capability_scope

CATALOG_LIMIT = 80


def build_context(db: Session, tenant_id: str, agent_id: str | None = None) -> dict[str, Any]:
    skill_rows = db.exec(
        select(GeneralSkill).where(GeneralSkill.tenant_id == tenant_id).limit(CATALOG_LIMIT)
    ).all()
    tool_rows = db.exec(
        select(Tool).where(Tool.tenant_id == tenant_id).limit(CATALOG_LIMIT)
    ).all()
    available_tools = _available_tools(db, tenant_id, agent_id)
    process_rows = []
    try:
        from itc_platform.process.models import BPDefinition

        process_rows = db.exec(
            select(BPDefinition).where(BPDefinition.tenant_id == tenant_id).limit(CATALOG_LIMIT)
        ).all()
    except Exception:
        process_rows = []
    return {
        "existing_business_processes": [
            {
                "key": row.key,
                "name": row.name,
                "description": row.description,
                "status": row.status,
                "category": row.category,
            }
            for row in process_rows
        ],
        "general_skills": [
            {
                "slug": row.slug,
                "name": row.name,
                "description": row.description or "",
                "status": row.status,
            }
            for row in skill_rows
        ],
        "tools": [
            {
                "name": row.name,
                "display_name": row.display_name or "",
                "description": row.description or "",
                "tool_type": row.tool_type,
                "method": row.method,
                "url": row.url or "",
            }
            for row in tool_rows
        ],
        "available_tools": available_tools,
        "available_general_skills": [
            {
                "id": row.id,
                "slug": row.slug,
                "name": row.name,
                "description": row.description or "",
                "capability_scope": row.capability_scope,
            }
            for row in skill_rows
            if row.status == "published"
        ],
        "available_knowledge_bases": _available_knowledge_bases(db, tenant_id, agent_id),
        "available_sops": _available_sops(db, tenant_id, agent_id),
        "existing_sops": [
            {
                "skill_id": row.skill_id,
                "name": row.name,
                "description": row.description or "",
                "status": row.status,
            }
            for row in visible_skill_rows(db, tenant_id, agent_id, include_inactive=True)
        ],
    }


def _available_tools(db: Session, tenant_id: str, agent_id: str | None) -> list[dict[str, Any]]:
    tools = visible_tool_rows(db, tenant_id, agent_id, include_inactive=False)
    return [
        {
            "id": tool.id,
            "name": tool.name,
            "display_name": tool.display_name,
            "description": tool.description,
            "bucket": tool.bucket or "未分桶",
            "method": tool.method,
            "url": tool.url,
            "input_schema": tool.input_schema,
            "output_schema": tool.output_schema,
        }
        for tool in tools
    ]


def _available_knowledge_bases(
    db: Session, tenant_id: str, agent_id: str | None
) -> list[dict[str, Any]]:
    visible = visible_knowledge_base_versions(
        db, tenant_id, agent_id, include_inactive=False
    )
    return [
        {
            "id": knowledge_base_id,
            "name": version.name,
            "description": version.description or "",
            "capability_scope": version.capability_scope,
        }
        for knowledge_base_id, version in visible.items()
    ]


def _available_sops(db: Session, tenant_id: str, agent_id: str | None) -> list[dict[str, Any]]:
    rows = visible_skill_rows(db, tenant_id, agent_id, include_inactive=True)
    return [
        {
            "skill_id": row.skill_id,
            "name": row.name,
            "description": row.description or "",
            "capability_scope": sop_capability_scope(row),
            "status": row.status,
            "nested_sop_ids": nested_sop_ids(row.content_json or {}),
        }
        for row in rows
    ]
