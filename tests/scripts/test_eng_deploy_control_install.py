from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Deploy controls require POSIX ownership and modes"
)

ROOT = Path(__file__).resolve().parents[2]
INSTALLER_PATH = ROOT / "scripts" / "eng_deploy_control_install.py"

SPEC = importlib.util.spec_from_file_location("eng_deploy_control_install", INSTALLER_PATH)
assert SPEC is not None and SPEC.loader is not None
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)
EUID = getattr(os, "geteuid", lambda: -1)()


def test_installs_versioned_read_only_control_bundle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
    )
    sources = {
        "scripts/eng_deploy": b"#!/bin/sh\nexit 0\n",
        "scripts/eng_deploy.sh": b"#!/bin/sh\nexit 0\n",
        "scripts/eng_deploy_release.py": b"# release helper\n",
        "scripts/eng_release_manifest.py": b"# manifest helper\n",
        "scripts/eng_deploy_sign_approval.py": b"# approval signer\n",
        "scripts/agent_install.sh": b"#!/bin/sh\nexit 0\n",
        "scripts/agent_factory_publish.py": b"# publication helper\n",
        "scripts/agent_factory_verify.sh": b"#!/bin/sh\nexit 0\n",
        "profile_templates/engineering-ops/factory-keys.yaml": b"read-only: []\n",
        "scripts/agent_factory_golden/using-your-skills.md": b"# Skills\n",
        "scripts/agent_factory_golden/self-evolution-loop.md": b"# Evolution\n",
    }
    for name, data in sources.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "control"], check=True)
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    versions = tmp_path / "versions"
    current = tmp_path / "control"

    release = installer.install_control(
        repo=repo,
        commit=commit,
        versions_root=versions,
        current_link=current,
    )

    assert current.resolve() == release
    assert release.stat().st_mode & 0o777 == 0o555
    manifest = json.loads((release / "control-manifest.json").read_text(encoding="ascii"))
    assert manifest["git_commit"] == commit
    for installed_name, (source_name, mode) in installer.CONTROL_FILES.items():
        path = release / installed_name
        assert path.read_bytes() == sources[source_name]
        assert path.stat().st_mode & 0o777 == mode
        assert manifest["files"][installed_name] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_install_ignores_git_replacement_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
    )
    for source in installer.CONTROL_FILES.values():
        path = repo / source[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("approved\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "approved"], check=True)
    approved = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    for source in installer.CONTROL_FILES.values():
        (repo / source[0]).write_text("substituted\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "substituted"], check=True)
    substituted = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "replace", approved, substituted], check=True)
    monkeypatch.setenv("GIT_DIR", os.fspath(tmp_path / "attacker-controlled-git-dir"))

    release = installer.install_control(
        repo=repo,
        commit=approved,
        versions_root=tmp_path / "versions",
        current_link=tmp_path / "control",
    )

    assert (release / "eng_deploy.sh").read_text(encoding="ascii") == "approved\n"


def test_rejects_symlink_and_writable_destination_ancestors(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink|unsafe"):
        installer._open_trusted_directory(linked, create=False)

    writable = tmp_path / "writable"
    writable.mkdir(mode=0o777)
    writable.chmod(0o777)
    with pytest.raises(ValueError, match="writable"):
        installer._open_trusted_directory(writable, create=False)


def test_rejects_destination_directory_owned_by_untrusted_uid() -> None:
    metadata = SimpleNamespace(st_mode=0o40755, st_uid=EUID + 1000)
    with pytest.raises(ValueError, match="owner"):
        installer._validate_directory_metadata(metadata, Path("/unsafe"))


@pytest.mark.skipif(EUID != 0, reason="requires root to create a foreign-owned path")
def test_rejects_actual_foreign_owned_destination(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    os.chown(foreign, 65534, 65534)
    try:
        with pytest.raises(ValueError, match="owner"):
            installer._open_trusted_directory(foreign, create=False)
    finally:
        os.chown(foreign, 0, 0)


def test_recovers_after_release_publication_before_link_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
    )
    for source in installer.CONTROL_FILES.values():
        path = repo / source[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{source[0]}\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "control"], check=True)
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    versions = tmp_path / "versions"
    current = tmp_path / "control"
    original_switch = installer._atomic_symlink_at

    def crash_before_switch(*_args, **_kwargs):
        raise RuntimeError("injected crash before current-link switch")

    monkeypatch.setattr(installer, "_atomic_symlink_at", crash_before_switch)
    with pytest.raises(RuntimeError, match="injected crash"):
        installer.install_control(
            repo=repo,
            commit=commit,
            versions_root=versions,
            current_link=current,
        )

    release = versions / commit
    assert release.is_dir()
    assert not current.exists()

    def crash_after_switch(*args, **kwargs):
        original_switch(*args, **kwargs)
        raise RuntimeError("injected crash after current-link switch")

    monkeypatch.setattr(installer, "_atomic_symlink_at", crash_after_switch)
    with pytest.raises(RuntimeError, match="injected crash after"):
        installer.install_control(
            repo=repo,
            commit=commit,
            versions_root=versions,
            current_link=current,
        )
    assert current.resolve() == release

    monkeypatch.setattr(installer, "_atomic_symlink_at", original_switch)
    recovered = installer.install_control(
        repo=repo,
        commit=commit,
        versions_root=versions,
        current_link=current,
    )
    assert recovered == release
    assert current.resolve() == release


def test_cli_rejects_modified_installer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([os.fspath(installer.GIT_BIN), "init", "-q", str(repo)], check=True)
    subprocess.run(
        [os.fspath(installer.GIT_BIN), "-C", str(repo), "config", "user.name", "Test"],
        check=True,
    )
    subprocess.run(
        [
            os.fspath(installer.GIT_BIN),
            "-C",
            str(repo),
            "config",
            "user.email",
            "test@example.com",
        ],
        check=True,
    )
    sources = {
        installer.INSTALLER_SOURCE: INSTALLER_PATH.read_bytes(),
        "scripts/eng_deploy": b"#!/bin/sh\nexit 0\n",
        "scripts/eng_deploy.sh": b"#!/bin/sh\nexit 0\n",
        "scripts/eng_deploy_release.py": b"# release helper\n",
        "scripts/eng_release_manifest.py": b"# manifest helper\n",
        "scripts/eng_deploy_sign_approval.py": b"# approval signer\n",
    }
    for name, data in sources.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    subprocess.run([os.fspath(installer.GIT_BIN), "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [os.fspath(installer.GIT_BIN), "-C", str(repo), "commit", "-qm", "control"],
        check=True,
    )
    commit = subprocess.run(
        [os.fspath(installer.GIT_BIN), "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    modified = tmp_path / "modified-installer.py"
    modified.write_bytes(INSTALLER_PATH.read_bytes() + b"\n# modified\n")
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            os.fspath(modified),
            "--repo",
            os.fspath(repo),
            "--commit",
            commit,
            "--versions-root",
            os.fspath(tmp_path / "versions"),
            "--current-link",
            os.fspath(tmp_path / "current"),
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "does not match the exact requested commit" in result.stderr
    assert not (tmp_path / "versions").exists()


def test_non_root_cli_rejects_unresolved_production_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(installer.os, "geteuid", lambda: 1000)
    alias = installer.DEFAULT_VERSIONS_ROOT / ".." / installer.DEFAULT_VERSIONS_ROOT.name

    with pytest.raises(SystemExit, match="requires root"):
        installer.main(
            [
                "--repo",
                ".",
                "--commit",
                "a" * 40,
                "--versions-root",
                os.fspath(alias),
                "--current-link",
                "/tmp/control-link",
            ]
        )


def test_production_path_match_keeps_final_symlink_identity(tmp_path: Path) -> None:
    release = tmp_path / "release"
    release.mkdir()
    expected = tmp_path / "current"
    expected.symlink_to(release, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(expected, target_is_directory=True)

    assert installer._targets_production_path(expected, expected)
    assert installer._targets_production_path(alias, expected)
