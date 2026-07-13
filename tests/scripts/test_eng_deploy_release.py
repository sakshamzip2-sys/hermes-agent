from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "scripts" / "eng_deploy_release.py"
DEPLOY_PATH = ROOT / "scripts" / "eng_deploy.sh"

SPEC = importlib.util.spec_from_file_location("eng_deploy_release", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def test_copy_pins_exact_digest_and_read_only_mode(tmp_path: Path) -> None:
    source = tmp_path / "candidate.whl"
    source.write_bytes(b"approved artifact")
    expected = hashlib.sha256(source.read_bytes()).hexdigest()
    destination = tmp_path / "pinned.whl"

    release._copy_approved_artifact(source, destination, expected)

    assert destination.read_bytes() == b"approved artifact"
    assert destination.stat().st_mode & 0o777 == 0o400


def test_copy_rejects_writable_or_changed_artifact(tmp_path: Path) -> None:
    source = tmp_path / "candidate.whl"
    source.write_bytes(b"artifact")
    source.chmod(0o666)
    expected = hashlib.sha256(source.read_bytes()).hexdigest()

    with pytest.raises(RuntimeError, match="ownership or mode"):
        release._copy_approved_artifact(source, tmp_path / "unsafe.whl", expected)

    source.chmod(0o600)
    with pytest.raises(RuntimeError, match="changed while it was pinned"):
        release._copy_approved_artifact(source, tmp_path / "changed.whl", "0" * 64)


def test_deployment_lock_is_exclusive_and_rejects_symlink(tmp_path: Path) -> None:
    lock = tmp_path / "deploy.lock"
    with release._deployment_lock(lock):
        with pytest.raises(BlockingIOError):
            with release._deployment_lock(lock):
                raise AssertionError("second deploy unexpectedly acquired the lock")

    target = tmp_path / "target.lock"
    target.touch(mode=0o600)
    link = tmp_path / "link.lock"
    link.symlink_to(target)
    with pytest.raises(OSError):
        with release._deployment_lock(link):
            raise AssertionError("symlink lock unexpectedly opened")


def test_atomic_link_switch_and_release_retention(tmp_path: Path) -> None:
    root = tmp_path / "releases"
    root.mkdir()
    releases = []
    for index in range(5):
        candidate = root / f"release-{index}"
        candidate.mkdir()
        os.utime(candidate, ns=(index + 1, index + 1))
        releases.append(candidate)

    current = tmp_path / "current"
    release._atomic_symlink(releases[0], current)
    release._atomic_symlink(releases[1], current)
    assert current.resolve() == releases[1]

    release._prune_releases(root, releases[1], keep=3)
    remaining = {item.name for item in root.iterdir()}
    assert remaining == {"release-1", "release-3", "release-4"}


def test_current_release_must_be_owned_and_inside_release_root(tmp_path: Path) -> None:
    root = tmp_path / "releases"
    root.mkdir()
    inside = root / "inside"
    inside.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    current = tmp_path / "current"

    release._atomic_symlink(inside, current)
    assert release._current_release(current, root) == inside

    release._atomic_symlink(outside, current)
    with pytest.raises(RuntimeError, match="escaped the release root"):
        release._current_release(current, root)


def test_signed_approval_token_is_not_passed_in_process_arguments() -> None:
    source = DEPLOY_PATH.read_text(encoding="utf-8")
    assert '3<<<"$APPROVAL_TOKEN"' in source
    assert '"$PYTHON_BIN" - "$APPROVAL_TOKEN"' not in source
    assert '"$PYTHON_BIN" - "${APPROVAL_TOKEN}"' not in source
