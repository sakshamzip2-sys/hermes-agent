"""Sanitized model-facing inventory of installed OpenComputer plugins."""

from __future__ import annotations

import json
import logging
from typing import Optional

from tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

_VALID_STATUSES = frozenset({"enabled", "disabled"})


def plugins_list(
    status: Optional[str] = None,
    source: Optional[str] = None,
    task_id: Optional[str] = None,
) -> str:
    """Return installed plugin metadata without paths, config, or errors."""
    del task_id
    normalized_status = str(status or "").strip().lower()
    normalized_source = str(source or "").strip().lower()
    if normalized_status and normalized_status not in _VALID_STATUSES:
        return tool_error(
            "status must be one of: enabled, disabled",
            success=False,
        )

    try:
        from hermes_cli.plugins import discover_plugins, get_plugin_manager

        discover_plugins()
        raw_plugins = get_plugin_manager().list_plugins()
        plugins = []
        for raw in raw_plugins:
            enabled = bool(raw.get("enabled"))
            if normalized_status == "enabled" and not enabled:
                continue
            if normalized_status == "disabled" and enabled:
                continue
            plugin_source = str(raw.get("source") or "")
            if normalized_source and plugin_source.lower() != normalized_source:
                continue
            plugins.append(
                {
                    "name": str(raw.get("name") or ""),
                    "version": str(raw.get("version") or ""),
                    "description": str(raw.get("description") or ""),
                    "enabled": enabled,
                    "source": plugin_source,
                    "capabilities": {
                        "tools": int(raw.get("tools") or 0),
                        "hooks": int(raw.get("hooks") or 0),
                        "middleware": int(raw.get("middleware") or 0),
                        "commands": int(raw.get("commands") or 0),
                        "skills": int(raw.get("skills") or 0),
                    },
                }
            )
        plugins.sort(key=lambda item: item["name"].lower())
        return json.dumps(
            {
                "success": True,
                "plugins": plugins,
                "count": len(plugins),
                "filters": {
                    "status": normalized_status or None,
                    "source": normalized_source or None,
                },
            },
            ensure_ascii=False,
        )
    except Exception:
        logger.warning("plugins_list failed", exc_info=True)
        return tool_error("Unable to list installed plugins.", success=False)


PLUGINS_LIST_SCHEMA = {
    "name": "plugins_list",
    "description": (
        "List installed OpenComputer plugins and sanitized capability counts. "
        "Use this for plugin inventory questions; skills are a separate inventory."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["enabled", "disabled"],
                "description": "Optional enabled-state filter.",
            },
            "source": {
                "type": "string",
                "description": "Optional exact source filter such as bundled or user.",
            },
        },
        "required": [],
    },
}


registry.register(
    name="plugins_list",
    toolset="skills",
    schema=PLUGINS_LIST_SCHEMA,
    handler=lambda args, **kw: plugins_list(
        status=args.get("status"),
        source=args.get("source"),
        task_id=kw.get("task_id"),
    ),
    emoji="🔌",
)
