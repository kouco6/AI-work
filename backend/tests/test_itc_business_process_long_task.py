from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

import app.db.models  # noqa: F401
import itc_platform.models  # noqa: F401
from app.db.models import ChatSession, HarnessTurnRecord, Tenant, User
from itc_platform.process import engine as svc
from itc_platform.process import executors
from itc_platform.process.models import BPEvent, BPInstance, BPTask, BPTaskRun
from itc_platform.process.schema import ProcessDefinition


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
    monkeypatch.setattr(
        "staffdeck_harness.runtime.jobs.enqueue_runtime_job",
        lambda *args, **kwargs: None,
    )
    engine = _engine()
    with Session(engine) as session:
        session.add(Tenant(id="t1", name="T1"))
        admin = User(
            tenant_id="t1", username="admin", display_name="Admin",
            role="admin", password_hash="x",
        )
        session.add(admin)
        session.commit()
        session.refresh(admin)
        yield session, admin


def _agent_definition() -> dict:
    return {
        "process_id": "long_task_flow",
        "name": "长任务流程",
        "start_form": [],
        "nodes": [
            {
                "node_id": "agent1",
                "type": "agent",
                "name": "数字员工阶段",
                "instruction": "生成交付文档并自检",
                "executor": {"mode": "agent_auto", "agent_id": "agent_demo", "instruction": ""},
                "form": [{"key": "summary", "label": "总结", "type": "text", "required": True}],
                "artifacts": [{"key": "doc", "name": "交付文档", "required": True, "kind": "text"}],
                "checks": [{"key": "passed", "label": "质量检查", "required": True}],
                "admission": {
                    "require_artifacts": True,
                    "require_checks": True,
                    "require_approval": False,
                },
            },
            {"node_id": "end", "type": "end", "name": "结束"},
        ],
        "edges": [{"source": "agent1", "target": "end"}],
        "start_node_id": "agent1",
    }


def _start_agent_task(db, admin) -> tuple[BPInstance, BPTask]:
    definition = ProcessDefinition.model_validate(_agent_definition())
    row = svc.create_definition(db, tenant_id="t1", user_id=admin.id, definition=definition)
    _, version, _ = svc.publish_version(db, tenant_id="t1", definition_id=row.id, user_id=admin.id)
    assert version.status == "published"
    instance = svc.start_instance(
        db, tenant_id="t1", user_id=admin.id, definition_key="long_task_flow", title="长任务实例"
    )
    task = db.exec(
        select(BPTask).where(BPTask.instance_id == instance.id, BPTask.node_id == "agent1")
    ).first()
    assert task is not None
    return instance, task


def _install_fake_loop(monkeypatch, responder):
    calls: list[str] = []

    class FakeAgentLoop:
        def __init__(self, _db):
            self.db = _db

        def handle_turn_stream(self, request):
            calls.append(request.message)
            reply = responder(request.message, len(calls))
            if reply.startswith("__error__:"):
                yield {
                    "event": "error",
                    "data": {"code": "LLM_ERROR", "message": reply.split(":", 1)[1]},
                }
                return
            yield {"event": "complete", "data": {"reply": reply}}

    monkeypatch.setattr("app.core.agent_loop.AgentLoop", FakeAgentLoop)
    return calls


def _final_reply(passed: bool = True, summary: str = "完成") -> str:
    return json.dumps(
        {
            "submission": {"summary": summary},
            "checks": {"passed": passed},
            "artifacts": [],
            "summary": summary,
        },
        ensure_ascii=False,
    )


def test_long_task_chunks_artifact_and_submits(db, monkeypatch) -> None:
    session, admin = db
    instance, task = _start_agent_task(session, admin)

    def responder(prompt: str, _index: int) -> str:
        if "最终汇总" in prompt:
            return _final_reply(passed=True)
        if "已写进度" in prompt:
            return "第二段内容</body></html>"
        return "<html><body>第一段内容"

    calls = _install_fake_loop(monkeypatch, responder)
    executors.run_agent_task(session, task)

    session.refresh(task)
    session.refresh(instance)
    assert task.status == "completed"
    assert instance.status == "completed"
    assert len(calls) == 3
    assert task.artifacts_json[0]["content"] == "<html><body>第一段内容第二段内容</body></html>"
    run = session.exec(select(BPTaskRun).where(BPTaskRun.task_id == task.id)).first()
    assert run is not None and run.status == "completed"
    assert run.state_json["artifacts"]["doc"]["chunks"] == 2
    event_types = [
        event.event_type
        for event in session.exec(
            select(BPEvent).where(BPEvent.task_id == task.id).order_by(BPEvent.id)
        ).all()
    ]
    assert event_types.count("agent_artifact_chunk") == 2
    assert "agent_artifact_completed" in event_types
    assert "agent_task_submitted" in event_types


def test_long_task_validation_failure_retries_with_repair(db, monkeypatch) -> None:
    session, admin = db
    _, task = _start_agent_task(session, admin)
    final_attempts = {"count": 0}

    def responder(prompt: str, _index: int) -> str:
        if "最终汇总" in prompt:
            final_attempts["count"] += 1
            if final_attempts["count"] == 1:
                return _final_reply(passed=False)
            assert "准入校验" in prompt
            return _final_reply(passed=True)
        if "已写进度" not in prompt:
            return "完整文档<!--ARTIFACT_DONE-->"
        raise AssertionError("应当一次性生成完整文档")

    _install_fake_loop(monkeypatch, responder)
    executors.run_agent_task(session, task)

    session.refresh(task)
    assert task.status == "completed", task.submission_json
    assert task.checks_json == {"passed": True}
    assert final_attempts["count"] == 2
    events = session.exec(
        select(BPEvent).where(BPEvent.task_id == task.id, BPEvent.event_type == "agent_validation_failed")
    ).all()
    assert len(events) == 1


def test_long_task_exhausted_model_failure_marks_waiting_input(db, monkeypatch) -> None:
    session, admin = db
    _, task = _start_agent_task(session, admin)

    def responder(prompt: str, _index: int) -> str:
        if "已写进度" not in prompt:
            return "第一段内容"
        return "__error__:模型输出达到上限"

    _install_fake_loop(monkeypatch, responder)
    executors.run_agent_task(session, task)

    session.refresh(task)
    assert task.status == "waiting_input"
    assert "生成失败" in task.submission_json["_error"]
    run = session.exec(select(BPTaskRun).where(BPTaskRun.task_id == task.id)).first()
    assert run is not None and run.status == "waiting_input"
    assert run.state_json["artifacts"]["doc"]["content"] == "第一段内容"
    waiting_events = session.exec(
        select(BPEvent).where(BPEvent.task_id == task.id, BPEvent.event_type == "agent_task_waiting_input")
    ).all()
    assert len(waiting_events) == 1


def test_long_task_resumes_from_checkpoint(db, monkeypatch) -> None:
    session, admin = db
    _, task = _start_agent_task(session, admin)

    def first_responder(prompt: str, _index: int) -> str:
        if "已写进度" not in prompt:
            return "开头部分"
        return "__error__:超时"

    _install_fake_loop(monkeypatch, first_responder)
    executors.run_agent_task(session, task)
    session.refresh(task)
    assert task.status == "waiting_input"

    def second_responder(prompt: str, _index: int) -> str:
        if "最终汇总" in prompt:
            return _final_reply(passed=True)
        assert "已写进度" in prompt
        assert "开头部分" in prompt
        return "续写部分<!--ARTIFACT_DONE-->"

    _install_fake_loop(monkeypatch, second_responder)
    session.refresh(task)
    executors.run_agent_task(session, task)

    session.refresh(task)
    assert task.status == "completed"
    assert task.artifacts_json[0]["content"] == "开头部分续写部分"
    resumed_events = session.exec(
        select(BPEvent).where(BPEvent.task_id == task.id, BPEvent.event_type == "agent_run_resumed")
    ).all()
    assert len(resumed_events) == 1


def test_runtime_status_aggregates_task_and_chat_sources(db) -> None:
    from app.api.agents import get_agents_runtime_status

    session, admin = db
    instance = BPInstance(
        tenant_id="t1",
        definition_id="def1",
        version_id="ver1",
        title="番茄流程",
        status="running",
        initiator_user_id=admin.id,
    )
    session.add(instance)
    session.commit()
    session.refresh(instance)

    running = BPTask(
        tenant_id="t1", instance_id=instance.id, node_id="n1", node_name="研发",
        execution_mode="agent", agent_id="agent_busy", status="running",
        started_at=datetime.utcnow(),
    )
    waiting = BPTask(
        tenant_id="t1", instance_id=instance.id, node_id="n2", node_name="测试",
        execution_mode="agent", agent_id="agent_wait", status="waiting_input",
    )
    chat_session = ChatSession(
        id="sess1", tenant_id="t1", user_id=admin.id, agent_id="agent_chat", status="active"
    )
    turn = HarnessTurnRecord(
        tenant_id="t1", session_id="sess1", client_turn_id="turn1", request_digest="d",
        status="started", lease_owner="test", lease_expires_at=datetime.utcnow() + timedelta(minutes=5),
    )
    session.add_all([running, waiting, chat_session, turn])
    session.commit()

    result = get_agents_runtime_status(tenant_id="t1", db=session, current_user=admin)
    agents = result["agents"]
    assert agents["agent_busy"]["busy"] is True
    assert agents["agent_busy"]["sources"] == ["task"]
    assert agents["agent_busy"]["current_title"] == "番茄流程 · 研发"
    assert agents["agent_wait"]["busy"] is False
    assert agents["agent_wait"]["status"] == "idle"
    assert agents["agent_wait"]["waiting_input_count"] == 1
    assert agents["agent_chat"]["busy"] is True
    assert agents["agent_chat"]["sources"] == ["chat"]
