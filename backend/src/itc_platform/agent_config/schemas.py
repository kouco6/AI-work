from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

ConfigKind = Literal["general_skill", "tool", "sop", "business_process"]


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class AttachmentText(BaseModel):
    name: str
    content: str = ""


class DraftItem(BaseModel):
    id: str
    kind: ConfigKind
    title: str = ""
    summary: str = ""
    status: Literal["ready", "needs_info"] = "ready"
    payload: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    missing_info: list[str] = Field(default_factory=list)


class AgentConfigTurnRequest(BaseModel):
    tenant_id: str
    agent_id: str
    message: str
    history: list[ChatMessage] = Field(default_factory=list)
    drafts: list[DraftItem] = Field(default_factory=list)
    attachments: list[AttachmentText] = Field(default_factory=list)
    model_config_id: str | None = None


class BusinessProcessAssistantRequest(BaseModel):
    tenant_id: str
    message: str
    history: list[ChatMessage] = Field(default_factory=list)
    drafts: list[DraftItem] = Field(default_factory=list)
    attachments: list[AttachmentText] = Field(default_factory=list)


class AgentConfigTurnResult(BaseModel):
    reply: str
    questions: list[str] = Field(default_factory=list)
    drafts: list[DraftItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
