#!/usr/bin/env python3
"""Install the deploy control plane from one exact Git commit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


DEFAULT_VERSIONS_ROOT = Path("/opt/opencomputer/deploy-controls")
DEFAULT_CURRENT_LINK = Path("/opt/opencomputer/deploy-control")
INSTALLER_SOURCE = "scripts/eng_deploy_control_install.py"
GIT_BIN = Path("/usr/bin/git")
CONTROL_FILES = {
    "eng_deploy.sh": ("scripts/eng_deploy.sh", 0o555),
    "eng_deploy_release.py": ("scripts/eng_deploy_release.py", 0o444),
    "eng_release_manifest.py": ("scripts/eng_release_manifest.py", 0o444),
    "eng_deploy_sign_approval.py": ("scripts/eng_deploy_sign_approval.py", 0o444),
}


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL, **kwargs)


def _git_bytes(repo: Path, commit: str, source: str) -> bytes:
    return _run(
        [os.fspath(GIT_BIN), "-C", os.fspath(repo), "show", f"{commit}:{source}"],
        capture_output=True,
    ).stdout


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_running_installer(repo: Path, commit: str) -> None:
    if not sys.flags.isolated:
        raise ValueError("installer must run with isolated Python (-I)")
    running = Path(__file__).resolve(strict=True).read_bytes()
    committed = _git_bytes(repo, commit, INSTALLER_SOURCE)
    if running != committed:
        raise ValueError("running installer does not match the exact requested commit")


def _atomic_symlink(target: Path, link: Path) -> None:
    temporary = link.with_name(f".{link.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    os.symlink(target, temporary)
    os.replace(temporary, link)


def install_control(
    *, repo: Path, commit: str, versions_root: Path, current_link: Path
) -> Path:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("commit must be a full lowercase Git SHA")
    repo = repo.resolve(strict=True)
    observed = _run(
        [
            os.fspath(GIT_BIN),
            "-C",
            os.fspath(repo),
            "rev-parse",
            f"{commit}^{{commit}}",
        ],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if observed != commit:
        raise ValueError("commit did not resolve exactly")
    files = {
        name: (source, mode, _git_bytes(repo, commit, source))
        for name, (source, mode) in CONTROL_FILES.items()
    }
    release = versions_root / commit
    versions_root.mkdir(parents=True, exist_ok=True, mode=0o755)
    if release.exists():
        raise ValueError("control version is already installed")
    with tempfile.TemporaryDirectory(prefix=f".{commit}.", dir=versions_root) as temp:
        prepared = Path(temp)
        hashes: dict[str, str] = {}
        for name, (_source, mode, data) in files.items():
            destination = prepared / name
            destination.write_bytes(data)
            os.chmod(destination, mode)
            hashes[name] = _sha256(data)
        manifest = {
            "schema_version": 1,
            "git_commit": commit,
            "files": hashes,
        }
        manifest_path = prepared / "control-manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="ascii",
        )
        os.chmod(manifest_path, 0o444)
        for path in prepared.iterdir():
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
                raise RuntimeError(f"unsafe prepared control file: {path}")
            if metadata.st_mode & 0o022:
                raise RuntimeError(f"writable prepared control file: {path}")
        os.chmod(prepared, 0o555)
        os.replace(prepared, release)
    current_link.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    _atomic_symlink(release, current_link)
    return release


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--versions-root", default=DEFAULT_VERSIONS_ROOT, type=Path)
    parser.add_argument("--current-link", default=DEFAULT_CURRENT_LINK, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if os.geteuid() != 0 and (
        args.versions_root == DEFAULT_VERSIONS_ROOT
        or args.current_link == DEFAULT_CURRENT_LINK
    ):
        raise SystemExit("deploy-control: production installation requires root")
    try:
        _verify_running_installer(args.repo.resolve(strict=True), args.commit)
        release = install_control(
            repo=args.repo,
            commit=args.commit,
            versions_root=args.versions_root,
            current_link=args.current_link,
        )
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"deploy-control: install failed: {exc}", file=sys.stderr)
        return 1
    print(f"deploy-control: INSTALLED commit={args.commit} path={release}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
