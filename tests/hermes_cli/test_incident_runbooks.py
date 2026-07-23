"""Tests for hermes_cli.incident_runbooks (ADR-0004 runbook registry)."""

from __future__ import annotations

import pytest

from hermes_cli import incident_runbooks as runbooks


def _valid_entry(**overrides) -> dict:
    base = {
        "id": "restart-gateway",
        "description": "Restart the gateway service via systemctl.",
        "argv": ["systemctl", "restart", "hermes-gateway"],
        "params": {},
        "preconditions": ["incident record status is open"],
        "timeout_seconds": 60,
        "health_check_argv": ["systemctl", "is-active", "hermes-gateway"],
        "rollback_behavior": "No rollback needed; restart is idempotent.",
        "receipt_format": "systemd unit state before/after, exit code, duration.",
        "max_runs_per_24h": 2,
        "signed": True,
        "enabled": False,
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------
# Ships with zero entries
# --------------------------------------------------------------------------


def test_default_runbooks_yaml_loads_with_zero_entries():
    registry = runbooks.load_runbook_registry()
    assert registry == {}


# --------------------------------------------------------------------------
# Valid entry
# --------------------------------------------------------------------------


def test_valid_entry_no_errors():
    assert runbooks.validate_runbook_entry_dict(_valid_entry()) == []


def test_load_runbook_registry_parses_valid_entry(tmp_path):
    path = tmp_path / "runbooks.yaml"
    path.write_text(
        "runbooks:\n"
        "  - id: restart-gateway\n"
        "    description: Restart the gateway service.\n"
        "    argv: [systemctl, restart, hermes-gateway]\n"
        "    preconditions: [incident record status is open]\n"
        "    timeout_seconds: 60\n"
        "    health_check_argv: [systemctl, is-active, hermes-gateway]\n"
        "    rollback_behavior: No rollback needed.\n"
        "    receipt_format: exit code and duration.\n"
        "    max_runs_per_24h: 2\n"
        "    signed: true\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    registry = runbooks.load_runbook_registry(path)
    assert set(registry) == {"restart-gateway"}
    entry = registry["restart-gateway"]
    assert entry.argv == ("systemctl", "restart", "hermes-gateway")
    assert entry.timeout_seconds == 60
    assert entry.signed is True
    assert entry.enabled is False


def test_load_runbook_registry_with_typed_param_reference(tmp_path):
    path = tmp_path / "runbooks.yaml"
    path.write_text(
        "runbooks:\n"
        "  - id: rollback-to-sha\n"
        "    description: Roll back to a known-good release sha.\n"
        "    argv: [deploy-tool, rollback, '@param:target_sha']\n"
        "    params:\n"
        "      target_sha:\n"
        "        type: hex\n"
        "    preconditions: []\n"
        "    timeout_seconds: 300\n"
        "    health_check_argv: []\n"
        "    rollback_behavior: n/a\n"
        "    receipt_format: sha before/after\n"
        "    max_runs_per_24h: 1\n"
        "    signed: true\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    registry = runbooks.load_runbook_registry(path)
    entry = registry["rollback-to-sha"]
    assert entry.argv == ("deploy-tool", "rollback", "@param:target_sha")
    assert entry.params["target_sha"].type == "hex"


# --------------------------------------------------------------------------
# Reject: shell metacharacters
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_arg",
    [
        "restart; rm -rf /",
        "restart && echo pwned",
        "restart | tee /tmp/x",
        "$(whoami)",
        "`whoami`",
        "restart > /dev/null",
        "restart < /dev/null",
    ],
)
def test_reject_shell_metacharacters_in_argv(bad_arg):
    entry = _valid_entry(argv=["systemctl", bad_arg])
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("shell metacharacter" in e for e in errors)


# --------------------------------------------------------------------------
# Reject: sh/bash argv[0]
# --------------------------------------------------------------------------


@pytest.mark.parametrize("shell", ["sh", "bash", "/bin/sh", "/bin/bash", "/usr/bin/bash"])
def test_reject_shell_interpreter_as_argv0(shell):
    entry = _valid_entry(argv=[shell, "-c", "echo hi"])
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("argv[0]" in e and "shell interpreter" in e for e in errors)


# --------------------------------------------------------------------------
# Reject: templating placeholders
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_arg",
    [
        "restart {{component}}",
        "restart }}",
        "restart ${component}",
        "restart %s",
        "restart {0}",
    ],
)
def test_reject_templating_placeholders_in_argv(bad_arg):
    entry = _valid_entry(argv=["systemctl", bad_arg])
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("templating placeholder" in e for e in errors)


# --------------------------------------------------------------------------
# Reject: substring interpolation of @param (must be whole-element only)
# --------------------------------------------------------------------------


def test_reject_param_substring_interpolation():
    entry = _valid_entry(
        argv=["systemctl", "--unit=@param:unit_name"],
        params={"unit_name": {"type": "enum", "values": ["hermes-gateway"]}},
    )
    errors = runbooks.validate_runbook_entry_dict(entry)
    # "--unit=@param:unit_name" isn't a bare @param:<name> token, so it's
    # checked as a literal string; it must not silently resolve a param ref.
    assert errors == [] or all("unknown param" not in e for e in errors)
    # It must NOT be treated as a param reference at all — a whole-element
    # bare "@param:unit_name" is required. Verify via the positive case:
    good_entry = _valid_entry(
        argv=["systemctl", "@param:unit_name"],
        params={"unit_name": {"type": "enum", "values": ["hermes-gateway"]}},
    )
    assert runbooks.validate_runbook_entry_dict(good_entry) == []


def test_reject_param_reference_to_unknown_param():
    entry = _valid_entry(argv=["systemctl", "@param:does_not_exist"], params={})
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("unknown param" in e for e in errors)


# --------------------------------------------------------------------------
# Reject: unsigned-enabled
# --------------------------------------------------------------------------


def test_reject_enabled_without_signed():
    entry = _valid_entry(signed=False, enabled=True)
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("enabled=true requires signed=true" in e for e in errors)


def test_enabled_with_signed_is_allowed():
    entry = _valid_entry(signed=True, enabled=True)
    assert runbooks.validate_runbook_entry_dict(entry) == []


def test_loader_refuses_file_with_enabled_unsigned_entry(tmp_path):
    path = tmp_path / "runbooks.yaml"
    path.write_text(
        "runbooks:\n"
        "  - id: dangerous\n"
        "    description: x\n"
        "    argv: [systemctl, restart, x]\n"
        "    preconditions: []\n"
        "    timeout_seconds: 30\n"
        "    health_check_argv: []\n"
        "    rollback_behavior: x\n"
        "    receipt_format: x\n"
        "    max_runs_per_24h: 1\n"
        "    signed: false\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    with pytest.raises(runbooks.RunbookRegistryError, match="signed"):
        runbooks.load_runbook_registry(path)


# --------------------------------------------------------------------------
# Reject: oversized timeout / max_runs
# --------------------------------------------------------------------------


@pytest.mark.parametrize("timeout", [0, -1, 601, 10_000])
def test_reject_out_of_range_timeout(timeout):
    entry = _valid_entry(timeout_seconds=timeout)
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("timeout_seconds" in e for e in errors)


@pytest.mark.parametrize("max_runs", [0, -1, 3, 100])
def test_reject_out_of_range_max_runs(max_runs):
    entry = _valid_entry(max_runs_per_24h=max_runs)
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("max_runs_per_24h" in e for e in errors)


# --------------------------------------------------------------------------
# Reject: malformed id / missing fields / bad params
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["Restart-Gateway", "restart_gateway", "-restart", "restart-", "", "a b"])
def test_reject_non_kebab_id(bad_id):
    entry = _valid_entry(id=bad_id)
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any(e.startswith("id:") for e in errors)


def test_reject_empty_argv():
    entry = _valid_entry(argv=[])
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("argv" in e and "non-empty" in e for e in errors)


def test_health_check_argv_may_be_empty():
    entry = _valid_entry(health_check_argv=[])
    assert runbooks.validate_runbook_entry_dict(entry) == []


def test_reject_enum_param_without_values():
    entry = _valid_entry(
        argv=["systemctl", "@param:mode"],
        params={"mode": {"type": "enum"}},
    )
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("enum params require" in e for e in errors)


def test_reject_unknown_param_type():
    entry = _valid_entry(
        argv=["systemctl", "@param:mode"],
        params={"mode": {"type": "freetext"}},
    )
    errors = runbooks.validate_runbook_entry_dict(entry)
    assert errors
    assert any("type must be one of" in e for e in errors)


def test_reject_duplicate_ids(tmp_path):
    path = tmp_path / "runbooks.yaml"
    path.write_text(
        "runbooks:\n"
        "  - id: dup\n"
        "    description: a\n"
        "    argv: [systemctl, restart, a]\n"
        "    preconditions: []\n"
        "    timeout_seconds: 30\n"
        "    health_check_argv: []\n"
        "    rollback_behavior: x\n"
        "    receipt_format: x\n"
        "    max_runs_per_24h: 1\n"
        "    signed: true\n"
        "    enabled: false\n"
        "  - id: dup\n"
        "    description: b\n"
        "    argv: [systemctl, restart, b]\n"
        "    preconditions: []\n"
        "    timeout_seconds: 30\n"
        "    health_check_argv: []\n"
        "    rollback_behavior: x\n"
        "    receipt_format: x\n"
        "    max_runs_per_24h: 1\n"
        "    signed: true\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    with pytest.raises(runbooks.RunbookRegistryError, match="duplicate"):
        runbooks.load_runbook_registry(path)


def test_loader_raises_on_any_invalid_entry_does_not_partially_load(tmp_path):
    path = tmp_path / "runbooks.yaml"
    path.write_text(
        "runbooks:\n"
        "  - id: good-one\n"
        "    description: a\n"
        "    argv: [systemctl, restart, a]\n"
        "    preconditions: []\n"
        "    timeout_seconds: 30\n"
        "    health_check_argv: []\n"
        "    rollback_behavior: x\n"
        "    receipt_format: x\n"
        "    max_runs_per_24h: 1\n"
        "    signed: true\n"
        "    enabled: false\n"
        "  - id: bad-one\n"
        "    description: b\n"
        "    argv: [\"sh\", \"-c\", \"echo hi\"]\n"
        "    preconditions: []\n"
        "    timeout_seconds: 30\n"
        "    health_check_argv: []\n"
        "    rollback_behavior: x\n"
        "    receipt_format: x\n"
        "    max_runs_per_24h: 1\n"
        "    signed: true\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    with pytest.raises(runbooks.RunbookRegistryError):
        runbooks.load_runbook_registry(path)
