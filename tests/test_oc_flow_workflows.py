"""Tests for the multi-agent workflow composer (plugins.oc_flow.workflows).

Stdlib + pytest only, no network, no LLM. The runner script is driven through
the real flow engine with an injected *recording* agent runner, so we can prove
the two things that matter: (1) spec validation, and (2) that a sequential
workflow actually threads each step's output into the next step's prompt (the
"agent 1 feeds agent 2" contract), while a parallel workflow does not.
"""

from __future__ import annotations

import json
from typing import List

import pytest

from plugins.oc_flow import db, workflows
from plugins.oc_flow.executor import AgentResult, AgentSpec
from plugins.oc_flow.runtime import run_flow


@pytest.fixture()
def flow_db(tmp_path, monkeypatch):
    """Isolate the oc_flow DB to a temp file and reset the cached connection."""
    monkeypatch.setenv("HERMES_OC_FLOW_DB", str(tmp_path / "oc_flow.db"))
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


def _recording_runner(seen: List[AgentSpec]):
    """An agent runner that records every spec and echoes a label-tagged output."""

    def _run(spec: AgentSpec) -> AgentResult:
        seen.append(spec)
        return AgentResult(text=f"OUTPUT_OF[{spec.label}]", ok=True, api_calls=1, model="fake")

    return _run


def _run_runner(tmp_path, spec: dict, seen: List[AgentSpec]):
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    return run_flow(
        script_path=str(workflows._RUNNER_PATH),
        args={"spec_file": str(spec_file)},
        agent_runner=_recording_runner(seen),
    )


# --------------------------------------------------------------------------- #
# Spec validation
# --------------------------------------------------------------------------- #

def test_validate_spec_normalizes_minimal():
    spec = workflows.validate_spec(
        {"steps": [{"agent_slug": "deep-research", "agent_name": "Deep Research", "prompt": "go"}]}
    )
    assert spec["mode"] == "sequential"
    assert spec["steps"][0]["agent_name"] == "Deep Research"
    assert spec["name"]  # auto-named


def test_validate_spec_default_name_uses_arrow_for_sequential():
    spec = workflows.validate_spec(
        {
            "mode": "sequential",
            "steps": [
                {"agent_slug": "deep-research", "agent_name": "Deep Research", "prompt": "a"},
                {"agent_slug": "finance", "agent_name": "Finance Agent", "prompt": "b"},
            ],
        }
    )
    assert spec["name"] == "Deep Research → Finance Agent"


def test_validate_spec_default_name_uses_plus_for_parallel():
    spec = workflows.validate_spec(
        {
            "mode": "parallel",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b"},
            ],
        }
    )
    assert spec["name"] == "A + B"


@pytest.mark.parametrize(
    "payload,msg",
    [
        ("nope", "JSON object"),
        ({"steps": []}, "non-empty"),
        ({"steps": [{"agent_name": "A"}]}, "needs a prompt"),
        ({"mode": "bogus", "steps": [{"prompt": "x"}]}, "mode must be"),
        ({"steps": [{"prompt": "x"}] * 9}, "too many"),
    ],
)
def test_validate_spec_rejects_bad_specs(payload, msg):
    with pytest.raises(workflows.WorkflowSpecError) as ei:
        workflows.validate_spec(payload)
    assert msg in str(ei.value)


def test_lean_meta_drops_system_prompts():
    spec = workflows.validate_spec(
        {"steps": [{"agent_slug": "finance", "agent_name": "Finance", "prompt": "p", "system_prompt": "SECRET SOUL"}]}
    )
    meta = workflows._lean_meta(spec)
    blob = json.dumps(meta)
    assert "SECRET SOUL" not in blob
    assert meta["workflow"]["steps"][0]["prompt"] == "p"


# --------------------------------------------------------------------------- #
# Execution — the core contract
# --------------------------------------------------------------------------- #

def test_sequential_threads_output_into_next_step(flow_db, tmp_path):
    spec = workflows.validate_spec(
        {
            "mode": "sequential",
            "steps": [
                {
                    "agent_slug": "deep-research",
                    "agent_name": "Deep Research",
                    "prompt": "research the topic",
                    "system_prompt": "YOU-ARE-RESEARCH",
                    "attachments": ["/tmp/data.csv"],
                },
                {
                    "agent_slug": "finance",
                    "agent_name": "Finance Agent",
                    "prompt": "model it",
                    "system_prompt": "YOU-ARE-FINANCE",
                },
            ],
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)

    assert outcome.status == "completed", outcome.error
    assert len(seen) == 2

    step1_prompt, step2_prompt = seen[0].prompt, seen[1].prompt
    # Persona system prompt is baked into each step.
    assert "YOU-ARE-RESEARCH" in step1_prompt
    assert "YOU-ARE-FINANCE" in step2_prompt
    # Attachment path is referenced for the agent to read.
    assert "/tmp/data.csv" in step1_prompt
    # The crux: step 2 receives step 1's output as context.
    assert "OUTPUT_OF[Deep Research]" in step2_prompt
    # And step 1 was NOT handed any prior output.
    assert "OUTPUT_OF[" not in step1_prompt

    # The run persisted two agent rows labeled by persona, plus two phases.
    agents = db.list_agents(outcome.run_id)
    assert [a["label"] for a in agents] == ["Deep Research", "Finance Agent"]
    phases = db.list_phases(outcome.run_id)
    assert len(phases) == 2
    assert phases[0]["title"].startswith("Step 1 — Deep Research")


def test_parallel_does_not_thread_output(flow_db, tmp_path):
    spec = workflows.validate_spec(
        {
            "mode": "parallel",
            "steps": [
                {"agent_name": "A", "prompt": "do a", "system_prompt": "SP-A"},
                {"agent_name": "B", "prompt": "do b", "system_prompt": "SP-B"},
            ],
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)

    assert outcome.status == "completed", outcome.error
    assert len(seen) == 2
    # No step carries another step's output in parallel mode.
    for s in seen:
        assert "OUTPUT_OF[" not in s.prompt
    agents = db.list_agents(outcome.run_id)
    assert {a["label"] for a in agents} == {"A", "B"}


def test_runner_fails_loudly_on_unreadable_spec(flow_db, tmp_path):
    # A spec_file that can't be read must mark the run failed, not silently
    # complete with zero steps and no output.
    outcome = run_flow(
        script_path=str(workflows._RUNNER_PATH),
        args={"spec_file": str(tmp_path / "does-not-exist.json")},
        agent_runner=_recording_runner([]),
    )
    assert outcome.status == "failed"
    assert outcome.error


def test_runner_fails_loudly_on_empty_steps(flow_db, tmp_path):
    spec_file = tmp_path / "empty.json"
    spec_file.write_text(json.dumps({"mode": "sequential", "steps": []}))
    outcome = run_flow(
        script_path=str(workflows._RUNNER_PATH),
        args={"spec_file": str(spec_file)},
        agent_runner=_recording_runner([]),
    )
    assert outcome.status == "failed"
    assert "no steps" in (outcome.error or "").lower()


def test_stage_upload_strips_newlines(tmp_path, monkeypatch):
    monkeypatch.setattr(workflows, "_hermes_root", lambda: tmp_path)
    info = workflows.stage_upload("re\nport\r.pdf", b"x")
    assert "\n" not in info["filename"] and "\r" not in info["filename"]
    assert info["filename"] == "report.pdf"


def test_stage_upload_writes_file(tmp_path, monkeypatch):
    monkeypatch.setattr(workflows, "_hermes_root", lambda: tmp_path)
    info = workflows.stage_upload("report.pdf", b"hello-bytes")
    from pathlib import Path

    p = Path(info["path"])
    assert p.is_file()
    assert p.read_bytes() == b"hello-bytes"
    assert info["filename"] == "report.pdf"
    assert info["bytes"] == 11
    # Staged under the redirected root, never the real ~/.hermes.
    assert str(tmp_path) in info["path"]


def test_stage_upload_sanitizes_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(workflows, "_hermes_root", lambda: tmp_path)
    info = workflows.stage_upload("../../etc/passwd", b"x")
    from pathlib import Path

    assert Path(info["path"]).name == "passwd"  # basename only, no traversal
    assert str(tmp_path) in info["path"]
