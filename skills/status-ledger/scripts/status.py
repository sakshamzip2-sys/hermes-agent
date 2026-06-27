#!/usr/bin/env python3
"""status.py - a durable STATUS ledger for long-running and looped work.

A single plaintext task map the next run inherits: what is Done, In progress,
Next, and Never touch (off-limits). Stdlib only. See SKILL.md for the protocol.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# (key, display title) in fixed canonical order.
SECTIONS = [
    ("done", "Done"),
    ("in-progress", "In progress"),
    ("next", "Next"),
    ("never-touch", "Never touch (off-limits)"),
]
KEY_TO_TITLE = {k: t for k, t in SECTIONS}
TITLE_TO_KEY = {t.lower(): k for k, t in SECTIONS}


def _out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def _resolve_path(args) -> Path:
    if getattr(args, "file", None):
        return Path(args.file)
    d = getattr(args, "dir", None) or "."
    return Path(d) / "STATUS.md"


def _scaffold() -> str:
    sections = {k: [] for k, _ in SECTIONS}
    return _render(sections)


def _parse(text: str):
    """Return key -> list[bullet]. Unknown sections are ignored."""
    result = {k: [] for k, _ in SECTIONS}
    current = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("## "):
            current = TITLE_TO_KEY.get(line[3:].strip().lower())
            continue
        if current and line.strip().startswith("- "):
            result[current].append(line.strip()[2:].strip())
    return result


def _render(sections) -> str:
    lines = ["# STATUS", ""]
    for key, title in SECTIONS:
        lines.append(f"## {title}")
        for item in sections[key]:
            lines.append(f"- {item}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _load(path: Path):
    if not path.exists():
        return None
    return _parse(path.read_text(encoding="utf-8"))


def _find(sections, match: str):
    for key, _ in SECTIONS:
        for i, item in enumerate(sections[key]):
            if match in item:
                return key, i
    return None, None


def cmd_init(args) -> int:
    path = _resolve_path(args)
    if path.exists():
        _out({"success": False, "error": f"{path} already exists; refusing to overwrite"})
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_scaffold(), encoding="utf-8")
    _out({"success": True, "action": "init", "path": str(path),
          "sections": [k for k, _ in SECTIONS]})
    return 0


def cmd_add(args) -> int:
    path = _resolve_path(args)
    sections = _load(path)
    if sections is None:
        _out({"success": False, "error": f"{path} not found; run init first"})
        return 1
    item = args.item.strip()
    if item in sections[args.section]:
        _out({"success": True, "action": "add", "noop": True,
              "section": args.section, "item": item})
        return 0
    sections[args.section].append(item)
    path.write_text(_render(sections), encoding="utf-8")
    _out({"success": True, "action": "add", "section": args.section, "item": item})
    return 0


def cmd_move(args) -> int:
    path = _resolve_path(args)
    sections = _load(path)
    if sections is None:
        _out({"success": False, "error": f"{path} not found; run init first"})
        return 1
    src_key, idx = _find(sections, args.match)
    if src_key is None or idx is None:
        _out({"success": False, "error": f"no item matching {args.match!r}"})
        return 1
    item = sections[src_key].pop(idx)
    if item not in sections[args.to]:
        sections[args.to].append(item)
    path.write_text(_render(sections), encoding="utf-8")
    _out({"success": True, "action": "move", "item": item, "from": src_key, "to": args.to})
    return 0


def cmd_done(args) -> int:
    args.to = "done"
    return cmd_move(args)


def cmd_show(args) -> int:
    path = _resolve_path(args)
    if not path.exists():
        _out({"success": False, "error": f"{path} not found"})
        return 1
    content = path.read_text(encoding="utf-8")
    _out({"success": True, "action": "show", "path": str(path),
          "content": content, "sections": _parse(content)})
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="status", description="Durable STATUS ledger")
    sub = p.add_subparsers(dest="cmd", required=True)
    keys = [k for k, _ in SECTIONS]

    def add_loc(sp):
        sp.add_argument("--dir", help="directory holding STATUS.md (default .)")
        sp.add_argument("--file", help="explicit path to the ledger file")

    sp = sub.add_parser("init"); add_loc(sp); sp.set_defaults(func=cmd_init)
    sp = sub.add_parser("add"); add_loc(sp)
    sp.add_argument("--section", required=True, choices=keys)
    sp.add_argument("item"); sp.set_defaults(func=cmd_add)
    sp = sub.add_parser("move"); add_loc(sp)
    sp.add_argument("--to", required=True, choices=keys)
    sp.add_argument("match"); sp.set_defaults(func=cmd_move)
    sp = sub.add_parser("done"); add_loc(sp)
    sp.add_argument("match"); sp.set_defaults(func=cmd_done)
    sp = sub.add_parser("show"); add_loc(sp); sp.set_defaults(func=cmd_show)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
