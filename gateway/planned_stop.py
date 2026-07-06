"""Systemd helper for marking gateway stops as intentional."""

from __future__ import annotations

import sys

from gateway.status import write_planned_stop_marker


def main(argv: list[str] | None = None) -> int:
    """Write the planned-stop marker for a target PID.

    Systemd calls this from ExecStop before it sends the service KillSignal.
    The helper is intentionally best-effort and always exits successfully so a
    marker write problem never blocks service shutdown.
    """

    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return 0

    try:
        target_pid = int(args[0])
    except (TypeError, ValueError):
        return 0

    if target_pid <= 0:
        return 0

    try:
        write_planned_stop_marker(target_pid)
    except Exception:
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
