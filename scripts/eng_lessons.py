#!/usr/bin/env python3
"""Append and retrieve provenance-bound engineering lessons."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

DEFAULT_STORE = Path(__file__).resolve().parents[1] / "lessons" / "engineering-lessons.jsonl"
SOURCES = {"successful-delivery", "resolved-incident"}
SECRET_RE = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._-]{12,}|sk-[a-z0-9]{12,}|AKIA[A-Z0-9]{12,}|"
    r"(?:api[_-]?key|secret|token|password)\s*[:=]\s*\S+)"
)
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")


def _has_control(value: str) -> bool:
    return any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value)


def _clean_path(raw: str) -> str:
    value = raw.strip().replace("\\", "/")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or _has_control(value):
        raise ValueError(f"unsafe repository path: {raw!r}")
    normalized = str(path)
    if normalized in {".", ""}:
        raise ValueError("lesson path must name a repository file or module")
    if SECRET_RE.search(normalized):
        raise ValueError("lesson path contains secret-shaped text")
    return normalized


def _clean_lesson(raw: str) -> str:
    if _has_control(raw):
        raise ValueError("lesson contains control characters")
    value = " ".join(raw.split())
    if not value or len(value) > 240:
        raise ValueError("lesson must be one non-empty sentence of at most 240 characters")
    if SECRET_RE.search(value):
        raise ValueError("lesson contains secret-shaped text")
    return value


def _records(store: Path) -> list[dict]:
    if not store.exists():
        return []
    records: list[dict] = []
    for line in store.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if "id" in item and "paths" in item and "lesson" in item:
            records.append(item)
    return records


def append_lesson(args: argparse.Namespace) -> int:
    if args.source not in SOURCES:
        raise ValueError(f"source must be one of {sorted(SOURCES)}")
    if not ID_RE.fullmatch(args.id):
        raise ValueError("id must be 1-80 safe identifier characters")
    if SECRET_RE.search(args.id):
        raise ValueError("id contains secret-shaped text")
    commit = args.commit.lower()
    if not COMMIT_RE.fullmatch(commit):
        raise ValueError("commit must be a 7-40 character lowercase git hex id")
    paths = sorted({_clean_path(path) for path in args.path})
    if not paths or len(paths) > 20:
        raise ValueError("provide 1-20 repository paths")
    entry = {
        "id": args.id,
        "commit": commit,
        "source": args.source,
        "paths": paths,
        "lesson": _clean_lesson(args.lesson),
        "recorded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    args.store.parent.mkdir(parents=True, exist_ok=True)
    with args.store.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    print(json.dumps(entry, sort_keys=True))
    return 0


def _matches(query: str, lesson_path: str) -> bool:
    q = PurePosixPath(query).parts
    candidate = PurePosixPath(lesson_path).parts
    shared = min(len(q), len(candidate))
    return query == lesson_path or (shared > 0 and q[:shared] == candidate[:shared])


def search_lessons(args: argparse.Namespace) -> int:
    queries = [_clean_path(path) for path in args.path]
    matches = [
        item for item in _records(args.store)
        if any(_matches(query, lesson_path) for query in queries for lesson_path in item["paths"])
    ]
    selected = matches[-args.limit:]
    if args.format == "spec":
        if not selected:
            print("PRIOR LESSONS: none")
        else:
            print("PRIOR LESSONS:")
            for item in selected:
                print(
                    f"- EVIDENCE ONLY | id={item['id']} | source={item['source']} | "
                    f"commit={item['commit']} | paths={','.join(item['paths'])} | {item['lesson']}"
                )
    else:
        for item in selected:
            print(json.dumps(item, sort_keys=True))
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--store", type=Path, default=DEFAULT_STORE)
    commands = root.add_subparsers(dest="command", required=True)
    add = commands.add_parser("append")
    add.add_argument("--id", required=True)
    add.add_argument("--commit", required=True)
    add.add_argument("--source", required=True)
    add.add_argument("--path", action="append", required=True)
    add.add_argument("--lesson", required=True)
    add.set_defaults(func=append_lesson)
    search = commands.add_parser("search")
    search.add_argument("--path", action="append", required=True)
    search.add_argument("--limit", type=int, default=5, choices=range(1, 6))
    search.add_argument("--format", choices=("jsonl", "spec"), default="jsonl")
    search.set_defaults(func=search_lessons)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        return args.func(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"eng_lessons: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
