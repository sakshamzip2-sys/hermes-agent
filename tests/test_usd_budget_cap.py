"""Tests for the hard USD budget caps (the Loop-Engineering money brake).

Covers:
  * The pure helper ``gateway.spend_tracker.usd_cap_status`` — session / day /
    month boundary crossings, the all-unset no-op, and exactly-at-cap.
  * The day/month USD ledger (``record_usd`` / ``usd_window_totals``).
  * ``read_usd_caps`` resolution from nested + flat config dicts.
  * A loop-level test proving ``agent.conversation_loop.run_conversation`` sets
    ``_turn_exit_reason == 'usd_budget_exhausted'`` and breaks once a cap is
    crossed (mirrors the existing iteration-budget exhaustion behavior).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gateway import spend_tracker as st


# ---------------------------------------------------------------------------
# usd_cap_status — pure unit tests
# ---------------------------------------------------------------------------

def test_all_unset_never_trips():
    # No caps configured at all → always None, even with big spend.
    assert st.usd_cap_status({}, session_cost_usd=999.0, day_usd=999.0, month_usd=999.0) is None
    assert st.usd_cap_status(None, session_cost_usd=999.0) is None
    # spend_limits present but no USD caps → still None.
    cfg = {"spend_limits": {"enabled": True, "org_monthly_tokens": 1000}}
    assert st.usd_cap_status(cfg, session_cost_usd=999.0, day_usd=999.0, month_usd=999.0) is None


def test_under_cap_returns_none():
    cfg = {"spend_limits": {"session_max_usd": 5.0, "daily_max_usd": 20.0, "monthly_max_usd": 200.0}}
    status = st.usd_cap_status(cfg, session_cost_usd=4.99, day_usd=19.5, month_usd=150.0)
    assert status is None


def test_session_cap_crossing():
    cfg = {"spend_limits": {"session_max_usd": 5.0}}
    assert st.usd_cap_status(cfg, session_cost_usd=4.99) is None
    status = st.usd_cap_status(cfg, session_cost_usd=5.01)
    assert status is not None and status.exceeded
    assert status.window == "session"
    assert status.cap_usd == 5.0


def test_day_cap_crossing():
    cfg = {"spend_limits": {"daily_max_usd": 20.0}}
    assert st.usd_cap_status(cfg, day_usd=19.99) is None
    status = st.usd_cap_status(cfg, day_usd=20.01)
    assert status is not None and status.exceeded
    assert status.window == "day"


def test_month_cap_crossing():
    cfg = {"spend_limits": {"monthly_max_usd": 200.0}}
    assert st.usd_cap_status(cfg, month_usd=199.99) is None
    status = st.usd_cap_status(cfg, month_usd=200.01)
    assert status is not None and status.exceeded
    assert status.window == "month"


def test_exactly_at_cap_trips():
    # >= semantics: an exactly-at-cap turn halts the loop before overspending.
    cfg = {"spend_limits": {"daily_max_usd": 20.0}}
    status = st.usd_cap_status(cfg, day_usd=20.0)
    assert status is not None and status.exceeded
    assert status.window == "day"
    assert status.spent_usd == 20.0


def test_session_checked_before_day_and_month():
    # All three over cap → session reported first (session → day → month order).
    cfg = {"spend_limits": {"session_max_usd": 1.0, "daily_max_usd": 1.0, "monthly_max_usd": 1.0}}
    status = st.usd_cap_status(cfg, session_cost_usd=5.0, day_usd=5.0, month_usd=5.0)
    assert status is not None and status.window == "session"


def test_flat_caps_dict_accepted():
    # usd_cap_status also accepts the flat caps dict stashed on agent._usd_caps.
    flat = {"daily_max_usd": 10.0}
    assert st.usd_cap_status(flat, day_usd=9.0) is None
    status = st.usd_cap_status(flat, day_usd=10.0)
    assert status is not None and status.window == "day"


def test_zero_and_negative_caps_are_unbounded():
    cfg = {"spend_limits": {"session_max_usd": 0, "daily_max_usd": -1, "monthly_max_usd": None}}
    assert st.usd_cap_status(cfg, session_cost_usd=1000.0, day_usd=1000.0, month_usd=1000.0) is None


# ---------------------------------------------------------------------------
# read_usd_caps — config resolution
# ---------------------------------------------------------------------------

def test_read_usd_caps_from_nested_config():
    cfg = {"spend_limits": {"session_max_usd": 5.0, "daily_max_usd": 0, "monthly_max_usd": 200.0}}
    caps = st.read_usd_caps(cfg)
    # Only caps > 0 survive.
    assert caps == {"session_max_usd": 5.0, "monthly_max_usd": 200.0}


def test_read_usd_caps_empty_when_unconfigured():
    assert st.read_usd_caps({}) == {}
    assert st.read_usd_caps({"spend_limits": {"enabled": True}}) == {}


# ---------------------------------------------------------------------------
# record_usd / usd_window_totals — persistence
# ---------------------------------------------------------------------------

@pytest.fixture
def temp_spend_db(tmp_path, monkeypatch):
    """Point the spend ledger at an isolated temp DB."""
    db = tmp_path / "spend.db"
    monkeypatch.setattr(st, "_default_db_path", lambda: db)
    st._db_connections.clear()
    yield db
    st._db_connections.clear()


def test_record_usd_noop_without_caps(temp_spend_db):
    # No USD cap configured → ledger is never touched.
    assert st.record_usd(5.0, config={}) == (0.0, 0.0)
    assert st.usd_window_totals(config={}) == {"day_usd": 0.0, "month_usd": 0.0}


def test_record_usd_accumulates_day_and_month(temp_spend_db):
    caps = {"daily_max_usd": 100.0}
    day1, month1 = st.record_usd(2.5, config=caps)
    assert day1 == pytest.approx(2.5)
    assert month1 == pytest.approx(2.5)
    day2, month2 = st.record_usd(1.5, config=caps)
    assert day2 == pytest.approx(4.0)
    assert month2 == pytest.approx(4.0)
    totals = st.usd_window_totals(config=caps)
    assert totals["day_usd"] == pytest.approx(4.0)
    assert totals["month_usd"] == pytest.approx(4.0)


# ---------------------------------------------------------------------------
# Loop-level test — run_conversation halts with usd_budget_exhausted
# ---------------------------------------------------------------------------

def test_conversation_loop_halts_on_usd_cap(temp_spend_db, monkeypatch):
    import agent.conversation_loop as cl
    import agent.turn_finalizer as tf
    from agent.iteration_budget import IterationBudget

    caps = {"daily_max_usd": 1.0}
    # Seed the ledger so today's spend already exceeds the cap, simulating a
    # prior cron fire / process restart that already burned the daily budget.
    st.record_usd(5.0, config=caps)
    assert st.usd_window_totals(config=caps)["day_usd"] == pytest.approx(5.0)

    # Stub the heavy per-turn prologue + finalization so we isolate the gate.
    ctx = SimpleNamespace(
        user_message="hi",
        original_user_message="hi",
        messages=[],
        conversation_history=[],
        active_system_prompt="sys",
        effective_task_id="task",
        turn_id="turn-1",
        current_turn_user_idx=0,
        should_review_memory=False,
        plugin_user_context=None,
        ext_prefetch_cache=None,
        preflight_compression_blocked=False,
    )
    monkeypatch.setattr(cl, "build_turn_context", lambda *a, **k: ctx)
    monkeypatch.setattr(
        tf, "finalize_turn",
        lambda *a, **k: {"turn_exit_reason": k.get("_turn_exit_reason")},
    )

    api_calls = {"n": 0}

    def _boom_call(*a, **k):  # pragma: no cover - must never run
        api_calls["n"] += 1
        raise AssertionError("API must not be called once the USD cap is crossed")

    agent = SimpleNamespace(
        api_mode="anthropic",
        max_iterations=5,
        iteration_budget=IterationBudget(5),
        _budget_grace_call=False,
        _interrupt_requested=False,
        quiet_mode=True,
        step_callback=None,
        session_estimated_cost_usd=0.0,
        _usd_caps=caps,
        _usd_day_spent=0.0,
        _usd_month_spent=0.0,
        _checkpoint_mgr=SimpleNamespace(new_turn=lambda: None),
        _api_call_count=0,
        _touch_activity=lambda *a, **k: None,
        _call_model=_boom_call,
    )

    result = cl.run_conversation(agent, "hi")

    assert result["turn_exit_reason"] == "usd_budget_exhausted"
    assert api_calls["n"] == 0


def test_conversation_loop_under_cap_does_not_break_early(temp_spend_db, monkeypatch):
    # Cap configured but spend under it: the gate is inert and the loop
    # proceeds past it (no spurious usd_budget_exhausted halt). We stop the
    # loop just past the gate, at the pre-API steer drain, to prove it got
    # there without driving a real API call.
    import agent.conversation_loop as cl
    import agent.turn_finalizer as tf
    from agent.iteration_budget import IterationBudget

    caps = {"daily_max_usd": 100.0}
    st.record_usd(5.0, config=caps)  # well under the $100 cap

    ctx = SimpleNamespace(
        user_message="hi",
        original_user_message="hi",
        messages=[],
        conversation_history=[],
        active_system_prompt="sys",
        effective_task_id="task",
        turn_id="turn-1",
        current_turn_user_idx=0,
        should_review_memory=False,
        plugin_user_context=None,
        ext_prefetch_cache=None,
        preflight_compression_blocked=False,
    )
    monkeypatch.setattr(cl, "build_turn_context", lambda *a, **k: ctx)
    monkeypatch.setattr(
        tf, "finalize_turn",
        lambda *a, **k: {"turn_exit_reason": k.get("_turn_exit_reason")},
    )

    reached = {"past_gate": False}

    class _StopLoop(Exception):
        pass

    def _drain(*a, **k):
        # Reached only if the USD gate did NOT break the loop.
        reached["past_gate"] = True
        raise _StopLoop

    agent = SimpleNamespace(
        api_mode="anthropic",
        max_iterations=5,
        iteration_budget=IterationBudget(5),
        _budget_grace_call=False,
        _interrupt_requested=False,
        quiet_mode=True,
        step_callback=None,
        session_estimated_cost_usd=0.0,
        _usd_caps=caps,
        _usd_day_spent=0.0,
        _usd_month_spent=0.0,
        _skill_nudge_interval=0,
        _checkpoint_mgr=SimpleNamespace(new_turn=lambda: None),
        _api_call_count=0,
        _touch_activity=lambda *a, **k: None,
        _drain_pending_steer=_drain,
    )

    with pytest.raises(_StopLoop):
        cl.run_conversation(agent, "hi")
    assert reached["past_gate"] is True
