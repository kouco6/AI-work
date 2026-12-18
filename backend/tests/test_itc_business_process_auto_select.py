from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

import app.db.models  # noqa: F401
import itc_platform.models  # noqa: F401
from app.db.models import AgentProfile, ChatSession, TeamTask, Tenant, User
from itc_platform.process import engine as svc
from itc_platform.process import executors
from itc_platform.process.models import BPEvent, BPTask, BPTaskRun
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
            tenant_id="t1",
            username="admin",
            display_name="Admin",
            role="admin",
            password_hash="x",
        )
        session.add(admin)
        session.commit()
        session.refresh(admin)
        yield session, admin


def _add_agent(
    session: Session,
    agent_id: str,
    name: str,
    *,
    org_level: str = "employee",
    role_name: str = "专员",
    tags: list[str] | None = None,
    is_overall: bool = False,
    status: str = "active",
) -> AgentProfile:
    agent = AgentProfile(
        id=agent_id,
        tenant_id="t1",
        name=name,
        description=f"{name}的职责说明",
        is_overall=is_overall,
        status=status,
        metadata_json={
            "org_level": org_level,
            "role_name": role_name,
            "expertise_tags": tags or [],
        },
    )
    session.add(agent)
    session.commit()
    return agent


def _auto_definition(executor_overrides: dict | None = None) -> dict:
    executor = {
        "mode": "agent_auto",
        "selection_mode": "auto",
        "agent_id": "",
        "instruction": "",
        "max_subtasks": 5,
        "max_concurrency": 3,
    }
    if executor_overrides:
        executor.update(executor_overrides)
    return {
        "process_id": "auto_flow",
        "name": "自动选人流程",
        "start_form": [],
        "nodes": [
            {
                "node_id": "agent1",
                "type": "agent",
                "name": "市场方案撰写",
                "instruction": "撰写市场推广文案与数据支持材料",
                "executor": executor,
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


def _start_auto_task(session: Session, admin: User, executor_overrides: dict | None = None) -> BPTask:
    definition = ProcessDefinition.model_validate(_auto_definition(executor_overrides))
    row = svc.create_definition(session, tenant_id="t1", user_id=admin.id, definition=definition)
    _, version, _ = svc.publish_version(
        session, tenant_id="t1", definition_id=row.id, user_id=admin.id
    )
    assert version.status == "published"
    instance = svc.start_instance(
        session, tenant_id="t1", user_id=admin.id, definition_key="auto_flow", title="自动选人实例"
    )
    task = session.exec(
        select(BPTask).where(BPTask.instance_id == instance.id, BPTask.node_id == "agent1")
    ).first()
    assert task is not None
    return task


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


def _install_fake_loop(monkeypatch, responder):
    calls: list[dict] = []

    class FakeAgentLoop:
        def __init__(self, _db):
            self.db = _db

        def handle_turn_stream(self, request):
            calls.append({"prompt": request.message, "agent_id": request.agent_id})
            reply = responder(request.message, len(calls), request.agent_id)
            if reply.startswith("__error__:"):
                yield {
                    "event": "error",
                    "data": {"code": "LLM_ERROR", "message": reply.split(":", 1)[1]},
                }
                return
            yield {"event": "complete", "data": {"reply": reply}}

    monkeypatch.setattr("app.core.agent_loop.AgentLoop", FakeAgentLoop)
    return calls


def _plan_reply(subtasks: list[dict], reasoning: str = "按专长分工") -> str:
    return json.dumps({"reasoning": reasoning, "subtasks": subtasks}, ensure_ascii=False)


def _setup_team(session: Session) -> None:
    _add_agent(
        session,
        "agent_strategist",
        "军师小智",
        org_level="strategist",
        role_name="协调军师",
        tags=["统筹", "市场"],
    )
    _add_agent(session, "agent_copy", "文案专员", role_name="文案", tags=["文案", "市场"])
    _add_agent(session, "agent_data", "数据专员", role_name="数据分析", tags=["数据", "市场"])
    _add_agent(
        session,
        "agent_overall",
        "开放广场",
        org_level="overall",
        role_name="开放广场",
        tags=["市场"],
        is_overall=True,
    )


def _base_responder(plan_calls: dict):
    def responder(prompt: str, _index: int, agent_id: str | None) -> str:
        if "规划任务拆解并指派" in prompt or "重新规划剩余子任务" in prompt:
            plan_calls["count"] = plan_calls.get("count", 0) + 1
            if "重新规划剩余子任务" in prompt:
                return plan_calls.get(
                    "replan",
                    _plan_reply(
                        [
                            {
                                "title": "补充文案缺口",
                                "instruction": "补充撰写未完成的文案部分",
                                "boundary": "只负责补写文案缺口",
                                "acceptance": "给出可汇总的补充文案",
                                "agent_id": "agent_copy",
                            }
                        ],
                        "改用文案专员补位",
                    ),
                )
            return plan_calls.get("plan", _plan_reply([
                {
                    "title": "撰写推广文案",
                    "instruction": "撰写主推广文案",
                    "boundary": "只负责文案，不负责数据",
                    "acceptance": "文案完整可发布",
                    "agent_id": "agent_copy",
                },
                {
                    "title": "整理市场数据",
                    "instruction": "整理市场数据支撑材料",
                    "boundary": "只负责数据，不负责文案",
                    "acceptance": "数据准确带结论",
                    "agent_id": "agent_data",
                },
            ]))
        if "受军师指派完成业务流程阶段" in prompt:
            if "撰写推广文案" in prompt or "补充文案缺口" in prompt:
                return "这是完整的推广文案成果"
            if "整理市场数据" in prompt:
                return "这是市场数据支撑成果"
            return "子任务成果"
        if "请汇总业务流程阶段" in prompt:
            return "军师聚合：已完成文案与数据成果，并标注缺口。"
        if "【本次产出物】" in prompt:
            return "最终交付文档<!--ARTIFACT_DONE-->"
        if "最终汇总与校验" in prompt:
            return _final_reply(passed=True)
        raise AssertionError(f"unexpected prompt: {prompt[:120]}")
    return responder


def test_schema_auto_selection_validation() -> None:
    data = _auto_definition()
    parsed = ProcessDefinition.model_validate(data)
    assert parsed.nodes[0].executor.selection_mode == "auto"
    assert parsed.nodes[0].executor.agent_id == ""

    fixed_empty = _auto_definition({"selection_mode": "fixed", "agent_id": ""})
    with pytest.raises(ValidationError):
        ProcessDefinition.model_validate(fixed_empty)

    sop_auto = _auto_definition({"mode": "sop_session", "selection_mode": "auto", "sop_skill_id": "s1"})
    with pytest.raises(ValidationError):
        ProcessDefinition.model_validate(sop_auto)


def test_agent_load_counts_process_team_and_running_chats(db) -> None:
    session, admin = db
    _setup_team(session)
    _start_auto_task(session, admin)
    session.add(
        TeamTask(
            team_id="team1",
            tenant_id="t1",
            title="团队任务",
            status="in_progress",
            assignee_agent_id="agent_copy",
        )
    )
    session.add(
        ChatSession(
            id="sess_running",
            tenant_id="t1",
            user_id=admin.id,
            agent_id="agent_data",
            status="running",
        )
    )
    session.commit()
    load = executors._agent_load(session, "t1")
    assert load.get("agent_copy", 0) >= 1
    assert load.get("agent_data", 0) >= 1


def test_auto_selection_plans_parallel_subtasks_and_aggregates(db, monkeypatch) -> None:
    session, admin = db
    _setup_team(session)
    task = _start_auto_task(session, admin)
    plan_calls: dict = {}
    calls = _install_fake_loop(monkeypatch, _base_responder(plan_calls))

    executors.run_agent_task(session, task)

    session.refresh(task)
    assert task.status == "completed", task.submission_json
    assert task.agent_id == "agent_strategist"
    assert task.artifacts_json[0]["content"] == "最终交付文档"

    run = session.exec(select(BPTaskRun).where(BPTaskRun.task_id == task.id)).first()
    assert run is not None and run.status == "completed"
    orch = run.state_json["orchestration"]
    assert orch["status"] == "done"
    assert orch["strategist"]["agent_id"] == "agent_strategist"
    assert [row["agent_id"] for row in orch["candidates"]] == ["agent_copy", "agent_data"]
    assert len(orch["subtasks"]) == 2
    assert all(item["status"] == "completed" for item in orch["subtasks"])
    assert "军师聚合" in orch["aggregation"]

    member_calls = [c for c in calls if "受军师指派完成业务流程阶段" in c["prompt"]]
    assert {c["agent_id"] for c in member_calls} == {"agent_copy", "agent_data"}
    planner_calls = [c for c in calls if "规划任务拆解并指派" in c["prompt"]]
    assert planner_calls and all(c["agent_id"] == "agent_strategist" for c in planner_calls)
    artifact_call = next(c for c in calls if "【本次产出物】" in c["prompt"])
    assert artifact_call["agent_id"] == "agent_strategist"
    assert "【军师协作结果】" in artifact_call["prompt"]
    assert "推广文案成果" in artifact_call["prompt"]
    final_call = next(c for c in calls if "最终汇总与校验" in c["prompt"])
    assert "【军师协作结果】" in final_call["prompt"]

    event_types = [
        event.event_type
        for event in session.exec(
            select(BPEvent).where(BPEvent.task_id == task.id).order_by(BPEvent.id)
        ).all()
    ]
    assert "agent_selection_resolved" in event_types
    assert "agent_orchestration_plan_ready" in event_types
    assert event_types.count("agent_subtask_started") == 2
    assert event_types.count("agent_subtask_finished") == 2
    assert "agent_aggregation_finished" in event_types
    assert "agent_task_submitted" in event_types

    sessions = session.exec(select(ChatSession).where(ChatSession.tenant_id == "t1")).all()
    worker_sessions = {row.agent_id for row in sessions if row.agent_id in {"agent_copy", "agent_data"}}
    assert worker_sessions == {"agent_copy", "agent_data"}


def test_plan_validation_retries_on_invalid_agent_or_limits(db, monkeypatch) -> None:
    session, admin = db
    _setup_team(session)
    task = _start_auto_task(session, admin)
    attempts = {"plan": 0}

    def responder(prompt: str, _index: int, _agent_id: str | None) -> str:
        if "规划任务拆解并指派" in prompt:
            attempts["plan"] += 1
            if attempts["plan"] == 1:
                return _plan_reply([
                    {
                        "title": "越界指派",
                        "instruction": "指派给候选池外的员工",
                        "boundary": "无",
                        "acceptance": "无",
                        "agent_id": "agent_overall",
                    }
                ])
            assert "候选池外" in prompt
            return _plan_reply([
                {
                    "title": "撰写推广文案",
                    "instruction": "撰写主推广文案",
                    "boundary": "只负责文案",
                    "acceptance": "文案完整",
                    "agent_id": "agent_copy",
                }
            ])
        if "受军师指派完成业务流程阶段" in prompt:
            return "文案成果"
        if "请汇总业务流程阶段" in prompt:
            return "聚合完成"
        if "【本次产出物】" in prompt:
            return "交付文档<!--ARTIFACT_DONE-->"
        if "最终汇总与校验" in prompt:
            return _final_reply(passed=True)
        raise AssertionError(prompt[:120])

    _install_fake_loop(monkeypatch, responder)
    executors.run_agent_task(session, task)
    session.refresh(task)
    assert task.status == "completed", task.submission_json
    assert attempts["plan"] == 2


def test_plan_fallback_single_candidate_completes(db, monkeypatch) -> None:
    session, admin = db
    _setup_team(session)
    task = _start_auto_task(session, admin, {"max_subtasks": 1})

    def responder(prompt: str, _index: int, _agent_id: str | None) -> str:
        if "规划任务拆解并指派" in prompt:
            return _plan_reply([
                {
                    "title": "任务一",
                    "instruction": "做任务一",
                    "boundary": "一",
                    "acceptance": "一",
                    "agent_id": "agent_copy",
                },
                {
                    "title": "任务二",
                    "instruction": "做任务二",
                    "boundary": "二",
                    "acceptance": "二",
                    "agent_id": "agent_data",
                },
            ])
        if "【本次产出物】" in prompt:
            return "单员工交付文档<!--ARTIFACT_DONE-->"
        if "最终汇总与校验" in prompt:
            return _final_reply(passed=True)
        raise AssertionError(prompt[:120])

    _install_fake_loop(monkeypatch, responder)
    executors.run_agent_task(session, task)
    session.refresh(task)
    assert task.status == "completed", task.submission_json
    assert task.agent_id == "agent_copy"
    run = session.exec(select(BPTaskRun).where(BPTaskRun.task_id == task.id)).first()
    assert run.state_json["orchestration"]["status"] == "fallback"
    events = session.exec(
        select(BPEvent).where(BPEvent.task_id == task.id, BPEvent.event_type == "agent_selection_fallback")
    ).all()
    assert len(events) == 1


def test_subtask_retry_and_replan_once(db, monkeypatch) -> None:
    session, admin = db
    _setup_team(session)
    task = _start_auto_task(session, admin)
    plan_calls: dict = {}
    failures = {"copy": 0}

    def responder(prompt: str, index: int, agent_id: str | None) -> str:
        if "受军师指派完成业务流程阶段" in prompt and "撰写推广文案" in prompt:
            failures["copy"] += 1
            return "__error__:文案模型超时"
        if "受军师指派完成业务流程阶段" in prompt and "补充文案缺口" in prompt:
            assert "未完成" in prompt or "补充" in prompt
            return "补充文案成果"
        if "请汇总业务流程阶段" in prompt:
            assert "未完成" in prompt
            return "聚合说明：数据完成，文案经重规划补齐。"
        return _base_responder(plan_calls)(prompt, index, agent_id)

    calls = _install_fake_loop(monkeypatch, responder)
    executors.run_agent_task(session, task)
    session.refresh(task)
    assert task.status == "completed", task.submission_json
    assert failures["copy"] == 2

    run = session.exec(select(BPTaskRun).where(BPTaskRun.task_id == task.id)).first()
    orch = run.state_json["orchestration"]
    assert orch["replan"]["status"] == "completed"
    assert len(orch["subtasks"]) == 3
    statuses = {(item["title"], item["status"]) for item in orch["subtasks"]}
    assert ("撰写推广文案", "failed") in statuses
    assert ("补充文案缺口", "completed") in statuses
    event_types = [
        event.event_type
        for event in session.exec(
            select(BPEvent).where(BPEvent.task_id == task.id).order_by(BPEvent.id)
        ).all()
    ]
    assert "agent_subtask_retry" in event_types
    assert "agent_subtask_failed" in event_types
    assert "agent_replan_started" in event_types
    assert "agent_replan_finished" in event_types
    replan_calls = [c for c in calls if "重新规划剩余子任务" in c["prompt"]]
    assert len(replan_calls) == 1
    assert replan_calls[0]["agent_id"] == "agent_strategist"


def test_auto_selection_uses_fallback_when_no_strategist(db, monkeypatch) -> None:
    session, admin = db
    _add_agent(session, "agent_fallback", "兜底专员", role_name="专员", tags=["文案"])
    task = _start_auto_task(session, admin, {"fallback_agent_id": "agent_fallback"})
    calls = _install_fake_loop(
        monkeypatch,
        lambda prompt, _index, _agent_id: (
            "交付文档<!--ARTIFACT_DONE-->" if "【本次产出物】" in prompt else _final_reply()
        ),
    )
    executors.run_agent_task(session, task)
    session.refresh(task)
    assert task.status == "completed", task.submission_json
    assert task.agent_id == "agent_fallback"
    assert all(call["agent_id"] == "agent_fallback" for call in calls)
    events = session.exec(
        select(BPEvent).where(BPEvent.task_id == task.id, BPEvent.event_type == "agent_selection_fallback")
    ).all()
    assert len(events) == 1
    assert "未找到在岗军师" in events[0].payload_json["detail"]


def test_auto_selection_waits_for_input_without_resources(db) -> None:
    session, admin = db
    _add_agent(session, "agent_copy", "文案专员", role_name="文案", tags=["文案"])
    task = _start_auto_task(session, admin)
    executors.run_agent_task(session, task)
    session.refresh(task)
    assert task.status == "waiting_input"
    error = task.submission_json["_error"]
    assert "自动选择数字员工失败" in error
    assert "未找到在岗军师" in error
    assert "未配置兜底数字员工" in error
    events = [
        event.event_type
        for event in session.exec(
            select(BPEvent).where(BPEvent.task_id == task.id).order_by(BPEvent.id)
        ).all()
    ]
    assert "agent_selection_failed" in events
    assert "agent_task_waiting_input" in events


def test_candidate_filtering_by_whitelist_and_roles(db) -> None:
    session, admin = db
    _setup_team(session)
    _add_agent(session, "agent_design", "设计专员", role_name="视觉设计", tags=["设计"])
    task = _start_auto_task(session, admin)

    # Directly exercise resource selection with whitelist / role narrowing.
    definition = ProcessDefinition.model_validate(_auto_definition())
    node = definition.node_map()["agent1"]
    resources = executors._select_auto_resources(
        session, task, node, node.executor.model_copy(update={"candidate_roles": ["设计"]})
    )
    assert [row["agent_id"] for row in resources["candidates"]] == ["agent_design"]
    assert resources["strategist"]["agent_id"] == "agent_strategist"

    resources = executors._select_auto_resources(
        session,
        task,
        node,
        node.executor.model_copy(update={"candidate_agent_ids": ["agent_data", "agent_design"]}),
    )
    assert [row["agent_id"] for row in resources["candidates"]] == ["agent_data", "agent_design"]
    assert all(row["agent_id"] != "agent_overall" for row in resources["candidates"])
