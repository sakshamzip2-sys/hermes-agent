#!/usr/bin/env python3
"""Quant research loop - state spine + enforced maker-checker / sign-off gate.

This is the "real stop condition" the article warns about: a loop fails quietly
when its done-signal is the agent's own claim. Here the gate is computed from
recorded state, never asserted by the maker.

Two invariants are enforced in code, not prose:

1. Maker-checker separation. A signal cannot clear unless an INDEPENDENT
   verification record exists whose verifier identity differs from the proposer.
2. Human sign-off (the finance soul's non-negotiable boundary). A signal can be
   research-cleared, but it never reaches execution clearance without a recorded
   human approval. There is no auto-execution path. This deliberately diverges
   from the source article's "auto mode" - the finance profile drafts; humans
   sign off before anything money-moving.

State lives in a JSON sidecar (machine-readable, the spine that survives between
runs). Exit codes are the ground-truth stop signal for an outer /loop or /goal.

Usage:
  quant_loop.py init   STATE.json
  quant_loop.py propose --state STATE.json --id mom-001 --by maker-sonnet \\
                        --thesis "30d momentum, vol-scaled, ex-earnings window"
  quant_loop.py verify  --state STATE.json --id mom-001 --by checker-opus \\
                        --verdict pass --metric sharpe=1.7 --metric max_dd=0.08
  quant_loop.py approve --state STATE.json --id mom-001 --approver pm@firm \\
                        --note "reviewed backtest, position sizing ok"
  quant_loop.py gate    --state STATE.json --id mom-001     # prints + exit code
  quant_loop.py lesson  --state STATE.json \\
                        --text "Momentum blew up on FOMC day; kill on FOMC."

Exit codes from `gate` (the loop's stop signal):
  0  CLEARED_FOR_EXECUTION  verified-pass AND human-approved (proceed to staged order)
  3  BLOCKED                no passing verification yet (keep iterating)
  4  AWAITING_SIGNOFF       verified-pass, but no human approval (hand to a human)
  5  REJECTED               verification verdict was fail (drop the signal)
  2  usage / not-found error
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Gate labels and their exit codes. The label is also written back to state so a
# human reading STATE never has to trust the agent's narration of where a signal
# stands.
CLEARED = ("CLEARED_FOR_EXECUTION", 0)
BLOCKED = ("BLOCKED", 3)
AWAITING_SIGNOFF = ("AWAITING_SIGNOFF", 4)
REJECTED = ("REJECTED", 5)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm(identity: str) -> str:
    """Canonical form for comparing actor identities.

    Independence is enforced on the normalized form so whitespace/case tricks
    (`alice` vs ` Alice `) cannot smuggle one actor into two roles.
    """
    return (identity or "").strip().casefold()


def load_state(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"no state file at {path}; run `init` first")
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def init_state(path: Path) -> dict:
    state = {"created": _now(), "signals": {}, "lessons": []}
    save_state(path, state)
    return state


def _get(state: dict, sig_id: str) -> dict:
    sig = state["signals"].get(sig_id)
    if sig is None:
        raise KeyError(f"unknown signal id: {sig_id}")
    return sig


def propose(state: dict, sig_id: str, by: str, thesis: str) -> dict:
    if not by:
        raise ValueError("propose requires --by (the maker's identity)")
    state["signals"][sig_id] = {
        "id": sig_id,
        "proposed_by": by,
        "thesis": thesis,
        "proposed_at": _now(),
        "verification": None,
        "human_approval": None,
    }
    return state["signals"][sig_id]


def verify(state: dict, sig_id: str, by: str, verdict: str, metrics: dict) -> dict:
    sig = _get(state, sig_id)
    verdict = verdict.lower()
    if verdict not in ("pass", "fail"):
        raise ValueError("verdict must be 'pass' or 'fail'")
    if not by:
        raise ValueError("verify requires --by (the checker's identity)")
    # Maker-checker separation enforced here: the verifier must not be the
    # proposer. The whole edge is that the maker never grades its own work.
    # Compared on the normalized form so case/whitespace cannot spoof a second
    # identity for the same actor.
    if _norm(by) == _norm(sig["proposed_by"]):
        raise ValueError(
            "maker-checker violation: verifier identity matches the proposer "
            f"({by!r}); verification must be independent"
        )
    sig["verification"] = {
        "verdict": verdict,
        "by": by,
        "metrics": metrics,
        "at": _now(),
    }
    return sig


def approve(state: dict, sig_id: str, approver: str, note: str) -> dict:
    sig = _get(state, sig_id)
    if not approver:
        raise ValueError("approve requires --approver (the human signing off)")
    # Sign-off only means something on top of a passing independent verification.
    v = sig.get("verification")
    if not v or v.get("verdict") != "pass":
        raise ValueError(
            "cannot sign off a signal that has not passed independent "
            "verification; verify with a passing verdict first"
        )
    # The human signing off must be a genuinely separate party from the maker and
    # the checker - otherwise one actor proposes, verifies, and approves its own
    # trade, which is exactly the conflict the finance soul forbids.
    a = _norm(approver)
    if a == _norm(sig["proposed_by"]):
        raise ValueError(
            f"sign-off conflict: approver {approver!r} is the proposer; the human "
            "approver must be an independent party"
        )
    if a == _norm(v["by"]):
        raise ValueError(
            f"sign-off conflict: approver {approver!r} is the verifier; the human "
            "approver must be an independent party"
        )
    sig["human_approval"] = {"approver": approver, "note": note, "at": _now()}
    return sig


def gate_decision(sig: dict) -> tuple[str, int]:
    """Pure function: derive the gate from recorded state alone."""
    v = sig.get("verification")
    if not v:
        return BLOCKED
    if v.get("verdict") == "fail":
        return REJECTED
    # verdict == pass
    if sig.get("human_approval"):
        return CLEARED
    return AWAITING_SIGNOFF


def gate(state: dict, sig_id: str) -> tuple[str, int]:
    sig = _get(state, sig_id)
    label, code = gate_decision(sig)
    sig["gate"] = {"label": label, "at": _now()}  # persist for the human reader
    return label, code


def add_lesson(state: dict, text: str) -> dict:
    if not text.strip():
        raise ValueError("lesson text is empty")
    entry = {
        "date": datetime.now(timezone.utc).date().isoformat(),
        "lesson": text,
        "promoted": False,
    }
    state["lessons"].append(entry)
    return entry


PROMOTED_HEADING = "## Promoted lessons (auto - managed by quant_loop.py promote)"


def promote_lessons(state: dict, rules_path: Path) -> int:
    """Append not-yet-promoted lessons into the maker's rulebook, mechanically.

    This is what makes the memory self-improving instead of aspirational: a loss
    recorded with `lesson` becomes a rule the next run actually reads. Idempotent
    - a lesson is promoted once, then flagged in state.
    """
    pending = [le for le in state["lessons"] if not le.get("promoted")]
    if not pending:
        return 0
    if not rules_path.exists():
        raise FileNotFoundError(f"rules file not found: {rules_path}")
    body = rules_path.read_text(encoding="utf-8").rstrip("\n")
    if PROMOTED_HEADING not in body:
        body += f"\n\n{PROMOTED_HEADING}\n"
    lines = [f"- {le['date']}: {le['lesson']}" for le in pending]
    body += "\n" + "\n".join(lines) + "\n"
    rules_path.write_text(body, encoding="utf-8")
    for le in pending:
        le["promoted"] = True
    return len(pending)


def _parse_metrics(pairs: list[str]) -> dict:
    out: dict[str, str] = {}
    for p in pairs or []:
        if "=" not in p:
            raise ValueError(f"--metric must be key=value, got {p!r}")
        k, v = p.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quant_loop", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("state")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state", required=True)
    common.add_argument("--id", dest="sig_id")

    p_prop = sub.add_parser("propose", parents=[common])
    p_prop.add_argument("--by", required=True)
    p_prop.add_argument("--thesis", required=True)

    p_ver = sub.add_parser("verify", parents=[common])
    p_ver.add_argument("--by", required=True)
    p_ver.add_argument("--verdict", required=True)
    p_ver.add_argument("--metric", action="append", default=[])

    p_app = sub.add_parser("approve", parents=[common])
    p_app.add_argument("--approver", required=True)
    p_app.add_argument("--note", default="")

    sub.add_parser("gate", parents=[common])

    p_les = sub.add_parser("lesson", parents=[common])
    p_les.add_argument("--text", required=True)

    p_prom = sub.add_parser("promote", parents=[common])
    p_prom.add_argument("--rules", required=True, help="path to alpha-research-rules.md")

    args = ap.parse_args(argv)

    try:
        if args.cmd == "init":
            init_state(Path(args.state))
            print(f"initialized {args.state}")
            return 0

        path = Path(args.state)
        state = load_state(path)

        if args.cmd == "propose":
            propose(state, args.sig_id, args.by, args.thesis)
            save_state(path, state)
            print(f"proposed {args.sig_id} by {args.by}")
            return 0
        if args.cmd == "verify":
            verify(state, args.sig_id, args.by, args.verdict, _parse_metrics(args.metric))
            save_state(path, state)
            print(f"verified {args.sig_id}: {args.verdict} by {args.by}")
            return 0
        if args.cmd == "approve":
            approve(state, args.sig_id, args.approver, args.note)
            save_state(path, state)
            print(f"signed off {args.sig_id} by {args.approver}")
            return 0
        if args.cmd == "gate":
            label, code = gate(state, args.sig_id)
            save_state(path, state)
            print(label)
            return code
        if args.cmd == "lesson":
            entry = add_lesson(state, args.text)
            save_state(path, state)
            print(f"recorded lesson {entry['date']}")
            return 0
        if args.cmd == "promote":
            n = promote_lessons(state, Path(args.rules))
            save_state(path, state)
            print(f"promoted {n} lesson(s) into {args.rules}")
            return 0
    except (FileNotFoundError, KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
