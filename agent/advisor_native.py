"""Native Anthropic advisor-tool helpers.

This module is deliberately request-shaping only. It does not decide when the
executor should consult the advisor; Anthropic's server-side tool lets the
executor model make that timing decision inside a single Messages request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from utils import base_url_host_matches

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


def is_native_advisor_route(
    provider: str | None,
    api_mode: str | None,
    base_url: str | None,
) -> bool:
    """Return whether a resolved runtime can use Anthropic's advisor tool."""
    return str(api_mode or "").strip().lower() == "anthropic_messages" and (
        str(provider or "").strip().lower() == "anthropic"
        or base_url_host_matches(base_url, "api.anthropic.com")
    )


def _merge_beta_header(
    extra_headers: Any,
    beta_headers: list[str] | tuple[str, ...] | None = None,
) -> dict[str, str]:
    headers = dict(extra_headers or {})
    existing = str(headers.get("anthropic-beta") or "").strip()
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for beta in [*(beta_headers or []), ADVISOR_BETA]:
        clean_beta = str(beta or "").strip()
        if clean_beta and clean_beta not in parts:
            parts.append(clean_beta)
    headers["anthropic-beta"] = ",".join(parts)
    return headers


def apply_native_advisor_to_kwargs(
    kwargs: dict[str, Any],
    *,
    executor_model: str,
    advisor_config: dict[str, Any] | None,
    beta_headers: list[str] | tuple[str, ...] | None = None,
    pair_validated: bool = False,
) -> bool:
    """Mutate Anthropic Messages kwargs to enable the native advisor tool.

    Returns True only when a tool was added. Defaults are inert: absent or
    disabled config leaves kwargs byte-for-byte unchanged.
    """
    cfg = advisor_config if isinstance(advisor_config, dict) else {}
    if not cfg.get("enabled", False):
        return False
    tool = build_advisor_tool(cfg)
    if not pair_validated:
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
    kwargs["extra_headers"] = _merge_beta_header(
        kwargs.get("extra_headers"),
        beta_headers,
    )
    return True


def normalize_advisor_blocks(content: Any) -> AdvisorTurnInfo:
    blocks = content if isinstance(content, list) else []
    server_uses = 0
    results = 0
    server_use_ids: list[str] = []
    result_ids: set[str] = set()
    errors: list[str] = []
    truncated = False
    for block in blocks:
        block_type = _get(block, "type")
        if block_type == "server_tool_use" and _get(block, "name") == ADVISOR_TOOL_NAME:
            server_uses += 1
            server_use_ids.append(str(_get(block, "id") or ""))
            continue
        if block_type != "advisor_tool_result":
            continue
        results += 1
        result_ids.add(str(_get(block, "tool_use_id") or ""))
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
        pending=(
            any(server_use_id not in result_ids for server_use_id in server_use_ids)
            if all(server_use_ids)
            else server_uses > results
        ),
    )


def advisor_history_is_pending(messages: list[dict[str, Any]]) -> bool:
    """Return whether stored history contains an unmatched advisor server use."""
    blocks: list[Any] = []
    for message in messages:
        for key in ("anthropic_content_blocks", "content"):
            value = message.get(key)
            if isinstance(value, list):
                blocks.extend(value)
                if key == "anthropic_content_blocks":
                    break
    return normalize_advisor_blocks(blocks).pending


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if hasattr(value, "__dict__"):
        return {str(k): _plain(v) for k, v in vars(value).items()}
    return value


def sanitize_advisor_block(block: Any) -> dict[str, Any] | None:
    """Return the request-safe native advisor block, preserving opaque content."""
    plain = _plain(block)
    if not isinstance(plain, dict):
        return None
    block_type = plain.get("type")
    if block_type == "server_tool_use" and plain.get("name") == ADVISOR_TOOL_NAME:
        return {
            "type": "server_tool_use",
            "id": str(plain.get("id") or ""),
            "name": ADVISOR_TOOL_NAME,
            "input": plain.get("input") if isinstance(plain.get("input"), dict) else {},
        }
    if block_type != "advisor_tool_result":
        return None
    content = plain.get("content")
    if not isinstance(content, dict) or content.get("type") not in {
        "advisor_result",
        "advisor_redacted_result",
        "advisor_tool_result_error",
    }:
        return None
    return {
        "type": "advisor_tool_result",
        "tool_use_id": str(plain.get("tool_use_id") or ""),
        "content": content,
    }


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
    def _strip_blocks(blocks: Any) -> Any:
        if not isinstance(blocks, list):
            return blocks
        kept = []
        for block in blocks:
            block_type = _get(block, "type")
            if block_type == "advisor_tool_result":
                continue
            if block_type == "server_tool_use" and _get(block, "name") == ADVISOR_TOOL_NAME:
                continue
            kept.append(block)
        return kept

    stripped: list[dict[str, Any]] = []
    for message in messages:
        msg = dict(message)
        for key in (
            "content",
            "anthropic_content_blocks",
            "_anthropic_content_blocks",
        ):
            original = msg.get(key)
            if not isinstance(original, list):
                continue
            kept = _strip_blocks(original)
            if kept:
                msg[key] = kept
            else:
                msg.pop(key, None)

        if msg.get("role") == "assistant":
            has_content = bool(msg.get("content"))
            has_replay_blocks = bool(msg.get("anthropic_content_blocks"))
            has_tool_calls = bool(msg.get("tool_calls"))
            has_reasoning = bool(
                msg.get("reasoning_details") or msg.get("reasoning_content")
            )
            if not (has_content or has_replay_blocks or has_tool_calls or has_reasoning):
                continue
        stripped.append(msg)
    return stripped
