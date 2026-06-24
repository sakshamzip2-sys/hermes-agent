"""Multi-stage task checklist — render + state engine.

The router/agent can post a live checklist of a multi-stage task into a chat and
tick stages off as it works, mirroring the "breaks the task into stages and shows
a checklist" behavior of hosted agent surfaces. This module is the pure,
dependency-free core: a checklist state machine plus a renderer. The agent-facing
tool (``tools/task_checklist_tool.py``) wires it to the live messaging adapter
(post once, then ``edit_message`` in place), but all the logic that is worth
testing lives here with no I/O, so it is fully unit-testable offline.

Design: defensive and total. Every public function tolerates junk input and never
raises — a checklist is a presentation aid and must never break a turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

# Stage lifecycle states and their rendered markers.
PENDING = "pending"
IN_PROGRESS = "in_progress"
DONE = "done"
FAILED = "failed"

_VALID_STATES = (PENDING, IN_PROGRESS, DONE, FAILED)

_MARKERS = {
    PENDING: "☐",       # ☐ ballot box
    IN_PROGRESS: "▶️",  # ▶️ play
    DONE: "✅",          # ✅ check
    FAILED: "❌",        # ❌ cross
}

# Bound how many stages we will track / render, so a runaway agent can't post a
# 10,000-line checklist into a channel.
MAX_STAGES = 25
_MAX_LABEL = 160
_MAX_NOTE = 200
_MAX_GOAL = 200


@dataclass
class Stage:
    label: str
    status: str = PENDING
    note: str = ""


@dataclass
class Checklist:
    goal: str = ""
    stages: List[Stage] = field(default_factory=list)

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------
    @classmethod
    def create(cls, goal: Optional[str], stage_labels) -> "Checklist":
        """Build a checklist from a goal and an iterable of stage labels.

        Junk labels are dropped; the list is capped at MAX_STAGES. Never raises.
        """
        g = _clip(goal, _MAX_GOAL)
        stages: List[Stage] = []
        if isinstance(stage_labels, (list, tuple)):
            for raw in stage_labels:
                label = _clip(raw, _MAX_LABEL)
                if label:
                    stages.append(Stage(label=label))
                if len(stages) >= MAX_STAGES:
                    break
        return cls(goal=g, stages=stages)

    # ------------------------------------------------------------------
    # Mutation
    # ------------------------------------------------------------------
    def set_status(self, index: int, status: str, note: Optional[str] = None) -> bool:
        """Set stage *index* (0-based) to *status*. Returns True on success."""
        if status not in _VALID_STATES:
            return False
        if not isinstance(index, int) or index < 0 or index >= len(self.stages):
            return False
        self.stages[index].status = status
        if note is not None:
            self.stages[index].note = _clip(note, _MAX_NOTE)
        return True

    def advance(self, note: Optional[str] = None) -> Optional[int]:
        """Mark the first non-finished stage done and the next one in_progress.

        Returns the index just completed, or None if nothing was pending. Lets an
        agent drive the checklist forward without tracking indices itself.
        """
        completed: Optional[int] = None
        for i, st in enumerate(self.stages):
            if st.status in (PENDING, IN_PROGRESS):
                st.status = DONE
                if note is not None:
                    st.note = _clip(note, _MAX_NOTE)
                completed = i
                break
        if completed is not None:
            for st in self.stages[completed + 1:]:
                if st.status == PENDING:
                    st.status = IN_PROGRESS
                    break
        return completed

    def finish(self, *, failed: bool = False) -> None:
        """Resolve every not-yet-terminal stage as done (or failed)."""
        target = FAILED if failed else DONE
        for st in self.stages:
            if st.status in (PENDING, IN_PROGRESS):
                st.status = target

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------
    @property
    def done_count(self) -> int:
        return sum(1 for s in self.stages if s.status in (DONE, FAILED))

    @property
    def is_complete(self) -> bool:
        return bool(self.stages) and all(
            s.status in (DONE, FAILED) for s in self.stages
        )

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def render(self) -> str:
        """Render the checklist as compact, chat-friendly markdown."""
        lines: List[str] = []
        header = "*Task:* " + (self.goal or "(in progress)")
        total = len(self.stages)
        if total:
            header += f"  _({self.done_count}/{total})_"
        lines.append(header)
        for st in self.stages:
            marker = _MARKERS.get(st.status, _MARKERS[PENDING])
            line = f"{marker} {st.label}"
            if st.note:
                line += f" — {st.note}"
            lines.append(line)
        if self.is_complete:
            failed = any(s.status == FAILED for s in self.stages)
            lines.append("_Done with errors._" if failed else "_All steps complete._")
        return "\n".join(lines)


def _clip(value, limit: int) -> str:
    if not isinstance(value, str):
        if value is None:
            return ""
        value = str(value)
    value = value.strip()
    return value[:limit]
