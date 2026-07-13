"""Compose + launch multi-agent workflows on top of the oc_flow engine.

The Parallel Agents tab's workflow composer posts a *spec* (an ordered list of
steps, each a persona + prompt + attachments, plus a sequential/parallel mode).
This module validates that spec, persists it, and detaches a background
``_workflow_runner.py`` flow that executes it — so the workflow shows up in the
exact same "dynamic workflows" surface (flow card + detail pane) as any other
oc_flow run, with no new entity type to teach the UI.

Why a static runner + a spec file (not generated source): the steps carry
arbitrary user text and persona system prompts. Templating those into a Python
source string would be an injection footgun; instead the runner is fixed code
and the spec travels as JSON (written to a file, referenced by path), which also
keeps the detached worker's command line tiny.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import db

logger = logging.getLogger("hermes.plugins.oc_flow.workflows")

_RUNNER_PATH = Path(__file__).resolve().parent / "_workflow_runner.py"
_MAX_STEPS = 8
_MAX_PROMPT_CHARS = 24000
_MAX_SYSTEM_PROMPT_CHARS = 40000


class WorkflowSpecError(ValueError):
    """Raised when a posted workflow spec is malformed (maps to HTTP 400)."""


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

def _hermes_root() -> Path:
    try:
        from hermes_constants import get_default_hermes_root

        root = Path(get_default_hermes_root())
    except Exception:
        root = Path(os.path.expanduser("~/.hermes"))
    return root


def workflows_dir() -> Path:
    """Where workflow spec files + staged uploads live."""
    d = _hermes_root() / "oc_flow_workflows"
    d.mkdir(parents=True, exist_ok=True)
    return d


def uploads_dir() -> Path:
    d = workflows_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# Persona resolution
# --------------------------------------------------------------------------- #

def resolve_system_prompt(slug: str) -> str:
    """Best-effort server-side fallback: a specialized agent's system prompt.

    The composer normally sends each step's ``system_prompt`` (from the
    frontend preset roster). When it doesn't, we resolve the agent definition's
    body so the step still runs *as* that persona. Returns "" if unknown.
    """
    slug = (slug or "").strip().lower()
    if not slug:
        return ""
    try:
        from tools.agent_defs import get_agent_definition

        definition = get_agent_definition(slug)
        if definition and definition.prompt:
            return str(definition.prompt)
    except Exception:
        pass
    return ""


# --------------------------------------------------------------------------- #
# Spec validation
# --------------------------------------------------------------------------- #

def _clean_str(value: Any, *, limit: int) -> str:
    s = str(value or "").strip()
    return s[:limit]


def validate_spec(payload: Any) -> Dict[str, Any]:
    """Validate + normalize a posted workflow spec. Raises WorkflowSpecError."""
    if not isinstance(payload, dict):
        raise WorkflowSpecError("body must be a JSON object")

    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise WorkflowSpecError("steps must be a non-empty list")
    if len(raw_steps) > _MAX_STEPS:
        raise WorkflowSpecError(f"too many steps (max {_MAX_STEPS})")

    mode = str(payload.get("mode") or "sequential").strip().lower()
    if mode not in ("sequential", "parallel"):
        raise WorkflowSpecError("mode must be 'sequential' or 'parallel'")

    cwd = _clean_str(payload.get("cwd"), limit=4096) or None

    steps: List[Dict[str, Any]] = []
    for i, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            raise WorkflowSpecError(f"step {i + 1} must be an object")
        slug = _clean_str(raw.get("agent_slug") or raw.get("slug"), limit=64).lower()
        name = _clean_str(raw.get("agent_name") or raw.get("name"), limit=120)
        prompt = _clean_str(raw.get("prompt"), limit=_MAX_PROMPT_CHARS)
        if not prompt:
            raise WorkflowSpecError(f"step {i + 1} ({name or slug or '?'}) needs a prompt")
        system_prompt = _clean_str(
            raw.get("system_prompt"), limit=_MAX_SYSTEM_PROMPT_CHARS
        )
        if not system_prompt and slug:
            system_prompt = resolve_system_prompt(slug)[:_MAX_SYSTEM_PROMPT_CHARS]
        attachments = [
            _clean_str(a, limit=4096)
            for a in (raw.get("attachments") or [])
            if _clean_str(a, limit=4096)
        ][:20]
        model = _clean_str(raw.get("model"), limit=120) or None
        provider = _clean_str(raw.get('provider'), limit=120) or None
        # Per-edge mode: how this step connects to the previous one. The first
        # step has no incoming edge. Any later step without a valid edge inherits
        # the run-level ``mode`` (keeps old single-mode specs working).
        edge = _resolve_edge(raw.get("edge"), i, mode)
        steps.append(
            {
                "agent_slug": slug,
                "agent_name": name or slug or f"Agent {i + 1}",
                "prompt": prompt,
                "system_prompt": system_prompt,
                "attachments": attachments,
                "model": model,
                'provider': provider,
                "edge": edge,
            }
        )

    name = _clean_str(payload.get("name"), limit=160) or _default_name(steps, mode)
    return {"name": name, "mode": mode, "cwd": cwd, "steps": steps}


def _resolve_edge(raw_edge: Any, index: int, default_mode: str) -> Optional[str]:
    """Validate + resolve one step's incoming-edge mode.

    Returns ``None`` for the first step (no incoming edge). For later steps, a
    provided edge must be 'sequential' or 'parallel'; an absent/blank edge falls
    back to the run-level default mode.
    """
    if index == 0:
        return None
    edge = str(raw_edge or "").strip().lower()
    if not edge:
        return default_mode
    if edge not in ("sequential", "parallel"):
        raise WorkflowSpecError(
            f"step {index + 1} edge must be 'sequential' or 'parallel'"
        )
    return edge


def _edges(steps: List[Dict[str, Any]], default_mode: str) -> List[str]:
    """The resolved incoming-edge mode for each step after the first."""
    return [
        s.get("edge") or default_mode
        for s in steps[1:]
    ]


def _default_name(steps: List[Dict[str, Any]], mode: str) -> str:
    labels = [s.get("agent_name") or s.get("agent_slug") or "Agent" for s in steps]
    if not labels:
        return "Workflow"
    # Join each label with the symbol of the edge that precedes it: arrow for a
    # sequential hand-off, plus for a parallel fan-out — so a mixed workflow
    # reads "Deep Research → Finance + Legal".
    parts = [labels[0]]
    for i in range(1, len(labels)):
        edge = steps[i].get("edge") or mode
        parts.append(" → " if edge == "sequential" else " + ")
        parts.append(labels[i])
    name = "".join(parts)
    return name[:160] if name else "Workflow"


def _description(spec: Dict[str, Any]) -> str:
    n = len(spec["steps"])
    word = "agent" if n == 1 else "agents"
    edges = _edges(spec["steps"], spec["mode"])
    if not edges:
        kind = "Single-agent"
    elif all(e == "sequential" for e in edges):
        kind = "Sequential"
    elif all(e == "parallel" for e in edges):
        kind = "Parallel"
    else:
        kind = "Mixed"
    return f"{kind} workflow · {n} {word}"


def _lean_meta(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Stored on the run row for the Tasks view (no bulky system prompts)."""
    return {
        "workflow": {
            "mode": spec["mode"],
            "cwd": spec.get("cwd"),
            "steps": [
                {
                    "agent_slug": s["agent_slug"],
                    "agent_name": s["agent_name"],
                    "prompt": s["prompt"],
                    "attachments": s.get("attachments") or [],
                    'provider': s.get('provider'),
                    # Per-edge mode (None on the first step) so the detail pane
                    # can show the real structure, not just one global mode.
                    "edge": s.get("edge"),
                }
                for s in spec["steps"]
            ],
        }
    }


# --------------------------------------------------------------------------- #
# Launch
# --------------------------------------------------------------------------- #

def _runner_sha() -> str:
    try:
        return hashlib.sha256(_RUNNER_PATH.read_bytes()).hexdigest()[:16]
    except Exception:
        return ""


def _hermes_entry() -> str:
    # Reuse the CLI's resolver so the detached worker re-invokes the same binary.
    try:
        from .cli import _hermes_entry as cli_entry

        return cli_entry()
    except Exception:
        argv0 = sys.argv[0] if sys.argv else ""
        return argv0 or "hermes"


def launch_workflow(payload: Any) -> Dict[str, Any]:
    """Validate a spec, persist it, and detach a background runner flow.

    Returns ``{run_id, name, status}``. Raises WorkflowSpecError on a bad spec.
    """
    spec = validate_spec(payload)
    run_id = db.new_run_id()

    # Persist the full spec (with system prompts) to a file the worker reads.
    spec_path = workflows_dir() / f"{run_id}.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    args_value = {"spec_file": str(spec_path)}
    args_json = json.dumps(args_value)

    # Pre-create the run row so the flow shows up immediately, carrying a lean
    # meta (per-step prompts) for the detail view's Tasks section.
    db.create_run(
        run_id=run_id,
        name=spec["name"],
        description=_description(spec),
        script_path=str(_RUNNER_PATH),
        script_sha=_runner_sha(),
        args=args_value,
        background=True,
        meta=_lean_meta(spec),
    )

    cmd = [
        sys.executable,
        _hermes_entry(),
        "flow",
        "run",
        str(_RUNNER_PATH),
        "--_worker-run-id",
        run_id,
        "--args",
        args_json,
        "--quiet",
    ]
    env = dict(os.environ)
    env["HERMES_OC_FLOW_DB"] = str(db.db_path())

    creationflags = 0
    start_new_session = True
    try:
        from hermes_cli._subprocess_compat import windows_detach_flags

        creationflags = windows_detach_flags()
        start_new_session = False
    except Exception as exc:  # noqa: BLE001 — POSIX path uses start_new_session
        # On Windows this means the worker may not survive a gateway restart;
        # on POSIX (the default deployment) start_new_session detaches correctly.
        logger.debug("oc_flow workflows: detach flags unavailable: %s", exc)

    try:
        subprocess.Popen(  # noqa: S603 — fixed argv, no shell
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=start_new_session,
            creationflags=creationflags,
        )
    except Exception as exc:  # noqa: BLE001
        db.finish_run(run_id, "failed", error=f"failed to spawn worker: {exc}")
        # Don't leave the spec file behind for a run that never started.
        try:
            spec_path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        raise

    return {"run_id": run_id, "name": spec["name"], "status": "pending"}


# --------------------------------------------------------------------------- #
# Upload staging (attachments)
# --------------------------------------------------------------------------- #

def stage_upload(filename: str, data: bytes) -> Dict[str, Any]:
    """Write an attachment to a per-call staging dir; return its server path."""
    safe = os.path.basename(str(filename or "").strip()) or "file"
    # Drop anything that could escape the staging dir or corrupt the name
    # (null bytes, newlines/CR), then strip leading dots.
    safe = (
        safe.replace("\x00", "").replace("\n", "").replace("\r", "").lstrip(".")
        or "file"
    )
    folder = uploads_dir() / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / safe
    dest.write_bytes(data)
    return {"path": str(dest), "filename": safe, "bytes": len(data), "ts": int(time.time())}


def decode_meta(run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Decode a run row's ``meta_json`` (returns None when absent/invalid)."""
    raw = run.get("meta_json") if isinstance(run, dict) else None
    if not raw:
        return None
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else None
    except Exception:
        return None
