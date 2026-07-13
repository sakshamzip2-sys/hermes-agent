from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
INSTALLER_PATH = ROOT / "scripts" / "eng_deploy_control_install.py"

SPEC = importlib.util.spec_from_file_location("eng_deploy_control_install", INSTALLER_PATH)
assert SPEC is not None and SPEC.loader is not None
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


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
        "scripts/eng_deploy.sh": b"#!/bin/sh\nexit 0\n",
        "scripts/eng_deploy_release.py": b"# release helper\n",
        "scripts/eng_release_manifest.py": b"# manifest helper\n",
        "scripts/eng_deploy_sign_approval.py": b"# approval signer\n",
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
