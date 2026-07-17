"""Focused durability and path-safety tests for the agent factory publisher."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="agent factory publication is POSIX-only"
)


REPO = Path(__file__).resolve().parents[1]
PUBLISHER_PATH = REPO / "scripts" / "agent_factory_publish.py"
SPEC = importlib.util.spec_from_file_location("agent_factory_publish", PUBLISHER_PATH)
assert SPEC is not None and SPEC.loader is not None
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    return home


def _publication(
    tmp_path: Path,
    home: Path,
    *,
    marker: str,
    action: str = "install",
) -> argparse.Namespace:
    staged = tmp_path / f"staged-{marker}"
    staged.mkdir()
    paths: dict[str, Path] = {}
    for name in ("cli", "gateway", "skills"):
        path = staged / name
        path.mkdir()
        (path / "payload.txt").write_text(marker + "\n", encoding="utf-8")
        paths[name] = path
    card = staged / "card.md"
    card.write_text(f"# {marker}\n", encoding="utf-8")
    return argparse.Namespace(
        action=action,
        home=str(home),
        slug="publisher-test",
        cli=str(paths["cli"]),
        gateway=str(paths["gateway"]),
        skills=str(paths["skills"]),
        card=str(card),
        content_hash="sha256:" + marker * 64,
        approval_task=f"approval-{marker}",
        installed_at=f"2026-07-17T00:00:0{marker}Z",
        sandbox=True,
    )


def _active_state(home: Path) -> tuple[str, dict[str, object]]:
    release_root = home / "agent-releases" / "publisher-test"
    target = os.readlink(release_root / "current")
    entry = json.loads(
        (release_root / target / "manifest-entry.json").read_text(encoding="utf-8")
    )
    return target, entry


def test_write_json_atomic_retries_short_os_write_calls(tmp_path, monkeypatch):
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    destination = directory / "value.json"
    real_write = os.write
    calls = 0

    def short_write(descriptor: int, payload: bytes) -> int:
        nonlocal calls
        calls += 1
        return real_write(descriptor, payload[:3])

    monkeypatch.setattr(publisher.os, "write", short_write)
    publisher.write_json_atomic(destination, {"complete": True})

    assert calls > 1
    assert json.loads(destination.read_text(encoding="utf-8")) == {"complete": True}


def test_completed_manifest_is_validated_before_current_switch(tmp_path, monkeypatch):
    home = _home(tmp_path)
    initial = _publication(tmp_path, home, marker="a")
    publisher.publish(initial)
    old_target, old_entry = _active_state(home)
    old_index = (home / "agents" / ".factory-manifest.json").read_bytes()
    real_write_json = publisher._write_json_atomic_at

    def write_invalid_manifest(
        parent_fd: int, name: str, value: object, mode: int = 0o600
    ) -> None:
        if name == "manifest-entry.json":
            value = {"content_hash": initial.content_hash}
        real_write_json(parent_fd, name, value, mode)

    monkeypatch.setattr(publisher, "_write_json_atomic_at", write_invalid_manifest)
    update = _publication(tmp_path, home, marker="b", action="update")

    with pytest.raises(SystemExit, match="invalid schema"):
        publisher.publish(update)

    assert _active_state(home) == (old_target, old_entry)
    assert (home / "agents" / ".factory-manifest.json").read_bytes() == old_index
    assert not (home / ".agent-factory" / publisher.TRANSACTION_NAME).exists()


def test_staged_input_symlink_is_rejected_without_dereference(tmp_path):
    home = _home(tmp_path)
    publication = _publication(tmp_path, home, marker="a")
    secret = tmp_path / "secret"
    secret.write_text("must not be copied\n", encoding="utf-8")
    Path(publication.cli, "linked-secret").symlink_to(secret)

    with pytest.raises(SystemExit, match="contains a symlink"):
        publisher.publish(publication)

    release_root = home / "agent-releases" / "publisher-test"
    assert not (release_root / "current").exists()
    assert not (home / "agents" / ".factory-manifest.json").exists()


def test_copy_release_preserves_path_based_helper_api(tmp_path):
    home = _home(tmp_path)
    publication = _publication(tmp_path, home, marker="a")
    release_root = home / "agent-releases" / publication.slug
    release_root.mkdir(parents=True, mode=0o700)

    release, entry = publisher.copy_release(publication, release_root)

    assert release.parent == release_root
    assert release.is_dir()
    assert entry["content_hash"] == publication.content_hash
    assert publisher.read_manifest_entry(release / "manifest-entry.json") == entry


def test_fsync_directory_rejects_symlink(tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)

    with pytest.raises(OSError):
        publisher.fsync_directory(link)


@pytest.mark.parametrize(
    "failpoint", ["after_transaction", "after_index", "after_current"]
)
def test_pending_publish_rolls_forward_after_each_durable_boundary(
    tmp_path, monkeypatch, failpoint
):
    home = _home(tmp_path)
    publisher.publish(_publication(tmp_path, home, marker="a"))
    update = _publication(tmp_path, home, marker="b", action="update")

    def fail_at(name: str) -> None:
        if name == failpoint:
            raise RuntimeError(f"simulated crash at {name}")

    monkeypatch.setattr(publisher, "_fault_injection_point", fail_at)
    with pytest.raises(RuntimeError, match="simulated crash"):
        publisher.publish(update)

    state_root = home / ".agent-factory"
    assert (state_root / publisher.TRANSACTION_NAME).is_file()
    monkeypatch.setattr(publisher, "_fault_injection_point", lambda _name: None)
    publisher.recover_pending_transaction(home, state_root)

    target, entry = _active_state(home)
    index = json.loads(
        (home / "agents" / ".factory-manifest.json").read_text(encoding="utf-8")
    )
    assert entry["content_hash"] == update.content_hash
    assert index["publisher-test"] == entry
    assert not (state_root / publisher.TRANSACTION_NAME).exists()
    release_root = home / "agent-releases" / "publisher-test"
    assert {child.name for child in release_root.iterdir()} == {"current", target}


@pytest.mark.parametrize(
    "failpoint", ["after_transaction", "after_index", "after_current"]
)
def test_pending_revoke_rolls_forward_after_each_durable_boundary(
    tmp_path, monkeypatch, failpoint
):
    home = _home(tmp_path)
    installed = _publication(tmp_path, home, marker="a")
    publisher.publish(installed)
    revoke = argparse.Namespace(
        action="revoke",
        home=str(home),
        slug=installed.slug,
    )

    def fail_at(name: str) -> None:
        if name == failpoint:
            raise RuntimeError(f"simulated crash at {name}")

    monkeypatch.setattr(publisher, "_fault_injection_point", fail_at)
    with pytest.raises(RuntimeError, match="simulated crash"):
        publisher.publish(revoke)

    state_root = home / ".agent-factory"
    assert (state_root / publisher.TRANSACTION_NAME).is_file()
    if failpoint in {"after_current", "after_index"}:
        assert not (home / "agent-releases" / installed.slug / "current").exists()
    monkeypatch.setattr(publisher, "_fault_injection_point", lambda _name: None)
    publisher.recover_pending_transaction(home, state_root)

    index = json.loads(
        (home / "agents" / ".factory-manifest.json").read_text(encoding="utf-8")
    )
    assert installed.slug not in index
    assert not (home / "agent-releases" / installed.slug).exists()
    assert not (state_root / publisher.TRANSACTION_NAME).exists()
    for destination, _target in publisher.public_links(home, installed.slug):
        assert not os.path.lexists(destination)


def test_symlinked_release_ancestor_is_rejected_before_outside_mutation(tmp_path):
    home = _home(tmp_path)
    attacker = tmp_path / "attacker"
    attacker.mkdir(mode=0o700)
    (home / "agent-releases").symlink_to(attacker, target_is_directory=True)
    publication = _publication(tmp_path, home, marker="a")

    with pytest.raises(SystemExit, match="unsafe publication directory"):
        publisher.publish(publication)

    assert list(attacker.iterdir()) == []


@pytest.mark.parametrize("replacement_kind", ["symlink", "directory"])
def test_swapped_public_link_ancestor_fails_closed_without_redirected_mutation(
    tmp_path, monkeypatch, replacement_kind
):
    home = _home(tmp_path)
    publication = _publication(tmp_path, home, marker="a")
    attacker = tmp_path / "attacker"
    attacker.mkdir(mode=0o700)
    (attacker / "sentinel").write_text("outside\n", encoding="utf-8")
    original = home / "profiles"
    displaced = home / "profiles.displaced"

    def swap_at_boundary(name: str) -> None:
        if name != "before_public_links":
            return
        original.rename(displaced)
        if replacement_kind == "symlink":
            original.symlink_to(attacker, target_is_directory=True)
        else:
            attacker.rename(original)

    monkeypatch.setattr(publisher, "_fault_injection_point", swap_at_boundary)

    with pytest.raises(SystemExit, match="changed during publication"):
        publisher.publish(publication)

    replacement = attacker if replacement_kind == "symlink" else original
    assert {child.name for child in replacement.iterdir()} == {"sentinel"}
    assert not (replacement / publication.slug).exists()


def test_swapped_release_ancestor_fails_closed_before_release_commit(
    tmp_path, monkeypatch
):
    home = _home(tmp_path)
    publication = _publication(tmp_path, home, marker="a")
    attacker = tmp_path / "attacker"
    attacker.mkdir(mode=0o700)
    (attacker / "sentinel").write_text("outside\n", encoding="utf-8")
    releases = home / "agent-releases"
    displaced = home / "agent-releases.displaced"

    def swap_at_boundary(name: str) -> None:
        if name != "before_release_commit":
            return
        releases.rename(displaced)
        releases.symlink_to(attacker, target_is_directory=True)

    monkeypatch.setattr(publisher, "_fault_injection_point", swap_at_boundary)

    with pytest.raises(SystemExit, match="changed during publication"):
        publisher.publish(publication)

    assert {child.name for child in attacker.iterdir()} == {"sentinel"}
    assert not (attacker / publication.slug).exists()
