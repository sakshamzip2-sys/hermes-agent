import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = ROOT / "scripts" / "linear_pipeline_loop" / "linear_pipeline_runner.py"
MIGRATION_RUNNER_PATH = ROOT / "scripts" / "linear_migration_loop" / "linear_swarm_runner.py"
WRAPPER_PATH = ROOT / "scripts" / "linear_pipeline_loop" / "run_maya_linear_pipeline_loop.sh"


def load_runner():
    spec = importlib.util.spec_from_file_location("linear_pipeline_runner_for_tests", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def load_migration_runner():
    spec = importlib.util.spec_from_file_location("linear_swarm_runner_for_tests", MIGRATION_RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_linear_defaults_target_fresh_opencomputer_workspace():
    runner = load_runner()
    migration_runner = load_migration_runner()

    assert runner.DEFAULT_LINEAR_TEAM_ID == "5404cefa-e136-4083-adbe-16ba09598acd"
    assert runner.DEFAULT_LINEAR_TEAM_KEY == "OC"
    assert runner.DEFAULT_LINEAR_PROJECT == "Open Computer"
    assert runner.LINEAR_BOARD_URL == "https://linear.app/opencomputer/project/open-computer-70221fb85611"
    assert migration_runner.DEFAULT_LINEAR_TEAM_ID == "5404cefa-e136-4083-adbe-16ba09598acd"
    assert migration_runner.DEFAULT_LINEAR_TEAM_KEY == "OC"
    assert migration_runner.DEFAULT_LINEAR_PROJECT == "Open Computer"


def test_team_selection_uses_id_when_linear_omits_team_key():
    for runner in (load_runner(), load_migration_runner()):
        class FakeRegistry:
            def dispatch(self, name, args):
                assert name == "mcp__linear__list_teams"
                assert args == {"limit": 50}
                return {"teams": [{"id": "team-opencomputer", "name": "OpenComputer"}]}

        team, blocker, details = runner.choose_team(FakeRegistry(), "OC", "team-opencomputer")

        assert blocker is None
        assert team == {"id": "team-opencomputer", "name": "OpenComputer", "key": "OC"}
        assert details["match"] == "id"
        assert details["matched_requested"] is True


def test_desktop_viewer_is_opt_in(monkeypatch):
    runner = load_runner()
    monkeypatch.delenv("MAYA_ENABLE_DESKTOP_VIEWER", raising=False)
    details = {"commands": []}

    result = runner.install_linear_viewer(details)

    assert result["ok"] is True
    assert result["skipped"] is True
    assert "desktop viewer disabled" in result["reason"]
    assert details["commands"] == []


def test_hermes_stage_blocks_nonzero_even_with_valid_output(monkeypatch):
    runner = load_runner()

    def fake_run_cmd(*_args, **_kwargs):
        return {
            "returncode": -6,
            "output": '{"failed": false, "marker": "HERMES_ORCHESTRATOR_OK", "linear_issue_id": "OC-1"}',
        }

    monkeypatch.setattr(runner, "run_cmd", fake_run_cmd)

    result = runner.run_hermes_stage({"identifier": "OC-1"}, {}, "goal")

    assert result["outcome"] == "blocked"
    assert result["blocker"] == "hermes_orchestrator_failed"
    assert "post_output_abort" not in result


def test_promotion_stage_never_restarts_gateway(monkeypatch):
    runner = load_runner()
    seen = []

    def fake_run_cmd(cmd, **_kwargs):
        seen.append(cmd)
        if cmd[:2] == ["systemctl", "is-active"]:
            return {"returncode": 0, "output": "active\n"}
        if cmd[:2] == ["curl", "-fsS"]:
            return {"returncode": 0, "output": '{"status":"ok"}'}
        return {"returncode": 99, "output": "unexpected"}

    monkeypatch.setattr(runner, "run_cmd", fake_run_cmd)

    result = runner.run_promotion_stage()

    assert result["outcome"] == "completed"
    assert all("restart" not in cmd for cmd in seen)


def test_create_issue_routes_to_open_computer_project():
    runner = load_runner()

    class FakeRegistry:
        def __init__(self):
            self.calls = []

        def dispatch(self, name, args):
            self.calls.append((name, args))
            if name == "mcp__linear__save_issue":
                return {"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"}
            if name == "mcp__linear__get_issue":
                return {"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"}
            raise AssertionError(name)

    registry = FakeRegistry()
    issue, blocker, _details = runner.create_issue(
        registry,
        team_id="team-1",
        project="Open Computer",
        title="Route me",
        description="Project must be explicit.",
    )

    assert blocker is None
    assert issue["identifier"] == "OC-123"
    assert ("mcp__linear__save_issue", {
        "team": "team-1",
        "title": "Route me",
        "description": "Project must be explicit.",
        "project": "Open Computer",
    }) in registry.calls


def test_pipeline_state_update_keeps_open_computer_project():
    runner = load_runner()

    class FakeRegistry:
        def __init__(self):
            self.calls = []

        def dispatch(self, name, args):
            self.calls.append((name, args))
            return {"id": "lin-1", "identifier": "OC-123"}

    registry = FakeRegistry()
    runner.set_issue_state(
        registry,
        {"id": "lin-1", "identifier": "OC-123"},
        "Done",
        {"linear_project": "Open Computer"},
    )

    assert ("mcp__linear__save_issue", {"id": "OC-123", "state": "Done", "project": "Open Computer"}) in registry.calls


def test_migration_loop_create_issue_routes_to_open_computer_project():
    runner = load_migration_runner()

    class FakeRegistry:
        def __init__(self):
            self.calls = []

        def dispatch(self, name, args):
            self.calls.append((name, args))
            if name == "mcp__linear__save_issue":
                return {"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"}
            if name == "mcp__linear__get_issue":
                return {"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"}
            raise AssertionError(name)

    registry = FakeRegistry()
    issue, blocker, _details = runner.create_issue(
        registry,
        team_id="team-1",
        project="Open Computer",
        title="Route migration",
        description="Project must be explicit.",
    )

    assert blocker is None
    assert issue["identifier"] == "OC-123"
    assert ("mcp__linear__save_issue", {
        "team": "team-1",
        "title": "Route migration",
        "description": "Project must be explicit.",
        "project": "Open Computer",
    }) in registry.calls


def test_wrapper_blocks_state_when_remote_rc_is_nonzero():
    text = WRAPPER_PATH.read_text(encoding="utf-8")

    assert 'if remote_rc != "0":' in text
    assert 'status = "blocked"' in text
    assert 'blocker = "remote_nonzero_exit"' in text
    assert 'if [[ "$VERIFY_RC" -eq 0 && "$REMOTE_RC" -eq 0 ]]' in text
    assert 'LINEAR_TEAM_ID="${LINEAR_TEAM_ID:-5404cefa-e136-4083-adbe-16ba09598acd}"' in text
    assert 'LINEAR_TEAM_KEY="${LINEAR_TEAM_KEY:-OC}"' in text
    assert 'LINEAR_PROJECT="${LINEAR_PROJECT:-Open Computer}"' in text
    assert "--team-id '$LINEAR_TEAM_ID'" in text
    assert "--team-key '$LINEAR_TEAM_KEY'" in text
    assert "--project '$LINEAR_PROJECT'" in text


def test_linear_orchestration_paths_do_not_use_raw_graphql_tokens():
    paths = [
        ROOT / "scripts" / "linear_pipeline_loop",
        ROOT / "scripts" / "linear_kanban_bridge",
        ROOT / "docs" / "linear",
        ROOT / "skills" / "autonomous-ai-agents" / "linear-orchestrator",
    ]
    forbidden = ("api.linear.app/graphql", "linear_graphql", "LINEAR_TOKEN")
    offenders = []
    for path in paths:
        files = [path] if path.is_file() else list(path.rglob("*"))
        for file_path in files:
            if not file_path.is_file() or file_path.suffix in {".pyc", ".png", ".jpg", ".pdf"}:
                continue
            text = file_path.read_text(encoding="utf-8", errors="ignore")
            for needle in forbidden:
                if needle in text:
                    offenders.append(f"{file_path.relative_to(ROOT)} contains {needle}")

    assert offenders == []
