"""``hermes bundles`` / ``oc bundles`` implementation — list channel access
bundles resolved from config.yaml (gateway.bundle_resolver)."""

from __future__ import annotations

import json
from dataclasses import asdict


def _load_config() -> dict:
    try:
        from gateway.run import _load_gateway_config
        return _load_gateway_config() or {}
    except Exception:
        return {}


def _fmt_list(value) -> str:
    if value is None:
        return "(all)"
    return ", ".join(value) if value else "(none)"


def run_bundles_command(args) -> None:
    from gateway.bundle_resolver import load_bundles, resolve_bundle

    config = _load_config()
    fmt = getattr(args, "format", "table")
    channel = getattr(args, "channel", None)

    if channel:
        bundle = resolve_bundle(channel, config)
        if bundle is None:
            print("null" if fmt == "json" else f"No access bundle matches channel {channel}.")
            return
        if fmt == "json":
            print(json.dumps(asdict(bundle)))
        else:
            print(f"Channel {channel} -> bundle '{bundle.name}'")
            print(f"  channels        : {', '.join(bundle.channel_ids)}")
            print(f"  allowed_toolsets: {_fmt_list(bundle.allowed_toolsets)}")
            print(f"  allowed_skills  : {_fmt_list(bundle.allowed_skills)}")
            print(f"  profile_slug    : {bundle.profile_slug or '(none)'}")
            print(f"  memory_isolated : {bundle.memory_isolated}")
            if bundle.system_prompt:
                print(f"  system_prompt   : {bundle.system_prompt}")
        return

    bundles = load_bundles(config)
    if not bundles:
        if fmt == "json":
            print("[]")
        else:
            print("No channel access bundles configured.")
            print("Add a `channel_access_bundles:` list to ~/.hermes/config.yaml.")
        return

    if fmt == "json":
        for bundle in bundles:
            print(json.dumps(asdict(bundle)))
        return

    headers = ["Name", "Channels", "Toolsets", "Skills", "Profile", "Prompt"]
    widths = [16, 20, 20, 20, 12, 24]

    def _row(cols):
        return "  ".join(f"{str(c):<{w}}" for c, w in zip(cols, widths))

    print(_row(headers))
    print("  ".join("-" * w for w in widths))
    for bundle in bundles:
        print(
            _row(
                [
                    bundle.name[:16],
                    (", ".join(bundle.channel_ids))[:20],
                    _fmt_list(bundle.allowed_toolsets)[:20],
                    _fmt_list(bundle.allowed_skills)[:20],
                    (bundle.profile_slug or "")[:12],
                    (bundle.system_prompt or "")[:24],
                ]
            )
        )
    print()
    print(f"{len(bundles)} bundle(s). '(all)' = no restriction on that axis.")
