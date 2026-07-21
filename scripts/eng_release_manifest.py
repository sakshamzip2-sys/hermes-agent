#!/usr/bin/env python3
"""Create, sign, and verify an immutable Hermes release manifest."""

from __future__ import annotations

import argparse
import base64
import binascii
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


MANIFEST_NAME = "manifest.json"
SIGNATURE_NAME = "manifest.sig"
TREE_ALGORITHM = "sha256-path-type-mode-content-v4"
EXCLUDED_TREE_PATHS = frozenset({MANIFEST_NAME, SIGNATURE_NAME})
# Git rewrites these caches as a side effect of ordinary read-only commands
# (``status`` refreshes the index, fetches rewrite FETCH_HEAD), so a release
# that embeds an operator checkout drifts without its content ever changing.
# Only regenerable caches are listed: refs, objects and hooks stay digested, so
# planting a hook or rewriting history is still detected.
EXCLUDED_GIT_CACHE_PATHS = frozenset(
    {
        ("index",),
        ("FETCH_HEAD",),
        ("ORIG_HEAD",),
        ("COMMIT_EDITMSG",),
        ("gc.log",),
        ("config.lock",),
    }
)
OPENSSL = Path("/usr/bin/openssl")
PROFILE_SKILL_TREE_KEYS = frozenset(
    {
        *(f"engineering/skills/{name}" for name in (
            "eng-pipeline",
            "eng-plan",
            "eng-build",
            "eng-review",
            "eng-security",
            "eng-eval",
        )),
        *(f"engineering-ops/skills/{name}" for name in (
            "eng-deploy",
            "eng-monitor",
            "eng-incident",
        )),
    }
)
PROFILE_RUNTIME_FILE_KEYS = frozenset(
    {
        "engineering/runtime/eng_review_workflow",
        "engineering/runtime/eng_eval",
        "engineering/runtime/operator-root",
        "engineering/runtime/review-runtime.json",
    }
)
PROFILE_TREE_KEYS = PROFILE_SKILL_TREE_KEYS | PROFILE_RUNTIME_FILE_KEYS


class ManifestError(RuntimeError):
    """A release manifest or its bound runtime failed verification."""


class ReleaseIntegrityViolation(ManifestError):
    """A prepared release is structurally unavailable or unsafe."""


class ReleaseIntegrityMismatch(ReleaseIntegrityViolation):
    """A verified release artifact differs from its signed manifest."""


def _resolve_release_symlink(path: Path) -> Path:
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        raise ReleaseIntegrityViolation(
            f"release symlink target is unavailable: {path}"
        ) from None
    except RuntimeError:
        raise ReleaseIntegrityViolation(
            f"release symlink target is unsafe: {path}"
        ) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ReleaseIntegrityViolation(
                f"release symlink target is unsafe: {path}"
            ) from None
        raise


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_volatile_git_cache(relative: Path) -> bool:
    """True for git's regenerable per-checkout caches inside an embedded ``.git``."""
    parts = relative.parts
    if ".git" not in parts:
        return False
    tail = parts[parts.index(".git") + 1:]
    if tail[:1] == ("logs",):
        return True
    return tail in EXCLUDED_GIT_CACHE_PATHS


def _tree_records(root: Path) -> list[bytes]:
    root = root.resolve(strict=True)
    records: list[bytes] = []

    def symlink_content(path: Path) -> bytes:
        raw_target = os.fsencode(os.readlink(path))
        resolved = _resolve_release_symlink(path)
        target_metadata = resolved.lstat()
        if stat.S_ISREG(target_metadata.st_mode):
            target_kind = b"file"
            target_digest = sha256_file(resolved).encode("ascii")
        elif stat.S_ISDIR(target_metadata.st_mode) and resolved.is_relative_to(root):
            target_kind = b"internal-directory"
            target_digest = b""
        else:
            raise ReleaseIntegrityViolation(
                f"release symlink target is unsafe: {path}"
            )
        target_path = (
            resolved.relative_to(root).as_posix().encode("utf-8")
            if resolved.is_relative_to(root)
            else os.fsencode(resolved)
        )
        target_mode = f"{stat.S_IMODE(target_metadata.st_mode):04o}".encode("ascii")
        fields = (raw_target, target_path, target_kind, target_mode, target_digest)
        return b"".join(len(field).to_bytes(8, "big") + field for field in fields)

    def visit(path: Path, relative: Path) -> None:
        metadata = path.lstat()
        relative_text = relative.as_posix()
        if relative_text in EXCLUDED_TREE_PATHS:
            return
        if _is_volatile_git_cache(relative):
            return
        if stat.S_ISDIR(metadata.st_mode):
            for child in sorted(path.iterdir(), key=lambda item: os.fsencode(item.name)):
                visit(child, relative / child.name)
            return
        encoded_path = relative_text.encode("utf-8", errors="strict")
        mode = f"{stat.S_IMODE(metadata.st_mode):04o}".encode("ascii")
        if stat.S_ISREG(metadata.st_mode):
            content = sha256_file(path).encode("ascii")
            kind = b"file"
        elif stat.S_ISLNK(metadata.st_mode):
            content = symlink_content(path)
            kind = b"symlink"
        else:
            raise ReleaseIntegrityViolation(
                f"unsupported release tree entry: {relative_text}"
            )
        fields = (kind, encoded_path, mode, content)
        records.append(b"".join(len(field).to_bytes(8, "big") + field for field in fields))

    for child in sorted(root.iterdir(), key=lambda item: os.fsencode(item.name)):
        visit(child, Path(child.name))
    return records


def tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for record in _tree_records(root):
        digest.update(len(record).to_bytes(8, "big"))
        digest.update(record)
    return digest.hexdigest()


def path_sha256(path: Path) -> str:
    metadata = path.lstat()
    if stat.S_ISREG(metadata.st_mode):
        return sha256_file(path)
    if stat.S_ISDIR(metadata.st_mode):
        return tree_sha256(path)
    raise ReleaseIntegrityViolation(
        f"runtime config must be a regular file or directory: {path}"
    )


def canonical_bytes(payload: dict[str, Any]) -> bytes:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("ascii")


def write_manifest(path: Path, payload: dict[str, Any]) -> None:
    data = canonical_bytes(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o444)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _load_private_key(path: Path, passphrase_env: str | None):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    password = None
    if passphrase_env:
        value = os.environ.get(passphrase_env)
        if value is None:
            raise ManifestError(f"passphrase env var is not set: {passphrase_env}")
        password = value.encode("utf-8")
    key = serialization.load_pem_private_key(path.read_bytes(), password=password)
    if not isinstance(key, Ed25519PrivateKey):
        raise ManifestError("release manifest private key must be Ed25519")
    return key


def _load_public_key(path: Path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = serialization.load_pem_public_key(path.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise ManifestError("release manifest public key must be Ed25519")
    return key


def _der_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    if offset + 2 > len(data):
        raise ManifestError("release manifest public key has invalid DER")
    tag = data[offset]
    length = data[offset + 1]
    cursor = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or cursor + count > len(data):
            raise ManifestError("release manifest public key has invalid DER")
        length = int.from_bytes(data[cursor : cursor + count], "big")
        cursor += count
    end = cursor + length
    if end > len(data):
        raise ManifestError("release manifest public key has invalid DER")
    return tag, data[cursor:end], end


def _assert_ed25519_public_key(path: Path) -> None:
    raw = path.read_bytes()
    match = re.fullmatch(
        rb"-----BEGIN PUBLIC KEY-----\r?\n"
        rb"([A-Za-z0-9+/=\r\n]+)"
        rb"-----END PUBLIC KEY-----\r?\n?",
        raw,
    )
    if match is None:
        raise ManifestError("release manifest public key must be Ed25519")
    try:
        der = base64.b64decode(re.sub(rb"\s+", b"", match.group(1)), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ManifestError("release manifest public key must be Ed25519") from exc
    outer_tag, outer, outer_end = _der_tlv(der, 0)
    algorithm_tag, algorithm, algorithm_end = _der_tlv(outer, 0)
    oid_tag, oid, oid_end = _der_tlv(algorithm, 0)
    key_tag, key_value, key_end = _der_tlv(outer, algorithm_end)
    if (
        outer_tag != 0x30
        or outer_end != len(der)
        or algorithm_tag != 0x30
        or oid_tag != 0x06
        or oid != b"\x2b\x65\x70"
        or oid_end != len(algorithm)
        or key_tag != 0x03
        or len(key_value) != 33
        or key_value[0] != 0
        or key_end != len(outer)
    ):
        raise ManifestError("release manifest public key must be Ed25519")


def verify_manifest_signature(
    manifest_path: Path, signature_path: Path, public_key_path: Path
) -> None:
    # OpenSSL performs the detached verification, but it accepts several public
    # key algorithms. Enforce the release contract before invoking it.
    _assert_ed25519_public_key(public_key_path)
    if not OPENSSL.is_file():
        raise ManifestError(f"required OpenSSL verifier is unavailable: {OPENSSL}")
    result = subprocess.run(
        [
            os.fspath(OPENSSL),
            "pkeyutl",
            "-verify",
            "-pubin",
            "-inkey",
            os.fspath(public_key_path),
            "-rawin",
            "-in",
            os.fspath(manifest_path),
            "-sigfile",
            os.fspath(signature_path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode != 0:
        raise ManifestError("release manifest signature is invalid")


def sign_manifest(
    manifest_path: Path,
    signature_path: Path,
    private_key_path: Path,
    *,
    passphrase_env: str | None = None,
) -> None:
    key = _load_private_key(private_key_path, passphrase_env)
    signature = key.sign(manifest_path.read_bytes())
    fd = os.open(signature_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    try:
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(signature)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.close(fd)


def _read_canonical_bytes(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError("manifest is not valid ASCII JSON") from exc
    if not isinstance(payload, dict) or canonical_bytes(payload) != raw:
        raise ManifestError("manifest is not canonical JSON")
    return payload


def _read_canonical_manifest(path: Path) -> dict[str, Any]:
    return _read_canonical_bytes(path.read_bytes())


def _validate_payload(payload: dict[str, Any]) -> None:
    required_strings = {
        "release_tag",
        "git_commit",
        "artifact_basename",
        "wheel_sha256",
        "tree_sha256",
        "tree_algorithm",
        "launcher_sha256",
        "verifier_sha256",
        "unit_sha256",
        "python_executable_sha256",
        "python_version",
        "rollback_reason",
        "db_backup_ref",
        "created_at",
    }
    if payload.get("schema_version") != 1:
        raise ManifestError("unsupported manifest schema")
    if any(not isinstance(payload.get(key), str) or not payload[key] for key in required_strings):
        raise ManifestError("manifest has missing or invalid string fields")
    if payload.get("tree_algorithm") != TREE_ALGORITHM:
        raise ManifestError("unsupported release tree algorithm")
    if not re.fullmatch(r"[0-9a-f]{40}", payload["git_commit"]):
        raise ManifestError("manifest Git commit is invalid")
    for key in (
        "wheel_sha256",
        "tree_sha256",
        "launcher_sha256",
        "verifier_sha256",
        "unit_sha256",
        "python_executable_sha256",
    ):
        if not re.fullmatch(r"[0-9a-f]{64}", payload[key]):
            raise ManifestError(f"manifest {key} is invalid")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.whl", payload["artifact_basename"]):
        raise ManifestError("manifest artifact basename is invalid")
    if not isinstance(payload.get("rollback_safe"), bool):
        raise ManifestError("manifest rollback_safe must be boolean")
    configs = payload.get("runtime_config_digests")
    if not isinstance(configs, dict) or not configs:
        raise ManifestError("manifest must bind at least one runtime config")
    for path, digest in configs.items():
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ManifestError("manifest runtime config path must be absolute")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ManifestError("manifest runtime config digest is invalid")
    profile_trees = payload.get("profile_tree_digests")
    if not isinstance(profile_trees, dict) or set(profile_trees) != PROFILE_TREE_KEYS:
        raise ManifestError("manifest profile tree set is incomplete")
    for relative, digest in profile_trees.items():
        if not isinstance(relative, str) or relative.startswith("/") or ".." in Path(relative).parts:
            raise ManifestError("manifest profile tree path is invalid")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ManifestError("manifest profile tree digest is invalid")


def create_manifest(
    *,
    release: Path,
    release_tag: str,
    git_commit: str,
    artifact: Path,
    launcher: Path,
    verifier: Path,
    unit: Path,
    runtime_configs: list[Path],
    profile_trees: dict[str, Path],
    python_version: str,
    rollback_safe: bool,
    rollback_reason: str,
    db_backup_ref: str,
    created_at: str,
) -> dict[str, Any]:
    if not runtime_configs:
        raise ManifestError("at least one runtime config is required")
    if set(profile_trees) != PROFILE_TREE_KEYS:
        raise ManifestError("all controlled profile trees are required")
    payload: dict[str, Any] = {
        "schema_version": 1,
        "release_tag": release_tag,
        "git_commit": git_commit,
        "artifact_basename": artifact.name,
        "wheel_sha256": sha256_file(artifact),
        "tree_sha256": tree_sha256(release),
        "tree_algorithm": TREE_ALGORITHM,
        "runtime_config_digests": {
            os.fspath(path.resolve(strict=True)): path_sha256(path)
            for path in sorted(runtime_configs, key=lambda item: os.fsencode(item))
        },
        "profile_tree_digests": {
            relative: path_sha256(profile_trees[relative])
            for relative in sorted(profile_trees)
        },
        "launcher_sha256": sha256_file(launcher),
        "verifier_sha256": sha256_file(verifier),
        "unit_sha256": sha256_file(unit),
        "python_executable_sha256": sha256_file(release / "bin" / "python"),
        "python_version": python_version,
        "rollback_safe": rollback_safe,
        "rollback_reason": rollback_reason,
        "db_backup_ref": db_backup_ref,
        "created_at": created_at,
    }
    _validate_payload(payload)
    return payload


def verify_release(
    *,
    release: Path,
    manifest_path: Path,
    signature_path: Path,
    public_key_path: Path,
    launcher: Path,
    verifier: Path,
    unit: Path,
) -> dict[str, Any]:
    try:
        payload = _read_canonical_manifest(manifest_path)
        _validate_payload(payload)
    except FileNotFoundError as exc:
        raise ReleaseIntegrityViolation("release manifest is unavailable") from exc
    except ManifestError as exc:
        raise ReleaseIntegrityViolation(str(exc)) from exc
    try:
        verify_manifest_signature(manifest_path, signature_path, public_key_path)
    except FileNotFoundError as exc:
        raise ReleaseIntegrityViolation(
            "release manifest signature material is unavailable"
        ) from exc
    except (ValueError, ManifestError) as exc:
        raise ReleaseIntegrityViolation(
            "release manifest signature is invalid"
        ) from exc
    try:
        actual_tree = tree_sha256(release)
    except FileNotFoundError as exc:
        raise ReleaseIntegrityViolation("release tree is unavailable") from exc
    if actual_tree != payload["tree_sha256"]:
        raise ReleaseIntegrityMismatch("release tree digest mismatch")
    python = release / "bin" / "python"
    if not python.exists() or sha256_file(python) != payload["python_executable_sha256"]:
        raise ReleaseIntegrityMismatch("release Python executable digest mismatch")
    artifact = release / "artifact" / payload["artifact_basename"]
    if not artifact.is_file() or sha256_file(artifact) != payload["wheel_sha256"]:
        raise ReleaseIntegrityMismatch("release wheel digest mismatch")
    controls = {
        "launcher_sha256": launcher,
        "verifier_sha256": verifier,
        "unit_sha256": unit,
    }
    for field, path in controls.items():
        if not path.is_file() or sha256_file(path) != payload[field]:
            raise ReleaseIntegrityMismatch(
                f"release control digest mismatch: {field}"
            )
    for config_name, expected in payload["runtime_config_digests"].items():
        config = Path(config_name)
        try:
            actual = path_sha256(config)
        except FileNotFoundError as exc:
            raise ReleaseIntegrityViolation(
                f"runtime config is unavailable: {config_name}"
            ) from exc
        except ReleaseIntegrityViolation:
            raise
        if actual != expected:
            raise ReleaseIntegrityMismatch(
                f"runtime config digest mismatch: {config_name}"
            )
    for relative, expected in payload["profile_tree_digests"].items():
        profile_tree = release / "profile-control" / relative
        try:
            actual = path_sha256(profile_tree)
        except FileNotFoundError as exc:
            raise ReleaseIntegrityViolation(
                f"profile tree is unavailable: {relative}"
            ) from exc
        except ReleaseIntegrityViolation:
            raise
        if actual != expected:
            raise ReleaseIntegrityMismatch(
                f"profile tree digest mismatch: {relative}"
            )
    return payload


def assert_secure_runtime_paths(
    *,
    release: Path,
    manifest_path: Path,
    signature_path: Path,
    public_key_path: Path,
    launcher: Path,
    verifier: Path,
    unit: Path,
) -> None:
    expected_uid = os.geteuid()  # windows-footgun: ok - POSIX release activation
    release_root = release.resolve(strict=True)
    for path in (release, *release.rglob("*")):
        metadata = path.lstat()
        if metadata.st_uid != expected_uid:
            raise ReleaseIntegrityViolation(
                f"release entry has unsafe owner: {path}"
            )
        if stat.S_ISLNK(metadata.st_mode):
            resolved = _resolve_release_symlink(path)
            target = resolved.lstat()
            if not resolved.is_relative_to(release_root):
                if (
                    not stat.S_ISREG(target.st_mode)
                    or target.st_uid != expected_uid
                    or target.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                ):
                    raise ReleaseIntegrityViolation(
                        f"external release symlink target is unsafe: {path}"
                    )
                current = resolved.parent
                while True:
                    ancestor = current.lstat()
                    if (
                        not stat.S_ISDIR(ancestor.st_mode)
                        or ancestor.st_uid != expected_uid
                        or ancestor.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                    ):
                        raise ReleaseIntegrityViolation(
                            f"external release symlink ancestor is unsafe: {path}"
                        )
                    if current == current.parent:
                        break
                    current = current.parent
        elif metadata.st_mode & 0o222:
            raise ReleaseIntegrityViolation(f"release entry is writable: {path}")
    for path in (manifest_path, signature_path, public_key_path, launcher, verifier, unit):
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != expected_uid:
            raise ReleaseIntegrityViolation(
                f"release control has unsafe type or owner: {path}"
            )
        if metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ReleaseIntegrityViolation(
                f"release control is group/world writable: {path}"
            )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    sign = subparsers.add_parser("sign", help="sign one canonical manifest")
    sign.add_argument("--manifest", required=True, type=Path)
    sign.add_argument("--signature", required=True, type=Path)
    sign.add_argument("--private-key", required=True, type=Path)
    sign.add_argument("--private-key-passphrase-env")

    verify = subparsers.add_parser("verify", help="verify a signed runtime release")
    verify.add_argument("--release", required=True, type=Path)
    verify.add_argument("--manifest", required=True, type=Path)
    verify.add_argument("--signature", required=True, type=Path)
    verify.add_argument("--public-key", required=True, type=Path)
    verify.add_argument("--launcher", required=True, type=Path)
    verify.add_argument("--verifier", required=True, type=Path)
    verify.add_argument("--unit", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "sign":
            sign_manifest(
                args.manifest,
                args.signature,
                args.private_key,
                passphrase_env=args.private_key_passphrase_env,
            )
            print(f"release-manifest: SIGNED sha256={sha256_file(args.manifest)}")
            return 0
        payload = verify_release(
            release=args.release,
            manifest_path=args.manifest,
            signature_path=args.signature,
            public_key_path=args.public_key,
            launcher=args.launcher,
            verifier=args.verifier,
            unit=args.unit,
        )
        assert_secure_runtime_paths(
            release=args.release,
            manifest_path=args.manifest,
            signature_path=args.signature,
            public_key_path=args.public_key,
            launcher=args.launcher,
            verifier=args.verifier,
            unit=args.unit,
        )
    except (ManifestError, OSError, ValueError) as exc:
        print(f"release-manifest: REFUSE: {exc}", file=sys.stderr)
        return 77
    print(
        "release-manifest: VERIFIED "
        f"commit={payload['git_commit']} tree_sha256={payload['tree_sha256']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
