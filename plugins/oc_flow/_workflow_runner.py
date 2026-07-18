"""Generic multi-agent workflow runner (oc_flow script).

This is the single, static flow script that powers the Parallel Agents tab's
**workflow composer**. Instead of generating Python source per workflow (which
would mean string-injecting user prompts), the composer ships a *spec* and this
one script executes it. The spec arrives via the flow ``args`` global as either:

    {"spec_file": "/abs/path/to/spec.json"}   # preferred — keeps the CLI args tiny
    {... the spec inline ...}                  # also accepted

Spec shape (see ``plugins/oc_flow/workflows.py`` for the builder/validator)::

    {
      "name": "Deep Research -> Finance + Legal",
      "mode": "sequential" | "parallel",     # DEFAULT edge mode (back-compat)
      "cwd": "/optional/working/dir",
      "steps": [
        {
          "agent_slug": "deep-research",
          "agent_name": "Deep Research",
          "prompt": "what the user typed for this step",
          "system_prompt": "the persona/SOUL guidance (baked into the prompt)",
          "attachments": ["/abs/path/a.pdf", ...],
          "model": null,
          "edge": "sequential" | "parallel"   # how THIS step connects to the
                                              # previous one. Ignored on step 0.
        },
        ...
      ]
    }

Execution model — **per-edge** mode (each step after the first owns the mode of
the edge that connects it to the previous step):

* A run of consecutive ``parallel`` edges forms a **group** whose agents all run
  concurrently (via the engine's ``parallel()``) and all receive the same input.
* A ``sequential`` edge **ends** the current group and starts a new one. The new
  group runs only after the previous group finishes, and every agent in it
  receives the previous group's combined output as context.

So ``DR --seq--> Finance --par--> Legal`` runs Deep Research first, then Finance
and Legal together (in parallel), both fed Deep Research's output. The legacy
single-mode behaviour is just the degenerate case: all-``sequential`` edges give
a pure chain (one agent per group), all-``parallel`` edges give one fan-out
group. A step with no ``edge`` falls back to the top-level ``mode`` (so old specs
that only set ``mode`` still work).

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


def _edge_of(step: Dict[str, Any], default_mode: str) -> str:
    """Resolve a step's incoming-edge mode, falling back to the run default.

    The composer resolves this server-side, but old specs (and direct API
    callers) may only set the top-level ``mode`` — so we fall back to it for any
    step that doesn't carry a valid ``edge``.
    """
    edge = str(step.get("edge") or "").strip().lower()
    return edge if edge in ("sequential", "parallel") else default_mode


def _build_groups(
    steps: List[Dict[str, Any]], default_mode: str
) -> List[List[int]]:
    """Partition step indices into groups by their per-edge mode.

    Step 0 always opens the first group. Each later step joins the current group
    when its incoming edge is ``parallel``, or opens a new group when it is
    ``sequential``. The result is an ordered list of groups, each a list of
    original step indices; within a group the agents run concurrently, and groups
    run in order with the prior group's output feeding the next.
    """
    groups: List[List[int]] = []
    for i in range(len(steps)):
        if i == 0:
            groups.append([0])
            continue
        if _edge_of(steps[i], default_mode) == "parallel":
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def _combine_group_outputs(
    steps: List[Dict[str, Any]], indices: List[int], outputs: List[Any]
) -> Any:
    """Combine a group's per-agent outputs into the context for the next group.

    A single-agent group passes its output through verbatim (so the classic
    "agent 1 feeds agent 2" chain hands the raw text downstream). A multi-agent
    group passes a labeled concatenation so the next group can tell which
    upstream agent produced what.
    """
    if len(indices) == 1:
        return outputs[indices[0]]
    sections: List[str] = []
    for idx in indices:
        text = _as_text(outputs[idx]).strip()
        if not text:
            continue
        sections.append(f"[{_step_label(steps[idx], idx)}]\n{text}")
    return "\n\n".join(sections) if sections else None


def _run() -> Dict[str, Any]:
    spec = _load_spec(args)  # noqa: F821 — injected
    steps: List[Dict[str, Any]] = list(spec.get("steps") or [])
    default_mode = str(spec.get("mode") or "sequential").strip().lower()
    if default_mode not in ("sequential", "parallel"):
        default_mode = "sequential"
    cwd: Optional[str] = spec.get("cwd") or None

    if not steps:
        raise ValueError("workflow has no steps")

    model_of = lambda s: (s.get("model") or None)  # noqa: E731

    groups = _build_groups(steps, default_mode)
    # Output slot per original step index, so the result stays aligned with the
    # steps the UI shows (outputs[i] is step i's output regardless of grouping).
    outputs: List[Any] = [None] * len(steps)
    prior: Any = None  # combined output of the previous group

    for gi, indices in enumerate(groups):
        if len(indices) == 1:
            idx = indices[0]
            step = steps[idx]
            label = _step_label(step, idx)
            title = f"Step {gi + 1} — {label}"
            phase(title)  # noqa: F821
            outputs[idx] = agent(  # noqa: F821
                _compose_prompt(step, prior),
                label=label,
                phase=title,
                model=model_of(step),
                provider=(step.get("provider") or None),
                cwd=cwd,
            )
        else:
            title = f"Step {gi + 1} — Parallel ({len(indices)} agents)"
            phase(title)  # noqa: F821

            def _make(idx: int):
                step = steps[idx]
                # Compose eagerly so every agent in the group sees the SAME prior
                # (this group's input), captured before the fan-out runs.
                prompt = _compose_prompt(step, prior)
                label = _step_label(step, idx)
                return lambda: agent(  # noqa: F821
                    prompt,
                    label=label,
                    phase=title,
                    model=model_of(step),
                    provider=(step.get("provider") or None),
                    cwd=cwd,
                )

            group_outputs = parallel([_make(idx) for idx in indices])  # noqa: F821
            for slot, idx in enumerate(indices):
                outputs[idx] = group_outputs[slot]

        prior = _combine_group_outputs(steps, indices, outputs)

    return {
        "mode": default_mode,
        "groups": groups,
        "steps": [
            {
                "agent": _step_label(s, i),
                "slug": s.get("agent_slug"),
                "prompt": s.get("prompt"),
                "edge": None if i == 0 else _edge_of(s, default_mode),
            }
            for i, s in enumerate(steps)
        ],
        "outputs": outputs,
    }


result(_run())  # noqa: F821 — `result` is injected; sets the flow return value
