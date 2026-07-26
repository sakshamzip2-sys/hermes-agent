"""Dispatcher integration tests for the ADR-0005 control-plane adapter."""

from __future__ import annotations

import subprocess
import sys

import pytest

from hermes_cli import control_plane_dispatch, kanban_db, run_ledger


def _task(*, skill: str, workspace_kind: str = "dir", branch_name: str | None = None):
    return kanban_db.Task(
        id="t_control_plane",
        title="Control-plane task",
        body="Implement the bounded change.",
        assignee="engineering",
        status="running",
        priority=0,
        created_by="test",
        created_at=1,
        started_at=1,
        completed_at=None,
        workspace_kind=workspace_kind,
        workspace_path=None,
        claim_lock="claim",
        claim_expires=9999999999,
        tenant=None,
        branch_name=branch_name,
        skills=[skill],
        max_runtime_seconds=60,
    )


def _policy(*stages: str):
    return {
        "kanban": {
            "runner_policy": {
                "version": "1",
                "instruction_policy_version": "1",
                "approved_aliases": {"claude": ["claude-opus-4-8"]},
                "stages": {
                    stage: {
                        "provider": "claude",
                        "model_alias": "claude-opus-4-8",
                        "reasoning_effort": "high",
                    }
                    for stage in stages
                },
            }
        }
    }


def _git_workspace(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "-C", str(workspace), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "git@github.com:Open-Computer-AI/OpenComputerV2.git"], check=True)
    (workspace / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(workspace), "commit", "-qm", "fixture"], check=True)
    return workspace


@pytest.fixture()
def conn(tmp_path):
    db = kanban_db.connect(db_path=tmp_path / "kanban.db")
    try:
        yield db
    finally:
        db.close()


def test_stage_skill_is_the_explicit_control_plane_opt_in():
    assert control_plane_dispatch.stage_for_skills(["eng-plan"]) == "plan"
    assert control_plane_dispatch.stage_for_skills(["sdlc-review"]) is None
    with pytest.raises(control_plane_dispatch.ControlPlaneDispatchError):
        control_plane_dispatch.stage_for_skills(["eng-plan", "eng-build"])


def test_instruction_bundle_uses_sealed_release_operator_source(monkeypatch, tmp_path):
    """The module path finds a sealed release despite a symlinked interpreter."""
    release = tmp_path / "release"
    skill = (
        release
        / "operator-source"
        / "profile_templates"
        / "engineering"
        / "skills"
        / "eng-plan"
        / "SKILL.md"
    )
    skill.parent.mkdir(parents=True)
    skill.write_text("sealed instruction bundle\n", encoding="utf-8")
    package_file = (
        release
        / "lib"
        / "python3.11"
        / "site-packages"
        / "hermes_cli"
        / "control_plane_dispatch.py"
    )
    monkeypatch.setattr(control_plane_dispatch, "__file__", str(package_file))
    # Mirrors the production venv where python resolves outside the release.
    monkeypatch.setattr(sys, "executable", str(tmp_path / "host-python"))

    assert control_plane_dispatch._instruction_bundle_digest("engineering", ["eng-plan"])


def test_plan_prepare_records_sanitized_identity_and_finishes(monkeypatch, conn, tmp_path):
    workspace = _git_workspace(tmp_path)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: _policy("plan"))

    prepared = control_plane_dispatch.prepare(conn, _task(skill="eng-plan"), str(workspace), "engineering")

    assert prepared is not None
    record = run_ledger.get_run(conn, prepared.run_id)
    assert record.run_state == "running"
    assert record.runner["provider"] == "claude"
    assert record.input_identity["repository"] == "Open-Computer-AI/OpenComputerV2"
    assert "body" not in record.input_identity
    control_plane_dispatch.finish(conn, "t_control_plane", succeeded=True)
    assert run_ledger.get_run(conn, prepared.run_id).run_state == "succeeded"


def test_build_prepare_holds_and_releases_an_exclusive_lease(monkeypatch, conn, tmp_path):
    workspace = _git_workspace(tmp_path)
    (workspace / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: _policy("build"))

    prepared = control_plane_dispatch.prepare(
        conn,
        _task(skill="eng-build", workspace_kind="worktree", branch_name="feat/control"),
        str(workspace),
        "engineering",
    )

    assert prepared is not None and prepared.lease_id is not None
    assert conn.execute(
        "SELECT COUNT(*) FROM worktree_leases WHERE lease_id = ? AND released_at IS NULL",
        (prepared.lease_id,),
    ).fetchone()[0] == 1
    control_plane_dispatch.finish(conn, "t_control_plane", succeeded=False)
    assert conn.execute(
        "SELECT released_at FROM worktree_leases WHERE lease_id = ?", (prepared.lease_id,)
    ).fetchone()[0] is not None


def test_blocking_a_dispatched_build_seals_its_attempt_and_releases_lease(monkeypatch, conn, tmp_path):
    workspace = _git_workspace(tmp_path)
    (workspace / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: _policy("build"))
    task_id = kanban_db.create_task(
        conn,
        title="build fixture",
        assignee="engineering",
        workspace_kind="worktree",
        workspace_path=str(workspace),
        branch_name="feat/block-finalize",
        skills=["eng-build"],
    )
    task = kanban_db.get_task(conn, task_id)
    assert task is not None
    prepared = control_plane_dispatch.prepare(conn, task, str(workspace), "engineering")
    assert prepared is not None and prepared.lease_id is not None

    assert kanban_db.block_task(conn, task_id, reason="needs operator", kind="needs_input")
    assert run_ledger.get_run(conn, prepared.run_id).run_state == "failed"
    assert conn.execute(
        "SELECT released_at FROM worktree_leases WHERE lease_id = ?", (prepared.lease_id,)
    ).fetchone()[0] is not None


def test_missing_alias_approval_blocks_before_a_worker_is_spawned(monkeypatch, conn, tmp_path):
    workspace = _git_workspace(tmp_path)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"kanban": {}})

    with pytest.raises(control_plane_dispatch.ControlPlaneDispatchError, match="approved_aliases"):
        control_plane_dispatch.prepare(conn, _task(skill="eng-plan"), str(workspace), "engineering")
    assert conn.execute("SELECT COUNT(*) FROM control_plane_runs").fetchone()[0] == 0


def test_default_spawn_uses_policy_argv_and_drops_parent_secrets(monkeypatch, conn, tmp_path):
    """The live dispatcher seam cannot fall back to ``dict(os.environ)``."""
    workspace = _git_workspace(tmp_path)
    root = tmp_path / ".hermes"
    (root / "profiles" / "engineering").mkdir(parents=True)
    root.joinpath("config.yaml").write_text("{}\n", encoding="utf-8")
    (root / "profiles" / "engineering" / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-for-the-child")
    monkeypatch.setattr(
        control_plane_dispatch,
        "_policy_and_validator",
        lambda: (
            _policy("plan")["kanban"]["runner_policy"],
            lambda spec: spec.model_alias == "claude-opus-4-8",
        ),
    )
    monkeypatch.setattr(kanban_db, "_resolve_hermes_argv", lambda: ["hermes"])
    captured = {}

    class FakeProc:
        pid = 1234

    real_popen = subprocess.Popen

    def fake_popen(argv, *args, **kwargs):
        if argv[0] != "hermes":
            return real_popen(argv, *args, **kwargs)
        captured["argv"] = list(argv)
        captured["env"] = dict(kwargs["env"])
        return FakeProc()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    pid = kanban_db._default_spawn(
        _task(skill="eng-plan"), str(workspace), conn=conn
    )

    assert pid == 1234
    assert captured["argv"][captured["argv"].index("-m") + 1] == "claude-opus-4-8"
    assert captured["argv"][captured["argv"].index("--provider") + 1] == "claude"
    assert captured["env"]["HERMES_KANBAN_TASK"] == "t_control_plane"
    assert "ANTHROPIC_API_KEY" not in captured["env"]
    assert run_ledger.get_run(conn, 1).run_state == "running"


def test_unavailable_provider_runtime_blocks_before_a_worker_is_spawned(
    monkeypatch, conn, tmp_path
):
    """Policy approval is not runtime readiness.

    A release that enables `claude` without shipping the anthropic SDK passes
    every policy gate. Before this check it would spawn a worker that died at
    agent start-up, consuming an attempt and surfacing as a protocol violation
    rather than as the packaging fault it is.
    """
    workspace = _git_workspace(tmp_path)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: _policy("plan"))
    monkeypatch.setattr(
        "hermes_cli.runner_policy.provider_runtime_available", lambda provider: False
    )

    with pytest.raises(
        control_plane_dispatch.ControlPlaneDispatchError, match="runtime is not installed"
    ):
        control_plane_dispatch.prepare(
            conn, _task(skill="eng-plan"), str(workspace), "engineering"
        )

    # No attempt row, and therefore no lease: the block happens before any
    # durable state is created, so a packaging fault cannot burn the retry
    # budget of a task that is otherwise fine.
    assert conn.execute("SELECT COUNT(*) FROM control_plane_runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM worktree_leases").fetchone()[0] == 0


def test_available_provider_runtime_still_dispatches(monkeypatch, conn, tmp_path):
    """The gate must not block the healthy path -- guards that always fire are bugs."""
    workspace = _git_workspace(tmp_path)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: _policy("plan"))
    monkeypatch.setattr(
        "hermes_cli.runner_policy.provider_runtime_available", lambda provider: True
    )

    prepared = control_plane_dispatch.prepare(
        conn, _task(skill="eng-plan"), str(workspace), "engineering"
    )
    assert prepared is not None
