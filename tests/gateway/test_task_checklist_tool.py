"""Tests for the agent-callable task_checklist tool (I/O wrapper + registration).

The render/state logic is covered in test_task_checklist.py; here we prove the
tool: posts on start, edits in place on update, falls back to a new post when
edit fails, gates correctly, and is registered + discoverable.
"""

from __future__ import annotations

import json

import pytest

import tools.task_checklist_tool as tct


class _Result:
    def __init__(self, success=True, message_id="m1", error=None):
        self.success = success
        self.message_id = message_id
        self.error = error


class _FakeAdapter:
    """Sync stand-in; with _run_async monkeypatched to identity, the tool's
    ``_run_async(adapter.send(...))`` returns these results directly."""

    def __init__(self, edit_ok=True):
        self.sends = []
        self.edits = []
        self._edit_ok = edit_ok

    def send(self, chat_id, content, metadata=None):
        self.sends.append({"chat_id": chat_id, "content": content, "metadata": metadata})
        return _Result(success=True, message_id=f"msg{len(self.sends)}")

    def edit_message(self, chat_id, message_id, content, finalize=False):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "content": content})
        return _Result(success=self._edit_ok, message_id=message_id)


@pytest.fixture(autouse=True)
def _wire(monkeypatch):
    """Point the tool at a live 'slack' chat + a fake adapter, and make
    _run_async a passthrough so the fake's sync returns flow through."""
    monkeypatch.setattr(tct, "_session_target", lambda: ("slack", "C123", None))
    adapter = _FakeAdapter()
    monkeypatch.setattr(tct, "_resolve_adapter", lambda platform: adapter)
    import model_tools
    monkeypatch.setattr(model_tools, "_run_async", lambda x: x, raising=False)
    # Clear cross-test state in the module store.
    with tct._STORE_LOCK:
        tct._STORE.clear()
    return adapter


def _call(**args):
    return json.loads(tct.task_checklist_tool(args))


def test_start_posts_checklist(_wire):
    out = _call(action="start", goal="Ship X", stages=["plan", "build", "test"])
    assert out["ok"] is True and out["delivered"] is True
    assert len(_wire.sends) == 1
    posted = _wire.sends[0]["content"]
    assert "Ship X" in posted and "plan" in posted
    # First stage marked in progress.
    assert tct.tc._MARKERS[tct.tc.IN_PROGRESS] in posted


def test_start_requires_stages(_wire):
    out = _call(action="start", goal="X", stages=[])
    assert "error" in out
    assert _wire.sends == []


def test_advance_edits_in_place(_wire):
    _call(action="start", goal="X", stages=["a", "b"])
    out = _call(action="advance", note="did a")
    assert out["ok"] is True
    # Edited the SAME message, did not post a second one.
    assert len(_wire.edits) == 1
    assert len(_wire.sends) == 1
    assert _wire.edits[0]["message_id"] == "msg1"
    assert "did a" in out["checklist"]
    assert tct.tc._MARKERS[tct.tc.DONE] in out["checklist"]


def test_update_specific_stage(_wire):
    _call(action="start", goal="X", stages=["a", "b", "c"])
    out = _call(action="update", index=2, status="failed", note="broke")
    assert out["ok"] is True
    assert "broke" in out["checklist"]
    assert tct.tc._MARKERS[tct.tc.FAILED] in out["checklist"]


def test_update_rejects_bad_index(_wire):
    _call(action="start", goal="X", stages=["a"])
    out = _call(action="update", index=9, status="done")
    assert "error" in out


def test_finish_resolves_all(_wire):
    _call(action="start", goal="X", stages=["a", "b"])
    out = _call(action="finish")
    assert "All steps complete." in out["checklist"]


def test_mutation_without_start_errors(_wire):
    out = _call(action="advance")
    assert "error" in out
    assert "start" in out["error"].lower()


def test_unknown_action_errors(_wire):
    _call(action="start", goal="X", stages=["a"])
    out = _call(action="nonsense")
    assert "error" in out


def test_no_active_chat_errors(monkeypatch, _wire):
    monkeypatch.setattr(tct, "_session_target", lambda: (None, None, None))
    out = _call(action="start", goal="X", stages=["a"])
    assert "error" in out


def test_edit_failure_falls_back_to_repost(monkeypatch, _wire):
    # Adapter that refuses edits -> tool must re-post instead of silently losing it.
    adapter = _FakeAdapter(edit_ok=False)
    monkeypatch.setattr(tct, "_resolve_adapter", lambda platform: adapter)
    _call(action="start", goal="X", stages=["a", "b"])
    assert len(adapter.sends) == 1
    _call(action="advance")
    assert len(adapter.edits) == 1      # tried to edit
    assert len(adapter.sends) == 2      # edit failed -> re-posted


def test_non_dict_args_errors():
    out = json.loads(tct.task_checklist_tool("not a dict"))
    assert "error" in out


# ---------------------------------------------------------------------------
# Registration + gating
# ---------------------------------------------------------------------------

def test_tool_is_registered():
    from tools.registry import registry
    # Importing the module above registered it.
    assert registry.get_entry("task_checklist") is not None
    assert "task_checklist" in registry.get_all_tool_names()
    assert registry.get_schema("task_checklist")["name"] == "task_checklist"


def test_registered_dispatch_routes_to_handler(_wire):
    # Prove the registered NAME routes to our handler end-to-end via the registry.
    from tools.registry import registry
    raw = registry.dispatch("task_checklist", {"action": "start", "goal": "Z", "stages": ["a"]})
    out = json.loads(raw)
    assert out["ok"] is True
    assert len(_wire.sends) == 1


def test_gate_allows_messaging_blocks_cli(monkeypatch):
    import gateway.session_context as sc
    monkeypatch.setattr(sc, "get_session_env", lambda k, d="": "slack" if "PLATFORM" in k else d)
    assert tct._check_task_checklist() is True
    monkeypatch.setattr(sc, "get_session_env", lambda k, d="": "local" if "PLATFORM" in k else d)
    assert tct._check_task_checklist() is False
    monkeypatch.setattr(sc, "get_session_env", lambda k, d="": "")
    assert tct._check_task_checklist() is False
