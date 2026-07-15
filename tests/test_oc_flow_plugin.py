"""Tests for the oc_flow dynamic-workflows plugin.

Stdlib + pytest only, no network, no LLM. Every test runs against an isolated
SQLite DB (``HERMES_OC_FLOW_DB`` → tmp) and drives the engine with an injected
fake agent runner, so the full machinery — phases, parallel/pipeline fan-out,
the resume cache, structured output, and the CLI — is exercised deterministically.
"""

from __future__ import annotations

from contextvars import ContextVar
import sys
import threading
from types import SimpleNamespace
from pathlib import Path
from typing import List

import pytest

from plugins.oc_flow import db
from plugins.oc_flow.executor import (
    AgentResult,
    AgentSpec,
    fake_agent_runner,
    resolve_default_runner,
    run_agent_task,
)
from plugins.oc_flow.runtime import FlowRuntime, extract_meta, run_flow


@pytest.fixture()
def flow_db(tmp_path, monkeypatch):
    """Isolate the oc_flow DB to a temp file and reset the cached connection."""
    monkeypatch.setenv("HERMES_OC_FLOW_DB", str(tmp_path / "oc_flow.db"))
    # Drop any thread-local connection so connect() reopens against the tmp path.
    for attr in ("conn", "path"):
        if hasattr(db._local, attr):
            try:
                if attr == "conn" and db._local.conn is not None:
                    db._local.conn.close()
            except Exception:
                pass
            delattr(db._local, attr)
    yield
    for attr in ("conn", "path"):
        if hasattr(db._local, attr):
            try:
                if attr == "conn" and db._local.conn is not None:
                    db._local.conn.close()
            except Exception:
                pass
            delattr(db._local, attr)


# --------------------------------------------------------------------------- #
# meta extraction
# --------------------------------------------------------------------------- #

def test_extract_meta_reads_literal():
    src = 'META = {"name": "x", "description": "d", "phases": ["A", "B"]}\nphase("A")\n'
    meta = extract_meta(src)
    assert meta["name"] == "x"
    assert meta["phases"] == ["A", "B"]


def test_extract_meta_handles_missing_and_nonliteral():
    assert extract_meta("x = 1\n") == {}
    # A computed META must NOT be executed — literal_eval fails → {}.
    assert extract_meta("META = dict(name='x')\n") == {}


# --------------------------------------------------------------------------- #
# DB layer
# --------------------------------------------------------------------------- #

def test_db_run_lifecycle(flow_db):
    rid = db.new_run_id()
    db.create_run(run_id=rid, name="t", description="d", script_path="s.py")
    run = db.get_run(rid)
    assert run is not None and run["status"] == "pending"

    db.mark_run_started(rid, pid=123)
    assert db.get_run(rid)["status"] == "running"

    db.add_phase(rid, 1, "Review")
    db.add_phase(rid, 1, "Review")  # idempotent on (run_id, seq)
    assert len(db.list_phases(rid)) == 1

    db.finish_run(rid, "completed", result={"ok": True})
    run = db.get_run(rid)
    assert run["status"] == "completed"
    assert db.decode_result(run) == {"ok": True}

    assert any(r["id"] == rid for r in db.list_runs())


def test_db_agent_resume_cache(flow_db):
    rid = db.new_run_id()
    db.create_run(run_id=rid, name="t")
    db.start_agent(rid, 1, label="a", prompt_sha="sha1")
    db.finish_agent(rid, 1, status="completed", result="hello", api_calls=2)

    # Cache hit only when the prompt hash matches.
    cached = db.get_cached_agent(rid, 1, "sha1")
    assert cached is not None and db.decode_result(cached) == "hello"
    assert db.get_cached_agent(rid, 1, "DIFFERENT") is None
    # A still-running agent is never a cache hit.
    db.start_agent(rid, 2, label="b", prompt_sha="sha2")
    assert db.get_cached_agent(rid, 2, "sha2") is None


# --------------------------------------------------------------------------- #
# Engine — sequential, parallel, pipeline
# --------------------------------------------------------------------------- #

def _echo_runner(spec: AgentSpec) -> AgentResult:
    return AgentResult(text=f"echo:{spec.prompt}", ok=True, api_calls=1, model="fake")


def test_sequential_flow(flow_db):
    src = """
META = {"name": "seq"}
phase("work")
log("starting")
a = agent("first")
b = agent("second")
result({"a": a, "b": b})
"""
    out = run_flow(source=src, agent_runner=_echo_runner)
    assert out.status == "completed", out.error
    assert out.result == {"a": "echo:first", "b": "echo:second"}
    assert out.agent_count == 2
    agents = db.list_agents(out.run_id)
    assert [a["status"] for a in agents] == ["completed", "completed"]
    assert {log["message"] for log in db.list_logs(out.run_id)} >= {"starting"}


def test_agent_profile_name_reaches_runner(flow_db):
    seen_profiles = []

    def capture_profile(spec: AgentSpec) -> AgentResult:
        seen_profiles.append((spec.extra or {}).get("profile_name"))
        return AgentResult(text="ok", ok=True)

    src = 'result(agent("profile task", profile_name="engineering"))\n'
    out = run_flow(source=src, agent_runner=capture_profile)

    assert out.status == "completed", out.error
    assert seen_profiles == ["engineering"]


@pytest.fixture()
def profile_root(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    (root / "profiles").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


def _run_with_fake_agent(monkeypatch, profile_name: str) -> tuple[AgentResult, list[dict]]:
    constructions = []

    class FakeAgent:
        def __init__(self, **kwargs):
            constructions.append(kwargs)

        def run_conversation(self, prompt, *, task_id):
            return {"final_response": "ok"}

    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    monkeypatch.setattr(
        "plugins.oc_flow.executor._resolve_runtime",
        lambda model, provider: ("test-model", {}, {}),
    )
    result = run_agent_task(
        AgentSpec(prompt="profile task", toolsets=[], extra={"profile_name": profile_name})
    )
    return result, constructions


def _assert_profile_setup_fails(monkeypatch, profile_name: str) -> AgentResult:
    result, constructions = _run_with_fake_agent(monkeypatch, profile_name)
    assert result.ok is False
    assert (result.error or "").startswith("profile setup failed:")
    assert constructions == []
    return result


def test_run_agent_task_rejects_profile_traversal_before_agent_construction(
    profile_root, monkeypatch
):
    result = _assert_profile_setup_fails(monkeypatch, "../engineering")
    assert "Invalid profile name" in (result.error or "")


def test_run_agent_task_rejects_absolute_profile_path_before_agent_construction(
    profile_root, monkeypatch
):
    result = _assert_profile_setup_fails(
        monkeypatch, str(profile_root / "profiles" / "engineering")
    )
    assert "Invalid profile name" in (result.error or "")


def test_run_agent_task_rejects_missing_profile_before_agent_construction(
    profile_root, monkeypatch
):
    result = _assert_profile_setup_fails(monkeypatch, "engineering")
    assert "does not exist" in (result.error or "")


def test_run_agent_task_rejects_default_profile_before_agent_construction(
    profile_root, monkeypatch
):
    result = _assert_profile_setup_fails(monkeypatch, "default")
    assert "outside" in (result.error or "")


def test_run_agent_task_rejects_symlink_profile_before_agent_construction(
    profile_root, monkeypatch
):
    actual = profile_root / "profiles" / "actual"
    actual.mkdir()
    (profile_root / "profiles" / "engineering").symlink_to(actual, target_is_directory=True)

    result = _assert_profile_setup_fails(monkeypatch, "engineering")
    assert "symlink" in (result.error or "")


def test_run_agent_task_rejects_profile_lookup_outside_root_before_construction(
    profile_root, monkeypatch
):
    escaped = profile_root / "escaped"
    escaped.mkdir()
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: escaped)

    result = _assert_profile_setup_fails(monkeypatch, "engineering")
    assert "outside" in (result.error or "")


def test_run_agent_task_fails_closed_when_profile_override_setup_errors(
    profile_root, monkeypatch
):
    (profile_root / "profiles" / "engineering").mkdir()

    def fail_override(path):
        raise RuntimeError("override unavailable")

    monkeypatch.setattr("hermes_constants.set_hermes_home_override", fail_override)
    result = _assert_profile_setup_fails(monkeypatch, "engineering")
    assert "override unavailable" in (result.error or "")


def test_run_agent_task_uses_profile_state_db_despite_stale_import_default(
    profile_root, monkeypatch
):
    profile_home = profile_root / "profiles" / "engineering"
    profile_home.mkdir()
    stale_default = profile_root / "state.db"
    constructed_dbs = []
    constructed_agents = []

    class FakeSessionDB:
        def __init__(self, db_path=None):
            self.db_path = db_path
            constructed_dbs.append(db_path)

    class FakeAgent:
        def __init__(self, **kwargs):
            constructed_agents.append(kwargs)

        def run_conversation(self, prompt, *, task_id):
            return {"final_response": "ok"}

    import hermes_state

    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", stale_default)
    monkeypatch.setattr(hermes_state, "SessionDB", FakeSessionDB)
    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    monkeypatch.setattr(
        "plugins.oc_flow.executor._resolve_runtime",
        lambda model, provider: ("test-model", {}, {}),
    )

    result = run_agent_task(
        AgentSpec(prompt="profile task", toolsets=[], extra={"profile_name": "engineering"})
    )

    assert result.ok is True, result.error
    assert stale_default != profile_home / "state.db"
    assert constructed_dbs == [profile_home / "state.db"]
    assert constructed_agents[0]["session_db"].db_path == profile_home / "state.db"


def test_run_agent_task_fails_closed_when_profile_state_db_construction_fails(
    profile_root, monkeypatch
):
    profile_home = profile_root / "profiles" / "engineering"
    profile_home.mkdir()
    constructed_agents = []

    class FailingSessionDB:
        def __init__(self, db_path=None):
            raise RuntimeError(f"cannot open {db_path}")

    class FakeAgent:
        def __init__(self, **kwargs):
            constructed_agents.append(kwargs)

    import hermes_state

    monkeypatch.setattr(hermes_state, "SessionDB", FailingSessionDB)
    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    monkeypatch.setattr(
        "plugins.oc_flow.executor._resolve_runtime",
        lambda model, provider: ("test-model", {}, {}),
    )

    result = run_agent_task(
        AgentSpec(prompt="profile task", toolsets=[], extra={"profile_name": "engineering"})
    )

    assert result.ok is False
    assert result.error == (
        f"profile session database setup failed: cannot open {profile_home / 'state.db'}"
    )
    assert constructed_agents == []


def test_run_agent_task_keeps_unscoped_session_db_behavior(monkeypatch):
    calls = []
    constructed_agents = []

    class FakeSessionDB:
        def __init__(self, *args, **kwargs):
            calls.append((args, kwargs))

    class FakeAgent:
        def __init__(self, **kwargs):
            constructed_agents.append(kwargs)

        def run_conversation(self, prompt, *, task_id):
            return {"final_response": "ok"}

    import hermes_state

    monkeypatch.setattr(hermes_state, "SessionDB", FakeSessionDB)
    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    monkeypatch.setattr(
        "plugins.oc_flow.executor._resolve_runtime",
        lambda model, provider: ("test-model", {}, {}),
    )

    result = run_agent_task(AgentSpec(prompt="unscoped task", toolsets=[]))

    assert result.ok is True, result.error
    assert calls == [((), {})]
    assert isinstance(constructed_agents[0]["session_db"], FakeSessionDB)


def test_run_agent_task_uses_ambient_profile_override_state_db(tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    profile_home = tmp_path / "profiles" / "engineering"
    profile_home.mkdir(parents=True)
    constructed_dbs = []
    constructed_agents = []

    class FakeSessionDB:
        def __init__(self, db_path=None):
            self.db_path = db_path
            constructed_dbs.append(db_path)

    class FakeAgent:
        def __init__(self, **kwargs):
            constructed_agents.append(kwargs)

        def run_conversation(self, prompt, *, task_id):
            return {"final_response": "ok"}

    import hermes_state

    monkeypatch.setattr(hermes_state, "SessionDB", FakeSessionDB)
    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    monkeypatch.setattr(
        "plugins.oc_flow.executor._resolve_runtime",
        lambda model, provider: ("test-model", {}, {}),
    )

    token = set_hermes_home_override(profile_home)
    try:
        result = run_agent_task(AgentSpec(prompt="ambient profile task", toolsets=[]))
    finally:
        reset_hermes_home_override(token)

    assert result.ok is True, result.error
    assert constructed_dbs == [profile_home / "state.db"]
    assert constructed_agents[0]["session_db"].db_path == profile_home / "state.db"


def test_parallel_fanout(flow_db):
    src = """
results = parallel([(lambda i=i: agent(f"task {i}")) for i in range(5)])
result(results)
"""
    out = run_flow(source=src, agent_runner=_echo_runner)
    assert out.status == "completed", out.error
    assert out.result == [f"echo:task {i}" for i in range(5)]
    assert out.agent_count == 5


def test_parallel_preserves_separate_context_per_submission():
    marker = ContextVar("oc_flow_parallel_test", default="main-fallback")
    token = marker.set("engineering")
    runtime = FlowRuntime("parallel-context-test", max_concurrency=2)

    def task(value):
        inherited = marker.get()
        marker.set(value)
        return inherited, marker.get()

    try:
        out = runtime.parallel([
            lambda: task("worker-a"),
            lambda: task("worker-b"),
        ])
        assert out == [
            ("engineering", "worker-a"),
            ("engineering", "worker-b"),
        ]
        assert marker.get() == "engineering"
    finally:
        marker.reset(token)


def test_pipeline_stages_chain(flow_db):
    src = """
items = ["x", "y"]
out = pipeline(items, lambda it: agent(f"stage1 {it}"), lambda prev: agent(f"stage2 {prev}"))
result(out)
"""
    out = run_flow(source=src, agent_runner=_echo_runner)
    assert out.status == "completed", out.error
    # Each item flows stage1 -> stage2 independently.
    assert out.result == ["echo:stage2 echo:stage1 x", "echo:stage2 echo:stage1 y"]
    assert out.agent_count == 4


def test_pipeline_preserves_separate_context_per_item():
    marker = ContextVar("oc_flow_pipeline_test", default="main-fallback")
    token = marker.set("engineering")
    runtime = FlowRuntime("pipeline-context-test", max_concurrency=2)

    def stage_one(item):
        inherited = marker.get()
        marker.set(f"worker-{item}")
        return inherited

    def stage_two(inherited, item):
        return inherited, marker.get(), item

    try:
        out = runtime.pipeline(["a", "b"], stage_one, stage_two)
        assert out == [
            ("engineering", "worker-a", "a"),
            ("engineering", "worker-b", "b"),
        ]
        assert marker.get() == "engineering"
    finally:
        marker.reset(token)


def test_pipeline_stage_receives_item_and_index(flow_db):
    src = """
def stage2(prev, item, index):
    return f"{item}#{index}:{prev}"
out = pipeline(["a", "b"], lambda it: agent(it), stage2)
result(out)
"""
    out = run_flow(source=src, agent_runner=_echo_runner)
    assert out.status == "completed", out.error
    assert out.result == ["a#0:echo:a", "b#1:echo:b"]


# --------------------------------------------------------------------------- #
# Structured output
# --------------------------------------------------------------------------- #

def test_structured_schema_via_fake_runner(flow_db):
    src = """
SCHEMA = {"type": "object", "required": ["findings"],
          "properties": {"findings": {"type": "array"}}}
r = agent("find things", schema=SCHEMA)
result(r)
"""
    out = run_flow(source=src, agent_runner=fake_agent_runner)
    assert out.status == "completed", out.error
    assert out.result == {"findings": []}


# --------------------------------------------------------------------------- #
# Error handling
# --------------------------------------------------------------------------- #

def test_flow_that_raises_is_marked_failed(flow_db):
    src = "raise ValueError('boom')\n"
    out = run_flow(source=src, agent_runner=_echo_runner)
    assert out.status == "failed"
    assert "boom" in (out.error or "")
    assert db.get_run(out.run_id)["status"] == "failed"


def test_failed_agent_propagates(flow_db):
    def failing(spec: AgentSpec) -> AgentResult:
        return AgentResult(ok=False, error="model exploded")

    src = "result(agent('go'))\n"
    out = run_flow(source=src, agent_runner=failing)
    assert out.status == "failed"
    agents = db.list_agents(out.run_id)
    assert agents and agents[0]["status"] == "failed"


# --------------------------------------------------------------------------- #
# Resume — the cache key is content-addressed, so it survives concurrency
# --------------------------------------------------------------------------- #

def test_resume_skips_cached_agents(flow_db):
    calls = {"n": 0}
    lock = threading.Lock()

    def counting(spec: AgentSpec) -> AgentResult:
        with lock:
            calls["n"] += 1
        return AgentResult(text=f"r:{spec.prompt}", ok=True, api_calls=1)

    src = """
phase("p")
a = parallel([(lambda i=i: agent(f"task {i}")) for i in range(4)])
result(a)
"""
    out1 = run_flow(source=src, agent_runner=counting)
    assert out1.status == "completed"
    assert calls["n"] == 4
    first_result = out1.result

    # Resume the SAME run with the SAME script: every agent is a cache hit.
    out2 = run_flow(source=src, run_id=out1.run_id, resume=True, agent_runner=counting)
    assert out2.status == "completed", out2.error
    assert calls["n"] == 4  # no new runner invocations
    assert out2.result == first_result


def test_resume_runs_only_new_agents(flow_db):
    calls: List[str] = []
    lock = threading.Lock()

    def recording(spec: AgentSpec) -> AgentResult:
        with lock:
            calls.append(spec.prompt)
        return AgentResult(text=f"r:{spec.prompt}", ok=True)

    src1 = "result([agent('alpha'), agent('beta')])\n"
    out1 = run_flow(source=src1, agent_runner=recording)
    assert out1.status == "completed"
    assert calls == ["alpha", "beta"]

    # Edited script: 'alpha' cached, 'gamma' is new.
    src2 = "result([agent('alpha'), agent('gamma')])\n"
    out2 = run_flow(source=src2, run_id=out1.run_id, resume=True, agent_runner=recording)
    assert out2.status == "completed", out2.error
    assert "gamma" in calls
    assert calls.count("alpha") == 1  # alpha was NOT re-run
    assert out2.result == ["r:alpha", "r:gamma"]


# --------------------------------------------------------------------------- #
# Runner selection
# --------------------------------------------------------------------------- #

def test_parallel_is_actually_concurrent(flow_db):
    """Prove parallel() truly overlaps work and respects the cap — a purely
    sequential implementation would fail this (max overlap would be 1)."""
    import time

    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    def slow(spec: AgentSpec) -> AgentResult:
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.12)
        with lock:
            active["now"] -= 1
        return AgentResult(text="ok", ok=True)

    src = "result(parallel([(lambda i=i: agent(f't{i}')) for i in range(6)]))\n"
    out = run_flow(source=src, agent_runner=slow, max_concurrency=4)
    assert out.status == "completed", out.error
    assert active["max"] >= 2, "parallel() did not run concurrently"
    assert active["max"] <= 4, "parallel() exceeded the concurrency cap"


def test_cache_key_includes_cwd_profile_and_max_iterations():
    from plugins.oc_flow.runtime import _sha

    base = _sha(AgentSpec(prompt="p"))
    with_cwd = _sha(AgentSpec(prompt="p", extra={"cwd": "/tmp/wt1"}))
    with_profile_a = _sha(AgentSpec(prompt="p", extra={"profile_name": "engineering"}))
    with_profile_b = _sha(AgentSpec(prompt="p", extra={"profile_name": "research"}))
    with_iter = _sha(AgentSpec(prompt="p", max_iterations=99))
    # Specs that differ only by cwd, profile, or max_iterations must hash
    # differently, or resume could cross an isolation boundary.
    assert len({base, with_cwd, with_profile_a, with_profile_b, with_iter}) == 5


def test_resume_serves_latest_value_per_spec(flow_db):
    """Across edits, a re-introduced identical spec resumes to its NEWEST
    cached value, not an arbitrarily old one (the dedup-to-latest fix)."""
    counter = {"n": 0}
    lock = threading.Lock()

    def varying(spec: AgentSpec) -> AgentResult:
        with lock:
            counter["n"] += 1
            n = counter["n"]
        return AgentResult(text=f"v{n}", ok=True)

    # run1: same spec called twice -> two completed rows (v1, v2), same sha.
    src = "result([agent('dup'), agent('dup')])\n"
    out1 = run_flow(source=src, agent_runner=varying)
    assert out1.result == ["v1", "v2"]

    # resume: both calls are cache hits and both get the latest value (v2);
    # the runner is never invoked again.
    out2 = run_flow(source=src, run_id=out1.run_id, resume=True, agent_runner=varying)
    assert counter["n"] == 2
    assert out2.result == ["v2", "v2"]


def test_worktree_isolation_for_subagent(flow_db, tmp_path):
    """agent(worktree=True) runs the subagent in its own git worktree, and the
    worktree path (not the user cwd) is what the runner receives — while the
    resume key stays stable (hashed on the logical spec, not the worktree)."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@t.t"],
        ["git", "config", "user.name", "t"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
    (repo / "f.txt").write_text("hello\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True, capture_output=True)

    seen_cwds = []

    def capture_cwd(spec: AgentSpec) -> AgentResult:
        seen_cwds.append((spec.extra or {}).get("cwd"))
        return AgentResult(text="ok", ok=True)

    src = f"result(agent('edit a file', cwd={str(repo)!r}, worktree=True))\n"
    out = run_flow(source=src, agent_runner=capture_cwd)
    assert out.status == "completed", out.error
    # The runner saw a worktree path under .worktrees/, not the bare repo root.
    cwd = seen_cwds[0]
    assert cwd is not None and ".worktrees/hermes-flow-" in cwd
    # Unchanged worktree was auto-removed.
    assert not Path(cwd).exists()


def test_worktree_helpers(tmp_path):
    import subprocess

    from plugins.oc_flow import worktrees

    # Outside a git repo: graceful None.
    assert worktrees.create_worktree(str(tmp_path)) is None

    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.t"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, capture_output=True)
    (repo / "a").write_text("x")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True, capture_output=True)

    wt = worktrees.create_worktree(str(repo))
    assert wt and Path(wt["path"]).is_dir()
    assert not worktrees.worktree_has_changes(wt["path"])
    # A new file makes it dirty → cleanup keeps it.
    (Path(wt["path"]) / "new.txt").write_text("dirty")
    assert worktrees.worktree_has_changes(wt["path"]) is True
    assert worktrees.cleanup_if_unchanged(wt) is False
    assert Path(wt["path"]).exists()
    # Force remove.
    assert worktrees.remove_worktree(wt["path"], force=True) is True


def test_worktreeinclude_copies_gitignored_files(tmp_path):
    """A gitignored file listed in .worktreeinclude is copied into a new worktree
    (so a subagent gets e.g. its .env), while a non-listed gitignored file is not."""
    import subprocess

    from plugins.oc_flow import worktrees

    repo = tmp_path / "r"
    repo.mkdir()
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@t.t"],
        ["git", "config", "user.name", "t"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
    (repo / ".gitignore").write_text(".env\nsecret.txt\n")
    (repo / ".worktreeinclude").write_text(".env\n")  # only .env is opted in
    (repo / ".env").write_text("TOKEN=abc")
    (repo / "secret.txt").write_text("nope")
    (repo / "tracked.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True, capture_output=True)

    wt = worktrees.create_worktree(str(repo))
    assert wt is not None
    wt_path = Path(wt["path"])
    # .env was copied (listed + gitignored); secret.txt was NOT (gitignored but not listed).
    assert (wt_path / ".env").read_text() == "TOKEN=abc"
    assert not (wt_path / "secret.txt").exists()
    worktrees.remove_worktree(str(wt_path), force=True)


def test_resolve_default_runner_env(monkeypatch):
    monkeypatch.delenv("OC_FLOW_FAKE_AGENT", raising=False)
    assert resolve_default_runner() is run_agent_task
    monkeypatch.setenv("OC_FLOW_FAKE_AGENT", "1")
    assert resolve_default_runner() is fake_agent_runner


def test_fake_runner_stub_shapes():
    schema = {
        "type": "object",
        "required": ["title", "count", "ok", "tags"],
        "properties": {
            "title": {"type": "string"},
            "count": {"type": "integer"},
            "ok": {"type": "boolean"},
            "tags": {"type": "array"},
        },
    }
    res = fake_agent_runner(AgentSpec(prompt="x", schema=schema))
    assert res.ok
    assert res.structured == {"title": "fake", "count": 0, "ok": False, "tags": []}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def test_cli_list_and_show(flow_db, capsys):
    import argparse

    from plugins.oc_flow import cli

    # Seed a completed run via the engine.
    out = run_flow(source='result(agent("hi"))\n', agent_runner=_echo_runner)

    # Mirror how main.py wires a plugin CLI command: setup() receives the
    # `flow` subparser node and adds its own sub-subcommands.
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    flow_parser = subparsers.add_parser("flow")
    cli.setup(flow_parser)

    args = parser.parse_args(["flow", "list"])
    assert cli.handle(args) == 0
    listing = capsys.readouterr().out
    assert out.run_id in listing

    args = parser.parse_args(["flow", "show", out.run_id])
    assert cli.handle(args) == 0
    shown = capsys.readouterr().out
    assert "completed" in shown
    assert "echo:hi" in shown


def test_cli_show_unknown_run(flow_db, capsys):
    import argparse

    from plugins.oc_flow import cli

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    flow_parser = subparsers.add_parser("flow")
    cli.setup(flow_parser)
    args = parser.parse_args(["flow", "show", "flow_doesnotexist"])
    assert cli.handle(args) == 2
