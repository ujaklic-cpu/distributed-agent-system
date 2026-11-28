"""Regression tests for node-agent bugs NODE-1..NODE-5 (Docker-free)."""

import importlib.util
import json
import os
import stat
import time
from pathlib import Path
from threading import Lock

import pytest

from node_agent import docker_manager, heartbeat, lifecycle
from shared.schemas import ToolJobRequest, ToolLimits, ToolType

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def runner_module():
    spec = importlib.util.spec_from_file_location("common_runner_under_test", ROOT / "tool-images" / "common_runner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _setup_runner(monkeypatch, tmp_path, module, command):
    ws = tmp_path / "workspace"
    ws.mkdir()
    results = ws / ".tool-results"
    results.mkdir()
    monkeypatch.setattr(module, "WORKSPACE", ws)
    monkeypatch.setenv("TOOL_COMMAND", command)
    monkeypatch.setenv("TOOL_RESULT_PATH", str(results / "job-att.json"))
    monkeypatch.setenv("TOOL_NAME", "analysis")
    monkeypatch.setenv("TOOL_TIMEOUT_SECONDS", "10")
    return ws, results / "job-att.json"


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory permissions")
def test_node1_runner_writes_envelope_when_workspace_read_only(monkeypatch, tmp_path, runner_module):
    ws, result = _setup_runner(monkeypatch, tmp_path, runner_module, "python3 -c \"print('x'*70000)\"; exit 3")
    ws.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        rc = runner_module.run_tool()
    finally:
        ws.chmod(0o755)

    assert rc == 3
    payload = json.loads(result.read_text())
    assert payload["exit_code"] == 3
    assert payload["stdout_truncated"] is True
    assert "truncated" in payload["stdout"]
    assert payload["artifacts"] == []


def test_node4_full_log_artifact_listed_once(monkeypatch, tmp_path, runner_module):
    _, result = _setup_runner(monkeypatch, tmp_path, runner_module, "python3 -c \"print('x'*70000)\"")
    assert runner_module.run_tool() == 0

    payload = json.loads(result.read_text())
    paths = [artifact["path"] for artifact in payload["artifacts"]]
    assert paths == ["artifacts/tool-logs/analysis-job-att.stdout.log"]
    assert payload["stdout_truncated"] is True


def test_node2_runner_timeout_reported_as_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(docker_manager.settings, "node_workspace_root", str(tmp_path))
    monkeypatch.setattr(docker_manager.settings, "host_workspace_root", str(tmp_path))
    job = ToolJobRequest(
        task_id="t",
        tool=ToolType.shell,
        workspace_id="ws",
        command="sleep 999",
        attempt_id="a1",
        limits=ToolLimits(timeout_seconds=1),
    )

    class FakeContainer:
        def wait(self, timeout):
            path = tmp_path / "ws" / ".tool-results" / f"{job.job_id}-a1.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": "tool-result.v1",
                        "exit_code": 124,
                        "stdout": "",
                        "stderr": "",
                        "duration_ms": 1000,
                        "artifacts": [],
                        "error": {"code": "TOOL_TIMEOUT", "message": "tool command timed out", "details": {}},
                    }
                )
            )
            return {"StatusCode": 124}

        def remove(self, force=False):
            pass

        def kill(self):
            pass

    class FakeContainers:
        @staticmethod
        def run(**kwargs):
            return FakeContainer()

    class FakeClient:
        containers = FakeContainers()

    runner = docker_manager.DockerToolRunner.__new__(docker_manager.DockerToolRunner)
    runner.client = FakeClient()
    runner._containers = {}
    runner._canceled = set()
    runner._lock = Lock()

    result = runner.run(job)

    assert result.status == "timeout"
    assert result.exit_code == 124


def test_node3_drain_notification_uses_node_token(monkeypatch):
    monkeypatch.setattr(lifecycle.settings, "orchestrator_url", "http://orch")
    monkeypatch.setattr(lifecycle.settings, "cluster_token", "cluster-secret-AAAA")
    monkeypatch.setattr(lifecycle.settings, "node_tokens", "node-secret-BBBB,node-secret-CCCC")
    captured = []

    class Response:
        status_code = 200

    def fake_post(url, headers=None, timeout=None):
        captured.append((url, headers))
        return Response()

    monkeypatch.setattr(lifecycle.httpx, "post", fake_post)
    lifecycle.notify_orchestrator_drain(True)
    lifecycle.notify_orchestrator_drain(False)

    assert [url for url, _ in captured] == [
        f"http://orch/nodes/{lifecycle.settings.node_id}/drain",
        f"http://orch/nodes/{lifecycle.settings.node_id}/resume",
    ]
    assert all(headers == {"Authorization": "Bearer node-secret-BBBB"} for _, headers in captured)
    assert heartbeat.node_auth_token() == "node-secret-BBBB"


def test_node3_node_token_falls_back_to_cluster_token(monkeypatch):
    monkeypatch.setattr(heartbeat.settings, "cluster_token", "cluster-secret-AAAA")
    monkeypatch.setattr(heartbeat.settings, "node_tokens", "")
    assert heartbeat.node_auth_token() == "cluster-secret-AAAA"


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_node5_heartbeat_loop_restarts_after_stop(monkeypatch):
    monkeypatch.setattr(heartbeat.settings, "orchestrator_url", "http://orch")
    monkeypatch.setattr(heartbeat.settings, "heartbeat_interval_seconds", 1)
    calls = []
    monkeypatch.setattr(heartbeat, "register_once", lambda: calls.append("register"))
    monkeypatch.setattr(heartbeat, "send_heartbeat", lambda **kwargs: calls.append("hb"))
    try:
        heartbeat.start_heartbeat_loop(lambda: 0)
        assert _wait_for(lambda: "hb" in calls)
        heartbeat.stop_heartbeat_loop()
        time.sleep(0.05)
        calls.clear()

        heartbeat.start_heartbeat_loop(lambda: 0)
        assert _wait_for(lambda: calls[:2] == ["register", "hb"])
    finally:
        heartbeat.stop_heartbeat_loop()
