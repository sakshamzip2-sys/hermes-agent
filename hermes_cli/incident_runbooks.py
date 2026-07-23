"""Runbook registry loader/validator — ops -> Linear incident intake (ADR-0004).

``incidents/runbooks.yaml`` ships with zero entries and no execution wiring
(ADR-0004 component 6). This module only defines and enforces the *shape* a
future runbook entry must have to load at all — a
``proposed_mitigation_class: runbook:<id>`` on an incident record
(``hermes_cli.incident_schema``) is validated against whatever ids this
loader accepts.

Invariants enforced at load time (fail closed — any violation raises
``RunbookRegistryError``, the loader never silently drops a bad entry):

* ``argv`` (and ``health_check_argv``, when present) are STATIC. Every
  element is either a literal string or the single whole-element token
  ``@param:<name>`` referencing a declared, typed param — never substring
  interpolation (``"--host=@param:host"`` is rejected; only a bare
  ``"@param:host"`` element is accepted).
* No shell metacharacters (``; | & $ ` < >``) in any argv element.
* ``argv[0]``'s basename is never ``sh``/``bash`` — no ``sh -c "..."``
  escape hatch.
* No templating placeholders (``{{``, ``}}``, ``${``, ``%s``, or a
  positional ``{0}``-style brace) in any argv element.
* Params are typed (``enum`` | ``hex`` | ``int``); no free-text param type
  exists, so a runbook can never accept arbitrary text into its argv.
* ``timeout_seconds`` in ``[1, 600]``; ``max_runs_per_24h`` in ``[1, 2]``.
* ``enabled: true`` REQUIRES ``signed: true`` — the loader refuses to load
  the file at all if any entry violates this (an unsigned runbook can never
  be enabled).

A runbook is never a path around the human deploy-approval gate (ADR-0004).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUNBOOKS_PATH = _REPO_ROOT / "incidents" / "runbooks.yaml"

_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SHELL_META_RE = re.compile(r"[;|&$`<>]")
_TEMPLATE_RE = re.compile(r"\{\{|\}\}|\$\{|%s|\{\d*\}")
_PARAM_REF_RE = re.compile(r"^@param:([a-z][a-z0-9_]*)$")
_SHELL_BASENAMES = frozenset({"sh", "bash"})
_PARAM_TYPES = frozenset({"enum", "hex", "int"})

MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 600
MIN_MAX_RUNS_PER_24H = 1
MAX_MAX_RUNS_PER_24H = 2


class RunbookRegistryError(ValueError):
    """Raised when ``incidents/runbooks.yaml`` (or an entry within it) violates an invariant."""


@dataclass(frozen=True)
class RunbookParam:
    type: str  # "enum" | "hex" | "int"
    values: tuple[str, ...] = ()  # required non-empty for type == "enum"


@dataclass(frozen=True)
class RunbookEntry:
    id: str
    description: str
    argv: tuple[str, ...]
    params: dict[str, RunbookParam]
    preconditions: tuple[str, ...]
    timeout_seconds: int
    health_check_argv: tuple[str, ...]
    rollback_behavior: str
    receipt_format: str
    max_runs_per_24h: int
    signed: bool
    enabled: bool


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1]


def _validate_argv_element(
    element: Any,
    params: dict[str, RunbookParam],
    field_name: str,
    index: int,
    errors: list[str],
) -> None:
    if not isinstance(element, str) or not element:
        errors.append(f"{field_name}[{index}]: must be a non-empty string, got {element!r}")
        return
    param_ref = _PARAM_REF_RE.match(element)
    if param_ref:
        name = param_ref.group(1)
        if name not in params:
            errors.append(f"{field_name}[{index}]: references unknown param {name!r}")
        return
    if _SHELL_META_RE.search(element):
        errors.append(f"{field_name}[{index}]: contains a shell metacharacter: {element!r}")
    if _TEMPLATE_RE.search(element):
        errors.append(f"{field_name}[{index}]: contains a templating placeholder: {element!r}")


def _validate_argv(
    raw_argv: Any,
    params: dict[str, RunbookParam],
    field_name: str,
    errors: list[str],
    *,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    argv = raw_argv if raw_argv is not None else []
    if not isinstance(argv, list):
        errors.append(f"{field_name}: must be a list of strings")
        return ()
    if not argv and not allow_empty:
        errors.append(f"{field_name}: must be a non-empty list of strings")
        return ()
    for index, element in enumerate(argv):
        _validate_argv_element(element, params, field_name, index, errors)
    if argv and isinstance(argv[0], str) and _basename(argv[0]) in _SHELL_BASENAMES:
        errors.append(f"{field_name}[0]: argv[0] must not be a shell interpreter ({argv[0]!r})")
    if argv and all(isinstance(element, str) for element in argv):
        return tuple(argv)
    return ()


def _validate_params(raw_params: Any, errors: list[str]) -> dict[str, RunbookParam]:
    params: dict[str, RunbookParam] = {}
    if raw_params is None:
        return params
    if not isinstance(raw_params, dict):
        errors.append("params: must be a mapping of name -> {type, values?}")
        return params
    for name, spec in raw_params.items():
        if not isinstance(spec, dict) or "type" not in spec:
            errors.append(f"params.{name}: must be a mapping with a 'type' key")
            continue
        param_type = spec["type"]
        if param_type not in _PARAM_TYPES:
            errors.append(f"params.{name}: type must be one of {sorted(_PARAM_TYPES)}, got {param_type!r}")
            continue
        values = spec.get("values")
        if param_type == "enum" and not values:
            errors.append(f"params.{name}: enum params require a non-empty 'values' list")
            continue
        if values is not None and not (isinstance(values, list) and all(isinstance(v, str) for v in values)):
            errors.append(f"params.{name}: 'values' must be a list of strings")
            continue
        params[name] = RunbookParam(type=param_type, values=tuple(values) if values else ())
    return params


def validate_runbook_entry_dict(entry: Any) -> list[str]:
    """Validate one raw ``runbooks.yaml`` entry. Returns human-readable error
    strings (empty list == valid). Used both by :func:`load_runbook_registry`
    and directly by tests that want per-invariant coverage.
    """
    errors: list[str] = []
    if not isinstance(entry, dict):
        return ["entry must be a mapping"]

    entry_id = entry.get("id")
    if not isinstance(entry_id, str) or not _ID_RE.match(entry_id):
        errors.append(f"id: must be kebab-case (^[a-z0-9]+(-[a-z0-9]+)*$), got {entry_id!r}")

    description = entry.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append("description: must be a non-empty string")

    params = _validate_params(entry.get("params"), errors)

    _validate_argv(entry.get("argv"), params, "argv", errors)
    _validate_argv(entry.get("health_check_argv"), params, "health_check_argv", errors, allow_empty=True)

    preconditions = entry.get("preconditions", [])
    if not isinstance(preconditions, list) or not all(isinstance(p, str) for p in preconditions):
        errors.append("preconditions: must be a list of strings")

    timeout_seconds = entry.get("timeout_seconds")
    if (
        not isinstance(timeout_seconds, int)
        or isinstance(timeout_seconds, bool)
        or not (MIN_TIMEOUT_SECONDS <= timeout_seconds <= MAX_TIMEOUT_SECONDS)
    ):
        errors.append(
            f"timeout_seconds: must be an int in [{MIN_TIMEOUT_SECONDS}, {MAX_TIMEOUT_SECONDS}], got {timeout_seconds!r}"
        )

    rollback_behavior = entry.get("rollback_behavior")
    if not isinstance(rollback_behavior, str) or not rollback_behavior.strip():
        errors.append("rollback_behavior: must be a non-empty string")

    receipt_format = entry.get("receipt_format")
    if not isinstance(receipt_format, str) or not receipt_format.strip():
        errors.append("receipt_format: must be a non-empty string")

    max_runs_per_24h = entry.get("max_runs_per_24h")
    if (
        not isinstance(max_runs_per_24h, int)
        or isinstance(max_runs_per_24h, bool)
        or not (MIN_MAX_RUNS_PER_24H <= max_runs_per_24h <= MAX_MAX_RUNS_PER_24H)
    ):
        errors.append(
            f"max_runs_per_24h: must be an int in [{MIN_MAX_RUNS_PER_24H}, {MAX_MAX_RUNS_PER_24H}], "
            f"got {max_runs_per_24h!r}"
        )

    signed = entry.get("signed")
    if not isinstance(signed, bool):
        errors.append("signed: must be a bool")

    enabled = entry.get("enabled")
    if not isinstance(enabled, bool):
        errors.append("enabled: must be a bool")

    if isinstance(signed, bool) and isinstance(enabled, bool) and enabled and not signed:
        errors.append("enabled=true requires signed=true (unsigned runbooks can never be enabled)")

    return errors


def load_runbook_registry(path: Path | str | None = None) -> dict[str, RunbookEntry]:
    """Load and validate ``incidents/runbooks.yaml`` (or ``path``).

    Fails closed: raises :class:`RunbookRegistryError` for a malformed file
    or ANY entry that violates an invariant — never silently skips a bad
    entry or partially loads the file.
    """
    resolved = Path(path) if path is not None else DEFAULT_RUNBOOKS_PATH
    with resolved.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise RunbookRegistryError(f"{resolved}: top level must be a mapping")

    entries_raw = raw.get("runbooks") or []
    if not isinstance(entries_raw, list):
        raise RunbookRegistryError(f"{resolved}: 'runbooks' must be a list")

    registry: dict[str, RunbookEntry] = {}
    for entry in entries_raw:
        errors = validate_runbook_entry_dict(entry)
        if errors:
            entry_id = entry.get("id") if isinstance(entry, dict) else entry
            raise RunbookRegistryError(f"{resolved}: invalid runbook entry {entry_id!r}: " + "; ".join(errors))

        entry_id = entry["id"]
        if entry_id in registry:
            raise RunbookRegistryError(f"{resolved}: duplicate runbook id: {entry_id!r}")

        params = _validate_params(entry.get("params"), [])
        registry[entry_id] = RunbookEntry(
            id=entry_id,
            description=entry["description"],
            argv=tuple(entry["argv"]),
            params=params,
            preconditions=tuple(entry.get("preconditions", [])),
            timeout_seconds=entry["timeout_seconds"],
            health_check_argv=tuple(entry.get("health_check_argv") or []),
            rollback_behavior=entry["rollback_behavior"],
            receipt_format=entry["receipt_format"],
            max_runs_per_24h=entry["max_runs_per_24h"],
            signed=entry["signed"],
            enabled=entry["enabled"],
        )

    return registry
