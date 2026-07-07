import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = ROOT / "scripts" / "linear_pipeline_loop" / "linear_pipeline_runner.py"
WRAPPER_PATH = ROOT / "scripts" / "linear_pipeline_loop" / "run_maya_linear_pipeline_loop.sh"


def load_runner():
    spec = importlib.util.spec_from_file_location("linear_pipeline_runner_for_tests", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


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
            "output": '{"failed": false, "marker": "HERMES_ORCHESTRATOR_OK", "linear_issue_id": "OPE-1"}',
        }

    monkeypatch.setattr(runner, "run_cmd", fake_run_cmd)

    result = runner.run_hermes_stage({"identifier": "OPE-1"}, {}, "goal")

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


def test_wrapper_blocks_state_when_remote_rc_is_nonzero():
    text = WRAPPER_PATH.read_text(encoding="utf-8")

    assert 'if remote_rc != "0":' in text
    assert 'status = "blocked"' in text
    assert 'blocker = "remote_nonzero_exit"' in text
    assert 'if [[ "$VERIFY_RC" -eq 0 && "$REMOTE_RC" -eq 0 ]]' in text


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
