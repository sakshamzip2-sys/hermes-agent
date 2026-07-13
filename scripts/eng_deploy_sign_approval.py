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
import importlib.util
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


_MANIFEST_PATH = Path(__file__).with_name("eng_release_manifest.py")
_MANIFEST_SPEC = importlib.util.spec_from_file_location(
    "eng_release_manifest", _MANIFEST_PATH
)
if _MANIFEST_SPEC is None or _MANIFEST_SPEC.loader is None:
    raise RuntimeError("could not load release manifest verifier")
release_manifest = importlib.util.module_from_spec(_MANIFEST_SPEC)
_MANIFEST_SPEC.loader.exec_module(release_manifest)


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


def _read_once(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"release material is not a regular file: {path}")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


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
    data = _read_once(path)
    return basename, hashlib.sha256(data).hexdigest()


def _release_binding(
    *,
    manifest_path: Path,
    signature_path: Path,
    public_key_path: Path,
    commit: str,
    artifact_basename: str,
    artifact_sha256: str,
) -> tuple[str, str, str, str, str]:
    paths = (manifest_path, signature_path, public_key_path)
    for path in paths:
        if not path.is_absolute() or path.is_symlink() or path.resolve(strict=True) != path:
            raise ValueError("release material paths must be absolute canonical non-symlinks")
        if not path.is_file():
            raise ValueError(f"release material is not a regular file: {path}")
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*\.manifest\.json", manifest_path.name
    ):
        raise ValueError("manifest basename is unsafe")
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*\.manifest\.sig", signature_path.name
    ):
        raise ValueError("manifest signature basename is unsafe")
    manifest_bytes, signature_bytes, public_key_bytes = (
        _read_once(manifest_path),
        _read_once(signature_path),
        _read_once(public_key_path),
    )
    payload = release_manifest._read_canonical_bytes(manifest_bytes)
    release_manifest._validate_payload(payload)
    if payload.get("git_commit") != commit:
        raise ValueError("release manifest commit does not match approval commit")
    if payload.get("artifact_basename") != artifact_basename:
        raise ValueError("release manifest artifact basename does not match approval artifact")
    if payload.get("wheel_sha256") != artifact_sha256:
        raise ValueError("release manifest wheel digest does not match approval artifact")
    try:
        public_key = serialization.load_pem_public_key(public_key_bytes)
        if not isinstance(public_key, Ed25519PublicKey):
            raise ValueError("release manifest public key is not Ed25519")
        public_key.verify(signature_bytes, manifest_bytes)
    except Exception as exc:
        raise ValueError("release manifest signature is invalid") from exc
    return (
        manifest_path.name,
        hashlib.sha256(manifest_bytes).hexdigest(),
        signature_path.name,
        hashlib.sha256(signature_bytes).hexdigest(),
        hashlib.sha256(public_key_bytes).hexdigest(),
    )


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
    p.add_argument("--manifest", type=Path, help="canonical signed release manifest")
    p.add_argument("--manifest-signature", type=Path, help="detached Ed25519 manifest signature")
    p.add_argument("--release-public-key", type=Path, help="public key that verifies the release manifest")
    p.add_argument("--ttl-seconds", type=int, default=600)
    p.add_argument("--nonce", default=None, help="optional deterministic nonce for tests/audits")
    p.add_argument("--json", action="store_true", help="emit JSON with token, public_key, and payload")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.ttl_seconds <= 0 or args.ttl_seconds > 86400:
        print("eng_deploy_sign_approval.py: --ttl-seconds must be 1..86400", file=sys.stderr)
        return 64
    release_values = (
        args.target,
        args.artifact,
        args.manifest,
        args.manifest_signature,
        args.release_public_key,
    )
    if any(value is not None for value in release_values) and not all(
        value is not None for value in release_values
    ):
        print(
            "eng_deploy_sign_approval.py: --target, --artifact, --manifest, "
            "--manifest-signature, and --release-public-key are required together",
            file=sys.stderr,
        )
        return 64
    artifact_binding = None
    release_binding = None
    if args.artifact is not None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", args.target or ""):
            print("eng_deploy_sign_approval.py: --target has an unsafe value", file=sys.stderr)
            return 64
        try:
            artifact_binding = _artifact_binding(args.artifact)
            release_binding = _release_binding(
                manifest_path=args.manifest,
                signature_path=args.manifest_signature,
                public_key_path=args.release_public_key,
                commit=args.commit,
                artifact_basename=artifact_binding[0],
                artifact_sha256=artifact_binding[1],
            )
        except ValueError as exc:
            print(f"eng_deploy_sign_approval.py: invalid release material: {exc}", file=sys.stderr)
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
        assert release_binding is not None
        (
            manifest_basename,
            manifest_sha256,
            signature_basename,
            signature_sha256,
            release_public_key_sha256,
        ) = release_binding
        payload.update({
            "v": 3,
            "target": args.target,
            "artifact_basename": artifact_basename,
            "artifact_sha256": artifact_sha256,
            "manifest_basename": manifest_basename,
            "manifest_sha256": manifest_sha256,
            "signature_basename": signature_basename,
            "signature_sha256": signature_sha256,
            "release_public_key_sha256": release_public_key_sha256,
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
