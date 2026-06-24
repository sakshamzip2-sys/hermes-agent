"""Verify the finance quant-research-loop skill: it is a real, discoverable skill
that ports loop engineering (maker-checker, lessons memory, externally-checkable
stop conditions) while keeping the finance soul's hard boundary - execution is
gated behind human sign-off, never auto-traded.

Real file IO and the real gate script, no mocks.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "profile_templates" / "finance" / "skills" / "quant-research-loop"
SCRIPT = SKILL / "scripts" / "quant_loop.py"


def _load_quant_loop():
    spec = importlib.util.spec_from_file_location("quant_loop", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---- skill membrane ---------------------------------------------------------

def test_skill_files_exist():
    assert (SKILL / "SKILL.md").exists()
    assert SCRIPT.exists()
    for ref in ("alpha-research-rules.md", "backtest-verification.md", "STATE.template.md"):
        assert (SKILL / "references" / ref).exists(), f"missing reference: {ref}"


def test_skill_has_frontmatter_name_and_triggers():
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---")
    assert "name: quant-research-loop" in text
    # A description with explicit trigger phrases (how v2 surfaces the skill).
    assert "Triggers on" in text


def test_skill_is_discoverable_by_the_profile_glob():
    # The finance profile loads skills via skills/*/SKILL.md - this new one must
    # be picked up by that same glob, same as the existing test_finance_profile.
    found = {p.parent.name for p in (SKILL.parent).glob("*/SKILL.md")}
    assert "quant-research-loop" in found


def test_skill_encodes_maker_checker_and_signoff_gate_not_autotrade():
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8").lower()
    # maker-checker separation
    assert "maker-checker" in text or "maker checker" in text
    assert "independent" in text and "verifier" in text or "checker" in text
    # human sign-off gate is explicit
    assert "sign off" in text or "sign-off" in text or "signoff" in text
    # and it explicitly is NOT auto-execution
    assert "auto-mode" in text or "auto mode" in text or "auto-execut" in text
    assert "gate" in text
    # externally checkable stop condition (the article's central warning)
    assert "stop condition" in text


# ---- enforced gate invariants (the real ground truth) -----------------------

def test_proposed_signal_with_no_verification_is_blocked(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    label, code = ql.gate(state, "a")
    assert (label, code) == ql.BLOCKED
    assert code == 3


def test_maker_cannot_verify_own_signal(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    with pytest.raises(ValueError, match="maker-checker"):
        ql.verify(state, "a", by="maker", verdict="pass", metrics={})


def test_passing_verification_alone_awaits_signoff_never_cleared(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    ql.verify(state, "a", by="checker", verdict="pass", metrics={"sharpe": "1.7"})
    label, code = ql.gate(state, "a")
    assert (label, code) == ql.AWAITING_SIGNOFF
    assert code == 4  # passed research, still NOT executable without a human


def test_cannot_sign_off_without_passing_verification(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    with pytest.raises(ValueError, match="not passed independent"):
        ql.approve(state, "a", approver="pm", note="lgtm")


def test_verified_and_signed_off_clears_for_execution(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    ql.verify(state, "a", by="checker", verdict="pass", metrics={"sharpe": "1.7"})
    ql.approve(state, "a", approver="pm", note="reviewed")
    label, code = ql.gate(state, "a")
    assert (label, code) == ql.CLEARED
    assert code == 0


def test_failed_verification_is_rejected(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    ql.verify(state, "a", by="checker", verdict="fail", metrics={"sharpe": "0.3"})
    label, code = ql.gate(state, "a")
    assert (label, code) == ql.REJECTED
    assert code == 5


def test_identity_spoof_via_case_or_whitespace_is_rejected(tmp_path):
    # The whole skill rests on maker != checker. Make sure ` Maker ` / `MAKER`
    # cannot pose as a second identity for `maker`.
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    for spoof in (" maker ", "MAKER", "Maker"):
        with pytest.raises(ValueError, match="maker-checker"):
            ql.verify(state, "a", by=spoof, verdict="pass", metrics={})


def test_approver_cannot_be_maker_or_checker(tmp_path):
    # The human sign-off must be a genuinely independent third party.
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.propose(state, "a", by="maker", thesis="t")
    ql.verify(state, "a", by="checker", verdict="pass", metrics={"sharpe": "1.7"})
    with pytest.raises(ValueError, match="approver"):
        ql.approve(state, "a", approver=" Maker ", note="self")   # == proposer
    with pytest.raises(ValueError, match="approver"):
        ql.approve(state, "a", approver="CHECKER", note="self")   # == verifier
    # a real third party works
    ql.approve(state, "a", approver="pm@firm", note="ok")
    assert ql.gate_decision(state["signals"]["a"]) == ql.CLEARED


def test_lessons_are_appendable_self_improving_memory(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    ql.add_lesson(state, "Momentum blew up on FOMC day; kill on FOMC.")
    assert len(state["lessons"]) == 1
    assert "FOMC" in state["lessons"][0]["lesson"]
    assert state["lessons"][0]["date"]  # dated


def test_promote_appends_lessons_to_rulebook_and_is_idempotent(tmp_path):
    ql = _load_quant_loop()
    state = ql.init_state(tmp_path / "s.json")
    rules = tmp_path / "alpha-research-rules.md"
    rules.write_text("# rules\n\n## Lessons learned\n", encoding="utf-8")
    ql.add_lesson(state, "Skip earnings windows.")
    ql.add_lesson(state, "Kill momentum on FOMC.")
    n = ql.promote_lessons(state, rules)
    assert n == 2
    body = rules.read_text(encoding="utf-8")
    assert "Skip earnings windows." in body and "Kill momentum on FOMC." in body
    assert all(le["promoted"] for le in state["lessons"])
    # idempotent: nothing new to promote, file unchanged
    assert ql.promote_lessons(state, rules) == 0
    assert rules.read_text(encoding="utf-8") == body
