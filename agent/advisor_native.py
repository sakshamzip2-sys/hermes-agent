"""Native Anthropic advisor-tool helpers.

This module is deliberately request-shaping only. It does not decide when the
executor should consult the advisor; Anthropic's server-side tool lets the
executor model make that timing decision inside a single Messages request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ADVISOR_BETA = "advisor-tool-2026-03-01"
ADVISOR_TOOL_TYPE = "advisor_20260301"
ADVISOR_TOOL_NAME = "advisor"
MIN_ADVISOR_MAX_TOKENS = 1024


class AdvisorPairError(ValueError):
    """Raised when an executor/advisor model pair is unsupported."""


@dataclass
class AdvisorTurnInfo:
    consult_count: int = 0
    error_codes: list[str] | None = None
    truncated: bool = False
    pending: bool = False

    def __post_init__(self) -> None:
        if self.error_codes is None:
            self.error_codes = []


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _canonical_model_id(model: str | None) -> str:
    m = str(model or "").strip().lower()
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    return m.replace(".", "-")


def _model_family(model: str | None) -> str | None:
    m = _canonical_model_id(model)
    families = (
        "claude-haiku-4-5",
        "claude-sonnet-4-6",
        "claude-sonnet-5",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-mythos-5",
    )
    for family in families:
        if m.startswith(family):
            return family
    return None


_COMPATIBLE_ADVISORS: dict[str, set[str]] = {
    "claude-haiku-4-5": {
        "claude-sonnet-4-6",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-mythos-5",
    },
    "claude-sonnet-4-6": {
        "claude-sonnet-4-6",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-mythos-5",
    },
    "claude-sonnet-5": {
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-mythos-5",
    },
    "claude-opus-4-6": {
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-mythos-5",
    },
    "claude-opus-4-7": {
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-mythos-5",
    },
    "claude-opus-4-8": {
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-fable-5",
        "claude-mythos-5",
    },
    "claude-fable-5": {"claude-fable-5"},
    "claude-mythos-5": {"claude-mythos-5"},
}


def validate_advisor_pair(executor_model: str | None, advisor_model: str | None) -> None:
    executor = _model_family(executor_model)
    advisor = _model_family(advisor_model)
    if not executor or not advisor or advisor not in _COMPATIBLE_ADVISORS.get(executor, set()):
        raise AdvisorPairError(
            f"unsupported native advisor pair: executor={executor_model!r} advisor={advisor_model!r}"
        )


def build_advisor_tool(advisor_config: dict[str, Any]) -> dict[str, Any]:
    cfg = advisor_config if isinstance(advisor_config, dict) else {}
    tool: dict[str, Any] = {
        "type": ADVISOR_TOOL_TYPE,
        "name": ADVISOR_TOOL_NAME,
        "model": str(cfg.get("model") or "claude-opus-4-8").strip()
        or "claude-opus-4-8",
    }
    max_tokens = cfg.get("max_tokens")
    if max_tokens is not None:
        try:
            max_tokens_int = int(max_tokens)
        except (TypeError, ValueError):
            max_tokens_int = MIN_ADVISOR_MAX_TOKENS
        tool["max_tokens"] = max(max_tokens_int, MIN_ADVISOR_MAX_TOKENS)
    max_uses = cfg.get("max_uses")
    if max_uses is not None:
        try:
            max_uses_int = int(max_uses)
        except (TypeError, ValueError):
            max_uses_int = 1
        tool["max_uses"] = max(1, max_uses_int)
    caching = cfg.get("caching")
    if isinstance(caching, dict):
        ttl = str(caching.get("ttl") or "").strip()
        if ttl in {"5m", "1h"}:
            tool["caching"] = {"type": "ephemeral", "ttl": ttl}
    return tool


def _merge_beta_header(extra_headers: Any) -> dict[str, str]:
    headers = dict(extra_headers or {})
    existing = str(headers.get("anthropic-beta") or "").strip()
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    if ADVISOR_BETA not in parts:
        parts.append(ADVISOR_BETA)
    headers["anthropic-beta"] = ",".join(parts)
    return headers


def apply_native_advisor_to_kwargs(
    kwargs: dict[str, Any],
    *,
    executor_model: str,
    advisor_config: dict[str, Any] | None,
) -> bool:
    """Mutate Anthropic Messages kwargs to enable the native advisor tool.

    Returns True only when a tool was added. Defaults are inert: absent or
    disabled config leaves kwargs byte-for-byte unchanged.
    """
    cfg = advisor_config if isinstance(advisor_config, dict) else {}
    if not cfg.get("enabled", False):
        return False
    tool = build_advisor_tool(cfg)
    validate_advisor_pair(executor_model, tool["model"])

    tools = list(kwargs.get("tools") or [])
    tools = [
        t
        for t in tools
        if not (
            isinstance(t, dict)
            and t.get("type") == ADVISOR_TOOL_TYPE
            and t.get("name") == ADVISOR_TOOL_NAME
        )
    ]
    tools.append(tool)
    kwargs["tools"] = tools
    kwargs["extra_headers"] = _merge_beta_header(kwargs.get("extra_headers"))
    return True


def normalize_advisor_blocks(content: Any) -> AdvisorTurnInfo:
    blocks = content if isinstance(content, list) else []
    server_uses = 0
    results = 0
    errors: list[str] = []
    truncated = False
    for block in blocks:
        block_type = _get(block, "type")
        if block_type == "server_tool_use" and _get(block, "name") == ADVISOR_TOOL_NAME:
            server_uses += 1
            continue
        if block_type != "advisor_tool_result":
            continue
        results += 1
        result_content = _get(block, "content", {})
        result_type = _get(result_content, "type")
        if result_type == "advisor_tool_result_error":
            code = _get(result_content, "error_code") or _get(result_content, "code")
            if code:
                errors.append(str(code))
        elif _get(result_content, "stop_reason") == "max_tokens":
            truncated = True
    return AdvisorTurnInfo(
        consult_count=server_uses,
        error_codes=errors,
        truncated=truncated,
        pending=server_uses > results,
    )


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if hasattr(value, "__dict__"):
        return {str(k): _plain(v) for k, v in vars(value).items()}
    return value


def advisor_iterations(usage: Any) -> list[dict[str, Any]]:
    iterations = _get(usage, "iterations", [])
    if not isinstance(iterations, list):
        return []
    out = []
    for item in iterations:
        if _get(item, "type") == "advisor_message":
            plain = _plain(item)
            if isinstance(plain, dict):
                out.append(plain)
    return out


def strip_advisor_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove native advisor blocks when the advisor tool is no longer present."""
    stripped: list[dict[str, Any]] = []
    for message in messages:
        msg = dict(message)
        content = msg.get("content")
        if isinstance(content, list):
            kept = []
            for block in content:
                block_type = _get(block, "type")
                if block_type == "advisor_tool_result":
                    continue
                if block_type == "server_tool_use" and _get(block, "name") == ADVISOR_TOOL_NAME:
                    continue
                kept.append(block)
            if not kept and msg.get("role") == "assistant":
                continue
            msg["content"] = kept
        stripped.append(msg)
    return stripped
