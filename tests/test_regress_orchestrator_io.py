from __future__ import annotations

import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from orchestrator import artifacts, verification
from orchestrator.config import settings

REPO_ROOT = Path(__file__).resolve().parents[1]


def _artifact_env(tmp_path, monkeypatch):
    ws_root = tmp_path / "workspaces"
    store = tmp_path / "store"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("host-only data")
    ws = ws_root / "ws1"
    ws.mkdir(parents=True)
    monkeypatch.setattr(artifacts.settings, "orchestrator_workspace_root", str(ws_root))
    monkeypatch.setattr(artifacts.settings, "artifact_storage_root", str(store))
    return ws, store, outside


def test_symlinked_output_dir_is_not_collected(tmp_path, monkeypatch):
    ws, store, outside = _artifact_env(tmp_path, monkeypatch)
    os.symlink(outside, ws / "output")

    records = artifacts.collect_workspace_artifacts("task-1", "ws1")

    assert records == []
    assert not list(store.rglob("secret.txt"))


def test_symlinked_artifacts_dir_is_not_collected(tmp_path, monkeypatch):
    ws, store, outside = _artifact_env(tmp_path, monkeypatch)
    (ws / "output").mkdir()
    (ws / "output" / "real.txt").write_text("ok")
    os.symlink(outside, ws / "artifacts")

    records = artifacts.collect_workspace_artifacts("task-1", "ws1")

    assert [r["name"] for r in records] == ["output/real.txt"]
    assert not list(store.rglob("secret.txt"))


def test_workspace_id_escaping_root_is_rejected(tmp_path, monkeypatch):
    _artifact_env(tmp_path, monkeypatch)
    (tmp_path / "outside" / "output").mkdir()
    (tmp_path / "outside" / "output" / "secret.txt").write_text("host-only data")

    with pytest.raises(ValueError):
        artifacts.collect_workspace_artifacts("task-1", "../outside")


def test_command_verifier_timeout_returns_failed_result(tmp_path, monkeypatch):
    monkeypatch.setattr(verification.settings, "orchestrator_workspace_root", str(tmp_path))
    (tmp_path / "ws").mkdir()

    result = verification.verify(
        {"type": "command_exit_zero", "command": "sleep 5", "timeout_seconds": 1}, workspace_id="ws"
    )

    assert result.passed is False
    assert result.status == "failed"
    assert result.exit_code is None
    assert "timed out" in result.details


def test_command_verifier_missing_workspace_returns_failed_result(tmp_path, monkeypatch):
    monkeypatch.setattr(verification.settings, "orchestrator_workspace_root", str(tmp_path))

    summary = verification.verify_all([{"type": "command_exit_zero", "command": "true"}], workspace_id="missing")

    assert summary["status"] == "failed"


def test_alembic_upgrade_head_on_fresh_sqlite(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    # env.py reads the URL from settings; no ini file so logging config is untouched.
    monkeypatch.setattr(settings, "database_url", url)
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "orchestrator" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "head")

    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            version = conn.execute(sa.text("select version_num from alembic_version")).scalar_one()
        columns = {c["name"] for c in sa.inspect(engine).get_columns("nodes")}
    finally:
        engine.dispose()
    assert version == "0008_step617_deployment_readiness"
    assert "protocol_version" in columns


def test_alembic_offline_sql_generation_through_0008(tmp_path, monkeypatch, capsys):
    url = f"sqlite:///{tmp_path / 'offline.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "orchestrator" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0005_memory_system:0008_step617_deployment_readiness", sql=True)

    assert "protocol_version" in capsys.readouterr().out
