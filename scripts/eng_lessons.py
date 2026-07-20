#!/usr/bin/env python3
"""Append and retrieve provenance-bound engineering lessons."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import stat
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

DEFAULT_STORE = Path(__file__).resolve().parents[1] / "lessons" / "engineering-lessons.jsonl"
DEFAULT_REPO = Path(__file__).resolve().parents[1]
DEFAULT_PUBLIC_KEY = Path("/root/.hermes/engineering-lessons/public-key.pem")
# Reviewed provisioning material for the fixed host trust anchor. Runtime
# retrieval never falls back to this mutable worktree path.
REPOSITORY_PUBLIC_KEY = DEFAULT_REPO / "lesson-trust" / "public-key.pem"
GIT = Path("/usr/bin/git")
SOURCES = {"successful-delivery", "resolved-incident"}
SECRET_RE = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._-]{12,}|sk-[a-z0-9]{12,}|AKIA[A-Z0-9]{12,}|"
    r"(?:api[_-]?key|secret|token|password)\s*[:=]\s*\S+)"
)
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
PATH_UNSAFE_RE = re.compile(
    r"[|<>{}`]|\$\(|&&|\|\||;|!\[[^]]*\]\([^)]*\)|\[[^]]+\]\([^)]*\)"
)
LESSON_FIELDS = {
    "id",
    "commit",
    "source",
    "paths",
    "lesson",
    "recorded_at",
    "receipt_sha256",
}
SCHEMA_RECORD = {"schema": "opencomputer.engineering-lessons", "version": 3}
RECEIPT_FIELDS = {
    "schema",
    "version",
    "id",
    "commit",
    "source",
    "paths",
    "status",
    "observed_at",
    "lesson_sha256",
}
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
        raise ValueError("commit must be a full 40-character lowercase git SHA")
    return raw


def _clean_digest(raw: object) -> str:
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9a-f]{64}", raw):
        raise ValueError("receipt_sha256 must be a lowercase SHA-256 digest")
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
        "receipt_sha256": _clean_digest(item["receipt_sha256"]),
    }


def _canonical_receipt_bytes(receipt: object) -> tuple[dict, bytes]:
    if not isinstance(receipt, dict) or set(receipt) != RECEIPT_FIELDS:
        raise ValueError("lesson receipt has an invalid schema")
    if receipt["schema"] != "opencomputer.engineering-lesson-receipt":
        raise ValueError("lesson receipt has an invalid schema")
    if receipt["version"] != 2:
        raise ValueError("lesson receipt has an unsupported version")
    source = receipt["source"]
    if source not in SOURCES:
        raise ValueError(f"source must be one of {sorted(SOURCES)}")
    expected_status = (
        "healthy" if source == "successful-delivery" else "resolved"
    )
    if receipt["status"] != expected_status:
        raise ValueError("lesson receipt status does not prove its source outcome")
    if not isinstance(receipt["paths"], list) or not all(
        isinstance(path, str) for path in receipt["paths"]
    ):
        raise ValueError("receipt paths must be a list of repository paths")
    paths = sorted({_clean_path(path) for path in receipt["paths"]})
    normalized = {
        "schema": receipt["schema"],
        "version": 2,
        "id": _clean_id(receipt["id"]),
        "commit": _clean_commit(receipt["commit"]),
        "source": source,
        "paths": paths,
        "status": expected_status,
        "observed_at": _clean_recorded_at(receipt["observed_at"]),
        "lesson_sha256": _clean_digest(receipt["lesson_sha256"]),
    }
    if paths != receipt["paths"] or not paths or len(paths) > 20:
        raise ValueError("receipt paths must contain 1-20 sorted, unique paths")
    canonical = (
        json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("ascii")
    return normalized, canonical


def _trusted_public_key(public_key_path: Path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        key_metadata = public_key_path.lstat()
    except OSError as exc:
        raise ValueError("lesson receipt public key is unavailable") from exc
    if (
        not stat.S_ISREG(key_metadata.st_mode)
        or key_metadata.st_uid not in {0, os.geteuid()}  # windows-footgun: ok
        or key_metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        or key_metadata.st_nlink != 1
    ):
        raise ValueError("lesson receipt public key has unsafe metadata")
    try:
        key = serialization.load_pem_public_key(public_key_path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("lesson receipt public key is invalid") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("lesson receipt public key must be Ed25519")
    return key


def _verify_receipt(
    *,
    receipt_path: Path,
    signature_path: Path,
    public_key_path: Path,
    repo: Path,
    lesson_id: str,
    commit: str,
    source: str,
    paths: list[str],
    lesson_sha256: str,
) -> tuple[str, bytes, bytes, str]:
    receipt_bytes = receipt_path.read_bytes()
    try:
        parsed = json.loads(receipt_bytes.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("lesson receipt is not valid ASCII JSON") from exc
    receipt, canonical = _canonical_receipt_bytes(parsed)
    if receipt_bytes != canonical:
        raise ValueError("lesson receipt is not canonical JSON")
    if (
        receipt["id"] != lesson_id
        or receipt["commit"] != commit
        or receipt["source"] != source
        or receipt["paths"] != paths
        or receipt["lesson_sha256"] != lesson_sha256
    ):
        raise ValueError("lesson receipt does not match the requested lesson provenance")
    key = _trusted_public_key(public_key_path)
    signature = signature_path.read_bytes()
    try:
        key.verify(signature, canonical)
    except Exception as exc:
        raise ValueError("lesson receipt signature is invalid") from exc

    if not GIT.is_file():
        raise ValueError("trusted Git executable is unavailable")
    git_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": os.fspath(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    commit_check = subprocess.run(
        [os.fspath(GIT), "-C", os.fspath(repo), "cat-file", "-e", f"{commit}^{{commit}}"],
        env=git_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if commit_check.returncode != 0:
        raise ValueError("lesson commit is not present in the trusted repository")
    changed = subprocess.run(
        [
            os.fspath(GIT),
            "-C",
            os.fspath(repo),
            "diff-tree",
            "--root",
            "--no-commit-id",
            "--name-only",
            "-r",
            commit,
        ],
        env=git_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if changed.returncode != 0:
        raise ValueError("trusted Git could not enumerate lesson commit paths")
    changed_paths = set(changed.stdout.splitlines())
    if not set(paths).issubset(changed_paths):
        raise ValueError("lesson paths are not bound to changes in the trusted commit")
    return (
        hashlib.sha256(canonical).hexdigest(),
        canonical,
        signature,
        receipt["observed_at"],
    )


def _provenance_paths(store: Path, receipt_sha256: str) -> tuple[Path, Path]:
    root = store.parent / ".engineering-lessons-provenance"
    return (
        root / f"{receipt_sha256}.receipt.json",
        root / f"{receipt_sha256}.receipt.sig",
    )


def _write_all(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short provenance write")
        view = view[written:]


def _persist_provenance(
    store: Path, receipt_sha256: str, receipt: bytes, signature: bytes
) -> None:
    receipt_path, signature_path = _provenance_paths(store, receipt_sha256)
    root = receipt_path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = root.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid not in {0, os.geteuid()}  # windows-footgun: ok - POSIX store
        or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise ValueError("lesson provenance directory has unsafe metadata")
    for path, payload in ((receipt_path, receipt), (signature_path, signature)):
        if path.exists():
            if path.is_symlink() or path.read_bytes() != payload:
                raise ValueError("lesson provenance artifact conflicts with its digest")
            continue
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        try:
            _write_all(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _read_safe_provenance(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        named = path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid not in {0, os.geteuid()}  # windows-footgun: ok - POSIX store
            or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or metadata.st_nlink != 1
            or (metadata.st_dev, metadata.st_ino) != (named.st_dev, named.st_ino)
        ):
            raise ValueError("lesson provenance artifact has unsafe metadata")
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 64 * 1024):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _verify_record_provenance(store: Path, record: dict, public_key) -> None:
    receipt_path, signature_path = _provenance_paths(
        store, record["receipt_sha256"]
    )
    receipt_bytes = _read_safe_provenance(receipt_path)
    signature = _read_safe_provenance(signature_path)
    try:
        parsed = json.loads(receipt_bytes.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("stored lesson receipt is invalid") from exc
    receipt, canonical = _canonical_receipt_bytes(parsed)
    if receipt_bytes != canonical:
        raise ValueError("stored lesson receipt is not canonical")
    if hashlib.sha256(canonical).hexdigest() != record["receipt_sha256"]:
        raise ValueError("stored lesson receipt digest does not match")
    if (
        receipt["id"] != record["id"]
        or receipt["commit"] != record["commit"]
        or receipt["source"] != record["source"]
        or receipt["paths"] != record["paths"]
        or receipt["observed_at"] != record["recorded_at"]
        or receipt["lesson_sha256"]
        != hashlib.sha256(record["lesson"].encode("utf-8")).hexdigest()
    ):
        raise ValueError("stored lesson receipt does not bind the lesson record")
    try:
        public_key.verify(signature, canonical)
    except Exception as exc:
        raise ValueError("stored lesson receipt signature is invalid") from exc


def _records(store: Path, public_key_path: Path) -> list[dict]:
    public_key = _trusted_public_key(public_key_path)
    if not store.exists():
        return []
    records: list[dict] = []
    rejected_count = 0
    for line in store.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            if item == SCHEMA_RECORD:
                continue
            record = _validate_record(item)
            _verify_record_provenance(store, record, public_key)
            records.append(record)
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            rejected_count += 1
    if rejected_count:
        raise ValueError(
            f"{rejected_count} lesson record(s) failed provenance verification"
        )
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
    if (
        args.store.resolve(strict=False) == DEFAULT_STORE.resolve(strict=False)
        and args.public_key.resolve(strict=False)
        not in {
            DEFAULT_PUBLIC_KEY,
            REPOSITORY_PUBLIC_KEY.resolve(strict=False),
        }
    ):
        raise ValueError("the production lesson store requires the fixed trusted public key")
    lesson = _clean_lesson(args.lesson)
    (
        receipt_sha256,
        receipt_bytes,
        receipt_signature,
        observed_at,
    ) = _verify_receipt(
        receipt_path=args.receipt,
        signature_path=args.receipt_signature,
        public_key_path=args.public_key,
        repo=args.repo.resolve(strict=True),
        lesson_id=lesson_id,
        commit=commit,
        source=args.source,
        paths=paths,
        lesson_sha256=hashlib.sha256(lesson.encode("utf-8")).hexdigest(),
    )
    entry = {
        "id": lesson_id,
        "commit": commit,
        "source": args.source,
        "paths": paths,
        "lesson": lesson,
        "recorded_at": observed_at,
        "receipt_sha256": receipt_sha256,
    }
    args.store.parent.mkdir(parents=True, exist_ok=True)
    _persist_provenance(
        args.store, receipt_sha256, receipt_bytes, receipt_signature
    )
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
    if (
        args.store.resolve(strict=False) == DEFAULT_STORE.resolve(strict=False)
        and args.public_key.resolve(strict=False)
        != DEFAULT_PUBLIC_KEY.resolve(strict=False)
    ):
        raise ValueError(
            "the production lesson store requires the fixed host public key"
        )
    queries = [_clean_path(path) for path in args.path]
    matches = [
        item for item in _records(args.store, args.public_key)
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
                    f"commit={item['commit']} | receipt={item['receipt_sha256']} | "
                    f"paths={','.join(item['paths'])} | lesson={lesson}"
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
    add.add_argument("--receipt", required=True, type=Path)
    add.add_argument("--receipt-signature", required=True, type=Path)
    add.add_argument("--public-key", type=Path, default=DEFAULT_PUBLIC_KEY)
    add.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    add.set_defaults(func=append_lesson)
    search = commands.add_parser("search")
    search.add_argument("--path", action="append", required=True)
    search.add_argument("--limit", type=int, default=5, choices=range(1, 6))
    search.add_argument("--format", choices=("jsonl", "spec"), default="jsonl")
    search.add_argument("--public-key", type=Path, default=DEFAULT_PUBLIC_KEY)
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
