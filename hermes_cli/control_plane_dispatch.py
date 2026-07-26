"""Fail-closed dispatch adapter for the engineering control plane.

The generic Kanban dispatcher handles many unrelated workflows.  This
module activates the stricter run-ledger / runner-policy / worktree-lease
contract only for cards that explicitly carry one of the engineering stage
skills.  It deliberately has no model, network, or secret access.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from hermes_cli import run_ledger, runner_policy, worktree_lease

__all__ = [
    "ControlPlaneDispatchError",
    "PreparedDispatch",
    "stage_for_skills",
    "prepare",
    "abort",
    "finish",
]


_SKILL_STAGES = {
    "eng-plan": "plan",
    "eng-build": "build",
    "eng-review": "assurance_review",
    "eng-security": "assurance_security",
    "eng-eval": "eval",
    "eng-deploy": "deploy",
    "eng-monitor": "monitor",
}


class ControlPlaneDispatchError(RuntimeError):
    """A pipeline card cannot be safely dispatched."""


@dataclass(frozen=True)
class PreparedDispatch:
    """Durable control-plane state created before a worker is spawned."""

    run_id: int
    stage: str
    spec: runner_policy.RunnerSpec
    lease_id: Optional[str] = None


def stage_for_skills(skills: Optional[list]) -> Optional[str]:
    """Return the one explicitly requested engineering stage, if any.

    Multiple stage skills on one card are ambiguous and are rejected.  A
    generic card with no engineering stage skill stays on the legacy path.
    """
    stages = {
        _SKILL_STAGES[str(skill)]
        for skill in (skills or [])
        if str(skill) in _SKILL_STAGES
    }
    if not stages:
        return None
    if len(stages) != 1:
        raise ControlPlaneDispatchError(
            "a control-plane task must name exactly one engineering stage skill"
        )
    return next(iter(stages))


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _git(workspace: str, *args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", workspace, *args], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ControlPlaneDispatchError(
            "control-plane cards require a readable Git workspace"
        ) from exc


def _repository_name(workspace: str) -> str:
    raw = _git(workspace, "config", "--get", "remote.origin.url")
    # Keep identity non-secret even if an operator mistakenly used an URL with
    # embedded credentials.  The ledger needs an owner/repository label, not a
    # clone URL.
    cleaned = raw.rsplit("@", 1)[-1].rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    if ":" in cleaned and "/" not in cleaned.split(":", 1)[0]:
        cleaned = cleaned.split(":", 1)[1]
    parts = [part for part in cleaned.split("/") if part]
    if len(parts) < 2:
        raise ControlPlaneDispatchError("origin remote has no owner/repository identity")
    return "/".join(parts[-2:])


def _instruction_bundle_digest(profile: str, skills: Optional[list]) -> str:
    module_path = Path(__file__).resolve()
    roots = [module_path.parents[1] / "profile_templates" / profile / "skills"]
    # A release venv's ``bin/python`` normally resolves to the host interpreter,
    # so it cannot identify the sealed release directory.  The installed module
    # remains beneath that directory, which makes its ancestor chain the stable
    # source of the operator payload.
    release_root = next(
        (
            parent
            for parent in module_path.parents
            if (parent / "operator-source" / "profile_templates").is_dir()
        ),
        None,
    )
    if release_root is not None:
        roots.append(
            release_root / "operator-source" / "profile_templates" / profile / "skills"
        )
    payload: list[bytes] = []
    for skill in sorted(str(skill) for skill in (skills or [])):
        path = next(
            (root / skill / "SKILL.md" for root in roots if (root / skill / "SKILL.md").is_file()),
            None,
        )
        if path is None:
            raise ControlPlaneDispatchError(
                f"required instruction bundle is missing: {profile}/{skill}"
            )
        payload.extend((skill.encode("utf-8"), b"\0", path.read_bytes(), b"\0"))
    if not payload:
        raise ControlPlaneDispatchError("control-plane task has no instruction bundle")
    return _sha256_bytes(b"".join(payload))


def _identity(task: Any, workspace: str, profile: str, stage: str) -> dict[str, Any]:
    head = _git(workspace, "rev-parse", "HEAD")
    spec_path = Path(workspace) / "SPEC.md"
    spec_sha256 = _sha256_bytes(spec_path.read_bytes()) if spec_path.is_file() else None
    contract = {
        "task_id": str(task.id),
        "title": str(task.title or ""),
        "body": str(task.body or ""),
        "stage": stage,
        "skills": sorted(str(skill) for skill in (task.skills or [])),
    }
    identity = {
        "repository": _repository_name(workspace),
        "base_sha": head,
        # A build produces its head; every other stage assesses the checked-out
        # candidate.  The state-machine's required-identity contract enforces
        # the latter before a review/eval can run.
        "head_sha": None if stage == "build" else head,
        "spec_sha256": spec_sha256,
        "task_contract_sha256": _sha256_bytes(
            json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ),
        "instruction_bundle_sha256": _instruction_bundle_digest(profile, task.skills),
    }
    missing = [name for name in run_ledger.stage_required_identity(stage) if not identity.get(name)]
    if missing:
        raise ControlPlaneDispatchError(
            "control-plane task is missing required identity: " + ", ".join(missing)
        )
    return identity


def _policy_and_validator() -> tuple[Optional[Mapping[str, Any]], runner_policy.AliasValidator]:
    try:
        from hermes_cli.config import load_config

        kanban = (load_config().get("kanban") or {})
    except Exception as exc:
        raise ControlPlaneDispatchError("unable to load runner policy configuration") from exc
    configured = kanban.get("runner_policy")
    policy = configured if isinstance(configured, Mapping) else None
    approved = (configured or {}).get("approved_aliases") if isinstance(configured, Mapping) else None
    if not isinstance(approved, Mapping):
        raise ControlPlaneDispatchError(
            "runner policy has no approved_aliases map; refusing unverified worker dispatch"
        )

    def validator(spec: runner_policy.RunnerSpec) -> bool:
        values = approved.get(spec.provider)
        return isinstance(values, list) and spec.model_alias in {str(value) for value in values}

    return policy, validator


def prepare(conn: sqlite3.Connection, task: Any, workspace: str, profile: str) -> Optional[PreparedDispatch]:
    """Create a durable attempt and, for builds, obtain an exclusive lease."""
    stage = stage_for_skills(task.skills)
    if stage is None:
        return None
    policy, validator = _policy_and_validator()
    requested_provider = task.provider_override or None
    spec = runner_policy.resolve(policy, stage, requested_provider=requested_provider)
    if task.model_override and task.model_override != spec.model_alias:
        raise ControlPlaneDispatchError(
            "task model override disagrees with the versioned runner policy"
        )
    runner_policy.validate(spec, validator=validator)
    # Policy approval is not runtime readiness.  A worker is spawned as a
    # subprocess of *this* interpreter (``_resolve_hermes_argv`` falls through
    # to ``sys.executable -m hermes_cli.main`` under the gateway's PATH), so
    # what is importable here is what will be importable there.  Without this
    # check a release whose venv lacks the provider SDK passes every policy
    # gate, spawns a worker, and the worker dies at agent start-up -- burning
    # an attempt and surfacing as a protocol violation rather than as the
    # packaging fault it is.
    if not runner_policy.provider_runtime_available(spec.provider):
        raise ControlPlaneDispatchError(
            f"provider {spec.provider!r} is approved by policy but its runtime "
            f"is not installed in this release "
            f"(missing distribution: "
            f"{runner_policy.PROVIDER_REQUIRED_DISTRIBUTION.get(spec.provider)!r}); "
            "refusing to spawn a worker that cannot start"
        )
    identity = _identity(task, workspace, profile, stage)
    run = run_ledger.create_run(
        conn,
        task_id=str(task.id),
        pipeline_id=str(task.workflow_template_id or task.project_id or task.id),
        stage=stage,
        input_identity=identity,
        runner=spec.as_run_record_runner(),
        environment={
            "worktree_lease_id": None,
            "sandbox_policy_ref": None,
            "capability_grant_ref": None,
            "network_policy": "profile-controlled",
        },
        limits={"runtime_seconds": task.max_runtime_seconds, "retry_budget": task.max_retries},
        model_policy_version=spec.policy_version,
        profile=profile,
    )
    lease_id: Optional[str] = None
    try:
        if stage == "build":
            if task.workspace_kind != "worktree" or not task.branch_name:
                raise ControlPlaneDispatchError(
                    "build tasks require a named Git worktree before dispatch"
                )
            repo_root = _git(workspace, "rev-parse", "--show-toplevel")
            ttl = max(int(task.max_runtime_seconds or 0), 3600) + 600
            lease = worktree_lease.acquire(
                conn,
                repo_root=repo_root,
                branch=str(task.branch_name),
                worktree_path=workspace,
                owner_run_id=run.run_id,
                ttl_seconds=ttl,
            )
            worktree_lease.assert_writable(conn, lease.lease_id, owner_run_id=run.run_id)
            lease_id = lease.lease_id
        run_ledger.transition(conn, run.run_id, "running", actor="dispatcher", reason="spawn prepared")
    except Exception:
        if lease_id:
            try:
                worktree_lease.release(conn, lease_id, owner_run_id=run.run_id, reason="prepare_failed")
            except Exception:
                pass
        try:
            run_ledger.transition(
                conn, run.run_id, "failed", actor="dispatcher", reason="prepare failed",
                failure_class="policy_rejected",
            )
        except Exception:
            pass
        raise
    return PreparedDispatch(run_id=run.run_id, stage=stage, spec=spec, lease_id=lease_id)


def abort(conn: sqlite3.Connection, prepared: PreparedDispatch, *, failure_class: str = "internal_error") -> None:
    """Close an attempt that never obtained a running child process."""
    if prepared.lease_id:
        try:
            worktree_lease.release(conn, prepared.lease_id, owner_run_id=prepared.run_id, reason="spawn_failed")
        except Exception:
            pass
    try:
        run_ledger.transition(
            conn, prepared.run_id, "failed", actor="dispatcher", reason="spawn failed",
            failure_class=failure_class,
        )
    except run_ledger.TerminalStateImmutable:
        pass


def finish(conn: sqlite3.Connection, task_id: str, *, succeeded: bool) -> None:
    """Seal the latest active control-plane attempt for a terminal task event.

    A finalization failure intentionally leaves the lease live rather than
    releasing a branch without a durable terminal record.  It then expires
    under the bounded attempt TTL and blocks any competing writer meantime.
    """
    row = conn.execute(
        "SELECT run_id FROM control_plane_runs WHERE task_id = ? AND run_state = 'running' "
        "ORDER BY run_id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return
    run_id = int(row[0])
    target = "succeeded" if succeeded else "failed"
    kwargs: dict[str, Any] = {}
    if not succeeded:
        kwargs["failure_class"] = "internal_error"
    run_ledger.transition(conn, run_id, target, actor="dispatcher", reason="task terminal", **kwargs)
    lease_row = conn.execute(
        "SELECT lease_id FROM worktree_leases WHERE owner_run_id = ? AND released_at IS NULL "
        "ORDER BY acquired_at DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if lease_row is not None:
        worktree_lease.release(conn, str(lease_row[0]), owner_run_id=run_id, reason="task_terminal")
