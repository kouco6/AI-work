"""业务流程成果包：实例完成后把各阶段表单/产出物/审批记录打包为 zip 并登记到输出物管理。"""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from datetime import datetime, timezone
from typing import Any

from sqlmodel import Session, select

from app.db.models import User
from itc_platform.artifacts.service import (
    resolve_artifact_path,
    safe_artifact_filename,
    store_artifact_bytes,
)
from itc_platform.models import ItcArtifact
from itc_platform.process.models import (
    BPArtifact,
    BPDefinition,
    BPEvent,
    BPInstance,
    BPTask,
    BPTaskParticipant,
    BPVersion,
)

PACKAGE_SOURCE = "流程"

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_time(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else "—"


def _safe_segment(value: Any, fallback: str = "未命名") -> str:
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(value or "")).strip(". ")
    return text[:60] or fallback


def _value_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value)


def _artifact_text(item: dict[str, Any]) -> str:
    for key in ("content", "text", "value", "summary", "result"):
        value = item.get(key)
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False, indent=2)
        if value not in (None, ""):
            return str(value)
    return ""


def _unique_member(used: set[str], name: str) -> str:
    candidate = name
    stem, dot, ext = name.rpartition(".")
    base = f"{stem}.{ext}" if dot and "/" not in ext else name
    index = 2
    while candidate in used:
        if dot and "/" not in ext:
            candidate = f"{stem}-{index}.{ext}"
        else:
            candidate = f"{base}-{index}"
        index += 1
    used.add(candidate)
    return candidate


def _user_display_names(db: Session, user_ids: set[str]) -> dict[str, str]:
    ids = {uid for uid in user_ids if uid}
    if not ids:
        return {}
    users = db.exec(select(User).where(User.id.in_(ids))).all()
    return {u.id: (u.display_name or u.username or u.id) for u in users}


def _collect_user_ids(
    instance: BPInstance,
    tasks: list[BPTask],
    participants: list[BPTaskParticipant],
    bp_artifacts: list[BPArtifact],
) -> set[str]:
    ids: set[str] = set()
    if instance.initiator_user_id:
        ids.add(instance.initiator_user_id)
    for task in tasks:
        if task.claimed_by_user_id:
            ids.add(task.claimed_by_user_id)
        approval = task.approval_json or {}
        if approval.get("by"):
            ids.add(str(approval["by"]))
    for participant in participants:
        if participant.user_id:
            ids.add(participant.user_id)
    for artifact in bp_artifacts:
        if artifact.uploaded_by:
            ids.add(artifact.uploaded_by)
    return ids


def _build_package_zip(
    db: Session,
    instance: BPInstance,
    *,
    definition_name: str,
    version_no: int | None,
    tasks: list[BPTask],
    participants_by_task: dict[str, list[BPTaskParticipant]],
    bp_artifacts: list[BPArtifact],
    names: dict[str, str],
) -> tuple[bytes, int, int]:
    """返回 ``(zip 字节, 产出物条目数, 用户数)``。"""
    def who(user_id: Any) -> str:
        uid = str(user_id or "")
        return names.get(uid, uid) if uid else "—"

    artifacts_by_task: dict[str, list[dict[str, Any]]] = {}
    for row in bp_artifacts:
        if row.task_id and isinstance(row.content_json, dict):
            artifacts_by_task.setdefault(row.task_id, []).append(row.content_json)

    buffer = io.BytesIO()
    used: set[str] = set()
    item_count = 0
    manifest: list[str] = [
        "# 流程成果包",
        "",
        f"- 流程名称：{definition_name}",
        f"- 流程版本：{f'v{version_no}' if version_no else '—'}",
        f"- 实例标题：{instance.title or '—'}",
        f"- 实例编号：{instance.id}",
        f"- 发起人：{who(instance.initiator_user_id)}",
        f"- 实例状态：{instance.status}",
        f"- 开始时间：{_fmt_time(instance.started_at)}",
        f"- 结束时间：{_fmt_time(instance.ended_at)}",
        f"- 打包时间：{_fmt_time(_now())}",
        f"- 阶段数量：{len(tasks)}",
        "",
        "## 阶段与产出物",
        "",
    ]

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, task in enumerate(tasks, start=1):
            folder = f"{index:02d}_{_safe_segment(task.node_name, '阶段')}"
            participants = [
                p
                for p in participants_by_task.get(task.id, [])
                if p.decided_at or p.status not in {"pending", ""}
            ]
            handlers = "、".join(who(p.user_id) for p in participants) if participants else who(task.claimed_by_user_id)
            record: list[str] = [
                f"# {index}. {task.node_name}",
                "",
                f"- 阶段类型：{task.node_type}",
                f"- 执行方式：{task.execution_mode}",
                f"- 状态：{task.status}",
                f"- 处理人：{handlers}",
                f"- 开始时间：{_fmt_time(task.started_at)}",
                f"- 完成时间：{_fmt_time(task.finished_at)}",
            ]
            if task.agent_id:
                record.append(f"- 数字员工：{task.agent_id}")
            if task.approval_json:
                approval = task.approval_json or {}
                record.append(
                    f"- 审批：{approval.get('decision') or '—'} · {who(approval.get('by'))}"
                    f"{(' · ' + str(approval.get('comment'))) if approval.get('comment') else ''}"
                )

            submission = task.submission_json or {}
            if submission:
                record += ["", "## 表单与提交内容", ""]
                for key, value in submission.items():
                    if key.startswith("_"):
                        continue
                    record.append(f"### {key}")
                    record.append("")
                    record.append(_value_text(value) or "—")
                    record.append("")
            checks = task.checks_json or {}
            if checks:
                record += ["", "## 检查项", ""]
                for key, value in checks.items():
                    record.append(f"- {key}：{'通过' if value else '未通过'}")
            if task.form_json:
                record += ["", "## 阶段表单定义", ""]
                record.append("```json")
                record.append(json.dumps(task.form_json, ensure_ascii=False, indent=2))
                record.append("```")

            items = list(task.artifacts_json or [])
            if not items:
                items = artifacts_by_task.get(task.id, [])
            links: list[str] = []
            artifact_lines: list[str] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "text")
                display_name = str(
                    item.get("name") or item.get("file_name") or item.get("key") or f"产出物{item_count + 1}"
                )
                item_count += 1
                if kind == "file":
                    storage_path = str(item.get("storage_path") or "")
                    written = False
                    if storage_path:
                        try:
                            source = resolve_artifact_path(storage_path)
                            if source.is_file():
                                filename = safe_artifact_filename(
                                    str(item.get("file_name") or display_name), f"产出物{item_count}"
                                )
                                member = _unique_member(used, f"{folder}/{filename}")
                                archive.write(source, member)
                                artifact_lines.append(f"- 产出物「{display_name}」（文件）：{member}")
                                written = True
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("跳过无法打包的文件产出物 %s: %s", display_name, exc)
                    if not written:
                        artifact_lines.append(f"- 产出物「{display_name}」（文件）：原文件缺失，未打包")
                elif kind == "link" or item.get("url"):
                    url = str(item.get("url") or _artifact_text(item) or "")
                    links.append(f"- {display_name}：{url}")
                    artifact_lines.append(f"- 产出物「{display_name}」（链接）：见 {folder}/链接清单.md")
                else:
                    content = _artifact_text(item)
                    if not content:
                        artifact_lines.append(f"- 产出物「{display_name}」（文本）：空")
                        continue
                    member = _unique_member(used, f"{folder}/{_safe_segment(display_name, '产出物')}.md")
                    archive.writestr(member, content)
                    artifact_lines.append(f"- 产出物「{display_name}」（文本）：{member}")

            if links:
                member = _unique_member(used, f"{folder}/链接清单.md")
                archive.writestr(member, "# 链接清单\n\n" + "\n".join(links) + "\n")

            record_name = _unique_member(used, f"{folder}/阶段记录.md")
            archive.writestr(record_name, "\n".join(record).strip() + "\n")

            manifest.append(f"### {index}. {task.node_name}（{task.status}）")
            manifest.append("")
            manifest.append(f"- 处理人：{handlers}")
            manifest.append(f"- 阶段记录：{record_name}")
            if artifact_lines:
                manifest.extend(artifact_lines)
            else:
                manifest.append("- 产出物：无")
            manifest.append("")

        manifest_name = _unique_member(used, "成果包清单.md")
        archive.writestr(manifest_name, "\n".join(manifest).strip() + "\n")

    return buffer.getvalue(), item_count, len(names)


def package_instance(db: Session, instance: BPInstance, *, actor_id: str | None = None) -> ItcArtifact:
    """为已完成的流程实例生成成果包并登记到 ``ItcArtifact``（输出物管理）。"""
    if instance.status != "completed":
        raise ValueError("仅已完成的流程实例可打包成果包")

    definition = db.get(BPDefinition, instance.definition_id)
    version = db.get(BPVersion, instance.version_id)
    definition_name = definition.name if definition is not None else "业务流程"
    version_no = version.version_no if version is not None else None

    tasks = list(
        db.exec(
            select(BPTask)
            .where(BPTask.instance_id == instance.id)
            .order_by(BPTask.started_at, BPTask.created_at)
        ).all()
    )
    bp_artifacts = list(
        db.exec(
            select(BPArtifact)
            .where(BPArtifact.instance_id == instance.id)
            .order_by(BPArtifact.created_at)
        ).all()
    )
    task_ids = {task.id for task in tasks}
    participants_by_task: dict[str, list[BPTaskParticipant]] = {}
    participants: list[BPTaskParticipant] = []
    if task_ids:
        participants = list(
            db.exec(select(BPTaskParticipant).where(BPTaskParticipant.task_id.in_(task_ids))).all()
        )
        for participant in participants:
            participants_by_task.setdefault(participant.task_id, []).append(participant)

    handled_participants = [
        p for p in participants if p.decided_at or p.status not in {"pending", ""}
    ]
    user_ids = _collect_user_ids(instance, tasks, handled_participants, bp_artifacts)
    names = _user_display_names(db, user_ids)

    zip_bytes, item_count, _ = _build_package_zip(
        db,
        instance,
        definition_name=definition_name,
        version_no=version_no,
        tasks=tasks,
        participants_by_task=participants_by_task,
        bp_artifacts=bp_artifacts,
        names=names,
    )

    previous = db.exec(
        select(ItcArtifact)
        .where(
            ItcArtifact.tenant_id == instance.tenant_id,
            ItcArtifact.source == PACKAGE_SOURCE,
            ItcArtifact.task_id == instance.id,
        )
        .order_by(ItcArtifact.id.desc())
    ).first()
    version_value = (previous.version or 1) + 1 if previous is not None else 1

    title = safe_artifact_filename(instance.title or "业务流程", "业务流程")
    if title.lower().endswith(".zip"):
        title = title[:-4]
    package_name = f"{title[:100]}-流程成果包.zip"
    storage_path, size = store_artifact_bytes(
        tenant_id=instance.tenant_id,
        category=f"process/{instance.id}",
        filename=package_name,
        data=zip_bytes,
        unique=True,
    )

    now = _now()
    shared_with = sorted(uid for uid in user_ids if uid)
    row = ItcArtifact(
        tenant_id=instance.tenant_id,
        name=package_name[:300],
        file_type="ZIP",
        agent_id=None,
        agent_name=definition_name[:128],
        produced_by=instance.initiator_user_id,
        source=PACKAGE_SOURCE,
        task_id=instance.id,
        session_id=None,
        version=version_value,
        parent_id=previous.id if previous is not None else None,
        size=size,
        storage_path=storage_path[:512],
        source_url="",
        visibility="user" if (shared_with or instance.initiator_user_id) else "all",
        shared_with=shared_with,
        archived=False,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()

    for bp_artifact in bp_artifacts:
        bp_artifact.itc_artifact_id = row.id
        db.add(bp_artifact)

    db.add(
        BPEvent(
            tenant_id=instance.tenant_id,
            instance_id=instance.id,
            actor_type="system",
            actor_id=actor_id,
            event_type="instance_packaged",
            payload_json={
                "artifact_id": row.id,
                "name": row.name,
                "version": version_value,
                "size": size,
                "items": item_count,
            },
        )
    )
    db.flush()
    return row


def latest_package(db: Session, instance: BPInstance) -> ItcArtifact | None:
    return db.exec(
        select(ItcArtifact)
        .where(
            ItcArtifact.tenant_id == instance.tenant_id,
            ItcArtifact.source == PACKAGE_SOURCE,
            ItcArtifact.task_id == instance.id,
        )
        .order_by(ItcArtifact.id.desc())
    ).first()
