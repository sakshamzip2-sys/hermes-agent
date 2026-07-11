"""Persistent slash-command worker — one HermesCLI per TUI session.

Protocol: reads JSON lines from stdin {id, command}, writes {id, ok, output|error} to stdout.
"""

# Stop a ``utils/`` (or ``proxy/``, ``ui/``) package in the launch directory
# from shadowing Hermes's own top-level modules.  This worker is spawned as
# ``-m tui_gateway.slash_worker`` and inherits the user's CWD, so the ``import
# cli`` below would otherwise resolve ``utils`` to a colliding local package
# and crash the child in a retry loop (issue #51286).  ``hermes_bootstrap``
# lives at the repo root, so importing it is safe before the guard runs (its
# name won't collide with a user package), and it owns the canonical
# path-hardening logic shared with the other entry points — #51693 added the
# guard to ``entry.py``/``acp_adapter/entry.py`` but missed this child.
import hermes_bootstrap

hermes_bootstrap.harden_import_path()

import argparse
import contextlib
import importlib
import io
import json
import os
import sys
import threading
import time

import psutil

_cli_mod = None
_HermesCLI = None
_Console = None
_tool_registry_preload_thread = None

# Env-overridable so the integration test can drive sub-second timing.
def _env_float(name: str, default: float) -> float:
    """Parse a float env knob, falling back to ``default`` on absent/malformed
    values. A bare ``float(os.environ.get(...))`` would raise ValueError at
    import time on a typo (e.g. ``HERMES_SLASH_WATCHDOG_POLL_S=2s``) and kill
    the worker before it can serve a single command."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


_WATCHDOG_POLL_S = max(0.05, _env_float("HERMES_SLASH_WATCHDOG_POLL_S", 2.0))
_ORPHAN_GRACE_S = max(0.0, _env_float("HERMES_SLASH_WATCHDOG_GRACE_S", 5.0))
_in_flight = threading.Event()  # set while a command is executing


def _is_orphaned(original_ppid, parent_create_time, getppid=os.getppid) -> bool:
    """True once our spawning gateway is gone. Compare to the ORIGINAL ppid
    (never ==1: Linux reparents to a subreaper) and guard PID reuse via
    create_time."""
    if getppid() != original_ppid:
        return True
    try:
        if not psutil.pid_exists(original_ppid):
            return True
        return psutil.Process(original_ppid).create_time() != parent_create_time
    except psutil.Error:
        return True


def _prepare_slash_worker_runtime() -> None:
    """Start bounded MCP discovery before HermesCLI snapshots tools.

    Each slash_worker child is its own process — the parent ``hermes serve``
    discovery thread does not populate this registry (issue #61891).
    """
    import logging

    from hermes_cli.mcp_startup import (
        start_background_mcp_discovery,
    )

    logger = logging.getLogger(__name__)
    start_background_mcp_discovery(
        logger=logger,
        thread_name="slash-worker-mcp-discovery",
    )
    _start_tool_registry_preload(logger, delay_s=1.0)


def _start_tool_registry_preload(logger, *, delay_s: float = 0.0) -> None:
    """Overlap heavy built-in tool registry import with MCP discovery."""
    global _tool_registry_preload_thread
    if _tool_registry_preload_thread is not None:
        return

    def _load() -> None:
        try:
            if delay_s > 0:
                time.sleep(delay_s)
            importlib.import_module("model_tools")
        except Exception:
            logger.debug("Slash worker tool registry preload failed", exc_info=True)

    thread = threading.Thread(
        target=_load,
        name="slash-worker-tool-registry-preload",
        daemon=True,
    )
    _tool_registry_preload_thread = thread
    thread.start()


def _wait_for_tool_registry_preload() -> None:
    thread = _tool_registry_preload_thread
    if thread is not None and thread.is_alive():
        thread.join()


def _start_parent_death_watchdog(original_ppid, parent_create_time) -> None:
    def _loop():
        while not _is_orphaned(original_ppid, parent_create_time):
            time.sleep(_WATCHDOG_POLL_S)
        deadline = time.monotonic() + _ORPHAN_GRACE_S
        while _in_flight.is_set() and time.monotonic() < deadline:
            time.sleep(0.05)  # let an in-flight command finish/flush
        os._exit(0)

    threading.Thread(target=_loop, daemon=True).start()


def _load_cli_runtime():
    """Import the heavy interactive CLI runtime only for commands that need it."""
    global _cli_mod, _HermesCLI, _Console
    if _cli_mod is None or _HermesCLI is None or _Console is None:
        import cli as cli_mod
        from cli import HermesCLI
        from rich.console import Console

        _cli_mod = cli_mod
        _HermesCLI = HermesCLI
        _Console = Console
    return _cli_mod, _HermesCLI, _Console


def _is_bare_tools_command(command: str) -> bool:
    cmd = (command or "").strip()
    if not cmd:
        return False
    if not cmd.startswith("/"):
        cmd = f"/{cmd}"
    parts = cmd.split()
    return len(parts) == 1 and parts[0].lower() == "/tools"


def _render_tools_overview() -> str:
    """Render bare /tools without constructing a full HermesCLI instance."""
    from tools.registry import registry

    mcp_complete = True
    try:
        from hermes_cli.mcp_startup import join_mcp_discovery

        # Bare /tools is an explicit inventory request. Give fast profile-local
        # MCP servers a little extra time to register before rendering, without
        # reintroducing an unbounded startup hang for dead servers.
        deadline = time.monotonic() + 7.0
        while True:
            if any(
                entry.toolset.startswith("mcp-")
                for entry in registry._snapshot_entries()
            ):
                mcp_complete = join_mcp_discovery(timeout=0)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                mcp_complete = join_mcp_discovery(timeout=0)
                break
            if join_mcp_discovery(timeout=min(0.1, remaining)):
                mcp_complete = True
                break
            mcp_complete = False
    except Exception:
        pass

    entries = sorted(registry._snapshot_entries(), key=lambda entry: entry.name)
    if not entries:
        return "(;_;) No tools available"

    lines: list[str] = []
    title = "(^_^)/ Available Tools"
    width = 78
    pad = width - len(title)
    lines.append("")
    lines.append("+" + "-" * width + "+")
    lines.append("|" + " " * (pad // 2) + title + " " * (pad - pad // 2) + "|")
    lines.append("+" + "-" * width + "+")
    lines.append("")

    by_toolset: dict[str, list[tuple[str, str]]] = {}
    for entry in entries:
        name = entry.name
        toolset = entry.toolset or "unknown"
        desc = (entry.description or entry.schema.get("description", "")).split("\n")[0]
        if ". " in desc:
            desc = desc[: desc.index(". ") + 1]
        by_toolset.setdefault(toolset, []).append((name, desc))

    for toolset in sorted(by_toolset):
        lines.append(f"  [{toolset}]")
        for name, desc in by_toolset[toolset]:
            lines.append(f"    * {name:<20} - {desc}")
        lines.append("")

    if not mcp_complete:
        lines.append("  MCP discovery is still warming; late tools may appear shortly.")
        lines.append("")
    if _tool_registry_preload_thread is not None and _tool_registry_preload_thread.is_alive():
        lines.append("  Built-in/plugin tool registry is still warming; showing discovered tools so far.")
        lines.append("")
    lines.append(f"  Total: {len(entries)} tools  ヽ(^o^)ノ")
    return "\n".join(lines)


def _build_cli(*, model: str | None, session_key: str):
    from hermes_cli.mcp_startup import wait_for_mcp_discovery

    wait_for_mcp_discovery()
    _cli_mod, HermesCLI, _Console = _load_cli_runtime()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return HermesCLI(model=model or None, compact=True, resume=session_key, verbose=False)


def _run(cli, command: str) -> str:
    cmd = (command or "").strip()
    if not cmd:
        return ""
    if not cmd.startswith("/"):
        cmd = f"/{cmd}"

    buf = io.StringIO()

    # Rich Console captures its file handle at construction time, so
    # contextlib.redirect_stdout won't affect it. Swap the console's
    # underlying file to our buffer so self.console.print() is captured.
    cli_mod, _HermesCLI, Console = _load_cli_runtime()
    cli.console = Console(file=buf, force_terminal=True, width=120)

    old = getattr(cli_mod, "_cprint", None)
    if old is not None:
        cli_mod._cprint = lambda text: print(text)

    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            cli.process_command(cmd)
    finally:
        if old is not None:
            cli_mod._cprint = old

    # Desktop chat bubbles render plain text, not ANSI. A worker-routed command
    # that emits Rich color (e.g. /journey building its own Console, which picks
    # up truecolor from the gateway's inherited COLORTERM) would otherwise leak
    # raw escapes; strip them at the single choke point. (The TUI opens /journey
    # as an overlay, so it never travels this path.)
    from tools.ansi_strip import strip_ansi

    return strip_ansi(buf.getvalue().rstrip())


def main():
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--session-key", required=True)
    p.add_argument("--model", default="")
    args = p.parse_args()

    os.environ["HERMES_SESSION_KEY"] = args.session_key
    os.environ["HERMES_INTERACTIVE"] = "1"

    # Start before the (hundreds-of-ms) HermesCLI build — that window is itself
    # an orphan risk if the gateway dies mid-spawn.
    orig_ppid = os.getppid()
    try:
        parent_create_time = psutil.Process(orig_ppid).create_time()
    except psutil.Error:
        parent_create_time = 0.0
    _start_parent_death_watchdog(orig_ppid, parent_create_time)
    _prepare_slash_worker_runtime()
    cli = None

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue

        _in_flight.set()
        rid = None
        try:
            req = json.loads(line)
            rid = req.get("id")
            command = req.get("command", "")
            if _is_bare_tools_command(command):
                out = _render_tools_overview()
            else:
                if cli is None:
                    cli = _build_cli(model=args.model, session_key=args.session_key)
                out = _run(cli, command)
            sys.stdout.write(json.dumps({"id": rid, "ok": True, "output": out}) + "\n")
            sys.stdout.flush()
        except Exception as e:
            sys.stdout.write(json.dumps({"id": rid, "ok": False, "error": str(e)}) + "\n")
            sys.stdout.flush()
        finally:
            _in_flight.clear()


if __name__ == "__main__":
    main()
