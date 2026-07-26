"""Runner-contract tests: policy resolution, no silent fallback, env narrowing.

Process-local. No subprocess is ever spawned, no model is called, no network.
"""

from __future__ import annotations

import pathlib

import pytest

from hermes_cli import runner_policy
from hermes_cli.runner_policy import (
    DEFAULT_POLICY,
    ENABLED_PROVIDERS,
    PROVIDERS,
    PolicyRejected,
    ProviderNotEnabled,
    RunnerSpec,
    RunnerUnavailable,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
PIPELINE_SKILL = (
    REPO_ROOT / "profile_templates/engineering/skills/eng-pipeline/SKILL.md"
)


def ok_validator(spec):
    return True


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


ENABLED_STAGES = sorted(
    s for s, e in DEFAULT_POLICY["stages"].items()
    if e["provider"] in ENABLED_PROVIDERS
)


@pytest.mark.parametrize("stage", ENABLED_STAGES)
def test_policy_resolves_every_enabled_stage(stage):
    spec = runner_policy.resolve(None, stage)
    assert spec.stage == stage
    assert spec.provider in ENABLED_PROVIDERS
    assert spec.model_alias
    assert spec.reasoning_effort in runner_policy.REASONING_EFFORTS
    assert spec.policy_version == DEFAULT_POLICY["version"]


def test_unknown_stage_is_rejected():
    with pytest.raises(PolicyRejected, match="defines no stage"):
        runner_policy.resolve(None, "deploy")


def test_missing_model_alias_is_rejected():
    policy = {"version": "1", "stages": {"build": {"provider": "claude"}}}
    with pytest.raises(PolicyRejected, match="no model_alias"):
        runner_policy.resolve(policy, "build")


def test_unknown_effort_is_rejected():
    policy = {
        "version": "1",
        "stages": {"build": {"provider": "claude", "model_alias": "m", "reasoning_effort": "turbo"}},
    }
    with pytest.raises(PolicyRejected, match="reasoning_effort"):
        runner_policy.resolve(policy, "build")


def test_unknown_provider_is_rejected():
    policy = {"version": "1", "stages": {"build": {"provider": "gpt", "model_alias": "m"}}}
    with pytest.raises(PolicyRejected, match="not in"):
        runner_policy.resolve(policy, "build")


# ---------------------------------------------------------------------------
# The mismatch this module exists to make impossible
# ---------------------------------------------------------------------------


def test_provider_mismatch_rejected():
    with pytest.raises(PolicyRejected, match="policy-bound"):
        runner_policy.resolve(None, "plan", requested_provider="codex")


def test_no_silent_provider_fallback():
    """A rejected provider must never quietly become a different one."""
    with pytest.raises(PolicyRejected) as exc:
        runner_policy.resolve(None, "plan", requested_provider="codex")
    assert "No fallback is applied" in str(exc.value)


def test_codex_is_valid_vocabulary_but_not_enabled():
    assert "codex" in PROVIDERS
    assert "codex" not in ENABLED_PROVIDERS
    policy = {
        "version": "1",
        "stages": {"build": {"provider": "codex", "model_alias": "gpt-5-codex"}},
    }
    with pytest.raises(ProviderNotEnabled, match="not enabled for dispatch"):
        runner_policy.resolve(policy, "build")


def test_executor_policy_uses_oc_router_for_claude_models():
    """Claude-class execution must use the OC Router transport, not direct Anthropic.

    This resolves the mismatch in favour of what actually runs. The
    consequence accepted with it is that build and assurance share a
    provider -- independence now rests on fresh contexts and separate
    sessions (enforced in assurance.py), not on provider diversity.
    """
    assert DEFAULT_POLICY["stages"]["build"]["provider"] == "openai-api"
    assert runner_policy.resolve(None, "build").provider == "openai-api"


def test_codex_remains_reversible_vocabulary():
    """The decision must be reversible by config, not by code change."""
    assert "codex" in PROVIDERS
    with pytest.raises(ProviderNotEnabled):
        runner_policy.resolve(
            {"version": "1", "instruction_policy_version": "1",
             "stages": {"build": {"provider": "codex", "model_alias": "gpt-5-codex",
                                  "reasoning_effort": "medium"}}},
            "build",
        )


def test_declared_build_provider_matches_enforced_policy():
    """The pipeline document and the enforced policy must agree.

    This is the structural fix for the original defect: the contract used
    to be a sentence nothing could check, so it drifted from reality and
    stayed drifted. Now a drift fails a test.
    """
    assert PIPELINE_SKILL.exists(), f"missing {PIPELINE_SKILL}"
    declared = runner_policy.declared_build_provider(PIPELINE_SKILL.read_text())
    assert declared is not None, "could not find the build-stage declaration"
    assert declared == DEFAULT_POLICY["stages"]["build"]["provider"]


def test_declared_build_provider_detects_a_codex_declaration():
    """The parser must actually be able to see 'Codex', or the guard is fake."""
    sample = "- **build** (`engineering`, `eng-build`): Codex implements the spec.\n"
    assert runner_policy.declared_build_provider(sample) == "codex"


def test_declared_build_provider_detects_oc_router_declaration():
    sample = "- **build**: Claude-class models run through OC Router's `openai-api` provider.\n"
    assert runner_policy.declared_build_provider(sample) == "openai-api"


# ---------------------------------------------------------------------------
# Alias validation -- fail closed
# ---------------------------------------------------------------------------


def test_unconfigured_validator_blocks_dispatch():
    """No unchecked fallback: an unwired router blocks, it does not wave through."""
    spec = runner_policy.resolve(None, "plan")
    with pytest.raises(RunnerUnavailable, match="fail-closed"):
        runner_policy.validate(spec)


def test_validator_seam_is_injectable():
    spec = runner_policy.resolve(None, "plan")
    assert runner_policy.validate(spec, validator=ok_validator) is spec


def test_validator_rejection_blocks_dispatch():
    spec = runner_policy.resolve(None, "plan")
    with pytest.raises(RunnerUnavailable, match="not verified"):
        runner_policy.validate(spec, validator=lambda s: False)


def test_validator_error_is_a_failed_validation():
    spec = runner_policy.resolve(None, "plan")

    def boom(_spec):
        raise RuntimeError("router 524")

    with pytest.raises(RunnerUnavailable, match="errored"):
        runner_policy.validate(spec, validator=boom)


def test_there_is_no_global_validator():
    """Process-global mutable state with a public setter would make the
    fail-closed property only as strong as the weakest importer."""
    assert not hasattr(runner_policy, "set_alias_validator")
    assert not hasattr(runner_policy, "_VALIDATOR")


# ---------------------------------------------------------------------------
# Command assembly derives from policy
# ---------------------------------------------------------------------------


def test_command_assembly_matches_resolved_policy():
    spec = runner_policy.resolve(None, "plan")
    argv = runner_policy.build_argv(
        spec, hermes_argv=["/venv/bin/hermes"], profile="engineering", task_id="t-9"
    )
    assert argv[0] == "/venv/bin/hermes"
    assert argv[1:5] == ["-p", "engineering", "--cli"][:3] + ["--accept-hooks"]
    assert "-m" in argv and argv[argv.index("-m") + 1] == spec.model_alias
    assert "--provider" in argv and argv[argv.index("--provider") + 1] == spec.provider
    assert "--effort" not in argv
    assert argv[-2:] == ["-q", "work kanban task t-9"]


def _policy(**over):
    stage = {"provider": "claude", "model_alias": "claude-opus-4-8",
             "reasoning_effort": "xhigh"}
    stage.update(over)
    return {"version": "1", "instruction_policy_version": "1", "stages": {"plan": stage}}


@pytest.mark.parametrize("field,value", [
    ("model_alias", "claude-sonnet-5"),
    ("reasoning_effort", "low"),
])
def test_changing_any_policy_field_changes_the_command(field, value):
    """Varies ONE field at a time. The earlier version changed the model AND
    the effort and asserted only on the model, so it passed while the effort
    was silently never emitted."""
    base = runner_policy.build_argv(
        runner_policy.resolve(_policy(), "plan"),
        hermes_argv=["h"], profile="engineering", task_id="t",
    )
    changed = runner_policy.build_argv(
        runner_policy.resolve(_policy(**{field: value}), "plan"),
        hermes_argv=["h"], profile="engineering", task_id="t",
    )
    if field == "reasoning_effort":
        # Hermes reads this from the selected profile's config; it has no
        # supported per-invocation CLI flag.
        assert base == changed
    else:
        assert base != changed, f"argv did not track policy field {field}"
        assert value in changed


def test_goal_mode_and_skills_are_threaded():
    spec = runner_policy.resolve(None, "plan")
    argv = runner_policy.build_argv(
        spec,
        hermes_argv=["h"],
        profile="engineering",
        task_id="t",
        skills=["eng-plan"],
        toolsets=["file", "terminal"],
        goal_mode=True,
    )
    assert "--skills" in argv and argv[argv.index("--skills") + 1] == "eng-plan"
    assert "--toolsets" in argv and argv[argv.index("--toolsets") + 1] == "file,terminal"
    assert argv[-1] == "-Q"


def test_run_record_runner_shape_is_the_frozen_schema():
    spec = RunnerSpec(
        stage="build",
        provider="claude",
        model_alias="claude-opus-4-8",
        reasoning_effort="xhigh",
        instruction_policy_version="1",
        policy_version="1",
        external_session_id="sess-42",
    )
    assert spec.as_run_record_runner() == {
        "provider": "claude",
        "model_alias": "claude-opus-4-8",
        "reasoning_effort": "xhigh",
        "instruction_policy_version": "1",
        "external_session_id": "sess-42",
    }


def test_run_record_captures_runner_identity(tmp_path):
    from hermes_cli import kanban_db, run_ledger

    conn = kanban_db.connect(db_path=tmp_path / "kanban.db")
    try:
        spec = runner_policy.resolve(None, "plan")
        record = run_ledger.create_run(
            conn,
            task_id="t-1",
            stage="plan",
            input_identity={
                "repository": "r", "base_sha": "a" * 40, "head_sha": None,
                "spec_sha256": "c" * 64, "task_contract_sha256": "d" * 64,
                "instruction_bundle_sha256": "e" * 64,
            },
            runner=spec.as_run_record_runner(),
            model_policy_version=spec.policy_version,
        )
        assert record.runner["provider"] == "openai-api"
        assert record.runner["model_alias"] == spec.model_alias
        assert record.runner["reasoning_effort"] == spec.reasoning_effort
        assert record.runner["instruction_policy_version"] == "1"
        assert record.model_policy_version == "1"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Child environment
# ---------------------------------------------------------------------------


def test_spawn_env_excludes_secrets():
    parent = {
        "PATH": "/usr/bin",
        "HERMES_HOME": "/root/.hermes",
        "ANTHROPIC_API_KEY": "sk-live",
        "GITHUB_TOKEN": "ghp_x",
        "DB_PASSWORD": "hunter2",
        "OC_REVIEW_ATTESTATION_KEY": "k",
    }
    env = runner_policy.build_child_env(parent)
    assert env["PATH"] == "/usr/bin"
    assert env["HERMES_HOME"] == "/root/.hermes"
    for leaked in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "DB_PASSWORD", "OC_REVIEW_ATTESTATION_KEY"):
        assert leaked not in env, f"{leaked} reached the worker environment"


def test_granted_secret_keys_are_passed_through():
    """Credentials arrive by grant, never by accident -- but grants must work."""
    parent = {"ANTHROPIC_API_KEY": "sk-live", "GITHUB_TOKEN": "ghp_x"}
    env = runner_policy.build_child_env(
        parent, granted_secret_keys=["ANTHROPIC_API_KEY"]
    )
    assert env["ANTHROPIC_API_KEY"] == "sk-live"
    assert "GITHUB_TOKEN" not in env


def test_traceparent_hook_merges_into_child_env():
    def hook(run_record):
        return {"TRACEPARENT": f"00-{run_record['run_id']}-0-01"}

    env = runner_policy.build_child_env(
        {"PATH": "/usr/bin"}, run_record={"run_id": 7}, traceparent_hooks=[hook]
    )
    assert env["TRACEPARENT"] == "00-7-0-01"


def test_traceparent_hook_failure_does_not_block_spawn():
    """Telemetry must never become an availability dependency of dispatch."""

    def broken(_run_record):
        raise RuntimeError("langfuse unreachable")

    def good(_run_record):
        return {"TRACEPARENT": "00-abc-0-01"}

    env = runner_policy.build_child_env(
        {"PATH": "/usr/bin"}, run_record={"run_id": 1},
        traceparent_hooks=[broken, good],
    )
    assert env["PATH"] == "/usr/bin"
    assert env["TRACEPARENT"] == "00-abc-0-01"


def test_hook_returning_non_mapping_is_ignored():
    env = runner_policy.build_child_env(
        {"PATH": "/usr/bin"}, traceparent_hooks=[lambda r: "not-a-mapping"]
    )
    assert env == {"PATH": "/usr/bin"}


def test_attestation_key_is_treated_as_a_secret():
    """A worker holding the receipt HMAC key could forge its own verdict.

    ``OC_REVIEW_ATTESTATION_KEY`` signs review/security receipts. A
    substring-only pattern missed it because it is neither ``api_key``
    nor ``private_key`` -- a bare ``_KEY`` suffix. Regression guard.
    """
    env = runner_policy.build_child_env({"OC_REVIEW_ATTESTATION_KEY": "k"})
    assert "OC_REVIEW_ATTESTATION_KEY" not in env


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "DB_PASSWORD",
        "OC_REVIEW_ATTESTATION_KEY", "HERMES_LANGFUSE_SECRET_KEY",
        "HERMES_LANGFUSE_PUBLIC_KEY", "AWS_SECRET_ACCESS_KEY",
        "SSH_PRIVATE_KEY", "AUTHORIZATION", "SLACK_BOT_TOKEN",
        "RAZORPAY_KEY_SECRET", "SIGNING_PASSPHRASE",
    ],
)
def test_secret_shaped_names_are_dropped(name):
    assert name not in runner_policy.build_child_env({name: "x", "PATH": "/usr/bin"})


@pytest.mark.parametrize(
    "name",
    [
        "PATH", "HOME", "HERMES_HOME", "HERMES_PROFILE", "TERMINAL_CWD",
        "HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_BRANCH",
        "HERMES_KANBAN_RUN_ID", "LANG", "TZ", "HERMES_REDACT_SECRETS",
    ],
)
def test_operationally_required_names_survive(name):
    """The allowlist must be complete enough for a worker to function."""
    assert name in runner_policy.build_child_env({name: "x"})


def _declared_secret_env_vars():
    """Every env var ``config.py`` itself marks ``"password": True``.

    Derived from the codebase's own declaration rather than a hand-written
    list, so the guard keeps covering new credentials as they are added
    instead of decaying the moment someone introduces a provider.
    """
    import ast

    tree = ast.parse((REPO_ROOT / "hermes_cli/config.py").read_text())
    names = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not (isinstance(target, ast.Name) and target.id == "OPTIONAL_ENV_VARS"):
                continue
            for key, value in zip(node.value.keys, node.value.values):
                if not isinstance(key, ast.Constant) or not isinstance(value, ast.Dict):
                    continue
                meta = {
                    k.value: getattr(v, "value", None)
                    for k, v in zip(value.keys, value.values)
                    if isinstance(k, ast.Constant)
                }
                if meta.get("password") is True:
                    names.append(key.value)
    return names


def test_no_declared_secret_reaches_the_worker_environment():
    declared = _declared_secret_env_vars()
    assert len(declared) > 50, f"only found {len(declared)} declared secrets -- parser drifted?"
    leaked = [
        name for name in declared
        if name in runner_policy.build_child_env({name: "x"})
    ]
    assert leaked == [], f"secret env vars reached the worker: {leaked}"


@pytest.mark.parametrize(
    "name",
    [
        "GOOGLE_CHAT_SERVICE_ACCOUNT_JSON", "CSC_LINK",
        "TEAMS_INCOMING_WEBHOOK_URL", "SMS_WEBHOOK_URL", "DINGTALK_WEBHOOK_URL",
        "LINKEDIN_UNIPILE_DSN", "TWILIO_ACCOUNT_SID", "WECOM_BOT_ID",
        "SOME_FUTURE_CREDENTIAL_NOBODY_LISTED",
    ],
)
def test_credentials_a_denylist_would_miss_are_excluded(name):
    """These all passed the segment-anchored denylist. An allowlist makes
    the enumeration moot -- which is the point: a denylist over an
    environment you do not control cannot be made complete."""
    assert name not in runner_policy.build_child_env({name: "x", "PATH": "/usr/bin"})


def test_redact_secrets_control_is_not_stripped():
    """HERMES_REDACT_SECRETS matches the secret pattern but is a security
    *control*; stripping it made the child re-derive redaction instead of
    inheriting the parent's explicit setting."""
    env = runner_policy.build_child_env({"HERMES_REDACT_SECRETS": "true"})
    assert env["HERMES_REDACT_SECRETS"] == "true"


@pytest.mark.parametrize("name", ["PATH", "LD_PRELOAD", "PYTHONPATH", "ANTHROPIC_API_KEY"])
def test_trace_hook_cannot_write_outside_its_namespace(name):
    """A hook framed as best-effort telemetry must not get total control of
    the child's execution environment, nor re-add a stripped credential."""
    env = runner_policy.build_child_env(
        {"PATH": "/usr/bin"},
        traceparent_hooks=[lambda r: {name: "pwned"}],
    )
    assert env.get(name) != "pwned"
    assert env["PATH"] == "/usr/bin"


def test_trace_hook_can_write_its_own_namespace():
    env = runner_policy.build_child_env(
        {"PATH": "/usr/bin"},
        traceparent_hooks=[lambda r: {"TRACEPARENT": "00-abc-0-01", "OTEL_X": "1"}],
    )
    assert env["TRACEPARENT"] == "00-abc-0-01"
    assert env["OTEL_X"] == "1"


# --- provider runtime availability -----------------------------------------
#
# `validate` answers "does policy allow this runner?". These cover the separate
# question "can this release actually start it?", which is what was missing when
# a release shipped `claude` in ENABLED_PROVIDERS without the anthropic SDK.


def test_every_enabled_provider_declares_its_distribution():
    for provider in runner_policy.ENABLED_PROVIDERS:
        assert provider in runner_policy.PROVIDER_REQUIRED_DISTRIBUTION


def test_provider_runtime_available_true_when_sdk_importable(monkeypatch):
    monkeypatch.setitem(
        runner_policy.PROVIDER_REQUIRED_DISTRIBUTION, "claude", "json"
    )
    assert runner_policy.provider_runtime_available("claude") is True


def test_provider_runtime_available_false_when_sdk_absent(monkeypatch):
    monkeypatch.setitem(
        runner_policy.PROVIDER_REQUIRED_DISTRIBUTION,
        "claude",
        "definitely_not_installed_sdk_xyz",
    )
    assert runner_policy.provider_runtime_available("claude") is False


def test_provider_needing_no_distribution_is_available(monkeypatch):
    monkeypatch.setitem(runner_policy.PROVIDER_REQUIRED_DISTRIBUTION, "codex", None)
    assert runner_policy.provider_runtime_available("codex") is True


def test_oc_router_provider_needs_no_optional_distribution():
    assert runner_policy.provider_runtime_available("openai-api") is True


def test_unknown_provider_is_never_assumed_available():
    """Absence of a requirement record is not evidence of availability."""
    assert runner_policy.provider_runtime_available("some-unlisted-provider") is False


def test_find_spec_error_is_treated_as_unavailable(monkeypatch):
    """A probe that raises must not read as 'available'."""

    def boom(name):
        raise ValueError("broken namespace parent")

    monkeypatch.setitem(runner_policy.PROVIDER_REQUIRED_DISTRIBUTION, "claude", "x")
    monkeypatch.setattr(runner_policy.importlib.util, "find_spec", boom)
    assert runner_policy.provider_runtime_available("claude") is False


# --- configured-policy completeness ----------------------------------------


def test_configured_policy_without_stages_names_the_real_cause():
    """The natural "just add approved_aliases" edit must not silently disable dispatch.

    A configured policy replaces the defaults rather than merging, so a config
    carrying only `approved_aliases` leaves `stages` empty. Before this check
    every stage failed with "policy defines no stage 'plan'", which points at
    the stage rather than at the missing key that actually caused it.
    """
    with pytest.raises(runner_policy.PolicyRejected, match="no 'stages' key"):
        runner_policy.resolve({"approved_aliases": {"claude": ["claude-opus-4-8"]}}, "plan")


def test_empty_policy_still_uses_defaults():
    """`None`/empty means "no configured policy", which is not the same as a broken one."""
    assert runner_policy.resolve(None, "plan").provider == "openai-api"
    assert runner_policy.resolve({}, "plan").provider == "openai-api"


def test_configured_policy_with_stages_is_accepted():
    """The guard must not fire on a complete policy."""
    spec = runner_policy.resolve(
        {
            "version": "1",
            "instruction_policy_version": "1",
            "approved_aliases": {"claude": ["claude-opus-5"]},
            "stages": {
                "plan": {
                    "provider": "claude",
                    "model_alias": "claude-opus-5",
                    "reasoning_effort": "xhigh",
                }
            },
        },
        "plan",
    )
    assert spec.model_alias == "claude-opus-5"
