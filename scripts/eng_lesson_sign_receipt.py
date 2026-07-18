#!/usr/bin/env python3
"""Create a canonical, signed engineering-lesson outcome receipt."""

from __future__ import annotations

import argparse
import hashlib
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from eng_lessons import (
    GIT,
    SOURCES,
    _canonical_receipt_bytes,
    _clean_commit,
    _clean_id,
    _clean_lesson,
    _clean_path,
)


def _trusted_private_key(path: Path) -> Ed25519PrivateKey:
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()  # windows-footgun: ok - POSIX operator key
        or stat.S_IMODE(metadata.st_mode) not in {0o400, 0o600}
        or metadata.st_nlink != 1
    ):
        raise ValueError("private key must be a singly-linked owner-only regular file")
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("private key must be Ed25519")
    return key


def _verify_commit_paths(repo: Path, commit: str, paths: list[str]) -> None:
    if not GIT.is_file():
        raise ValueError("trusted Git executable is unavailable")
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": os.fspath(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    exists = subprocess.run(
        [os.fspath(GIT), "-C", os.fspath(repo), "cat-file", "-e", f"{commit}^{{commit}}"],
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if exists.returncode != 0:
        raise ValueError("commit is not present in the trusted repository")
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
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if changed.returncode != 0 or not set(paths).issubset(changed.stdout.splitlines()):
        raise ValueError("receipt paths are not changes in the trusted commit")


def _write_new(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    try:
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short receipt write")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--private-key", required=True, type=Path)
    result.add_argument("--repo", required=True, type=Path)
    result.add_argument("--id", required=True)
    result.add_argument("--commit", required=True)
    result.add_argument("--source", required=True, choices=sorted(SOURCES))
    result.add_argument("--path", action="append", required=True)
    result.add_argument("--lesson", required=True)
    result.add_argument("--observed-at")
    result.add_argument("--receipt-out", required=True, type=Path)
    result.add_argument("--signature-out", required=True, type=Path)
    return result


def main() -> int:
    args = parser().parse_args()
    try:
        lesson_id = _clean_id(args.id)
        commit = _clean_commit(args.commit.lower())
        paths = sorted({_clean_path(path) for path in args.path})
        if not paths or len(paths) > 20:
            raise ValueError("provide 1-20 repository paths")
        lesson = _clean_lesson(args.lesson)
        repo = args.repo.resolve(strict=True)
        _verify_commit_paths(repo, commit, paths)
        observed_at = (
            args.observed_at
            or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        )
        receipt, canonical = _canonical_receipt_bytes(
            {
                "schema": "opencomputer.engineering-lesson-receipt",
                "version": 2,
                "id": lesson_id,
                "commit": commit,
                "source": args.source,
                "paths": paths,
                "status": (
                    "healthy"
                    if args.source == "successful-delivery"
                    else "resolved"
                ),
                "observed_at": observed_at,
                "lesson_sha256": hashlib.sha256(
                    lesson.encode("utf-8")
                ).hexdigest(),
            }
        )
        del receipt
        key = _trusted_private_key(args.private_key)
        _write_new(args.receipt_out, canonical)
        try:
            _write_new(args.signature_out, key.sign(canonical))
        except Exception:
            args.receipt_out.unlink(missing_ok=True)
            raise
        print(hashlib.sha256(canonical).hexdigest())
        return 0
    except (OSError, ValueError) as exc:
        print(f"eng_lesson_sign_receipt: {exc}", file=os.sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
