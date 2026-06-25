"""Channel Access Bundles — a Claude-Tag-style per-channel compartment.

A bundle unifies the previously-scattered per-channel controls (system prompt,
auto-loaded skills, allowed toolsets, pinned profile) into one declarative block
keyed by channel id::

    channel_access_bundles:
      - name: "engineering"
        channel_ids: ["C0ENG01", "C0ENG02"]
        system_prompt: "You are the engineering assistant."
        allowed_skills: ["git-basics"]
        allowed_toolsets: ["web", "vision"]   # intersected with platform tools
        profile_slug: "coding"
        memory_isolated: true

Design contract:
  * ADDITIVE + BACKWARD-COMPATIBLE — a channel with no bundle behaves exactly as
    before; an explicit ``slack.channel_prompts`` / ``channel_skill_bindings``
    entry ALWAYS wins over a bundle-derived one.
  * FAIL-OPEN — any malformed bundle config is skipped; loaders never raise into
    the caller, so a bad bundle can never break config loading or message
    handling.

The bundle's ``system_prompt`` and ``allowed_skills`` are MATERIALIZED into the
existing, tested ``channel_prompts`` / ``channel_skill_bindings`` paths at config
load (see gateway/config.py), so bundles take effect through code that already
works rather than a new dispatch path. ``allowed_toolsets`` is exposed via
``effective_toolsets_for_channel`` for callers that scope per-channel tools.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ChannelAccessBundle:
    name: str
    channel_ids: List[str] = field(default_factory=list)
    allowed_toolsets: Optional[List[str]] = None  # None => no toolset restriction
    allowed_skills: Optional[List[str]] = None
    system_prompt: Optional[str] = None
    profile_slug: Optional[str] = None
    memory_isolated: bool = True


def _as_str_list(value: Any) -> Optional[List[str]]:
    if value is None:
        return None
    if isinstance(value, str):
        v = value.strip()
        return [v] if v else None
    if isinstance(value, (list, tuple)):
        out = [str(v).strip() for v in value if str(v).strip()]
        return out or None
    return None


def load_bundles(config: Optional[Dict[str, Any]]) -> List[ChannelAccessBundle]:
    """Parse ``channel_access_bundles`` from a gateway config dict. Fail-open:
    returns ``[]`` on anything malformed; skips individual bad entries."""
    if not isinstance(config, dict):
        return []
    raw = config.get("channel_access_bundles")
    if not isinstance(raw, list):
        return []
    bundles: List[ChannelAccessBundle] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            cids = _as_str_list(entry.get("channel_ids")) or []
            if not cids:
                continue
            sp = entry.get("system_prompt")
            sp = str(sp).strip() if isinstance(sp, str) and str(sp).strip() else None
            profile = entry.get("profile_slug")
            bundles.append(
                ChannelAccessBundle(
                    name=str(entry.get("name") or ""),
                    channel_ids=cids,
                    allowed_toolsets=_as_str_list(entry.get("allowed_toolsets")),
                    allowed_skills=_as_str_list(entry.get("allowed_skills")),
                    system_prompt=sp,
                    profile_slug=str(profile).strip() if profile else None,
                    memory_isolated=bool(entry.get("memory_isolated", True)),
                )
            )
        except Exception:
            continue
    return bundles


def resolve_bundle(channel_id: str, config: Optional[Dict[str, Any]]) -> Optional[ChannelAccessBundle]:
    """First bundle whose ``channel_ids`` contains *channel_id*, else None."""
    if not channel_id:
        return None
    try:
        for bundle in load_bundles(config):
            if str(channel_id) in bundle.channel_ids:
                return bundle
    except Exception:
        return None
    return None


def effective_toolsets_for_channel(
    channel_id: str,
    platform_toolset_keys: Any,
    config: Optional[Dict[str, Any]],
) -> set:
    """Intersect a channel's ``allowed_toolsets`` with the platform's toolset
    keys. No bundle, or a bundle with no ``allowed_toolsets``, is a passthrough
    (returns the platform keys unchanged). Fail-open."""
    keys = set(platform_toolset_keys or [])
    try:
        bundle = resolve_bundle(channel_id, config)
        if bundle is not None and bundle.allowed_toolsets is not None:
            return keys & set(bundle.allowed_toolsets)
    except Exception:
        pass
    return keys


def bundle_channel_prompts(config: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """{channel_id: system_prompt} derived from bundles, for materializing into
    the existing ``channel_prompts`` map. First bundle wins per channel."""
    out: Dict[str, str] = {}
    for bundle in load_bundles(config):
        if bundle.system_prompt:
            for cid in bundle.channel_ids:
                out.setdefault(str(cid), bundle.system_prompt)
    return out


def bundle_skill_bindings(config: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """[{id, skills}] derived from bundles, for the existing
    ``channel_skill_bindings`` list. One binding per (bundle, channel)."""
    out: List[Dict[str, Any]] = []
    for bundle in load_bundles(config):
        if bundle.allowed_skills:
            for cid in bundle.channel_ids:
                out.append({"id": str(cid), "skills": list(bundle.allowed_skills)})
    return out
