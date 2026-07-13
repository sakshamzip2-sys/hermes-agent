#!/usr/bin/env python3
"""Mint a human-held signed approval token for scripts/eng_deploy.sh.

This utility intentionally does not create or manage approval keys. A human or
separate approval authority keeps the Ed25519 private key and uses this script to
mint a short-lived token bound to one branch/commit/deploy-task/approval-task,
target, artifact basename, and SHA-256 combination. The deploy worker receives
only the token; the public key is installed separately at the deploy trust root.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _load_private_key(path: Path, passphrase_env: str | None) -> Ed25519PrivateKey:
    password = None
    if passphrase_env:
        value = os.environ.get(passphrase_env)
        if value is None:
            raise ValueError(f"passphrase env var is not set: {passphrase_env}")
        password = value.encode("utf-8")
    key = serialization.load_pem_private_key(path.read_bytes(), password=password)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("approval private key must be an Ed25519 private key")
    return key


def _artifact_binding(path: Path) -> tuple[str, str]:
    if not path.is_absolute():
        raise ValueError("artifact path must be absolute")
    if path.is_symlink():
        raise ValueError("artifact path must not be a symlink")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"artifact is not readable: {exc}") from exc
    if resolved != path:
        raise ValueError("artifact path must be canonical")
    basename = path.name
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.whl", basename)
        or ".." in basename
    ):
        raise ValueError("artifact basename must be a safe .whl filename")
    if not path.is_file():
        raise ValueError("artifact must be a regular file")
    return basename, hashlib.sha256(path.read_bytes()).hexdigest()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mint an eng_deploy.sh signed approval token")
    p.add_argument("--private-key", required=True, type=Path, help="PEM Ed25519 private key held by the approver")
    p.add_argument(
        "--private-key-passphrase-env",
        help="environment variable containing the PEM passphrase; avoids passphrases in argv",
    )
    p.add_argument("--branch", required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--deploy-task", required=True)
    p.add_argument("--approval-task", required=True)
    p.add_argument("--target", help="approved deployment target (required with --artifact)")
    p.add_argument(
        "--artifact", "--wheel", dest="artifact", type=Path,
        help="exact wheel bytes to hash and bind (required with --target)",
    )
    p.add_argument("--ttl-seconds", type=int, default=600)
    p.add_argument("--nonce", default=None, help="optional deterministic nonce for tests/audits")
    p.add_argument("--json", action="store_true", help="emit JSON with token, public_key, and payload")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.ttl_seconds <= 0 or args.ttl_seconds > 86400:
        print("eng_deploy_sign_approval.py: --ttl-seconds must be 1..86400", file=sys.stderr)
        return 64
    if (args.target is None) != (args.artifact is None):
        print("eng_deploy_sign_approval.py: --target and --artifact are required together", file=sys.stderr)
        return 64
    artifact_binding = None
    if args.artifact is not None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", args.target or ""):
            print("eng_deploy_sign_approval.py: --target has an unsafe value", file=sys.stderr)
            return 64
        try:
            artifact_binding = _artifact_binding(args.artifact)
        except ValueError as exc:
            print(f"eng_deploy_sign_approval.py: invalid artifact: {exc}", file=sys.stderr)
            return 64
    try:
        key = _load_private_key(args.private_key, args.private_key_passphrase_env)
    except Exception as exc:
        print(f"eng_deploy_sign_approval.py: could not load approval private key: {exc}", file=sys.stderr)
        return 66

    payload = {
        "v": 1,
        "scope": "eng-deploy-approval",
        "branch": args.branch,
        "commit": args.commit,
        "deploy_task": args.deploy_task,
        "approval_task": args.approval_task,
        "exp": int(time.time()) + args.ttl_seconds,
        "nonce": args.nonce or secrets.token_urlsafe(18),
    }
    if artifact_binding is not None:
        artifact_basename, artifact_sha256 = artifact_binding
        payload.update({
            "v": 2,
            "target": args.target,
            "artifact_basename": artifact_basename,
            "artifact_sha256": artifact_sha256,
        })
    payload_b64 = _b64url(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    sig_b64 = _b64url(key.sign(payload_b64.encode("ascii")))
    public_key = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    result = {
        "token": f"{payload_b64}.{sig_b64}",
        "public_key": base64.b64encode(public_key).decode("ascii"),
        "payload": payload,
    }
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(result["token"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
