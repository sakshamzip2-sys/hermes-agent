"""Adapter: reconcile live oc_agents sessions into the spine.

This is the proactive watchdog reconcile that runs ON TOP of oc_agents' own
read-triggered reconcile floor (it does not replace it). It maps each live
``bg_session`` to a ``RunLiveness`` and runs the three-signal reconciler, which
writes truthful ``run.failed`` / ``run.stalled`` / slow-annotation events into
the spine when a worker is dead, wedged, or slow. The oc_agents floor keeps
flipping the bg_session row itself, so the two planes agree without this module
writing back into oc_agents.
"""

from __future__ import annotations

import time
from typing import Callable, List, Optional

from plugins.oc_agents import db as agents_db

from . import reconciler
from .reconciler import ReconcileConfig, RunLiveness, Verdict, default_pid_alive


def _runliveness(
    row: dict,
    *,
    now: float,
    pid_alive: Callable[[Optional[int], Optional[float]], bool],
) -> RunLiveness:
    status = row["status"]
    pid = row.get("pid")
    # last_liveness_at must reflect PROCESS liveness, NOT progress. bg_sessions
    # only has one timestamp (updated_at), which advances on real progress — so
    # feeding it as BOTH signals made a long-but-live tool call (stale progress)
    # look stale on liveness too and get falsely written run.stalled. oc_agents
    # records no separate liveness heartbeat, so derive liveness from the pid
    # probe: a confirmed-alive process has fresh liveness (=now) -> stale
    # progress classifies as 'slow', never 'stalled'. A dead pid leaves liveness
    # None so classify's dead-pid branch fails it correctly. (M1 uses pid-only;
    # a pid+start-time reuse guard is a later hardening.)
    live = False
    if pid:
        try:
            live = pid_alive(pid, None)
        except Exception:
            live = True  # fail-safe: cannot confirm dead => treat as alive
    return RunLiveness(
        run_id=f"agents:{row['id']}",
        status=status,
        pid=pid,
        pid_start_time=None,
        started_at=row.get("started_at") or row.get("created_at"),
        last_progress_at=row.get("updated_at"),
        last_liveness_at=now if live else None,
        is_terminal=status in reconciler.TERMINAL_STATUSES,
    )


def reconcile_agents(
    *,
    now: Optional[float] = None,
    cfg: Optional[ReconcileConfig] = None,
    pid_alive: Callable[[Optional[int], Optional[float]], bool] = default_pid_alive,
) -> List[Verdict]:
    """Reconcile every live oc_agents session and emit spine events. Returns the
    verdicts (one per live session)."""
    _now = time.time() if now is None else now
    rows = agents_db.list_sessions(include_done=False)
    runs = [_runliveness(r, now=_now, pid_alive=pid_alive) for r in rows]
    return reconciler.reconcile_and_emit(runs, now=_now, cfg=cfg, pid_alive=pid_alive)
