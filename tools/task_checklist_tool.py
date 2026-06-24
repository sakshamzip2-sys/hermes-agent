"""Agent-callable ``task_checklist`` tool.

Posts a live, multi-stage task checklist into the current chat and ticks stages
off as the agent works — the self-hosted analog of a hosted agent's "breaks the
task into stages and shows a checklist" surface. It posts once, remembers the
message, and edits it in place on each update (falling back to a fresh post where
the platform has no edit API).

This is an EDGE capability: it is gated to messaging platforms via a ``check_fn``
in ``toolsets.py`` (it is meaningless on the CLI/api_server), so it never ships on
the core tool surface. All the render/state logic lives in
``gateway/task_checklist.py`` and is unit-tested offline; this module is the thin,
defensive I/O wrapper. It never raises into the agent loop.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Dict, Optional, Tuple

from gateway import task_checklist as tc

logger = logging.getLogger(__name__)

# Per-(platform,chat,thread) live checklist: (Checklist, message_id). Bounded so a
# long-running gateway can't accumulate unbounded state.
_STORE: "dict[str, Tuple[tc.Checklist, Optional[str]]]" = {}
_STORE_LOCK = threading.Lock()
_STORE_CAP = 500


def _session_target() -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (platform, chat_id, thread_id) for the current turn, or Nones."""
    try:
        from gateway.session_context import get_session_env
        platform = get_session_env("HERMES_SESSION_PLATFORM", "") or ""
        chat_id = get_session_env("HERMES_SESSION_CHAT_ID", "") or ""
        thread_id = get_session_env("HERMES_SESSION_THREAD_ID", "") or ""
        return (platform or None, chat_id or None, thread_id or None)
    except Exception:
        return (None, None, None)


def _store_key(platform: str, chat_id: str, thread_id: Optional[str]) -> str:
    return f"{platform}:{chat_id}" + (f":t{thread_id}" if thread_id else "")


def _resolve_adapter(platform: str):
    """Resolve the live adapter for *platform* via the gateway runner, or None."""
    try:
        from gateway.run import _gateway_runner_ref
        runner = _gateway_runner_ref()
        if runner is None:
            return None
        from gateway.config import Platform
        try:
            plat = Platform(platform)
        except Exception:
            plat = platform  # some adapters key by raw string
        adapters = getattr(runner, "adapters", {}) or {}
        return adapters.get(plat) or adapters.get(platform)
    except Exception:
        return None


def _post(adapter, chat_id: str, thread_id: Optional[str], content: str) -> Optional[str]:
    """Send a new message; return its message_id or None. Never raises."""
    from model_tools import _run_async
    metadata = {"thread_id": thread_id} if thread_id else None
    try:
        result = _run_async(adapter.send(chat_id=chat_id, content=content, metadata=metadata))
        if getattr(result, "success", False):
            return getattr(result, "message_id", None)
    except Exception as exc:
        logger.info("task_checklist: post failed (%s)", type(exc).__name__)
    return None


def _edit(adapter, chat_id: str, message_id: str, content: str) -> bool:
    """Edit a message in place; return True on success. Never raises."""
    from model_tools import _run_async
    try:
        result = _run_async(adapter.edit_message(chat_id, message_id, content))
        return bool(getattr(result, "success", False))
    except Exception as exc:
        logger.info("task_checklist: edit failed (%s)", type(exc).__name__)
        return False


def _render_and_sync(key: str, cl: tc.Checklist, platform: str, chat_id: str,
                     thread_id: Optional[str], message_id: Optional[str]) -> Dict[str, Any]:
    """Push the current checklist to the chat (edit in place, else re-post)."""
    content = cl.render()
    adapter = _resolve_adapter(platform)
    if adapter is None:
        # No live adapter (e.g. offline/test) — keep state, report the render.
        with _STORE_LOCK:
            _STORE[key] = (cl, message_id)
        return {"ok": True, "delivered": False, "checklist": content}

    delivered_id = message_id
    edited = False
    if message_id:
        edited = _edit(adapter, chat_id, message_id, content)
    if not edited:
        new_id = _post(adapter, chat_id, thread_id, content)
        if new_id:
            delivered_id = new_id
    with _STORE_LOCK:
        _STORE[key] = (cl, delivered_id)
        while len(_STORE) > _STORE_CAP:
            _STORE.pop(next(iter(_STORE)))
    return {"ok": True, "delivered": bool(delivered_id), "checklist": content}


def task_checklist_tool(args: Any, **_kw) -> str:
    """Entry point for the ``task_checklist`` tool. Always returns a JSON string.

    Actions:
      - ``start``  {goal, stages:[...]}        post a fresh checklist
      - ``advance`` {note?}                     complete the current stage, start next
      - ``update`` {index, status, note?}       set a specific stage's status
      - ``finish`` {failed?}                    resolve all remaining stages
    """
    try:
        if not isinstance(args, dict):
            return json.dumps({"error": "args must be an object"})
        action = str(args.get("action", "start")).strip().lower()
        platform, chat_id, thread_id = _session_target()
        if not platform or not chat_id:
            return json.dumps({"error": "no active chat to post a checklist into"})
        key = _store_key(platform, chat_id, thread_id)

        if action == "start":
            cl = tc.Checklist.create(args.get("goal"), args.get("stages"))
            if not cl.stages:
                return json.dumps({"error": "start requires a non-empty 'stages' list"})
            # Mark the first stage in progress so the board reads as live.
            cl.set_status(0, tc.IN_PROGRESS)
            out = _render_and_sync(key, cl, platform, chat_id, thread_id, None)
            return json.dumps(out)

        # Mutating actions need an existing checklist.
        with _STORE_LOCK:
            entry = _STORE.get(key)
        if entry is None:
            return json.dumps({"error": "no active checklist; call action='start' first"})
        cl, message_id = entry

        if action == "advance":
            cl.advance(note=args.get("note"))
        elif action == "update":
            idx = args.get("index")
            status = str(args.get("status", "")).strip().lower()
            if not cl.set_status(idx if isinstance(idx, int) else -1, status, note=args.get("note")):
                return json.dumps({"error": f"invalid index/status (got index={idx!r}, status={status!r})"})
        elif action == "finish":
            cl.finish(failed=bool(args.get("failed", False)))
        else:
            return json.dumps({"error": f"unknown action '{action}'"})

        out = _render_and_sync(key, cl, platform, chat_id, thread_id, message_id)
        return json.dumps(out)
    except Exception as exc:  # pragma: no cover - total defensive guard
        logger.warning("task_checklist tool failed: %s", exc)
        return json.dumps({"error": f"task_checklist failed: {type(exc).__name__}"})


# ---------------------------------------------------------------------------
# Registration (edge capability: gated to live messaging platforms only)
# ---------------------------------------------------------------------------

TASK_CHECKLIST_SCHEMA = {
    "name": "task_checklist",
    "description": (
        "Post and maintain a live, multi-stage task checklist in the current chat, "
        "ticking stages off as you work. Use for multi-step requests so the user can "
        "watch progress.\n"
        "- action='start' with goal + stages:[...] posts the checklist (first stage "
        "marked in progress).\n"
        "- action='advance' (optional note) completes the current stage and starts the next.\n"
        "- action='update' with index + status ('pending'|'in_progress'|'done'|'failed') "
        "and optional note sets a specific stage.\n"
        "- action='finish' (optional failed=true) resolves all remaining stages.\n"
        "The same message is edited in place on each update."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["start", "advance", "update", "finish"],
                "description": "What to do. Default 'start'.",
            },
            "goal": {"type": "string", "description": "For 'start': the overall task goal."},
            "stages": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For 'start': ordered list of stage labels.",
            },
            "index": {"type": "integer", "description": "For 'update': 0-based stage index."},
            "status": {
                "type": "string",
                "enum": ["pending", "in_progress", "done", "failed"],
                "description": "For 'update': the new status of the stage.",
            },
            "note": {"type": "string", "description": "Optional short note for the stage."},
            "failed": {"type": "boolean", "description": "For 'finish': mark remaining stages failed."},
        },
        "required": [],
    },
}


def _check_task_checklist() -> bool:
    """Available only on a live messaging platform (not CLI/local)."""
    try:
        from gateway.session_context import get_session_env
        platform = get_session_env("HERMES_SESSION_PLATFORM", "")
        return bool(platform) and platform != "local"
    except Exception:
        return False


from tools.registry import registry  # noqa: E402

# Bare module-level registration (the registry's auto-discovery AST-scans for a
# top-level ``registry.register(...)`` call; a try-wrapped call is not discovered).
registry.register(
    name="task_checklist",
    toolset="task_checklist",
    schema=TASK_CHECKLIST_SCHEMA,
    handler=task_checklist_tool,
    check_fn=_check_task_checklist,
    emoji="📋",
)
