"""Generic multi-agent workflow runner (oc_flow script).

This is the single, static flow script that powers the Parallel Agents tab's
**workflow composer**. Instead of generating Python source per workflow (which
would mean string-injecting user prompts), the composer ships a *spec* and this
one script executes it. The spec arrives via the flow ``args`` global as either:

    {"spec_file": "/abs/path/to/spec.json"}   # preferred — keeps the CLI args tiny
    {... the spec inline ...}                  # also accepted

Spec shape (see ``plugins/oc_flow/workflows.py`` for the builder/validator)::

    {
      "name": "Deep Research -> Finance",
      "mode": "sequential" | "parallel",
      "cwd": "/optional/working/dir",
      "steps": [
        {
          "agent_slug": "deep-research",
          "agent_name": "Deep Research",
          "prompt": "what the user typed for this step",
          "system_prompt": "the persona/SOUL guidance (baked into the prompt)",
          "attachments": ["/abs/path/a.pdf", ...],
          "model": null
        },
        ...
      ]
    }

Execution model:
* **sequential** — run steps in order; each step's composed prompt carries the
  previous step's output as context (this is the "agent 1 feeds agent 2" chain).
* **parallel** — fan all steps out concurrently via the engine's ``parallel()``;
  a failed step resolves to ``None`` instead of killing the run.

Each step runs as a real v2 subagent (the engine's ``agent()`` helper). The
persona is applied by prepending its system prompt to the task — model-agnostic,
needs no engine change, and the ``label`` makes the per-agent row in the detail
view read "Deep Research", "Finance Agent", etc.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:  # editor/type-check only — injected at runtime by the engine
    from plugins.oc_flow._flow_api import (  # noqa: F401
        agent,
        args,
        parallel,
        phase,
        result,
    )

# A pure-literal META so the engine's extract_meta() has a fallback name; the
# launcher overrides the run's real name/description when it pre-creates the row.
META = {
    "name": "OpenComputer Workflow",
    "description": "Multi-agent workflow composed in the Parallel Agents tab",
}

_PREV_OPEN = "<<<PREVIOUS_STEP_OUTPUT"
_PREV_CLOSE = "PREVIOUS_STEP_OUTPUT"


def _load_spec(raw: Any) -> Dict[str, Any]:
    """Resolve the workflow spec from the injected ``args``.

    A ``spec_file`` that can't be read (or isn't a JSON object) is a hard error:
    we raise so the engine records the run as *failed* with a clear message,
    rather than silently completing with zero steps and no output.
    """
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("workflow args must be a JSON object")
    spec_file = raw.get("spec_file")
    if spec_file:
        with open(str(spec_file), "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise ValueError(f"spec_file is not a JSON object: {spec_file}")
        return loaded
    return raw


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, indent=2, default=str)
    except Exception:
        return str(value)


def _compose_prompt(step: Dict[str, Any], prior: Any) -> str:
    """Build the full prompt for one step: persona + attachments + prior + task."""
    parts: List[str] = []
    system_prompt = str(step.get("system_prompt") or "").strip()
    if system_prompt:
        parts.append(system_prompt)
        parts.append("\n---\n")

    attachments = [str(a) for a in (step.get("attachments") or []) if a]
    if attachments:
        parts.append(
            "Attached files for this task (read them with your file tools as needed):"
        )
        parts.extend(f"- {path}" for path in attachments)
        parts.append("")

    prior_text = _as_text(prior).strip()
    if prior_text:
        parts.append(
            "Context handed to you from the previous step in this workflow "
            "(use it as input; do not just repeat it):"
        )
        parts.append(_PREV_OPEN)
        parts.append(prior_text)
        parts.append(_PREV_CLOSE)
        parts.append("")

    parts.append("Your task:")
    parts.append(str(step.get("prompt") or "").strip())
    return "\n".join(parts).strip()


def _step_label(step: Dict[str, Any], index: int) -> str:
    return str(
        step.get("agent_name") or step.get("agent_slug") or f"Agent {index + 1}"
    )


def _run() -> Dict[str, Any]:
    spec = _load_spec(args)  # noqa: F821 — injected
    steps: List[Dict[str, Any]] = list(spec.get("steps") or [])
    mode = str(spec.get("mode") or "sequential").strip().lower()
    cwd: Optional[str] = spec.get("cwd") or None

    if not steps:
        raise ValueError("workflow has no steps")

    model_of = lambda s: (s.get("model") or None)  # noqa: E731

    outputs: List[Any] = []
    if mode == "parallel":
        phase(f"Parallel run ({len(steps)} agents)")  # noqa: F821

        def _make(step: Dict[str, Any], index: int):
            label = _step_label(step, index)
            prompt = _compose_prompt(step, None)
            return lambda: agent(  # noqa: F821
                prompt,
                label=label,
                phase=f"Parallel run ({len(steps)} agents)",
                model=model_of(step),
                cwd=cwd,
            )

        outputs = parallel([_make(s, i) for i, s in enumerate(steps)])  # noqa: F821
    else:
        prior: Any = None
        for i, step in enumerate(steps):
            label = _step_label(step, i)
            title = f"Step {i + 1} — {label}"
            phase(title)  # noqa: F821
            out = agent(  # noqa: F821
                _compose_prompt(step, prior),
                label=label,
                phase=title,
                model=model_of(step),
                cwd=cwd,
            )
            outputs.append(out)
            prior = out

    return {
        "mode": mode,
        "steps": [
            {
                "agent": _step_label(s, i),
                "slug": s.get("agent_slug"),
                "prompt": s.get("prompt"),
            }
            for i, s in enumerate(steps)
        ],
        "outputs": outputs,
    }


result(_run())  # noqa: F821 — `result` is injected; sets the flow return value
