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

from tui_gateway._stdin_recovery import handle_spurious_eof

_cli_mod = None
_HermesCLI = None
_Console = None
_tool_registry_preload_thread = None
_preloaded_tool_definitions = None
_preloaded_mcp_complete = True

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
_TOOLS_PRELOAD_WAIT_S = max(
    0.0, _env_float("HERMES_SLASH_TOOLS_PRELOAD_WAIT_S", 9.25)
)
_in_flight = threading.Event()  # set while a command is executing


def _is_orphaned(original_ppid, getppid=os.getppid) -> bool:
    """Return whether this worker no longer has its original POSIX parent."""
    return getppid() != original_ppid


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
    _start_tool_registry_preload(logger)


def _start_tool_registry_preload(logger, *, delay_s: float = 0.0) -> None:
    """Overlap heavy built-in tool registry import with MCP discovery."""
    global _tool_registry_preload_thread
    if _tool_registry_preload_thread is not None:
        return

    def _load() -> None:
        global _preloaded_tool_definitions, _preloaded_mcp_complete
        try:
            if delay_s > 0:
                time.sleep(delay_s)
            mcp_complete = _wait_for_mcp_inventory(timeout=7.0)
            model_tools = importlib.import_module("model_tools")
            tools = model_tools.get_tool_definitions(quiet_mode=True)
            if _configured_mcp_toolsets():
                tools = model_tools.get_tool_definitions(quiet_mode=True)
            _preloaded_mcp_complete = mcp_complete
            _preloaded_tool_definitions = tools
        except Exception:
            logger.debug("Slash worker tool registry preload failed", exc_info=True)

    thread = threading.Thread(
        target=_load,
        name="slash-worker-tool-registry-preload",
        daemon=True,
    )
    _tool_registry_preload_thread = thread
    thread.start()


def _wait_for_tool_registry_preload(timeout: float | None = None) -> bool:
    thread = _tool_registry_preload_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    return thread is None or not thread.is_alive()


def _configured_mcp_toolsets() -> set[str]:
    try:
        from hermes_cli.config import read_raw_config

        servers = (read_raw_config() or {}).get("mcp_servers") or {}
    except Exception:
        return set()
    if not isinstance(servers, dict):
        return set()
    return {
        f"mcp-{name}"
        for name, config in servers.items()
        if not isinstance(config, dict) or config.get("enabled", True)
    }


def _mcp_toolsets_ready(expected_toolsets: set[str]) -> bool:
    if not expected_toolsets:
        return True
    try:
        from tools.registry import registry

        registered_toolsets = set(registry.get_registered_toolset_names())
    except Exception:
        return False
    return expected_toolsets.issubset(registered_toolsets)


def _registry_tool_definitions_for_toolsets(
    toolsets: set[str] | None = None,
) -> list[dict]:
    from tools.registry import registry

    if toolsets:
        names = {
            name
            for toolset in toolsets
            for name in registry.get_tool_names_for_toolset(toolset)
        }
    else:
        names = set(registry.get_all_tool_names())
    return registry.get_definitions(names, quiet=True)


def _wait_for_mcp_inventory(timeout: float = 7.0) -> bool:
    try:
        from hermes_cli.mcp_startup import join_mcp_discovery
    except Exception:
        return True

    expected_toolsets = _configured_mcp_toolsets()
    if not expected_toolsets:
        return join_mcp_discovery(timeout=0)

    deadline = time.monotonic() + timeout
    while True:
        if _mcp_toolsets_ready(expected_toolsets):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _mcp_toolsets_ready(expected_toolsets)
        if join_mcp_discovery(timeout=min(0.1, remaining)):
            return _mcp_toolsets_ready(expected_toolsets)


def _start_parent_death_watchdog(original_ppid) -> None:
    def _loop():
        while not _is_orphaned(original_ppid):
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
    expected_toolsets = _configured_mcp_toolsets()
    deadline = time.monotonic() + _TOOLS_PRELOAD_WAIT_S
    preload_complete = _wait_for_tool_registry_preload(timeout=0)
    while not preload_complete:
        if expected_toolsets and _mcp_toolsets_ready(expected_toolsets):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        preload_complete = _wait_for_tool_registry_preload(
            timeout=min(0.05, remaining),
        )

    if preload_complete:
        from model_tools import get_tool_definitions, get_toolset_for_tool

        tools = _preloaded_tool_definitions
        if tools is None:
            mcp_complete = _wait_for_mcp_inventory(timeout=7.0)
            tools = get_tool_definitions(quiet_mode=True)
        else:
            mcp_complete = _preloaded_mcp_complete
            if (
                not mcp_complete
                and expected_toolsets
                and _mcp_toolsets_ready(expected_toolsets)
            ):
                mcp_complete = _wait_for_mcp_inventory(timeout=0)
                tools = get_tool_definitions(quiet_mode=True)
    else:
        remaining = max(0.0, deadline - time.monotonic())
        mcp_complete = _wait_for_mcp_inventory(timeout=min(0.5, remaining))
        tools = _registry_tool_definitions_for_toolsets(
            expected_toolsets if expected_toolsets else None
        )

        from tools.registry import registry

        get_toolset_for_tool = registry.get_toolset_for_tool
    if not tools and not preload_complete:
        return (
            "(^_^)/ Tool registry is still warming; "
            "no discovered tools are ready yet."
        )
    if not tools:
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
    for tool in sorted(tools, key=lambda t: t["function"]["name"]):
        name = tool["function"]["name"]
        toolset = get_toolset_for_tool(name) or "unknown"
        desc = tool["function"].get("description", "").split("\n")[0]
        if ". " in desc:
            desc = desc[: desc.index(". ") + 1]
        by_toolset.setdefault(toolset, []).append((name, desc))

    for toolset in sorted(by_toolset):
        lines.append(f"  [{toolset}]")
        for name, desc in by_toolset[toolset]:
            lines.append(f"    * {name:<20} - {desc}")
        lines.append("")

    if not preload_complete:
        lines.append("  Tool registry is still warming; showing discovered tools so far.")
        lines.append("")
    elif not mcp_complete:
        lines.append("  MCP discovery is still warming; late tools may appear shortly.")
        lines.append("")
    lines.append(f"  Total: {len(tools)} tools  ヽ(^o^)ノ")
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
    _start_parent_death_watchdog(orig_ppid)
    _prepare_slash_worker_runtime()
    cli = None

    # Spurious stdin-EOF recovery (same O_NONBLOCK shared file-description
    # issue as the gateway entry point — any child inheriting fd 0 can flip
    # the flag and launder EAGAIN into an apparent EOF).
    _sw_recovery_times: list[float] = []

    def _sw_log(reason: str) -> None:
        print(f"[slash-worker] {reason}", file=sys.stderr, flush=True)

    while True:
        raw = sys.stdin.readline()
        if not raw:
            if not handle_spurious_eof(_sw_recovery_times, _sw_log):
                break
            continue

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
