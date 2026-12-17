"""通用技能草稿归一化：元信息 + SKILL.md + 纯文本辅助文件。"""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlparse

ALLOWED_TEXT_EXTENSIONS = {".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".csv"}
MAX_TEXT_FILE_BYTES = 256 * 1024
MAX_FILES = 20
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MIME_BY_EXTENSION = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".csv": "text/csv",
}


def normalize_general_skill(
    raw: dict[str, Any],
    *,
    existing: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    warnings: list[str] = []
    missing: list[str] = []
    name = _text(raw.get("name"))[:80]
    description = _text(raw.get("description"))[:500]
    slug = _slug(raw.get("slug") or name)
    if not name:
        if slug:
            name = slug
        else:
            missing.append("技能名称")
            name = "未命名技能"
    if not slug:
        slug = f"skill-{_digest(name)}"
    if not description:
        warnings.append("草稿未填写技能描述，建议补充「做什么、什么时候使用」。")

    markdown = _text(raw.get("markdown"))
    files, file_warnings = _normalize_files(raw.get("files"))
    warnings.extend(file_warnings)
    if not markdown:
        markdown = next(
            (item["content"] for item in files if item["path"].lower() == "skill.md"), ""
        )
    if not markdown.strip():
        if description:
            markdown = _fallback_markdown(name, description)
            warnings.append(
                "模型未给出 SKILL.md 正文，已按名称与描述生成基础结构，请继续对话补充步骤。"
            )
        else:
            missing.append("技能说明（什么时候使用、要做什么、按什么步骤做）")
            markdown = _fallback_markdown(name, "")

    other_files = [item for item in files if item["path"].lower() != "skill.md"]
    root_file = {
        "path": "SKILL.md",
        "content": markdown,
        "size": len(markdown.encode("utf-8")),
        "mime_type": "text/markdown",
    }
    final_files = [root_file, *other_files[: MAX_FILES - 1]]
    directories = sorted(
        {parent for item in final_files if (parent := _parent_dir(item["path"]))}
    )
    payload = {
        "name": name,
        "slug": slug,
        "description": description,
        "homepage": _http_url(raw.get("homepage")),
        "markdown": markdown,
        "files": final_files,
        "directories": directories,
        "status": "published",
        "capability_scope": "general",
    }
    for item in existing or []:
        if item.get("slug") == slug or (item.get("name") and item.get("name") == name):
            warnings.append(
                f"已存在同名技能「{item.get('name') or slug}」，保存时会更新该技能；"
                "若它属于开放广场，系统会自动改用新的 slug。"
            )
            break
    return payload, warnings, missing


def _normalize_files(raw_files: Any) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    result: list[dict[str, Any]] = []
    if not isinstance(raw_files, list):
        return result, warnings
    seen: set[str] = set()
    for item in raw_files:
        if len(result) >= MAX_FILES:
            warnings.append(f"辅助文件超过 {MAX_FILES} 个，多余文件已忽略。")
            break
        if isinstance(item, str):
            item = {"path": item, "content": ""}
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").replace("\\", "/").strip().lstrip("/")
        if not path or ".." in path.split("/"):
            warnings.append("已忽略路径不合法的辅助文件。")
            continue
        if path.lower() in seen:
            continue
        extension = f".{path.rsplit('.', 1)[-1].lower()}" if "." in path else ""
        if extension not in ALLOWED_TEXT_EXTENSIONS:
            warnings.append(
                f"辅助文件 {path} 不是纯文本类型（仅支持 md/txt/json/yaml/csv），已忽略。"
            )
            continue
        content = item.get("content")
        content = content if isinstance(content, str) else str(content or "")
        if len(content.encode("utf-8")) > MAX_TEXT_FILE_BYTES:
            warnings.append(f"辅助文件 {path} 超过 256KB，已忽略。")
            continue
        seen.add(path.lower())
        result.append(
            {
                "path": path,
                "content": content,
                "size": len(content.encode("utf-8")),
                "mime_type": MIME_BY_EXTENSION.get(extension, "text/plain"),
            }
        )
    return result, warnings


def _fallback_markdown(name: str, description: str) -> str:
    body = description or "（待补充技能说明）"
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "---\n\n"
        f"# {name}\n\n"
        f"{body}\n"
    )


def _slug(value: Any) -> str:
    text = _text(value).lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:64].strip("-")
    return text if SLUG_PATTERN.match(text) else ""


def _digest(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest()[:8]


def _parent_dir(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _http_url(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return text
    return ""


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()
