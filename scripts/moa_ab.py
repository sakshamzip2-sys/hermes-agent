#!/usr/bin/env python3
"""Build an advisor-layer A/B matrix without spending tokens by default."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


VALID_VARIANTS = {
    "per_iteration",
    "user_turn",
    "on_demand",
    "native_on_demand",
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _load_cases(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SystemExit(f"cases file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"cases file is not valid JSON: {path}: {exc}") from exc

    cases = raw.get("cases") if isinstance(raw, dict) else raw
    if not isinstance(cases, list):
        raise SystemExit("cases file must contain a list or an object with a 'cases' list")

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for idx, case in enumerate(cases, start=1):
        if not isinstance(case, dict):
            raise SystemExit(f"case #{idx} must be an object")
        case_id = str(case.get("id") or "").strip()
        prompt = str(case.get("prompt") or "").strip()
        check_command = str(case.get("check_command") or "").strip()
        if not case_id:
            raise SystemExit(f"case #{idx} is missing id")
        if case_id in seen:
            raise SystemExit(f"duplicate case id: {case_id}")
        if not prompt:
            raise SystemExit(f"case {case_id} is missing prompt")
        if not check_command:
            raise SystemExit(f"case {case_id} is missing check_command")
        seen.add(case_id)
        out.append(case)
    return out


def _variant_overlay(variant: str) -> dict[str, Any]:
    if variant == "per_iteration":
        return {"fanout": "per_iteration", "native_advisor": {"enabled": False}}
    if variant == "user_turn":
        return {"fanout": "user_turn", "native_advisor": {"enabled": False}}
    if variant == "on_demand":
        return {
            "fanout": "on_demand",
            "nudge_turn": 2,
            "max_consults_per_turn": 3,
            "native_advisor": {"enabled": False},
        }
    if variant == "native_on_demand":
        return {
            "fanout": "on_demand",
            "nudge_turn": 2,
            "max_consults_per_turn": 3,
            "native_advisor": {
                "enabled": True,
                "model": "claude-opus-4-8",
                "max_tokens": 2048,
                "max_uses": 3,
                "caching": {"ttl": "5m"},
            },
        }
    raise SystemExit(f"unknown variant: {variant}")


def _build_matrix(cases: list[dict[str, Any]], variants: list[str]) -> list[dict[str, Any]]:
    matrix: list[dict[str, Any]] = []
    for case in cases:
        for variant in variants:
            matrix.append(
                {
                    "case_id": case["id"],
                    "variant": variant,
                    "prompt": case["prompt"],
                    "tags": case.get("tags", []),
                    "success_criteria": case.get("success_criteria", []),
                    "moa_overlay": _variant_overlay(variant),
                }
            )
    return matrix


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cases",
        default=str(_repo_root() / "evals" / "advisor" / "cases.json"),
        help="Path to advisor eval cases JSON.",
    )
    parser.add_argument(
        "--variant",
        action="append",
        choices=sorted(VALID_VARIANTS),
        help="Variant to include. Repeatable. Defaults to all variants.",
    )
    parser.add_argument(
        "--out",
        help="Optional path to write the matrix JSON. Stdout is always a short summary.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full matrix JSON to stdout.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate cases and build the offline matrix without model calls.",
    )
    args = parser.parse_args(argv)

    variants = args.variant or ["per_iteration", "user_turn", "on_demand", "native_on_demand"]
    cases = _load_cases(Path(args.cases))
    matrix = _build_matrix(cases, variants)

    payload = {
        "dry_run": bool(args.dry_run),
        "case_count": len(cases),
        "variants": variants,
        "run_count": len(matrix),
        "matrix": matrix,
    }
    if args.out:
        Path(args.out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            json.dumps(
                {
                    "dry_run": payload["dry_run"],
                    "case_count": payload["case_count"],
                    "variants": payload["variants"],
                    "run_count": payload["run_count"],
                    "out": args.out or None,
                },
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
