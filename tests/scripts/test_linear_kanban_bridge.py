import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = ROOT / "scripts" / "linear_kanban_bridge" / "linear_kanban_bridge_runner.py"
WRAPPER_PATH = ROOT / "scripts" / "linear_kanban_bridge" / "run_maya_linear_kanban_bridge.sh"
STATE_PATH = ROOT / "scripts" / "linear_kanban_bridge" / "STATE.md"


def load_bridge():
    spec = importlib.util.spec_from_file_location("linear_kanban_bridge_runner_for_tests", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_bridge_defaults_target_fresh_opencomputer_workspace():
    bridge = load_bridge()
    wrapper = WRAPPER_PATH.read_text(encoding="utf-8")

    assert bridge.DEFAULT_LINEAR_TEAM_ID == "5404cefa-e136-4083-adbe-16ba09598acd"
    assert bridge.DEFAULT_LINEAR_TEAM_KEY == "OC"
    assert bridge.DEFAULT_LINEAR_PROJECT == "Open Computer"
    assert 'LINEAR_TEAM_ID="${LINEAR_TEAM_ID:-5404cefa-e136-4083-adbe-16ba09598acd}"' in wrapper


def sample_task(module, **overrides):
    values = {
        "id": "t_1234abcd",
        "title": "Implement the Maya Linear bridge",
        "body": "Keep Kanban as execution and mirror state to Linear.",
        "assignee": "codex",
        "status": "running",
        "priority": 2,
        "created_by": "hermes",
        "created_at": 123,
        "completed_at": None,
        "result": None,
        "event_id": 7,
        "event_kind": "claimed",
        "event_payload": {"run_id": 44},
    }
    values.update(overrides)
    return module.TaskSnapshot(**values)


def test_status_mapping_keeps_kanban_execution_semantics():
    bridge = load_bridge()

    assert bridge.linear_state_for_kanban_status("ready") == "Todo"
    assert bridge.linear_state_for_kanban_status("running") == "In Progress"
    assert bridge.linear_state_for_kanban_status("review") == "In Review"
    assert bridge.linear_state_for_kanban_status("done") == "Done"
    assert bridge.linear_state_for_kanban_status("blocked") == "In Progress"


def test_issue_description_marks_linear_as_mirror_not_dispatch_queue():
    bridge = load_bridge()
    task = sample_task(bridge, body="secret body should be opt-in", result="secret result should be opt-in")

    description = bridge.build_issue_description("default", task, "In Progress")

    assert "Hermes-Kanban-Link: default/t_1234abcd" in description
    assert "Kanban remains the execution queue" in description
    assert "Linear is the human-visible status board" in description
    assert "secret body" not in description
    assert "secret result" not in description
    assert "api.linear.app/graphql" not in description.lower()


def test_issue_description_can_opt_into_body_without_result():
    bridge = load_bridge()
    task = sample_task(bridge, body="public body", result="private result")

    description = bridge.build_issue_description("default", task, "In Progress", include_body=True)

    assert "public body" in description
    assert "private result" not in description


def test_update_comment_hides_event_detail_by_default():
    bridge = load_bridge()
    task = sample_task(
        bridge,
        event_payload={
            "summary": "secret production result",
            "reason": "secret handoff context",
        },
    )

    comment = bridge.build_update_comment("default", task, "In Progress", created=False)

    assert "secret production result" not in comment
    assert "secret handoff context" not in comment
    assert "Event detail mirroring is disabled" in comment


def test_update_comment_event_detail_is_explicit_opt_in():
    bridge = load_bridge()
    task = sample_task(bridge, event_payload={"summary": "public operator note"})

    comment = bridge.build_update_comment("default", task, "In Progress", created=False, include_event_detail=True)

    assert "public operator note" in comment


def test_sidecar_link_upsert_is_idempotent(tmp_path):
    bridge = load_bridge()
    db_path = tmp_path / "bridge.db"
    conn = bridge.open_sidecar(db_path)
    try:
        bridge.upsert_link(
            conn,
            board="default",
            task_id="t_1234abcd",
            issue={"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"},
            event_id=7,
            status="running",
            digest="digest-a",
        )
        bridge.upsert_link(
            conn,
            board="default",
            task_id="t_1234abcd",
            issue={"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"},
            event_id=9,
            status="done",
            digest="digest-b",
        )
        row = conn.execute("SELECT * FROM links WHERE board_slug = ? AND task_id = ?", ("default", "t_1234abcd")).fetchone()
    finally:
        conn.close()

    assert row["linear_identifier"] == "OC-123"
    assert row["last_kanban_event_id"] == 9
    assert row["last_synced_status"] == "done"
    assert row["sync_rev"] == 2


def test_cursor_scope_is_board_specific(tmp_path):
    bridge = load_bridge()
    conn = bridge.open_sidecar(tmp_path / "bridge.db")
    try:
        bridge.set_cursor(conn, "default", 10)
        bridge.set_cursor(conn, "eng", 4)
        assert bridge.get_cursor(conn, "default") == 10
        assert bridge.get_cursor(conn, "eng") == 4
    finally:
        conn.close()


def test_reserved_placeholder_is_written_before_remote_issue_id(tmp_path):
    bridge = load_bridge()
    conn = bridge.open_sidecar(tmp_path / "bridge.db")
    try:
        row = bridge.reserve_link(
            conn,
            board="default",
            task_id="t_1234abcd",
            event_id=7,
            status="running",
            digest="pending",
        )
        assert row["linear_identifier"] == ""
        assert row["last_kanban_event_id"] == 7

        bridge.upsert_link(
            conn,
            board="default",
            task_id="t_1234abcd",
            issue={"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"},
            event_id=7,
            status="running",
            digest="digest-a",
        )
        row = bridge.get_link(conn, "default", "t_1234abcd")
    finally:
        conn.close()

    assert row["linear_identifier"] == "OC-123"


def test_issue_state_matching_is_exact_case_insensitive():
    bridge = load_bridge()

    assert bridge.issue_state_matches("todo", "Todo") is True
    assert bridge.issue_state_matches("Backlog", "Todo") is False


def test_unchanged_link_proves_linear_write_with_run_marker(tmp_path):
    bridge = load_bridge()
    task = sample_task(bridge)
    linear_state = bridge.linear_state_for_kanban_status(task.status)
    digest = bridge.task_digest(task, linear_state)
    conn = bridge.open_sidecar(tmp_path / "bridge.db")
    run_id = "run123"

    class FakeRegistry:
        def __init__(self):
            self.calls = []

        def dispatch(self, name, args):
            self.calls.append((name, args))
            marker = f"Hermes-Kanban-Link: default/{task.id}"
            run_marker = f"Hermes-Bridge-Run: {run_id}"
            if name == "mcp__linear__save_comment":
                return {"comment": {"id": "comment-1"}}
            if name == "mcp__linear__list_comments":
                return {"comments": [{"id": "comment-1", "body": f"{run_marker}\n{marker}"}]}
            issue = {
                "id": "lin-1",
                "identifier": "OC-123",
                "url": "https://linear.app/opencomputer/issue/OC-123/x",
                "title": "Issue",
                "state": {"name": linear_state},
                "description": marker,
                "team": {"id": "team-1", "key": "OC", "name": "OpenComputer"},
                "project": {"id": "proj-1", "name": "Open Computer"},
            }
            return issue

    try:
        bridge.upsert_link(
            conn,
            board="default",
            task_id=task.id,
            issue={"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"},
            event_id=task.event_id,
            status=task.status,
            digest=digest,
        )
        registry = FakeRegistry()
        result = bridge.sync_task(
            registry,
            conn,
            team_id="team-1",
            team={"id": "team-1", "key": "OC", "name": "OpenComputer"},
            project="Open Computer",
            board="default",
            task=task,
            run_id=run_id,
            state_overrides={},
            comment=False,
            include_body=False,
            include_result=False,
            include_event_detail=False,
        )
    finally:
        conn.close()

    assert result["action"] == "verified"
    assert result["linear_write_performed"] is True
    assert result["linear_run_marker_verified"] is True
    assert result["linear_team_match"] is True
    assert result["linear_project_match"] is True
    assert ("mcp__linear__save_issue", {"id": "OC-123", "state": linear_state, "project": "Open Computer"}) in registry.calls
    proof_calls = [args for name, args in registry.calls if name == "mcp__linear__save_comment"]
    assert proof_calls
    assert proof_calls[0]["issueId"] == "lin-1"
    assert f"Hermes-Bridge-Run: {run_id}" in proof_calls[0]["body"]
    assert f"Hermes-Kanban-Link: default/{task.id}" in proof_calls[0]["body"]
    assert ("mcp__linear__list_comments", {"issueId": "lin-1", "limit": 100}) in registry.calls
    assert result["linear_state_match"] is True
    assert result["description_has_marker"] is True


def test_choose_team_requires_exact_requested_match():
    bridge = load_bridge()

    class FakeRegistry:
        def dispatch(self, name, args):
            assert name == "mcp__linear__list_teams"
            return {"teams": [{"id": "team-1", "key": "ENG", "name": "Engineering"}]}

    import pytest

    with pytest.raises(RuntimeError, match="LINEAR_TEAM_KEY='OC' not found"):
        bridge.choose_team(FakeRegistry(), "OC")


def test_choose_team_accepts_explicit_id_when_mcp_omits_key():
    bridge = load_bridge()

    class FakeRegistry:
        def dispatch(self, name, args):
            assert name == "mcp__linear__list_teams"
            return {"teams": [{"id": "team-opencomputer", "name": "OpenComputer"}]}

    team, details = bridge.choose_team(FakeRegistry(), "OC", "team-opencomputer")

    assert team == {"id": "team-opencomputer", "name": "OpenComputer", "key": "OC"}
    assert details == {"teams_seen": 1, "matched_requested": True, "match": "id"}


def test_linked_issue_must_match_requested_team(tmp_path):
    bridge = load_bridge()
    task = sample_task(bridge)
    linear_state = bridge.linear_state_for_kanban_status(task.status)
    digest = bridge.task_digest(task, linear_state)
    conn = bridge.open_sidecar(tmp_path / "bridge.db")

    class FakeRegistry:
        def dispatch(self, name, args):
            marker = f"Hermes-Kanban-Link: default/{task.id}"
            return {
                "id": "lin-1",
                "identifier": "ENG-123",
                "url": "https://linear.app/opencomputer/issue/ENG-123/x",
                "title": "Issue",
                "state": {"name": linear_state},
                "description": marker,
                "team": {"id": "team-eng", "key": "ENG", "name": "Engineering"},
                "project": {"id": "proj-1", "name": "Open Computer"},
            }

    import pytest

    try:
        bridge.upsert_link(
            conn,
            board="default",
            task_id=task.id,
            issue={"id": "lin-1", "identifier": "ENG-123", "url": "https://linear.app/opencomputer/issue/ENG-123/x"},
            event_id=task.event_id,
            status=task.status,
            digest=digest,
        )
        with pytest.raises(RuntimeError, match="outside requested team"):
            bridge.sync_task(
                FakeRegistry(),
                conn,
                team_id="team-oc",
                team={"id": "team-oc", "key": "OC", "name": "OpenComputer"},
                project="Open Computer",
                board="default",
                task=task,
                run_id="run123",
                state_overrides={},
                comment=False,
                include_body=False,
                include_result=False,
                include_event_detail=False,
            )
    finally:
        conn.close()


def test_validate_existing_links_writes_run_marker_for_idle_board(tmp_path, monkeypatch):
    bridge = load_bridge()
    task = sample_task(bridge)
    linear_state = bridge.linear_state_for_kanban_status(task.status)
    conn = bridge.open_sidecar(tmp_path / "bridge.db")
    run_id = "run123"

    class FakeRegistry:
        def __init__(self):
            self.calls = []

        def dispatch(self, name, args):
            self.calls.append((name, args))
            marker = f"Hermes-Kanban-Link: default/{task.id}"
            run_marker = f"Hermes-Bridge-Run: {run_id}"
            if name == "mcp__linear__save_comment":
                return {"comment": {"id": "comment-1"}}
            if name == "mcp__linear__list_comments":
                return {"comments": [{"id": "comment-1", "body": f"{run_marker}\n{marker}"}]}
            assert name == "mcp__linear__get_issue"
            return {
                "id": "lin-1",
                "identifier": "OC-123",
                "url": "https://linear.app/opencomputer/issue/OC-123/x",
                "title": "Issue",
                "state": {"name": linear_state},
                "description": marker,
                "team": {"id": "team-1", "key": "OC", "name": "OpenComputer"},
                "project": {"id": "proj-1", "name": "Open Computer"},
            }

    monkeypatch.setattr(bridge, "get_current_task", lambda board, task_id: task)
    try:
        bridge.upsert_link(
            conn,
            board="default",
            task_id=task.id,
            issue={"id": "lin-1", "identifier": "OC-123", "url": "https://linear.app/opencomputer/issue/OC-123/x"},
            event_id=task.event_id,
            status=task.status,
            digest="digest-a",
        )
        registry = FakeRegistry()
        results = bridge.validate_existing_links(
            registry,
            conn,
            team={"id": "team-1", "key": "OC", "name": "OpenComputer"},
            project="Open Computer",
            board="default",
            state_overrides={},
            run_id=run_id,
            limit=1,
        )
    finally:
        conn.close()

    assert len(results) == 1
    assert results[0]["linear_write_performed"] is True
    assert results[0]["linear_run_marker_verified"] is True
    assert results[0]["linear_team_match"] is True
    assert ("mcp__linear__list_comments", {"issueId": "lin-1", "limit": 100}) in registry.calls


def test_tracked_state_file_is_bootstrap_not_stale_pass():
    state = STATE_PATH.read_text(encoding="utf-8")

    assert "status: bootstrap" in state
    assert "status: pass" not in state
    assert "latest_evidence: none" in state
    assert "runs/202" not in state


def test_verifier_rejects_pass_with_unread_kanban_backlog(tmp_path):
    evidence = {
        "status": "pass",
        "host": "maya",
        "linked_total": 1,
        "details": {
            "linear_token": {"access_token_present": True},
            "linear_write_proof_items": 1,
            "sync_results": [
                {
                    "task_id": "t_old",
                    "linear_write_performed": True,
                    "linear_run_marker_verified": True,
                    "linear_state_match": True,
                    "description_has_marker": True,
                    "linear_team_match": True,
                }
            ],
        },
        "verifier_checks": {
            "maya_host": True,
            "linear_mcp_connected": True,
            "linear_mcp_rw": True,
            "kanban_read": True,
            "kanban_backlog_drained": False,
            "mirrored_or_linked_tasks": True,
            "linear_state_verified": True,
            "linear_marker_verified": True,
            "linear_run_marker_verified": True,
            "linear_team_verified": True,
            "sidecar_db": True,
            "bitwarden_not_broken": True,
            "raw_graphql_avoided": True,
            "state_written": True,
        },
    }
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")

    result = subprocess.run(
        [str(ROOT / "scripts" / "linear_kanban_bridge" / "verify_maya_linear_kanban_bridge.sh"), str(path)],
        check=False,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 1
    assert "kanban_backlog_drained" in result.stdout


def test_runner_marks_unread_kanban_backlog_as_blocking():
    runner = RUNNER_PATH.read_text(encoding="utf-8")

    assert '"kanban_backlog_drained": bool(details.get("kanban_backlog_drained"))' in runner
    assert 'and details["kanban_backlog_drained"]' in runner
    assert 'blocker = "kanban_event_backlog"' in runner


def test_maya_wrapper_keeps_state_per_run_and_rejects_path_run_ids():
    wrapper = WRAPPER_PATH.read_text(encoding="utf-8")

    assert 'LOCAL_STATE="$LOCAL_RUN_DIR/STATE.md"' in wrapper
    assert 'LOCAL_WRAPPER_STATE="$LOCAL_RUN_DIR/WRAPPER_STATE.md"' in wrapper
    assert 'scp -q -- "$MAYA_HOST:$REMOTE_STATE" "$LOCAL_STATE"' in wrapper
    assert 'python3 - "$LOCAL_STATE"' in wrapper
    assert 'LINEAR_TEAM_ID="${LINEAR_TEAM_ID:-5404cefa-e136-4083-adbe-16ba09598acd}"' in wrapper
    assert 'LINEAR_PROJECT="${LINEAR_PROJECT:-Open Computer}"' in wrapper
    assert '--linear-project "$linear_project"' in wrapper
    assert '*..*' in wrapper
    assert '.* |' in wrapper
    assert '*[!A-Za-z0-9_-]*' in wrapper
    assert 'invalid MAYA_HOST' in wrapper
    assert 'fetched_remote_state_current' in wrapper
