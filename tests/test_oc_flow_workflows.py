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


def test_validate_spec_resolves_per_step_edges():
    spec = workflows.validate_spec(
        {
            "mode": "sequential",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b", "edge": "sequential"},
                {"agent_name": "C", "prompt": "c", "edge": "parallel"},
            ],
        }
    )
    # First step never has an incoming edge.
    assert spec["steps"][0]["edge"] is None
    assert spec["steps"][1]["edge"] == "sequential"
    assert spec["steps"][2]["edge"] == "parallel"


def test_validate_spec_edge_falls_back_to_global_mode():
    # A later step with no edge inherits the run-level mode (old single-mode spec).
    spec = workflows.validate_spec(
        {
            "mode": "parallel",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b"},
            ],
        }
    )
    assert spec["steps"][0]["edge"] is None
    assert spec["steps"][1]["edge"] == "parallel"


def test_validate_spec_ignores_edge_on_first_step():
    spec = workflows.validate_spec(
        {"steps": [{"agent_name": "A", "prompt": "a", "edge": "parallel"}]}
    )
    assert spec["steps"][0]["edge"] is None


def test_validate_spec_rejects_bad_edge():
    with pytest.raises(workflows.WorkflowSpecError) as ei:
        workflows.validate_spec(
            {
                "steps": [
                    {"agent_name": "A", "prompt": "a"},
                    {"agent_name": "B", "prompt": "b", "edge": "diagonal"},
                ]
            }
        )
    assert "edge must be" in str(ei.value)


def test_validate_spec_mixed_default_name():
    spec = workflows.validate_spec(
        {
            "mode": "sequential",
            "steps": [
                {"agent_name": "Deep Research", "prompt": "a"},
                {"agent_name": "Finance Agent", "prompt": "b", "edge": "sequential"},
                {"agent_name": "Legal Agent", "prompt": "c", "edge": "parallel"},
            ],
        }
    )
    assert spec["name"] == "Deep Research → Finance Agent + Legal Agent"


def test_description_reports_mixed():
    spec = workflows.validate_spec(
        {
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b", "edge": "sequential"},
                {"agent_name": "C", "prompt": "c", "edge": "parallel"},
            ]
        }
    )
    assert workflows._description(spec) == "Mixed workflow · 3 agents"


def test_lean_meta_carries_per_step_edge():
    spec = workflows.validate_spec(
        {
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b", "edge": "parallel"},
            ]
        }
    )
    meta = workflows._lean_meta(spec)
    steps = meta["workflow"]["steps"]
    assert steps[0]["edge"] is None
    assert steps[1]["edge"] == "parallel"


def _by_label(seen: List[AgentSpec]) -> dict:
    """Map each recorded agent's label to its composed prompt (order-independent)."""
    return {s.label: s.prompt for s in seen}


def test_mixed_seq_then_parallel_user_scenario(flow_db, tmp_path):
    """The exact case the user described:

    Deep Research --sequential--> Finance --parallel--> Legal.
    Finance and Legal both run AFTER Deep Research, in parallel with each other,
    and both receive Deep Research's output (and NOT each other's).
    """
    spec = workflows.validate_spec(
        {
            "mode": "sequential",
            "steps": [
                {"agent_name": "Deep Research", "prompt": "research", "system_prompt": "DR"},
                {"agent_name": "Finance Agent", "prompt": "model", "edge": "sequential"},
                {"agent_name": "Legal Agent", "prompt": "review", "edge": "parallel"},
            ],
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)
    assert outcome.status == "completed", outcome.error
    assert len(seen) == 3

    prompts = _by_label(seen)
    # Deep Research is the head of the chain — no prior output handed in.
    assert "OUTPUT_OF[" not in prompts["Deep Research"]
    # Finance and Legal both receive Deep Research's output...
    assert "OUTPUT_OF[Deep Research]" in prompts["Finance Agent"]
    assert "OUTPUT_OF[Deep Research]" in prompts["Legal Agent"]
    # ...but NOT each other's (they are parallel siblings in the same group).
    assert "OUTPUT_OF[Legal Agent]" not in prompts["Finance Agent"]
    assert "OUTPUT_OF[Finance Agent]" not in prompts["Legal Agent"]

    # Two groups → two phases: a single-agent step then a 2-agent parallel group.
    phases = db.list_phases(outcome.run_id)
    titles = [p["title"] for p in phases]
    assert len(phases) == 2
    assert titles[0].startswith("Step 1 — Deep Research")
    assert "Parallel (2 agents)" in titles[1]


def test_mixed_parallel_then_sequential_combines_group_output(flow_db, tmp_path):
    """A --parallel--> B --sequential--> C.

    A and B fan out together (a 2-agent group); C runs after and receives BOTH
    A's and B's outputs combined.
    """
    spec = workflows.validate_spec(
        {
            "mode": "sequential",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b", "edge": "parallel"},
                {"agent_name": "C", "prompt": "c", "edge": "sequential"},
            ],
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)
    assert outcome.status == "completed", outcome.error
    assert len(seen) == 3

    prompts = _by_label(seen)
    # The fan-out group gets no prior context.
    assert "OUTPUT_OF[" not in prompts["A"]
    assert "OUTPUT_OF[" not in prompts["B"]
    # C receives the combined output of the whole previous group.
    assert "OUTPUT_OF[A]" in prompts["C"]
    assert "OUTPUT_OF[B]" in prompts["C"]


def test_per_step_edge_overrides_global_mode(flow_db, tmp_path):
    """Global mode=parallel, but a step's edge=sequential splits the group."""
    spec = workflows.validate_spec(
        {
            "mode": "parallel",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b"},  # edge inherits parallel
                {"agent_name": "C", "prompt": "c", "edge": "sequential"},
            ],
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)
    assert outcome.status == "completed", outcome.error

    prompts = _by_label(seen)
    # A and B are one parallel group (no threading between them).
    assert "OUTPUT_OF[" not in prompts["A"]
    assert "OUTPUT_OF[" not in prompts["B"]
    # C is split off by its sequential edge and receives A+B's combined output.
    assert "OUTPUT_OF[A]" in prompts["C"]
    assert "OUTPUT_OF[B]" in prompts["C"]


def test_outputs_stay_aligned_with_step_order(flow_db, tmp_path):
    """The result's outputs[] must be indexed by step order regardless of grouping."""
    spec = workflows.validate_spec(
        {
            "mode": "sequential",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b", "edge": "parallel"},
                {"agent_name": "C", "prompt": "c", "edge": "sequential"},
            ],
        }
    )
    outcome = _run_runner(tmp_path, spec, [])
    assert outcome.status == "completed", outcome.error
    outputs = outcome.result["outputs"]
    assert outputs == [
        "OUTPUT_OF[A]",
        "OUTPUT_OF[B]",
        "OUTPUT_OF[C]",
    ]
    # The result echoes each step's resolved edge for the UI.
    assert [s["edge"] for s in outcome.result["steps"]] == [None, "parallel", "sequential"]


def test_parallel_siblings_each_get_own_prompt(flow_db, tmp_path):
    """Guards the parallel `_make` closure: each sibling must carry its OWN task,
    not a late-bound copy of the last step's prompt."""
    spec = workflows.validate_spec(
        {
            "steps": [
                {"agent_name": "A", "prompt": "TASK_A"},
                {"agent_name": "B", "prompt": "TASK_B", "edge": "parallel"},
                {"agent_name": "C", "prompt": "TASK_C", "edge": "parallel"},
            ]
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)
    assert outcome.status == "completed", outcome.error
    prompts = _by_label(seen)
    assert "TASK_A" in prompts["A"]
    assert "TASK_B" in prompts["B"] and "TASK_C" not in prompts["B"]
    assert "TASK_C" in prompts["C"] and "TASK_B" not in prompts["C"]


def test_three_way_parallel_combines_into_sequential(flow_db, tmp_path):
    """A 3-agent parallel group's combined output feeds the next sequential step."""
    spec = workflows.validate_spec(
        {
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b", "edge": "parallel"},
                {"agent_name": "C", "prompt": "c", "edge": "parallel"},
                {"agent_name": "D", "prompt": "d", "edge": "sequential"},
            ]
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)
    assert outcome.status == "completed", outcome.error
    assert outcome.result["groups"] == [[0, 1, 2], [3]]
    prompts = _by_label(seen)
    for upstream in ("A", "B", "C"):
        assert f"OUTPUT_OF[{upstream}]" in prompts["D"]


def test_legacy_global_parallel_still_one_group(flow_db, tmp_path):
    """An old spec (only top-level mode, no per-step edge) keeps working."""
    spec = workflows.validate_spec(
        {
            "mode": "parallel",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b"},
                {"agent_name": "C", "prompt": "c"},
            ],
        }
    )
    seen: List[AgentSpec] = []
    outcome = _run_runner(tmp_path, spec, seen)
    assert outcome.status == "completed", outcome.error
    # All three fan out together — one group, no output threading at all.
    for s in seen:
        assert "OUTPUT_OF[" not in s.prompt
    phases = db.list_phases(outcome.run_id)
    assert len(phases) == 1
    assert "Parallel (3 agents)" in phases[0]["title"]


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


def test_standard_parallel_workflow_preserves_ambient_profile_context(flow_db, tmp_path):
    from hermes_constants import (
        get_hermes_home,
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    profile_home = tmp_path / "profiles" / "engineering"
    profile_home.mkdir(parents=True)
    spec = workflows.validate_spec(
        {
            "mode": "parallel",
            "steps": [
                {"agent_name": "A", "prompt": "a"},
                {"agent_name": "B", "prompt": "b"},
            ],
        }
    )
    spec_file = tmp_path / "profile-context-spec.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    seen_homes = []

    def capture_home(spec: AgentSpec) -> AgentResult:
        seen_homes.append(get_hermes_home())
        return AgentResult(text=f"OUTPUT_OF[{spec.label}]", ok=True)

    token = set_hermes_home_override(profile_home)
    try:
        outcome = run_flow(
            script_path=str(workflows._RUNNER_PATH),
            args={"spec_file": str(spec_file)},
            agent_runner=capture_home,
        )
    finally:
        reset_hermes_home_override(token)

    assert outcome.status == "completed", outcome.error
    assert seen_homes == [profile_home, profile_home]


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
