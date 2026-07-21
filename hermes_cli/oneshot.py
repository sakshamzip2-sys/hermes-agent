"""Oneshot (-z) mode: send a prompt, get the final content block, exit.

Bypasses cli.py entirely.  No banner, no spinner, no session_id line,
no stderr chatter.  Just the agent's final text to stdout.

Toolsets = explicit --toolsets when provided, otherwise whatever the user has
configured for "cli" in `oc tools`.
Rules / memory / AGENTS.md / preloaded skills = same as a normal chat turn.
Approvals = auto-bypassed (HERMES_YOLO_MODE=1 is set for the call).
Working directory = the user's CWD (AGENTS.md etc. resolve from there as usual).

Model / provider selection mirrors `oc chat`:
    - Both optional. If omitted, use the user's configured default.
    - If both given, pair them exactly as given.
    - If only --model given, auto-detect the provider that serves it.
    - If only --provider given, error out (ambiguous — caller must pick a model).

Env var fallbacks (used when the corresponding arg is not passed):
    - HERMES_INFERENCE_MODEL
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Optional

from gateway.session_context import declare_stateless_channel
from hermes_cli.fallback_config import get_fallback_chain


def _normalize_toolsets(toolsets: object = None) -> list[str] | None:
    if not toolsets:
        return None

    raw_items = [toolsets] if isinstance(toolsets, str) else toolsets
    if not isinstance(raw_items, (list, tuple)):
        raw_items = [raw_items]

    normalized: list[str] = []
    for item in raw_items:
        if isinstance(item, str):
            normalized.extend(part.strip() for part in item.split(","))
        else:
            normalized.append(str(item).strip())

    return [item for item in normalized if item] or None


def _validate_explicit_toolsets(toolsets: object = None) -> tuple[list[str] | None, str | None]:
    normalized = _normalize_toolsets(toolsets)
    if normalized is None:
        return None, None

    try:
        from toolsets import validate_toolset
    except Exception as exc:
        return None, f"oc -z: failed to validate --toolsets: {exc}\n"

    built_in = [name for name in normalized if validate_toolset(name)]
    unresolved = [name for name in normalized if name not in built_in]

    if unresolved:
        try:
            from hermes_cli.plugins import discover_plugins

            discover_plugins()
            plugin_valid = [name for name in unresolved if validate_toolset(name)]
        except Exception:
            plugin_valid = []

        if plugin_valid:
            built_in.extend(plugin_valid)
            unresolved = [name for name in unresolved if name not in plugin_valid]

    if any(name in {"all", "*"} for name in built_in):
        ignored = [name for name in normalized if name not in {"all", "*"}]
        if ignored:
            sys.stderr.write(
                "oc -z: --toolsets all enables every toolset; "
                f"ignoring additional entries: {', '.join(ignored)}\n"
            )
        return None, None

    mcp_names: set[str] = set()
    mcp_disabled: set[str] = set()
    if unresolved:
        try:
            from hermes_cli.config import read_raw_config
            from hermes_cli.tools_config import _parse_enabled_flag

            cfg = read_raw_config()
            mcp_servers = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else {}
            for name, server_cfg in mcp_servers.items():
                if not isinstance(server_cfg, dict):
                    continue
                if _parse_enabled_flag(server_cfg.get("enabled", True), default=True):
                    mcp_names.add(str(name))
                else:
                    mcp_disabled.add(str(name))
        except Exception:
            mcp_names = set()
            mcp_disabled = set()

    mcp_valid = [name for name in unresolved if name in mcp_names]
    disabled = [name for name in unresolved if name in mcp_disabled]
    unknown = [name for name in unresolved if name not in mcp_names and name not in mcp_disabled]
    valid = built_in + mcp_valid

    if unknown:
        sys.stderr.write(f"oc -z: ignoring unknown --toolsets entries: {', '.join(unknown)}\n")
    if disabled:
        sys.stderr.write(
            "oc -z: ignoring disabled MCP servers (set enabled: true in config.yaml to use): "
            f"{', '.join(disabled)}\n"
        )

    if not valid:
        return None, "oc -z: --toolsets did not contain any valid toolsets.\n"

    return valid, None


def run_oneshot(
    prompt: str,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    toolsets: object = None,
    output_format: str = "text",
    append_system_prompt: Optional[str] = None,
    max_turns: Optional[int] = None,
    allowed_tools: Optional[str] = None,
    disallowed_tools: Optional[str] = None,
    usage_file: Optional[str] = None,
) -> int:
    """Execute a single prompt and print only the final content block.

    Args:
        prompt: The user message to send.  ``"-"`` reads the prompt from
            stdin (``echo "..." | oc -z -``).
        model: Optional model override. Falls back to HERMES_INFERENCE_MODEL
            env var, then config.yaml's model.default / model.model.
        provider: Optional provider override. Falls back to config.yaml's
            model.provider, then "auto".
        toolsets: Optional comma-separated string or iterable of toolsets.
        output_format: ``"text"`` (default) prints only the final response;
            ``"json"`` emits a single machine-parseable object
            (``final_response`` / ``session_id`` / ``failed`` / ``error`` /
            ``usage``) — emitted even on failure so scripts can ``jq`` it and
            read the exit code, mirroring ``claude -p --output-format json``.
        append_system_prompt: Optional text appended to the system prompt's
            context tier (``claude -p --append-system-prompt`` semantic).

    Returns the exit code.  The caller owns process termination.
    """
    # --- stdin piping: ``oc -z -`` reads the prompt from stdin -------------
    # Done before the stdout/stderr redirect so any error reaches the real
    # terminal cleanly.
    if prompt == "-":
        try:
            prompt = sys.stdin.read()
        except Exception as exc:  # noqa: BLE001 — surface, never crash silently
            sys.stderr.write(f"oc -z: failed to read prompt from stdin: {exc}\n")
            return 2
        prompt = (prompt or "").strip()
        if not prompt:
            sys.stderr.write(
                "oc -z: '-' was given but stdin was empty — nothing to run.\n"
            )
            return 2

    output_format = (output_format or "text").strip().lower()
    if output_format not in {"text", "json"}:
        sys.stderr.write(
            f"oc -z: unknown --output-format {output_format!r} "
            "(use 'text' or 'json').\n"
        )
        return 2

    # Silence every stdlib logger for the duration.  AIAgent, tools, and
    # provider adapters all log to stderr through the root logger; file
    # handlers added by setup_logging() keep working (they're attached to
    # the root logger's handler list, not affected by level), but no
    # bytes reach the terminal.
    logging.disable(logging.CRITICAL)

    # --provider without --model is ambiguous: carrying the user's configured
    # model across to a different provider is usually wrong (that provider may
    # not host it), and silently picking the provider's catalog default hides
    # the mismatch.  Require the caller to be explicit.  Validate BEFORE the
    # stderr redirect so the message actually reaches the terminal.
    env_model_early = os.getenv("HERMES_INFERENCE_MODEL", "").strip()
    if provider and not ((model or "").strip() or env_model_early):
        sys.stderr.write(
            "oc -z: --provider requires --model (or HERMES_INFERENCE_MODEL). "
            "Pass both explicitly, or neither to use your configured defaults.\n"
        )
        return 2

    explicit_toolsets, toolsets_error = _validate_explicit_toolsets(toolsets)
    if toolsets_error:
        sys.stderr.write(toolsets_error)
        return 2
    use_config_toolsets = _normalize_toolsets(toolsets) is None

    # Auto-approve any shell / tool approvals.  Non-interactive by
    # definition — a prompt would hang forever.
    os.environ["HERMES_YOLO_MODE"] = "1"
    os.environ["HERMES_ACCEPT_HOOKS"] = "1"

    # One-shot prints a single final response and exits: there is no later turn
    # for a detached subagent's completion to re-enter, and nothing here drains
    # process_registry.completion_queue (only cli.py's interactive process_loop
    # and the gateway watchers do). Left unbound, async_delivery_supported()
    # defaults True, delegate_task is forced background, and every subagent
    # result is discarded. Declaring the channel stateless routes delegate_task
    # to its inline/synchronous path. See declare_stateless_channel().
    declare_stateless_channel()

    # Redirect stderr AND stdout to devnull for the entire call tree.
    # We'll print the final response to the real stdout at the end.
    real_stdout = sys.stdout
    real_stderr = sys.stderr
    devnull = open(os.devnull, "w", encoding="utf-8")

    result: Optional[dict] = None
    failure: BaseException | None = None
    try:
        with redirect_stdout(devnull), redirect_stderr(devnull):
            try:
                result = _run_agent(
                    prompt,
                    model=model,
                    provider=provider,
                    toolsets=explicit_toolsets,
                    use_config_toolsets=use_config_toolsets,
                    append_system_prompt=append_system_prompt,
                    max_turns=max_turns,
                    allowed_tools=allowed_tools,
                    disallowed_tools=disallowed_tools,
                )
            except BaseException as exc:  # noqa: BLE001
                # Capture anything that escapes the agent (including OSError
                # from prompt_toolkit/Vt100 when stdout is a non-TTY pipe,
                # KeyboardInterrupt, SystemExit, etc.) so we can surface it on
                # the real stderr instead of crashing past the redirect with a
                # traceback that the caller never sees. A silent exit in a
                # cron / SSH / subprocess context is the worst failure mode.
                # See #30623.
                failure = exc
    finally:
        try:
            devnull.close()
        except Exception:
            pass

    if failure is not None:
        # Re-raise control-flow exceptions so the parent handles them as usual
        # (Ctrl-C / explicit sys.exit() inside the agent).
        if isinstance(failure, (KeyboardInterrupt, SystemExit)):
            raise failure
        _write_usage_file(usage_file, {}, failure=f"{failure}")
        if output_format == "json":
            _emit_json(
                real_stdout,
                {
                    "final_response": "",
                    "session_id": None,
                    "failed": True,
                    "error": f"{failure}",
                    "usage": None,
                },
            )
            return 1
        real_stderr.write(f"oc -z: agent failed: {failure}\n")
        real_stderr.flush()
        return 1

    # ``_run_agent`` normally returns the full ``run_conversation`` dict, but
    # accept a bare string too (back-compat: callers/tests that stub
    # ``_run_agent`` to return the final text directly) — wrap it rather than
    # discard it, so the text/json paths and exit codes stay correct.
    if isinstance(result, str):
        result = {"final_response": result, "failed": not result.strip()}
    elif not isinstance(result, dict):
        result = {}
    response = str(result.get("final_response") or "")
    empty = not response.strip()
    # An empty final response is a failure in both modes — a clean exit with no
    # output would look like success to an automation wrapper.
    failed = bool(result.get("failed")) or empty

    _write_usage_file(usage_file, result, failure=str(result.get("error") or "") if failed else None)

    if output_format == "json":
        _emit_json(
            real_stdout,
            {
                "final_response": response,
                "session_id": result.get("session_id"),
                "failed": failed,
                "error": result.get("error"),
                "usage": _build_usage(result),
            },
        )
        return 1 if failed else 0

    # Text mode (original behaviour) — only the final response to stdout.
    if not empty:
        real_stdout.write(response)
        if not response.endswith("\n"):
            real_stdout.write("\n")
        real_stdout.flush()
        return 0

    # Empty final response is a failure — a clean exit with no output would look
    # like success to an automation wrapper.  Distinguish an explicitly
    # failed/partial run (exit 2) from a silently empty one (exit 1), matching
    # upstream's exit-code contract.
    if result.get("failed") or result.get("partial"):
        real_stderr.write(
            "oc -z: run failed or was left partial with no output.\n"
        )
        real_stderr.flush()
        return 2
    real_stderr.write(
        "oc -z: no final response was produced; treating the run as failed.\n"
    )
    real_stderr.flush()
    return 1


def _emit_json(stream: Any, payload: dict) -> None:
    """Write a single-line JSON object + newline to ``stream`` and flush.

    ``default=str`` keeps the call total — any non-serialisable value (e.g. a
    usage object) is stringified rather than raising and producing no output,
    which would defeat the point of a machine-readable mode.
    """
    stream.write(json.dumps(payload, ensure_ascii=False, default=str))
    stream.write("\n")
    stream.flush()


# Token / cost fields ``run_conversation`` returns at the TOP LEVEL of its
# result dict (it surfaces these flat, not under a ``usage`` key).  Projected
# into a single ``usage`` object for the JSON output so callers get tokens +
# cost like ``claude -p --output-format json``.
_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "estimated_cost_usd",
    "cost_source",
    "cost_status",
    "api_calls",
    "model",
    "provider",
)


def _build_usage(result: dict) -> Optional[dict]:
    """Build the ``usage`` object from the flat token/cost fields the agent
    returns.  Returns ``None`` when no usage data is present, so empty/failed
    runs stay explicitly ``null`` rather than emitting a misleading all-zero
    object."""
    if not isinstance(result, dict):
        return None
    usage = {k: result[k] for k in _USAGE_KEYS if result.get(k) is not None}
    return usage or None


def _write_usage_file(path: Optional[str], result: dict, failure: Optional[str] = None) -> None:
    """Best-effort JSON usage report for ``oc -z --usage-file``.

    Automation should never fail just because accounting output cannot be
    written, so every filesystem error is swallowed. Missing fields are
    serialized as ``null`` rather than raising ``KeyError``.
    """
    if not path:
        return

    result = result if isinstance(result, dict) else {}
    report_keys = (
        "estimated_cost_usd",
        "cost_status",
        "cost_source",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "total_tokens",
        "api_calls",
        "model",
        "provider",
        "session_id",
        "completed",
        # NOTE(merge): billing-audit field from upstream — the service tier
        # this run REQUESTED via request_overrides.extra_body (e.g. OpenAI
        # "flex"), so batch pipelines can verify the tier they think they are
        # paying for actually went out on the wire. None when unset.
        "service_tier",
    )
    failed = bool(result.get("failed")) or bool(failure)
    report = {key: result.get(key) for key in report_keys}
    report["failed"] = failed
    if failure:
        report["failure"] = failure

    try:
        output_path = Path(path).expanduser()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, ensure_ascii=False, default=str) + "\n",
            encoding="utf-8",
        )
    except Exception:
        return


def _create_session_db_for_oneshot():
    """Best-effort SessionDB for ``oc -z`` / oneshot mode.

    Oneshot bypasses ``HermesCLI._init_agent()``, so it must wire the SQLite
    session store itself. Without this, the ``session_search``/recall tool is
    advertised but every call returns "Session database not available.".
    """
    try:
        from hermes_state import SessionDB

        return SessionDB()
    except Exception as exc:
        logging.debug("SQLite session store not available for oneshot mode: %s", exc)
        return None


def _split_tool_list(value: Optional[str]) -> Optional[list]:
    """Parse a comma-separated --allowedTools/--disallowedTools value.

    Entries are permission-rule strings (``Bash(npm run *)``, ``Read``, ...).
    Returns None when nothing was supplied so callers can leave the bucket
    untouched.
    """
    if not value or not str(value).strip():
        return None
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _run_agent(
    prompt: str,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    toolsets: object = None,
    use_config_toolsets: bool = True,
    append_system_prompt: Optional[str] = None,
    max_turns: Optional[int] = None,
    allowed_tools: Optional[str] = None,
    disallowed_tools: Optional[str] = None,
) -> dict:
    """Build an AIAgent exactly like a normal CLI chat turn would, then
    run a single conversation.  Returns the full ``run_conversation`` result
    dict (``final_response`` / ``failed`` / ``error`` / ``usage`` ...) with
    ``session_id`` surfaced, so ``run_oneshot`` can emit either plain text or
    a machine-readable JSON object.

    ``append_system_prompt`` is threaded through as ``run_conversation``'s
    ``system_message`` — which the prompt builder appends to the system
    prompt's *context* tier (see ``agent/system_prompt.py``), exactly the
    Claude-Code ``--append-system-prompt`` semantic (append, not replace)."""
    # Imports are local so they don't run when hermes is invoked for
    # other commands (keeps top-level CLI startup cheap).
    from hermes_cli.config import load_config
    from hermes_cli.models import detect_provider_for_model
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_cli.tools_config import _get_platform_tools
    from run_agent import AIAgent

    cfg = load_config()

    # Resolve effective model: explicit arg → env var → config.
    model_cfg = cfg.get("model") or {}
    if isinstance(model_cfg, str):
        cfg_model = model_cfg
    else:
        cfg_model = model_cfg.get("default") or model_cfg.get("model") or ""

    env_model = os.getenv("HERMES_INFERENCE_MODEL", "").strip()
    effective_model = (model or "").strip() or env_model or cfg_model

    # Resolve effective provider: explicit arg → (auto-detect from model if
    # model was explicit) → env / config (handled inside resolve_runtime_provider).
    #
    # When --model is given without --provider, auto-detect the provider that
    # serves that model — same semantic as `/model <name>` in an interactive
    # session.  Without this, resolve_runtime_provider() would fall back to
    # the user's configured default provider, which may not host the model
    # the caller just asked for.
    effective_provider = (provider or "").strip() or None
    explicit_base_url_from_alias: Optional[str] = None
    if effective_provider is None and (model or env_model):
        # Only auto-detect when the model was explicitly requested via arg or
        # env var (not when it came from config — that's the "use my defaults"
        # path and the configured provider is already correct).
        explicit_model = (model or "").strip() or env_model
        if explicit_model:
            # First check DIRECT_ALIASES populated from config.yaml `model_aliases:`.
            # These map a user-defined alias to (model, provider, base_url) for
            # endpoints not in any catalog (local servers, custom proxies, etc.).
            try:
                from hermes_cli import model_switch as _ms
                _ms._ensure_direct_aliases()
                direct = _ms.DIRECT_ALIASES.get(explicit_model.strip().lower())
            except Exception:
                direct = None
            if direct is not None:
                effective_model = direct.model
                effective_provider = direct.provider
                if direct.base_url:
                    explicit_base_url_from_alias = direct.base_url.rstrip("/")
            else:
                cfg_provider = ""
                if isinstance(model_cfg, dict):
                    cfg_provider = str(model_cfg.get("provider") or "").strip().lower()
                current_provider = (
                    cfg_provider
                    or os.getenv("HERMES_INFERENCE_PROVIDER", "").strip().lower()
                    or "auto"
                )
                detected = detect_provider_for_model(explicit_model, current_provider)
                if detected:
                    effective_provider, effective_model = detected

    runtime = resolve_runtime_provider(
        requested=effective_provider,
        target_model=effective_model or None,
        explicit_base_url=explicit_base_url_from_alias,
    )

    # Pull in explicit toolsets when provided; otherwise use whatever the user
    # has enabled for "cli". sorted() gives stable ordering for config-derived
    # sets; explicit values preserve user order.
    toolsets_list = _normalize_toolsets(toolsets)
    if toolsets_list is None and use_config_toolsets:
        toolsets_list = sorted(_get_platform_tools(cfg, "cli"))

    session_db = _create_session_db_for_oneshot()
    # The try spans agent construction (not just ``chat``) so the SQLite store
    # opened above is always closed — including when ``AIAgent(...)`` itself
    # raises on a provider/config error. The one-shot exit path hard-exits via
    # os._exit and skips finalizers, so an un-closed connection here would leak.
    agent = None
    try:
        # Read the effective fallback chain from profile config so oneshot
        # workers honour the same merge semantics as interactive CLI and
        # gateway sessions.
        _fb = get_fallback_chain(cfg)

        agent = AIAgent(
            api_key=runtime.get("api_key"),
            base_url=runtime.get("base_url"),
            provider=runtime.get("provider"),
            api_mode=runtime.get("api_mode"),
            model=effective_model,
            enabled_toolsets=toolsets_list,
            quiet_mode=True,
            platform="cli",
            session_db=session_db,
            credential_pool=runtime.get("credential_pool"),
            fallback_model=_fb or None,
            # Interactive callbacks are intentionally NOT wired beyond this
            # one.  In oneshot mode there's no user sitting at a terminal:
            #   - clarify  → returns a synthetic "pick a default" instruction
            #                so the agent continues instead of stalling on
            #                the tool's built-in "not available" error
            #   - sudo password prompt → terminal_tool gates on
            #                HERMES_INTERACTIVE which we never set
            #   - shell-hook approval → auto-approved via HERMES_ACCEPT_HOOKS=1
            #                (set above); also falls back to deny on non-tty
            #   - dangerous-command approval → bypassed via HERMES_YOLO_MODE=1
            #   - skill secret capture → returns gracefully when no callback set
            clarify_callback=_oneshot_clarify_callback,
        )

        # Belt-and-braces: make sure AIAgent doesn't invoke any streaming
        # display callbacks that would bypass our stdout capture.
        agent.suppress_status_output = True
        agent.stream_delta_callback = None
        agent.tool_gen_callback = None

        # --max-turns: cap the agent's tool-call iterations (claude -p parity).
        if max_turns is not None:
            try:
                mt = int(max_turns)
                if mt > 0:
                    agent.max_iterations = mt
            except (TypeError, ValueError):
                pass

        # --allowedTools / --disallowedTools map onto the W1 permission engine as
        # runtime allow/deny rules (model-agnostic, enforced at the central tool
        # gate).  Entries are permission-rule strings, e.g. "Bash(npm run *)" or a
        # bare tool name.  ``_runtime_rules`` is process-global, so we clear it in a
        # finally — a oneshot embedded in a long-lived process (CI reusing the
        # interpreter) must not leak its restrictions into the next call.
        _allow = _split_tool_list(allowed_tools)
        _deny = _split_tool_list(disallowed_tools)
        _rules_set = False
        if _allow is not None or _deny is not None:
            try:
                from tools.permission_rules import set_runtime_rules

                set_runtime_rules(allow=_allow, deny=_deny)
                _rules_set = True
            except Exception:  # noqa: BLE001 — policy must never break the run
                pass

        try:
            result = agent.run_conversation(
                prompt, system_message=(append_system_prompt or None)
            )
        finally:
            if _rules_set:
                try:
                    from tools.permission_rules import clear_runtime_rules

                    clear_runtime_rules()
                except Exception:  # noqa: BLE001
                    pass
        if not isinstance(result, dict):
            result = {"final_response": str(result or ""), "failed": False}
        # Surface the (possibly rotated) session id so JSON callers get the live
        # session — run_conversation can start a continuation session on mid-run
        # compression, mirroring the quiet -Q path's stderr session_id line.
        live_session = getattr(agent, "session_id", None)
        if live_session:
            result["session_id"] = live_session
        else:
            result.setdefault("session_id", None)
        return result
    finally:
        # NOTE(merge): upstream added explicit resource cleanup here because
        # oneshot has no _active_agent_ref and the hard-exit path skips
        # finalizers. Ordering mirrors gateway/run.py:_cleanup_agent_resources.
        if agent is not None:
            try:
                session_messages = getattr(agent, "_session_messages", None)
                if isinstance(session_messages, list):
                    agent.shutdown_memory_provider(session_messages)
                else:
                    agent.shutdown_memory_provider()
            except Exception:
                logging.debug("oneshot memory/context cleanup failed", exc_info=True)
            try:
                agent.close()
            except Exception:
                logging.debug("oneshot agent cleanup failed", exc_info=True)
        # agent.close() calls session_db.end_session() but leaves the connection
        # open; close it here to checkpoint the WAL before os._exit skips
        # finalizers.
        if session_db is not None:
            try:
                session_db.close()
            except Exception:
                logging.debug("oneshot session store cleanup failed", exc_info=True)


def _oneshot_clarify_callback(question: str, choices=None) -> str:
    """Clarify is disabled in oneshot mode — tell the agent to pick a
    default and proceed instead of stalling or erroring."""
    if choices:
        return (
            f"[oneshot mode: no user available. Pick the best option from "
            f"{choices} using your own judgment and continue.]"
        )
    return (
        "[oneshot mode: no user available. Make the most reasonable "
        "assumption you can and continue.]"
    )
