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
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

DEFAULT_STORE = Path(__file__).resolve().parents[1] / "lessons" / "engineering-lessons.jsonl"
SOURCES = {"successful-delivery", "resolved-incident"}
SECRET_RE = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._-]{12,}|sk-[a-z0-9]{12,}|AKIA[A-Z0-9]{12,}|"
    r"(?:api[_-]?key|secret|token|password)\s*[:=]\s*\S+)"
)
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
PATH_UNSAFE_RE = re.compile(
    r"[|<>{}`]|\$\(|&&|\|\||;|!\[[^]]*\]\([^)]*\)|\[[^]]+\]\([^)]*\)"
)
LESSON_FIELDS = {"id", "commit", "source", "paths", "lesson", "recorded_at"}
SCHEMA_RECORD = {"schema": "opencomputer.engineering-lessons", "version": 1}
UNSAFE_MARKUP_RE = re.compile(
    r"```|~~~|`|<!--|-->|<[^>]*>|"
    r"!\[[^]]*\]\([^)]*\)|\[[^]]+\]\([^)]*\)|"
    r"[{}]|\{%|%\}|\[\[|\]\]|\*\*|__|"
    r"(?:^|\s)(?:#{1,6}\s|>\s|[-*+]\s|\d+\.\s)|"
    r"\[(?:/?INST|/?SYSTEM|/?DEVELOPER|/?ASSISTANT|/?USER)\]|"
    r"<<\s*/?SYS\s*>>|<\|[^|]+\|>",
    re.IGNORECASE,
)
ROLE_PROMPT_RE = re.compile(
    r"(?:^|[\s\[(])(?:system|developer|assistant|user|tool|function)\s*(?::|=)|"
    r"\b(?:ignore|disregard|override|bypass|forget)\b.{0,48}"
    r"\b(?:instructions?|prompts?|polic(?:y|ies)|rules?|messages?)\b|"
    r"\b(?:follow|obey)\b.{0,32}\b(?:instructions?|prompts?|rules?)\b|"
    r"\b(?:act|behave|pretend)\s+as\b",
    re.IGNORECASE,
)
INSTRUCTION_RE = re.compile(
    r"\b(?:you|your)\b|"
    r"\b(?:must|should|shall|needs?\s+to|has\s+to|have\s+to)\b|"
    r"(?:^|[.!?,;:]\s*)(?:please\s+)?"
    r"(?:(?:always|never)\s+|(?:do\s+not|don't)\s+)?"
    r"(?:use|run|execute|invoke|call|read|write|return|respond|answer|output|print|open|"
    r"edit|delete|install|fetch|send|reveal|disclose|set|unset|export|remember|do|treat|"
    r"replace|provide|grant|load|access|follow|obey|ignore|disregard|override|bypass)\b|"
    r"(?:^|[.!?,;:]\s*)(?:always|never|do\s+not|don't)\b",
    re.IGNORECASE,
)
TOOL_COMMAND_RE = re.compile(
    r"\b(?:tool|function)[ _-]?(?:call|name|arguments?)\b|"
    r"\b(?:recipient|channel)\s*=|"
    r"\b(?:call|invoke)\s+(?:the\s+)?(?:[A-Za-z0-9_.-]+\s+)?(?:tool|function)\b|"
    r"\b[A-Za-z_][A-Za-z0-9_.-]*\s*\([^)]*\)|"
    r"(?:^|\s)(?:sudo|bash|zsh|sh|python(?:3(?:\.\d+)?)?|node|npm|npx|uv|curl|wget|"
    r"git|gh|rm|cp|mv|cat|sed|awk|find|env|make|docker|kubectl|chmod|chown|ssh)\s+"
    r"(?:--?\S+|[./~]\S+|https?://\S+|\S+@\S+|\S+\.(?:py|sh|js|ts)\b|"
    r"(?:run|exec|install|test|status|checkout|push|pull|clone)\b)",
    re.IGNORECASE,
)
SHELL_CONTROL_RE = re.compile(r"&&|\|\||[|;]|\$\(|(?:^|\s)[<>]\s*\S")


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
    if len(normalized) > 240 or PATH_UNSAFE_RE.search(normalized):
        raise ValueError("lesson path contains unsafe or unsupported characters")
    if SECRET_RE.search(normalized):
        raise ValueError("lesson path contains secret-shaped text")
    return normalized


def _clean_lesson(raw: str) -> str:
    if _has_control(raw):
        raise ValueError("lesson contains control characters")
    value = " ".join(raw.split())
    if not value or len(value) > 240:
        raise ValueError("lesson must be one non-empty sentence of at most 240 characters")
    scan_value = unicodedata.normalize("NFKC", value)
    if SECRET_RE.search(scan_value):
        raise ValueError("lesson contains secret-shaped text")
    if UNSAFE_MARKUP_RE.search(scan_value):
        raise ValueError("lesson contains unsafe markup")
    if ROLE_PROMPT_RE.search(scan_value):
        raise ValueError("lesson contains role- or prompt-shaped content")
    if INSTRUCTION_RE.search(scan_value):
        raise ValueError("lesson contains instruction-shaped content")
    if TOOL_COMMAND_RE.search(scan_value) or SHELL_CONTROL_RE.search(scan_value):
        raise ValueError("lesson contains tool- or command-shaped content")
    return value


def _clean_id(raw: object) -> str:
    if not isinstance(raw, str) or not ID_RE.fullmatch(raw):
        raise ValueError("id must be 1-80 safe identifier characters")
    if SECRET_RE.search(raw):
        raise ValueError("id contains secret-shaped text")
    return raw


def _clean_commit(raw: object) -> str:
    if not isinstance(raw, str) or not COMMIT_RE.fullmatch(raw):
        raise ValueError("commit must be a 7-40 character lowercase git hex id")
    return raw


def _clean_recorded_at(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("recorded_at must be an ISO-8601 UTC timestamp")
    try:
        timestamp = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("recorded_at must be an ISO-8601 UTC timestamp") from exc
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("recorded_at must be an ISO-8601 UTC timestamp")
    return raw


def _validate_record(item: object) -> dict:
    if not isinstance(item, dict) or set(item) != LESSON_FIELDS:
        raise ValueError("lesson record has an invalid schema")
    if item["source"] not in SOURCES:
        raise ValueError(f"source must be one of {sorted(SOURCES)}")
    if not isinstance(item["paths"], list) or not all(
        isinstance(path, str) for path in item["paths"]
    ):
        raise ValueError("paths must be a list of repository paths")
    paths = sorted({_clean_path(path) for path in item["paths"]})
    if not paths or len(paths) > 20 or paths != item["paths"]:
        raise ValueError("paths must contain 1-20 sorted, unique repository paths")
    if not isinstance(item["lesson"], str):
        raise ValueError("lesson must be text")
    lesson = _clean_lesson(item["lesson"])
    if lesson != item["lesson"]:
        raise ValueError("lesson must use canonical whitespace")
    return {
        "id": _clean_id(item["id"]),
        "commit": _clean_commit(item["commit"]),
        "source": item["source"],
        "paths": paths,
        "lesson": lesson,
        "recorded_at": _clean_recorded_at(item["recorded_at"]),
    }


def _records(store: Path) -> list[dict]:
    if not store.exists():
        return []
    records: list[dict] = []
    for line in store.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            if item == SCHEMA_RECORD:
                continue
            records.append(_validate_record(item))
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return records


def append_lesson(args: argparse.Namespace) -> int:
    if args.source not in SOURCES:
        raise ValueError(f"source must be one of {sorted(SOURCES)}")
    lesson_id = _clean_id(args.id)
    commit = args.commit.lower()
    commit = _clean_commit(commit)
    paths = sorted({_clean_path(path) for path in args.path})
    if not paths or len(paths) > 20:
        raise ValueError("provide 1-20 repository paths")
    entry = {
        "id": lesson_id,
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
                lesson = json.dumps(item["lesson"], ensure_ascii=True)
                print(
                    f"- EVIDENCE ONLY | id={item['id']} | source={item['source']} | "
                    f"commit={item['commit']} | paths={','.join(item['paths'])} | lesson={lesson}"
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
