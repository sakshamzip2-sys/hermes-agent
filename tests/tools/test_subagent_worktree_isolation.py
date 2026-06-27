"""Per-subagent git worktree isolation (``delegation.subagent_worktree_isolation``).

When enabled, each delegated child runs in its OWN ``.worktrees/<name>``
checkout on a throwaway ``hermes/subagent-<id>`` branch, so two concurrent
sub-agents editing the same repo can't clobber each other. The child is steered
into the worktree via the existing per-task ``cwd`` override seam
(``register_task_env_overrides`` → ``resolve_task_overrides``); an unchanged
worktree is removed on completion (and the override cleared), a changed one is
kept for merging.

Default (flag unset/false) is a strict no-op: the helper returns ``None`` and
registers no override, so existing behavior — every child sharing the parent's
checkout — is unchanged.
"""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import delegate_tool, subagent_worktree, terminal_tool


@pytest.fixture(autouse=True)
def _clean_overrides():
    yield
    for sid in list(terminal_tool._task_env_overrides.keys()):
        terminal_tool.clear_task_env_overrides(sid)


def _init_repo(path: Path) -> Path:
    """Initialise a tiny git repo with one commit so HEAD resolves."""
    path.mkdir(parents=True, exist_ok=True)

    def run(*args):
        subprocess.run(
            ["git", *args], cwd=str(path), check=True,
            capture_output=True, text=True,
        )

    run("init", "-q")
    run("config", "user.email", "test@example.com")
    run("config", "user.name", "Test")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    run("add", "README.md")
    run("commit", "-q", "-m", "init")
    return path


# --- _get_subagent_worktree_isolation (config getter) ----------------------

def test_getter_defaults_false(monkeypatch):
    monkeypatch.setattr(delegate_tool, "_load_config", lambda: {})
    assert delegate_tool._get_subagent_worktree_isolation() is False


def test_getter_explicit_false(monkeypatch):
    monkeypatch.setattr(
        delegate_tool, "_load_config",
        lambda: {"subagent_worktree_isolation": False},
    )
    assert delegate_tool._get_subagent_worktree_isolation() is False


@pytest.mark.parametrize("value", [True, "true", "yes", "1", "on"])
def test_getter_truthy_variants(monkeypatch, value):
    monkeypatch.setattr(
        delegate_tool, "_load_config",
        lambda: {"subagent_worktree_isolation": value},
    )
    assert delegate_tool._get_subagent_worktree_isolation() is True


# --- _maybe_worktree_isolate_child: flag OFF (default = exact current behavior)

def test_flag_off_returns_none_and_registers_no_override(monkeypatch):
    monkeypatch.setattr(delegate_tool, "_load_config", lambda: {})
    # _resolve_workspace_hint should not even matter when the flag is off, but
    # provide a parent anyway to prove the early-return is solely the gate.
    parent = SimpleNamespace(cwd="/some/dir")
    handle = delegate_tool._maybe_worktree_isolate_child("sa-1-off", parent)
    assert handle is None
    assert "sa-1-off" not in terminal_tool._task_env_overrides


def test_flag_off_explicit_false_returns_none(monkeypatch):
    monkeypatch.setattr(
        delegate_tool, "_load_config",
        lambda: {"subagent_worktree_isolation": False},
    )
    parent = SimpleNamespace(cwd="/some/dir")
    assert delegate_tool._maybe_worktree_isolate_child("sa-1b-off", parent) is None
    assert "sa-1b-off" not in terminal_tool._task_env_overrides


# --- _maybe_worktree_isolate_child: flag ON --------------------------------

def test_flag_on_registers_cwd_override(monkeypatch):
    fake_handle = {
        "path": "/repo/.worktrees/subagent-abcd1234",
        "branch": "hermes/subagent-abcd1234",
        "repo_root": "/repo",
    }
    monkeypatch.setattr(
        delegate_tool, "_load_config",
        lambda: {"subagent_worktree_isolation": True},
    )
    monkeypatch.setattr(delegate_tool, "_resolve_workspace_hint", lambda pa: "/repo")
    # create_worktree is monkeypatched; the helper imports it lazily from the
    # subagent_worktree module, so patching the module attr is picked up.
    monkeypatch.setattr(subagent_worktree, "create_worktree", lambda cwd: fake_handle)

    handle = delegate_tool._maybe_worktree_isolate_child("sa-2-on", object())

    assert handle == fake_handle
    # The child is steered into the worktree via the existing cwd-override seam.
    assert terminal_tool._task_env_overrides["sa-2-on"] == {"cwd": fake_handle["path"]}
    # A cwd-only override is NOT an isolation key — it must not spin up a
    # separate container (collapses to the shared 'default' container id).
    assert terminal_tool._resolve_container_task_id("sa-2-on") == "default"


def test_flag_on_no_workspace_hint_returns_none(monkeypatch):
    monkeypatch.setattr(
        delegate_tool, "_load_config",
        lambda: {"subagent_worktree_isolation": True},
    )
    monkeypatch.setattr(delegate_tool, "_resolve_workspace_hint", lambda pa: None)
    # create_worktree must never be reached when there is no workspace hint.
    monkeypatch.setattr(
        subagent_worktree, "create_worktree",
        lambda cwd: pytest.fail("create_worktree should not run without a hint"),
    )
    assert delegate_tool._maybe_worktree_isolate_child("sa-3-nohint", object()) is None
    assert "sa-3-nohint" not in terminal_tool._task_env_overrides


def test_flag_on_create_worktree_failure_returns_none(monkeypatch):
    monkeypatch.setattr(
        delegate_tool, "_load_config",
        lambda: {"subagent_worktree_isolation": True},
    )
    monkeypatch.setattr(delegate_tool, "_resolve_workspace_hint", lambda pa: "/repo")
    monkeypatch.setattr(subagent_worktree, "create_worktree", lambda cwd: None)
    assert delegate_tool._maybe_worktree_isolate_child("sa-4-fail", object()) is None
    assert "sa-4-fail" not in terminal_tool._task_env_overrides


# --- subagent_worktree module helpers (real git) ---------------------------

def test_create_worktree_real_repo(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    handle = subagent_worktree.create_worktree(str(repo))
    assert handle is not None
    assert handle["branch"].startswith("hermes/subagent-")
    wt_path = Path(handle["path"])
    assert wt_path.is_dir()
    assert wt_path.parent == repo / ".worktrees"
    # A freshly created worktree off HEAD has no changes.
    assert subagent_worktree.worktree_has_changes(handle["path"]) is False


def test_create_worktree_outside_repo_returns_none(tmp_path):
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    assert subagent_worktree.create_worktree(str(not_a_repo)) is None


def test_cleanup_if_unchanged_removes_unchanged(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    handle = subagent_worktree.create_worktree(str(repo))
    assert handle is not None
    wt_path = Path(handle["path"])
    assert wt_path.is_dir()

    removed = subagent_worktree.cleanup_if_unchanged(handle)
    assert removed is True
    assert not wt_path.exists()


def test_cleanup_if_unchanged_keeps_changed(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    handle = subagent_worktree.create_worktree(str(repo))
    assert handle is not None
    wt_path = Path(handle["path"])
    # Simulate the sub-agent leaving work behind.
    (wt_path / "new_file.txt").write_text("subagent work\n", encoding="utf-8")
    assert subagent_worktree.worktree_has_changes(handle["path"]) is True

    removed = subagent_worktree.cleanup_if_unchanged(handle)
    assert removed is False
    assert wt_path.is_dir()  # kept for merging


def test_cleanup_if_unchanged_none_is_noop():
    # Isolation never applied → handle is None → no-op, no raise.
    assert subagent_worktree.cleanup_if_unchanged(None) is False


# --- _cleanup_child_worktree: removes unchanged worktree AND clears override -

def test_cleanup_child_worktree_removes_and_clears_override(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    handle = subagent_worktree.create_worktree(str(repo))
    assert handle is not None
    wt_path = Path(handle["path"])

    sid = "sa-9-clean"
    terminal_tool.register_task_env_overrides(sid, {"cwd": handle["path"]})
    assert sid in terminal_tool._task_env_overrides

    child = SimpleNamespace(_subagent_worktree=handle, _subagent_id=sid)
    delegate_tool._cleanup_child_worktree(child)

    # Unchanged worktree removed, and the per-child cwd override cleared.
    assert not wt_path.exists()
    assert sid not in terminal_tool._task_env_overrides


def test_cleanup_child_worktree_noop_without_handle():
    child = SimpleNamespace(_subagent_worktree=None, _subagent_id="sa-10-none")
    # Must not raise and must not touch overrides.
    delegate_tool._cleanup_child_worktree(child)
    assert "sa-10-none" not in terminal_tool._task_env_overrides


def test_cleanup_child_worktree_keeps_changed_but_clears_override(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    handle = subagent_worktree.create_worktree(str(repo))
    assert handle is not None
    wt_path = Path(handle["path"])
    (wt_path / "left_behind.txt").write_text("work\n", encoding="utf-8")

    sid = "sa-11-keep"
    terminal_tool.register_task_env_overrides(sid, {"cwd": handle["path"]})

    child = SimpleNamespace(_subagent_worktree=handle, _subagent_id=sid)
    delegate_tool._cleanup_child_worktree(child)

    # Changed worktree kept for merging, but the stale override is still cleared.
    assert wt_path.is_dir()
    assert sid not in terminal_tool._task_env_overrides
