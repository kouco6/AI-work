"""工具草稿归一化：校验 URL 来源、占位凭证、补全 JSON Schema。"""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlparse

VALID_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
VALID_TOOL_TYPES = {"http", "a2a", "mcp"}
NAME_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{1,63}$")
SECRET_KEY_HINT = re.compile(
    r"(authorization|token|secret|password|passwd|api[-_]?key|cookie|credential|signature)",
    re.IGNORECASE,
)
PLACEHOLDER = "<占位：保存后在工具页填写>"
DEFAULT_INPUT_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}
DEFAULT_OUTPUT_SCHEMA: dict[str, Any] = {"type": "object"}


def normalize_tool(
    raw: dict[str, Any],
    *,
    source_text: str,
    existing: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    warnings: list[str] = []
    missing: list[str] = []
    raw_name = str(raw.get("name") or "").strip()
    name = _tool_name(raw_name)
    if not raw_name:
        missing.append("工具英文标识（例如 query_order_status）")
    if not name:
        digest = hashlib.md5(raw_name.encode("utf-8")).hexdigest()[:8]
        name = f"tool_{digest}"
    display_name = str(raw.get("display_name") or "").strip()[:80] or name
    description = str(raw.get("description") or "").strip()[:1000]
    bucket = str(raw.get("bucket") or "").strip()[:40] or "未分桶"

    tool_type = str(raw.get("tool_type") or "").strip().lower()
    if tool_type not in VALID_TOOL_TYPES:
        if tool_type:
            warnings.append(f"不支持的工具类型「{tool_type}」，已按 HTTP 工具处理。")
        tool_type = "http"

    method = str(raw.get("method") or "").strip().upper()
    if method not in VALID_METHODS:
        if method:
            warnings.append(f"不支持的 HTTP 方法「{method}」，已改为 POST。")
        method = "POST"

    url = str(raw.get("url") or "").strip()
    if tool_type in {"http", "a2a"}:
        url, url_warnings, url_missing = _validated_url(url, source_text)
        warnings.extend(url_warnings)
        if url_missing:
            missing.append(url_missing)

    headers, header_warnings = _sanitize_headers(raw.get("headers"))
    warnings.extend(header_warnings)
    auth, auth_warnings = _sanitize_auth(raw.get("auth"))
    warnings.extend(auth_warnings)

    mcp_config_raw = raw.get("mcp_config")
    mcp_config: dict[str, Any] = {}
    if tool_type == "mcp":
        if isinstance(mcp_config_raw, dict) and mcp_config_raw:
            mcp_config, mcp_warnings = _sanitize_nested_secrets(mcp_config_raw)
            warnings.extend(mcp_warnings)
        if not mcp_config:
            missing.append("MCP 服务器连接配置（mcp_config）")

    input_schema, input_warnings = _schema(raw.get("input_schema"), DEFAULT_INPUT_SCHEMA)
    output_schema, output_warnings = _schema(raw.get("output_schema"), DEFAULT_OUTPUT_SCHEMA)
    warnings.extend(input_warnings)
    warnings.extend(output_warnings)
    if not description:
        warnings.append("草稿未填写工具描述，建议补充用途说明，方便数字员工判断何时调用。")

    allowed_skills = raw.get("allowed_skills")
    payload = {
        "name": name,
        "display_name": display_name,
        "description": description,
        "bucket": bucket,
        "tool_type": tool_type,
        "method": method,
        "url": url,
        "headers": headers,
        "auth": auth,
        "mcp_config": mcp_config,
        "input_schema": input_schema,
        "output_schema": output_schema,
        "allowed_skills": [
            str(item).strip() for item in allowed_skills if str(item).strip()
        ]
        if isinstance(allowed_skills, list)
        else [],
        "capability_scope": "general",
        "enabled": True,
    }
    _append_dedup_warnings(payload, warnings, existing)
    return payload, warnings, missing


def url_is_from_source(url: str, source_text: str) -> bool:
    candidate = url.strip().lower().rstrip("/")
    if not candidate:
        return False
    haystack = (source_text or "").lower()
    if candidate in haystack:
        return True
    parsed = urlparse(candidate)
    compact = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    return bool(compact) and compact in haystack


def _validated_url(url: str, source_text: str) -> tuple[str, list[str], str]:
    warnings: list[str] = []
    if not url:
        return "", warnings, "接口地址（URL）"
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        warnings.append("接口地址格式不正确（需为 http/https 的完整 URL），已清空。")
        return "", warnings, "接口地址（URL）"
    if not url_is_from_source(url, source_text):
        warnings.append(
            "草稿中的接口地址未出现在你提供的对话或附件原文里，已按规则清空；"
            "请粘贴接口文档或直接给出 URL。"
        )
        return "", warnings, "接口地址（请粘贴接口文档或直接给出 URL）"
    return url, warnings, ""


def _sanitize_headers(raw: Any) -> tuple[dict[str, str], list[str]]:
    if not isinstance(raw, dict):
        return {}, []
    result: dict[str, str] = {}
    replaced = False
    for key, value in raw.items():
        key_text = str(key or "").strip()
        if not key_text:
            continue
        value_text = str(value if value is not None else "").strip()
        if SECRET_KEY_HINT.search(key_text):
            result[key_text] = PLACEHOLDER
            replaced = True
        else:
            result[key_text] = value_text
    warnings: list[str] = []
    if replaced:
        warnings.append("请求头中的凭证类字段已替换为占位符，保存后请在工具页填写真实值。")
    return result, warnings


def _sanitize_auth(raw: Any) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(raw, dict) or not raw:
        return {}, []
    result: dict[str, Any] = {}
    for key, value in raw.items():
        key_text = str(key or "").strip()
        if not key_text:
            continue
        if key_text.lower() == "type" and isinstance(value, (str, int, float, bool)):
            result[key_text] = str(value).strip() or "bearer"
        else:
            result[key_text] = PLACEHOLDER
    return result, ["认证配置仅保留结构占位，真实密钥请保存后到工具页填写。"]


def _sanitize_nested_secrets(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    replaced = False

    def walk(value: Any) -> Any:
        nonlocal replaced
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                key_text = str(key)
                if SECRET_KEY_HINT.search(key_text) and isinstance(item, str) and item:
                    cleaned[key_text] = PLACEHOLDER
                    replaced = True
                else:
                    cleaned[key_text] = walk(item)
            return cleaned
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    cleaned = walk(raw)
    warnings = ["MCP 配置中的凭证类字段已替换为占位符，保存后请在工具页填写真实值。"] if replaced else []
    return cleaned, warnings


def _schema(raw: Any, default: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(raw, dict) or not raw:
        return dict(default), []
    if raw.get("type") != "object":
        return dict(default), ["Schema 顶层必须是 type=object 的 JSON Schema，已回退为默认结构。"]
    if "properties" not in raw and raw["type"] == "object":
        return {**raw, "properties": raw.get("properties") or {}}, []
    return raw, []


def _append_dedup_warnings(
    payload: dict[str, Any],
    warnings: list[str],
    existing: list[dict[str, Any]] | None,
) -> None:
    name = str(payload.get("name") or "").lower()
    url = str(payload.get("url") or "").lower().rstrip("/")
    for item in existing or []:
        existing_name = str(item.get("name") or "").lower()
        if name and existing_name == name:
            warnings.append(
                f"已存在同名工具「{item.get('name')}」，保存时会因重名失败；"
                "请改名或直接到工具页复用已有工具。"
            )
            return
        if url and str(item.get("url") or "").lower().rstrip("/") == url:
            warnings.append(
                f"已有工具「{item.get('name')}」指向相同接口"
                f"（{item.get('method')} {item.get('url')}），如无需重复创建可删除此草稿。"
            )


def _tool_name(value: str) -> str:
    text = re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()
    if not text:
        return ""
    if not text[0].isalpha():
        text = f"tool_{text}"
    text = text[:64].rstrip("_")
    return text if NAME_PATTERN.match(text) else ""
