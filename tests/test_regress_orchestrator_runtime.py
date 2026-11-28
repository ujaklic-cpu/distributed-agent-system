"""Regression tests for orchestrator runtime bugs.

Covers: sticky cancel (runner stops and never overwrites ``canceled``), cancel
releasing node capacity and workspace locks, lost-job requeue skipping terminal
tasks, malformed optimizer scores, aborted agent loops, contradictory final-check
output, and fractional-string routing scores.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import orchestrator.app as app_mod
from orchestrator import db, registry, state_machine, worker
from orchestrator.db import Base, JobRecord, NodeRecord, TaskRecord, WorkspaceLockRecord
from orchestrator.routing import clamp_score, route_subtask
from shared import messages
from shared.schemas import (
    AgentChatResponse,
    AgentJobResult,
    AgentRole,
    TaskMode,
    ToolJobResult,
    ToolRequest,
)


class FakeQueue:
    def __init__(self) -> None:
        self.items: list[str] = []

    def enqueue(self, task_id, priority=5):
        self.items.append(task_id)


class FakeModel:
    def __init__(self, responder) -> None:
        self.responder = responder
        self.calls = 0

    def run_agent(self, req, base_url=None):
        self.calls += 1
        response = self.responder(req)
        if isinstance(response, str):
            response = AgentChatResponse(content=response)
        return AgentJobResult(
            job_id=req.job_id,
            attempt_id=req.attempt_id,
            generation=req.generation,
            node_id="node-1",
            status="ok",
            response=response,
            duration_ms=1,
        )


class FakeTools:
    def run_tool(self, job, base_url=None):
        return ToolJobResult(
            job_id=job.job_id,
            attempt_id=job.attempt_id,
            generation=job.generation,
            node_id="node-1",
            status="ok",
            exit_code=0,
            duration_ms=1,
        )


def _prompt_kind(req) -> str:
    system = req.messages[0].content
    for name in (
        "SMART_PLANNING_PROMPT",
        "EVALUATOR_PROMPT",
        "OPTIMIZER_PROMPT",
        "FINAL_CHECK_PROMPT",
        "SMART_REVIEW_PROMPT",
        "WORKER_PROMPT",
    ):
        if system == getattr(messages, name):
            return name
    return "?"


@pytest.fixture
def Session(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'runtime.db'}")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    for module in (db, registry, state_machine, app_mod, worker):
        monkeypatch.setattr(module, "SessionLocal", session_factory)
    monkeypatch.setattr(app_mod, "queue", FakeQueue())
    monkeypatch.setattr(worker, "queue", FakeQueue())
    monkeypatch.setattr(
        app_mod.httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network disabled in tests"))
    )
    monkeypatch.setattr(state_machine, "collect_workspace_artifacts", lambda task_id, ws: [])
    with session_factory() as session:
        session.add(
            NodeRecord(
                id="node-1",
                hostname="n",
                base_url="",
                status="healthy",
                cpu_total=16,
                cpu_free=16,
                ram_total_gb=64,
                ram_free_gb=64,
                gpu_json=json.dumps([{"id": "g0", "vram_gb_free": 24}]),
                capabilities_json=json.dumps(["smart_agent", "code_worker", "fast_worker", "tool_shell", "cpu_worker"]),
                supported_tools_json=json.dumps(["shell"]),
                docker_available=1,
                loaded_models_json="[]",
                last_heartbeat=datetime.now(UTC),
            )
        )
        session.add(
            TaskRecord(
                id="task-1", goal="g", status="queued", workspace_id="ws1", mode="normal", correlation_id="task-1"
            )
        )
        session.commit()
    return session_factory


def _happy_responder(overrides: dict[str, str] | None = None):
    defaults = {
        "SMART_PLANNING_PROMPT": json.dumps(
            {"subtasks": [{"id": "T1", "description": "answer", "difficulty": 8, "risk": 2, "executor": "smart_agent"}]}
        ),
        "WORKER_PROMPT": '{"success": true, "summary": "done"}',
        "SMART_REVIEW_PROMPT": '{"passed": true, "score": 90}',
        "EVALUATOR_PROMPT": '{"passed": true, "score": 90}',
        "OPTIMIZER_PROMPT": '{"changed": false, "score_after": 90, "summary": "fine"}',
        "FINAL_CHECK_PROMPT": '{"passed": true, "status": "passed"}',
    }
    defaults.update(overrides or {})
    return lambda req: defaults.get(_prompt_kind(req), "{}")


# --- cancel is sticky and stops the runner (orch-core F1) --------------------------------


def test_cancel_during_inflight_job_stays_canceled_and_stops_runner(Session):
    canceled: dict[str, str] = {}
    base = _happy_responder()

    def responder(req):
        if not canceled:
            canceled["status"] = app_mod.cancel_task_v1("task-1").status.value
        return base(req)

    runner = state_machine.TaskRunner()
    runner.model_client = FakeModel(responder)
    runner.run_task("task-1")

    assert canceled["status"] == "canceled"
    with Session() as session:
        task = session.get(TaskRecord, "task-1")
        assert task.status == "canceled"
        assert task.error_code == "TASK_CANCELED"
        # The runner stopped: only the in-flight planning job was ever created.
        assert session.query(JobRecord).filter(JobRecord.task_id == "task-1").count() == 1
    assert runner.model_client.calls == 1


def test_cancel_between_jobs_is_not_overwritten_by_next_phase(Session):
    base = _happy_responder()

    def responder(req):
        if _prompt_kind(req) == "WORKER_PROMPT":
            # Cancel lands after the worker job finished, before evaluation starts.
            with Session() as session:
                task = session.get(TaskRecord, "task-1")
                task.status = "canceled"
                task.error_code = "TASK_CANCELED"
                session.commit()
        return base(req)

    runner = state_machine.TaskRunner()
    runner.model_client = FakeModel(responder)
    runner.run_task("task-1")

    with Session() as session:
        task = session.get(TaskRecord, "task-1")
        assert task.status == "canceled"
        assert task.error_code == "TASK_CANCELED"
        kinds = {job.job_type for job in session.query(JobRecord).all()}
    assert "smart_evaluation" not in kinds


def test_finish_task_as_failed_does_not_overwrite_terminal_status(Session):
    with Session() as session:
        session.get(TaskRecord, "task-1").status = "canceled"
        session.commit()
    state_machine._finish_task_as_failed("task-1", "boom", "TASK_UNHANDLED_EXCEPTION")
    with Session() as session:
        assert session.get(TaskRecord, "task-1").status == "canceled"


# --- cancel releases node capacity (orch-core F2 / orch-api ORCH-1) ----------------------


_FULL_NODE = registry.JobRequirements("cpu_worker", min_cpu_cores=16, min_ram_gb=8, required_capability="cpu_worker")


class _FakeCancelResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300


class _FakeCancelClient:
    def __init__(self, status_code: int, calls: list[str]) -> None:
        self.status_code = status_code
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None):
        self.calls.append(url)
        return _FakeCancelResponse(self.status_code)


def _reserve_running_job_with_lock(Session) -> str:
    with Session() as session:
        session.get(NodeRecord, "node-1").base_url = "http://node-1.invalid:8090"
        session.commit()
    job_id, node = registry.create_reserved_job("task-1", _FULL_NODE)
    assert node is not None
    assert registry.acquire_workspace_lock("ws1", "write", job_id)
    return job_id


def _assert_node_released(Session, job_id: str) -> None:
    with Session() as session:
        node_row = session.get(NodeRecord, "node-1")
        job = session.get(JobRecord, job_id)
        assert job.status == "lost"
        assert job.error_code == "TASK_CANCELED"
        assert node_row.running_jobs == 0
        assert node_row.reserved_cpu_cores == 0
        assert node_row.reserved_ram_gb == 0
        assert json.loads(node_row.reserved_vram_json or "{}") == {}
        assert session.query(WorkspaceLockRecord).count() == 0


def test_cancel_confirmed_by_node_releases_reservation_running_slot_and_workspace_lock(Session, monkeypatch):
    job_id = _reserve_running_job_with_lock(Session)
    calls: list[str] = []
    monkeypatch.setattr(app_mod.httpx, "Client", lambda *a, **k: _FakeCancelClient(200, calls))

    app_mod.cancel_task_v1("task-1")

    assert calls == [f"http://node-1.invalid:8090/jobs/{job_id}/cancel"]
    _assert_node_released(Session, job_id)
    # Capacity is usable again for new work, and a second release is a no-op.
    assert registry.release_canceled_job(job_id) is False
    _, node2 = registry.create_reserved_job("task-other", _FULL_NODE)
    assert node2 is not None
    with Session() as session:
        assert session.get(NodeRecord, "node-1").running_jobs == 1


@pytest.mark.parametrize("status_code", [None, 503])
def test_unconfirmed_cancel_keeps_capacity_until_late_result_is_rejected(Session, monkeypatch, status_code):
    job_id = _reserve_running_job_with_lock(Session)
    if status_code is not None:
        monkeypatch.setattr(app_mod.httpx, "Client", lambda *a, **k: _FakeCancelClient(status_code, []))

    app_mod.cancel_task_v1("task-1")

    # The node may still be running the container: nothing is handed out yet.
    with Session() as session:
        assert session.get(NodeRecord, "node-1").running_jobs == 1
        assert session.query(WorkspaceLockRecord).count() == 1
    assert registry.create_reserved_job("task-other", _FULL_NODE)[1] is None
    assert not registry.acquire_workspace_lock("ws1", "write", "job-other")

    # The late node result is rejected and the runner stops; capacity returns exactly once.
    late = ToolJobResult(job_id=job_id, node_id="node-1", status="ok", exit_code=0, duration_ms=1)
    with pytest.raises(state_machine.TaskCanceled):
        state_machine._finish_job_or_raise(job_id, late, "done", "task-1", "tool")
    _assert_node_released(Session, job_id)
    assert registry.release_canceled_job(job_id) is False


# --- lost-job requeue respects terminal statuses (orch-api ORCH-2) -----------------------


@pytest.mark.parametrize("status", ["canceled", "verified", "unverified", "completed"])
def test_requeue_lost_jobs_skips_terminal_tasks(Session, status):
    with Session() as session:
        session.get(TaskRecord, "task-1").status = status
        session.add(
            JobRecord(
                id="job-x",
                task_id="task-1",
                job_type="tool",
                status="running",
                assigned_node_id="node-1",
                lease_expires_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        session.commit()

    worker.requeue_lost_jobs()

    with Session() as session:
        assert session.get(TaskRecord, "task-1").status == status
        assert session.get(JobRecord, "job-x").status == "lost"
    assert worker.queue.items == []


@pytest.mark.parametrize("status", ["verified", "unverified", "completed"])
def test_run_task_skips_all_terminal_statuses(Session, status):
    with Session() as session:
        session.get(TaskRecord, "task-1").status = status
        session.commit()
    runner = state_machine.TaskRunner()
    runner.model_client = FakeModel(_happy_responder())
    runner.run_task("task-1")
    assert runner.model_client.calls == 0
    with Session() as session:
        assert session.get(TaskRecord, "task-1").status == status


# --- malformed scores do not crash the task (orch-core F3) -------------------------------


@pytest.mark.parametrize("score_after", ['"high"', '"90%"', "[1]"])
def test_non_numeric_optimizer_score_does_not_fail_task(Session, score_after):
    runner = state_machine.TaskRunner()
    runner.model_client = FakeModel(
        _happy_responder({"OPTIMIZER_PROMPT": f'{{"changed": false, "score_after": {score_after}, "summary": "s"}}'})
    )
    runner.run_task("task-1")
    with Session() as session:
        task = session.get(TaskRecord, "task-1")
        assert task.status == "done", (task.status, task.error)


def test_non_numeric_evaluator_score_does_not_fail_task(Session):
    runner = state_machine.TaskRunner()
    runner.model_client = FakeModel(_happy_responder({"EVALUATOR_PROMPT": '{"passed": true, "score": "great"}'}))
    runner.run_task("task-1")
    with Session() as session:
        task = session.get(TaskRecord, "task-1")
        assert task.status == "done", (task.status, task.error)


# --- aborted agent loop is not success (orch-core F4) ------------------------------------


def _subtask_plan():
    return state_machine.SubtaskPlan(
        id="T1", description="d", difficulty=8, risk=2, executor=AgentRole.smart_agent, success_condition="c"
    )


def _run_agent_subtask(steps):
    calls = {"n": 0}

    def responder(req):
        index = min(calls["n"], len(steps) - 1)
        calls["n"] += 1
        return steps[index]

    runner = state_machine.TaskRunner()
    runner.model_client = FakeModel(responder)
    runner.tool_client = FakeTools()
    return runner._run_agent_subtask("task-1", "g", "ws1", TaskMode.normal, _subtask_plan(), AgentRole.smart_agent)


def _tool_step(*commands):
    return AgentChatResponse(
        content="tools",
        tool_requests=[ToolRequest(tool="shell", args={"command": c}, reason="r") for c in commands],
    )


def test_agent_requesting_too_many_tools_after_success_is_failure(Session, monkeypatch):
    monkeypatch.setattr(state_machine, "acquire_workspace_lock", lambda *a, **k: True)
    result = _run_agent_subtask([_tool_step("ls"), _tool_step(*[f"echo {i}" for i in range(10)])])
    assert result["content"] == "Agent requested too many tools in one step."
    assert result["success"] is False


def test_agent_step_limit_exhaustion_is_failure(Session, monkeypatch):
    monkeypatch.setattr(state_machine, "acquire_workspace_lock", lambda *a, **k: True)
    monkeypatch.setattr(state_machine.settings, "max_agent_steps", 2)
    result = _run_agent_subtask([_tool_step("ls"), _tool_step("pwd")])
    assert result["success"] is False


def test_agent_finishing_normally_after_tools_is_success(Session, monkeypatch):
    monkeypatch.setattr(state_machine, "acquire_workspace_lock", lambda *a, **k: True)
    result = _run_agent_subtask([_tool_step("ls"), AgentChatResponse(content='{"success": true}')])
    assert result["success"] is True


# --- contradictory final check is never a pass (orch-core F5) ----------------------------


@pytest.mark.parametrize(
    "output, expected",
    [
        ('{"passed": false, "status": "passed"}', ("unverified", None)),
        ('{"passed": true, "status": "failed"}', ("unverified", None)),
        ('{"passed": true, "status": "unverified"}', ("unverified", None)),
        ('{"passed": true, "status": "passed"}', ("passed", True)),
        ('{"passed": true}', ("passed", True)),
        ('{"status": "passed"}', ("passed", True)),
        ('{"passed": false}', ("failed", False)),
    ],
)
def test_final_check_normalization(Session, output, expected):
    runner = state_machine.TaskRunner()
    runner.model_client = FakeModel(lambda req: output)
    verdict = runner._final_check("task-1", "g", "ws1", TaskMode.normal, "result", [], {}, [])
    assert (verdict["status"], verdict["passed"]) == expected
    assert verdict["verified"] is expected[1]


# --- fractional-string scores (orch-core F6) ---------------------------------------------


@pytest.mark.parametrize("value, expected", [("8.5", 8), (8.5, 8), ("8", 8), (" 9 ", 9), ("nan", 5), (None, 5)])
def test_clamp_score_parses_fractional_strings(value, expected):
    assert clamp_score(value, 5) == expected


def test_fractional_string_risk_routes_to_smart_agent():
    decision = route_subtask(
        requested_executor=AgentRole.code_worker,
        difficulty=5,
        risk=clamp_score("8.5", 5),
        description="edit file",
    )
    assert decision.executor == AgentRole.smart_agent
