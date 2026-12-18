from __future__ import annotations

import zipfile
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

import app.db.models  # noqa: F401
import itc_platform.models  # noqa: F401
from app.db.models import Tenant, User
from itc_platform.agent_config.engine import AgentConfigEngine
from itc_platform.artifacts.service import (
    get_artifact_for_download,
    list_artifacts,
    resolve_artifact_path,
    store_artifact_bytes,
)
from itc_platform.agent_config.kinds.business_process import build_business_process_draft
from itc_platform.agent_config.schemas import AgentConfigTurnRequest, DraftItem
from itc_platform.process import engine as svc
from itc_platform.models import ItcArtifact
from itc_platform.process.models import (
    BPArtifact,
    BPDefinition,
    BPEvent,
    BPInstance,
    BPNotification,
    BPTask,
    BPTaskParticipant,
    BPTrigger,
)
from itc_platform.process.packaging import package_instance
from itc_platform.process.schema import ProcessDefinition
from itc_platform.process.templates import BUILTIN_TEMPLATES


def _engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("ITC_STORAGE_ROOT", str(tmp_path / "itc-storage"))
    engine = _engine()
    with Session(engine) as session:
        session.add(Tenant(id="t1", name="T1"))
        admin = User(
            tenant_id="t1", username="admin", display_name="Admin",
            role="admin", password_hash="x",
        )
        m1 = User(
            tenant_id="t1", username="m1", display_name="M1",
            role="member", password_hash="x",
        )
        m2 = User(
            tenant_id="t1", username="m2", display_name="M2",
            role="member", password_hash="x",
        )
        session.add_all([admin, m1, m2])
        session.commit()
        for user in (admin, m1, m2):
            session.refresh(user)
        yield session, admin, m1, m2


def _publish(db, admin, definition_dict, *, key="p"):
    definition = ProcessDefinition.model_validate(definition_dict)
    row = svc.create_definition(db, tenant_id="t1", user_id=admin.id, definition=definition)
    _, version, _ = svc.publish_version(
        db, tenant_id="t1", definition_id=row.id, user_id=admin.id
    )
    return row, version


def _node(node_id, name, **kwargs):
    base = {
        "node_id": node_id,
        "type": "human",
        "name": name,
        "assignee": {"type": "role", "ref": "member", "mode": "any"},
        "admission": {"require_artifacts": False, "require_checks": False},
    }
    base.update(kwargs)
    return base


def _todo(db, user, node_id):
    return next(
        task
        for task in svc.my_todo_tasks(db, user)
        if task.node_id == node_id and task.status == "pending"
    )


def test_dev_process_flow_reject_and_complete(db) -> None:
    session, admin, m1, _ = db
    spec = next(t for t in BUILTIN_TEMPLATES if t["key"] == "dev_process")
    row, version = _publish(session, admin, spec["definition"], key="dev_process")
    assert version.status == "published"

    instance = svc.start_instance(
        session,
        tenant_id="t1",
        user_id=admin.id,
        definition_key="dev_process",
        title="需求A",
        form={"title": "需求A", "detail": "说明", "priority": "P1"},
    )
    assert instance.status == "running"
    assert instance.current_node_ids == ["n_requirement"]

    # 缺少必填字段应被拦截
    task = _todo(session, m1, "n_requirement")
    with pytest.raises(svc.ProcessError):
        svc.submit_task(session, task_id=task.id, user=m1, user_id=m1.id, submission={})

    svc.submit_task(
        session, task_id=task.id, user=m1, user_id=m1.id,
        submission={"requirement_doc": "doc"},
        checks={"requirement_confirmed": True},
        artifacts=[{"key": "requirement_doc", "name": "需求文档", "content": "doc"}],
    )
    task_dev = _todo(session, m1, "n_develop")
    svc.submit_task(
        session, task_id=task_dev.id, user=m1, user_id=m1.id,
        submission={"code_link": "http://code"},
        checks={"dev_done": True},
        artifacts=[{"key": "code_link", "name": "代码链接", "url": "http://code"}],
    )

    # 测试审批驳回回到开发
    task_test = _todo(session, admin, "n_test")
    svc.submit_task(
        session, task_id=task_test.id, user=admin, user_id=admin.id,
        decision="reject", comment="有缺陷",
    )
    session.refresh(instance)
    assert instance.status == "running"
    assert instance.current_node_ids == ["n_develop"]
    task_dev2 = _todo(session, m1, "n_develop")
    svc.submit_task(
        session, task_id=task_dev2.id, user=m1, user_id=m1.id,
        submission={"code_link": "http://code2"},
        checks={"dev_done": True},
        artifacts=[{"key": "code_link", "name": "代码链接", "url": "http://code2"}],
    )
    task_test2 = _todo(session, admin, "n_test")
    svc.submit_task(
        session, task_id=task_test2.id, user=admin, user_id=admin.id,
        decision="approve",
        submission={"test_report": "ok"},
        checks={"test_passed": True},
        artifacts=[{"key": "test_report", "name": "测试报告", "content": "ok"}],
    )
    task_release = _todo(session, m1, "n_release")
    svc.submit_task(
        session, task_id=task_release.id, user=m1, user_id=m1.id,
        submission={"release_note": "v1"},
        checks={"release_done": True},
        artifacts=[{"key": "release_note", "name": "发布说明", "content": "v1"}],
    )
    session.refresh(instance)
    assert instance.status == "completed"
    assert instance.current_node_ids == []

    stats = svc.process_stats(session, "t1")
    assert stats["total_instances"] == 1
    assert stats["completed_instances"] == 1


def test_parallel_join_waits_for_all_branches(db) -> None:
    session, admin, m1, m2 = db
    definition = {
        "process_id": "parallel_demo",
        "name": "并行评审",
        "nodes": [
            _node("start", "发起"),
            {"node_id": "fork", "type": "parallel", "name": "并行"},
            _node("a", "评审A"),
            _node("b", "评审B"),
            {"node_id": "join", "type": "join", "name": "汇合"},
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [
            {"source": "start", "target": "fork"},
            {"source": "fork", "target": "a"},
            {"source": "fork", "target": "b"},
            {"source": "a", "target": "join"},
            {"source": "b", "target": "join"},
            {"source": "join", "target": "end"},
        ],
    }
    _publish(session, admin, definition)
    instance = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="parallel_demo"
    )
    task_start = _todo(session, m1, "start")
    svc.submit_task(session, task_id=task_start.id, user=m1, user_id=m1.id)
    task_a = _todo(session, m1, "a")
    task_b = _todo(session, m2, "b")
    svc.submit_task(session, task_id=task_a.id, user=m1, user_id=m1.id)
    session.refresh(instance)
    assert instance.status == "running"
    assert "join" in instance.current_node_ids
    svc.submit_task(session, task_id=task_b.id, user=m2, user_id=m2.id)
    session.refresh(instance)
    assert instance.status == "completed"


def test_countersign_all_requires_every_participant(db) -> None:
    session, admin, m1, m2 = db
    definition = {
        "process_id": "countersign_demo",
        "name": "会签",
        "nodes": [
            {
                "node_id": "review",
                "type": "approval",
                "name": "会签审批",
                "assignee": {"type": "role", "ref": "member", "mode": "all"},
                "admission": {"require_artifacts": False, "require_checks": False},
                "reject_to": "review",
            },
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "review", "target": "end"}],
    }
    _publish(session, admin, definition)
    instance = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="countersign_demo"
    )
    task = session.exec(select(BPTask).where(BPTask.instance_id == instance.id)).one()
    participants = session.exec(
        select(BPTaskParticipant).where(BPTaskParticipant.task_id == task.id)
    ).all()
    assert {p.user_id for p in participants} == {m1.id, m2.id}
    svc.submit_task(session, task_id=task.id, user=m1, user_id=m1.id, decision="approve")
    session.refresh(task)
    assert task.status == "pending"
    session.refresh(instance)
    assert instance.status == "running"
    with pytest.raises(svc.ProcessError):
        # m1 不能重复替代 m2
        svc.submit_task(session, task_id=task.id, user=m1, user_id=m1.id, decision="approve")
    svc.submit_task(session, task_id=task.id, user=m2, user_id=m2.id, decision="approve")
    session.refresh(instance)
    assert instance.status == "completed"


def test_subprocess_completion_unblocks_parent(db) -> None:
    session, admin, m1, _ = db
    child_def = {
        "process_id": "child_flow",
        "name": "子流程",
        "nodes": [
            _node("c1", "子任务"),
            {"node_id": "cend", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "c1", "target": "cend"}],
    }
    _publish(session, admin, child_def, key="child_flow")
    parent_def = {
        "process_id": "parent_flow",
        "name": "父流程",
        "nodes": [
            _node("p1", "父任务"),
            {
                "node_id": "sub",
                "type": "subprocess",
                "name": "子流程节点",
                "subprocess": {"definition_key": "child_flow", "input_mapping": {}},
            },
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [
            {"source": "p1", "target": "sub"},
            {"source": "sub", "target": "end"},
        ],
    }
    _publish(session, admin, parent_def, key="parent_flow")
    parent = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="parent_flow"
    )
    task_p1 = _todo(session, m1, "p1")
    svc.submit_task(session, task_id=task_p1.id, user=m1, user_id=m1.id)
    session.refresh(parent)
    child = session.exec(select(BPInstance).where(BPInstance.parent_instance_id == parent.id)).one()
    assert child.status == "running"
    child_task = _todo(session, m1, "c1")
    svc.submit_task(session, task_id=child_task.id, user=m1, user_id=m1.id)
    session.refresh(child)
    session.refresh(parent)
    assert child.status == "completed"
    assert parent.status == "completed"


def test_versioning_impact_and_migration(db) -> None:
    session, admin, m1, _ = db
    definition = {
        "process_id": "version_demo",
        "name": "版本流程V1",
        "nodes": [
            _node("s1", "步骤"),
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "s1", "target": "end"}],
    }
    row, v1 = _publish(session, admin, definition)
    instance = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="version_demo"
    )

    definition_v2 = dict(definition, name="版本流程V2")
    updated = svc.update_draft(
        session,
        tenant_id="t1",
        definition_id=row.id,
        user_id=admin.id,
        definition=ProcessDefinition.model_validate(definition_v2),
        changelog="改名",
    )
    row, v2, impact = svc.publish_version(
        session, tenant_id="t1", definition_id=updated.id, user_id=admin.id
    )
    assert impact == 1
    session.refresh(v1)
    assert v1.status == "disabled"
    session.refresh(instance)
    assert instance.version_id == v1.id

    result = svc.migrate_instances(
        session, tenant_id="t1", definition_id=row.id, version_id=v2.id
    )
    assert result["migrated"] == [instance.id]
    session.refresh(instance)
    assert instance.version_id == v2.id


def test_sla_timeout_notifies_and_escalates(db) -> None:
    session, admin, m1, _ = db
    definition = {
        "process_id": "sla_demo",
        "name": "超时流程",
        "nodes": [
            _node(
                "s1",
                "限时任务",
                sla={"duration_seconds": 60, "escalate_to": "admin", "escalate_ref": ""},
            ),
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "s1", "target": "end"}],
    }
    _publish(session, admin, definition)
    instance = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="sla_demo"
    )
    fired = svc.process_due_timers(session, now=svc._now() + timedelta(hours=1))
    assert fired == 1
    task = session.exec(select(BPTask).where(BPTask.instance_id == instance.id)).one()
    assert task.escalation_level == 1
    notifications = session.exec(
        select(BPNotification).where(BPNotification.instance_id == instance.id)
    ).all()
    kinds = {(n.user_id, n.kind) for n in notifications}
    assert (m1.id, "timeout") in kinds
    assert (admin.id, "escalate") in kinds


def test_schedule_trigger_starts_instance(db) -> None:
    session, admin, m1, _ = db
    definition = {
        "process_id": "schedule_demo",
        "name": "定时流程",
        "triggers": [
            {"type": "schedule", "name": "每日巡检", "config": {"interval_seconds": 60}}
        ],
        "nodes": [
            _node("s1", "巡检"),
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "s1", "target": "end"}],
    }
    row, version = _publish(session, admin, definition)
    trigger = session.exec(
        select(BPTrigger).where(BPTrigger.version_id == version.id)
    ).one()
    trigger.next_run_at = svc._now() - timedelta(seconds=1)
    session.add(trigger)
    session.commit()
    count = svc.process_due_triggers(session)
    assert count == 1
    instances = session.exec(
        select(BPInstance).where(BPInstance.definition_id == row.id)
    ).all()
    assert len(instances) == 1
    assert instances[0].current_node_ids == ["s1"]


def test_ai_config_business_process_draft() -> None:
    request = AgentConfigTurnRequest(
        tenant_id="t1",
        agent_id="a1",
        message="做一个简单的开发流程",
    )
    raw = {
        "title": "简易开发流程",
        "payload": {
            "process_id": "simple_dev",
            "description": "需求到发布",
            "nodes": [
                {"node_id": "n1", "type": "human", "name": "需求整理", "assignee_ref": "member"},
                {"node_id": "n2", "type": "approval", "name": "审批"},
            ],
        },
    }
    payload, warnings, missing = build_business_process_draft(raw, request=request, context={})
    assert missing == []
    definition = ProcessDefinition.model_validate(payload)
    assert definition.process_id == "simple_dev"
    assert any(node.type == "end" for node in definition.nodes)
    assert any(edge.target == "n_end" for edge in definition.edges)
    assert any("真人" in item for item in warnings)


def test_process_assistant_engine_keeps_draft_and_filters_other_kinds() -> None:
    existing_definition = {
        "process_id": "leave_process",
        "name": "请假流程",
        "nodes": [
            {"node_id": "n_apply", "type": "human", "name": "提交申请"},
            {"node_id": "n_end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "n_apply", "target": "n_end"}],
        "start_node_id": "n_apply",
    }
    request = AgentConfigTurnRequest(
        tenant_id="t1",
        agent_id="",
        message="把提交申请改名为提交请假",
        drafts=[
            DraftItem(
                id="current-process",
                kind="business_process",
                payload=existing_definition,
            )
        ],
    )
    updated = dict(
        existing_definition,
        name="请假流程（修订）",
        nodes=[
            {"node_id": "n_apply", "type": "human", "name": "提交请假"},
            {"node_id": "n_end", "type": "end", "name": "结束"},
        ],
    )
    parsed = {
        "reply": "已修改阶段名称",
        "upserts": [
            {
                "id": "current-process",
                "kind": "business_process",
                "title": "请假流程",
                "payload": updated,
            },
            {
                "id": "tool:foo",
                "kind": "tool",
                "title": "工具",
                "payload": {"name": "foo"},
            },
        ],
    }
    result = AgentConfigEngine().build_result(
        request,
        parsed,
        {"existing_business_processes": [{"key": "leave_process", "name": "请假流程"}]},
        allowed_kinds={"business_process"},
    )
    assert [draft.id for draft in result.drafts] == ["current-process"]
    assert result.drafts[0].kind == "business_process"
    assert result.drafts[0].payload["process_id"] == "leave_process"
    assert result.drafts[0].payload["name"] == "请假流程（修订）"
    assert result.drafts[0].payload["start_node_id"] == "n_apply"
    assert not any("已存在同标识流程" in warning for warning in result.warnings)
    assert any("仅处理业务流程" in warning for warning in result.warnings)

    create_request = AgentConfigTurnRequest(
        tenant_id="t1", agent_id="", message="新建请假流程"
    )
    create_parsed = {
        "reply": "已生成",
        "upserts": [
            {
                "id": "current-process",
                "kind": "business_process",
                "payload": updated,
            }
        ],
    }
    create_result = AgentConfigEngine().build_result(
        create_request,
        create_parsed,
        {"existing_business_processes": [{"key": "leave_process", "name": "请假流程"}]},
        allowed_kinds={"business_process"},
    )
    assert any("已存在同标识流程" in warning for warning in create_result.warnings)


def test_completed_instance_packages_outputs_into_artifact_library(db) -> None:
    session, admin, m1, m2 = db
    storage_path, _size = store_artifact_bytes(
        tenant_id="t1",
        category="process/demo",
        filename="方案.pdf",
        data=b"PDF-BYTES",
    )
    definition = {
        "process_id": "pkg_demo",
        "name": "交付流程",
        "nodes": [
            _node(
                "s1",
                "方案提交",
                artifacts=[
                    {"key": "doc", "name": "方案文档", "required": True, "kind": "text"},
                    {"key": "spec", "name": "方案文件", "required": True, "kind": "file"},
                    {"key": "ref", "name": "参考资料", "required": False, "kind": "link"},
                ],
                admission={
                    "require_artifacts": True,
                    "require_checks": False,
                    "require_approval": False,
                },
            ),
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "s1", "target": "end"}],
    }
    _publish(session, admin, definition)
    instance = svc.start_instance(
        session,
        tenant_id="t1",
        user_id=admin.id,
        definition_key="pkg_demo",
        title="客户A交付",
    )
    task = _todo(session, m1, "s1")
    svc.submit_task(
        session,
        task_id=task.id,
        user=m1,
        user_id=m1.id,
        submission={"summary": "完成"},
        artifacts=[
            {"key": "doc", "name": "方案文档", "content": "方案正文"},
            {
                "key": "spec",
                "name": "方案文件",
                "file_name": "方案.pdf",
                "kind": "file",
                "storage_path": storage_path,
                "size": 9,
            },
            {
                "key": "ref",
                "name": "参考资料",
                "url": "https://example.com/r",
                "kind": "link",
            },
        ],
    )
    session.refresh(instance)
    assert instance.status == "completed"

    packages = session.exec(
        select(ItcArtifact).where(
            ItcArtifact.source == "流程",
            ItcArtifact.task_id == instance.id,
        )
    ).all()
    assert len(packages) == 1
    pkg = packages[0]
    assert pkg.name == "客户A交付-流程成果包.zip"
    assert pkg.file_type == "ZIP"
    assert pkg.produced_by == admin.id
    assert pkg.version == 1
    assert pkg.parent_id is None
    assert pkg.visibility == "user"
    assert admin.id in (pkg.shared_with or [])
    assert m1.id in (pkg.shared_with or [])
    assert m2.id not in (pkg.shared_with or [])
    assert pkg.size > 0

    package_path = resolve_artifact_path(pkg.storage_path)
    assert package_path.is_file()
    with zipfile.ZipFile(package_path) as archive:
        names = archive.namelist()
        assert "成果包清单.md" in names
        assert any(name.endswith("阶段记录.md") for name in names)
        assert any(name.endswith("方案文档.md") for name in names)
        assert any(name.endswith("方案.pdf") for name in names)
        assert any(name.endswith("链接清单.md") for name in names)
        manifest = archive.read("成果包清单.md").decode("utf-8")
        assert "客户A交付" in manifest
        assert "交付流程" in manifest
        pdf_member = next(name for name in names if name.endswith("方案.pdf"))
        assert archive.read(pdf_member) == b"PDF-BYTES"

    bp_artifacts = session.exec(
        select(BPArtifact).where(BPArtifact.instance_id == instance.id)
    ).all()
    assert len(bp_artifacts) == 3
    assert all(item.itc_artifact_id == pkg.id for item in bp_artifacts)

    engine = session.get_bind()
    initiator_outputs = list_artifacts(
        "t1", user_id=admin.id, is_admin=False, view="platform", engine=engine
    )
    participant_outputs = list_artifacts(
        "t1", user_id=m1.id, is_admin=False, view="platform", engine=engine
    )
    outsider_outputs = list_artifacts(
        "t1", user_id=m2.id, is_admin=False, view="platform", engine=engine
    )
    admin_outputs = list_artifacts(
        "t1", user_id=admin.id, is_admin=True, view="platform", engine=engine
    )
    assert any(o["id"] == str(pkg.id) and o["taskId"] == instance.id for o in initiator_outputs)
    assert any(o["id"] == str(pkg.id) for o in participant_outputs)
    assert not any(o["id"] == str(pkg.id) for o in outsider_outputs)
    assert any(o["id"] == str(pkg.id) for o in admin_outputs)

    packaged_events = session.exec(
        select(BPEvent).where(
            BPEvent.instance_id == instance.id,
            BPEvent.event_type == "instance_packaged",
        )
    ).all()
    assert len(packaged_events) == 1

    downloadable = get_artifact_for_download(
        tenant_id="t1", artifact_id=pkg.id, user_id=m1.id, is_admin=False, engine=engine
    )
    assert downloadable is not None and downloadable[0].is_file()
    assert downloadable[1] == pkg.name
    assert (
        get_artifact_for_download(
            tenant_id="t1", artifact_id=pkg.id, user_id=m2.id, is_admin=False, engine=engine
        )
        is None
    )

    second = package_instance(session, instance)
    session.commit()
    assert second.id != pkg.id
    assert second.version == 2
    assert second.parent_id == pkg.id
    assert second.name == "客户A交付-流程成果包.zip"


def test_file_artifact_requires_real_file_value(db) -> None:
    session, admin, m1, _ = db
    definition = {
        "process_id": "file_demo",
        "name": "文件产出流程",
        "nodes": [
            _node(
                "s1",
                "上传文件",
                artifacts=[
                    {"key": "spec", "name": "方案文件", "required": True, "kind": "file"}
                ],
                admission={
                    "require_artifacts": True,
                    "require_checks": False,
                    "require_approval": False,
                },
            ),
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "s1", "target": "end"}],
    }
    _publish(session, admin, definition)
    instance = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="file_demo"
    )
    task = _todo(session, m1, "s1")
    with pytest.raises(svc.ProcessError):
        svc.submit_task(session, task_id=task.id, user=m1, user_id=m1.id)
    with pytest.raises(svc.ProcessError):
        svc.submit_task(
            session,
            task_id=task.id,
            user=m1,
            user_id=m1.id,
            artifacts=[{"key": "spec", "name": "方案文件", "kind": "file"}],
        )
    storage_path, _ = store_artifact_bytes(
        tenant_id="t1",
        category="process/upload",
        filename="设计稿.txt",
        data=b"hello-file",
    )
    svc.submit_task(
        session,
        task_id=task.id,
        user=m1,
        user_id=m1.id,
        artifacts=[
            {
                "key": "spec",
                "name": "方案文件",
                "file_name": "设计稿.txt",
                "kind": "file",
                "storage_path": storage_path,
                "size": 10,
            }
        ],
    )
    session.refresh(instance)
    assert instance.status == "completed"


def test_upload_task_artifact_endpoint_saves_file(db) -> None:
    import asyncio

    from itc_platform.process.router import upload_task_artifact

    session, admin, m1, _ = db
    definition = {
        "process_id": "upload_demo",
        "name": "上传流程",
        "nodes": [
            _node(
                "s1",
                "上传文件",
                artifacts=[
                    {"key": "spec", "name": "方案文件", "required": True, "kind": "file"}
                ],
                admission={
                    "require_artifacts": True,
                    "require_checks": False,
                    "require_approval": False,
                },
            ),
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "s1", "target": "end"}],
    }
    _publish(session, admin, definition)
    svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="upload_demo"
    )
    task = _todo(session, m1, "s1")

    class _FakeUpload:
        filename = "设计稿.txt"
        content_type = "text/plain"

        async def read(self) -> bytes:
            return b"hello-file"

    result = asyncio.run(
        upload_task_artifact(
            task_id=task.id,
            tenant_id="t1",
            spec_key="spec",
            file=_FakeUpload(),  # type: ignore[arg-type]
            current_user=m1,
            db=session,
        )
    )
    assert result["key"] == "spec"
    assert result["name"] == "方案文件"
    assert result["file_name"] == "设计稿.txt"
    assert result["kind"] == "file"
    assert result["size"] == 10
    stored = resolve_artifact_path(result["storage_path"])
    assert stored.is_file()
    assert stored.read_bytes() == b"hello-file"


def test_package_instance_requires_completed_instance(db) -> None:
    session, admin, _, _ = db
    definition = {
        "process_id": "not_done",
        "name": "未完成流程",
        "nodes": [
            _node("s1", "步骤"),
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "s1", "target": "end"}],
    }
    _publish(session, admin, definition)
    instance = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="not_done"
    )
    with pytest.raises(ValueError):
        package_instance(session, instance)
