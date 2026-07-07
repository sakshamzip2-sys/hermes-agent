"""Regression: installer update should preserve package-lock edits.

Desktop/bootstrap installs update an existing managed checkout in place. Local
build steps often rewrite tracked ``package-lock.json`` without touching the
matching ``package.json``; treating that churn as a real local edit forces an
autostash and can abort the repository stage before the desktop comes back up.

Even when the edit looks like runtime churn, it can still be a legitimate local
change. The installer must preserve it through the normal autostash path instead
of silently resetting the file.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
INSTALL_PS1 = REPO_ROOT / "scripts" / "install.ps1"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs git and bash",
)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def _extract_install_sh_function(name: str) -> str:
    text = INSTALL_SH.read_text()
    match = re.search(rf"{name}\(\) \{{.*?\n\}}", text, re.DOTALL)
    assert match is not None, f"{name}() not found in install.sh"
    return match.group(0)


def _extract_install_sh_autostash_block() -> str:
    text = INSTALL_SH.read_text()
    match = re.search(
        r'local autostash_ref="".*?\n            fi\n',
        text,
        re.DOTALL,
    )
    assert match is not None, "autostash block not found in install.sh"
    return match.group(0)


@pytest.mark.live_system_guard_bypass
def test_install_sh_preserves_runtime_lockfile_churn_in_stash(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "hermes-agent"
    repo.mkdir()
    _git(repo, "init")
    (repo / "package.json").write_text('{"dependencies":{"a":"1"}}\n')
    (repo / "package-lock.json").write_text('{"lock":"old"}\n')
    _git(repo, "add", "package.json", "package-lock.json")
    _git(repo, "commit", "-m", "init")

    (repo / "package-lock.json").write_text('{"lock":"runtime-churn"}\n')

    script = (
        "set -e\n"
        'log_info() { echo "INFO: $*"; }\n'
        'INSTALL_DIR="$PWD"\n'
        f"{_extract_install_sh_function('discard_update_lockfile_churn')}\n"
        "run() {\n"
        f"{_extract_install_sh_autostash_block()}"
        "}\n"
        "run\n"
    )
    res = subprocess.run(
        ["bash", "-c", script], cwd=repo, capture_output=True, text=True
    )

    assert res.returncode == 0, res.stderr
    stash_list = _git(repo, "stash", "list").stdout.strip()
    assert stash_list
    assert (repo / "package-lock.json").read_text() == '{"lock":"old"}\n'
    assert "runtime-churn" in _git(repo, "stash", "show", "-p", "stash@{0}").stdout


def test_install_sh_lockfile_cleanup_is_non_destructive_before_status_probe() -> None:
    text = INSTALL_SH.read_text()
    idx_cleanup = text.index('discard_update_lockfile_churn "$INSTALL_DIR"')
    idx_status = text.index('if [ -n "$(git status --porcelain)" ]')
    idx_stash = text.index("git stash push --include-untracked")
    assert idx_cleanup < idx_status < idx_stash
    for name in ("discard_update_lockfile_churn", "restore_dirty_lockfiles"):
        function_text = _extract_install_sh_function(name)
        assert "git -C" not in function_text
        assert "checkout --" not in function_text


def test_install_ps1_lockfile_cleanup_is_non_destructive_before_status_probe() -> None:
    text = INSTALL_PS1.read_text()
    assert "function Discard-LockfileChurn" in text
    idx_cleanup = text.index("Discard-LockfileChurn $InstallDir")
    idx_status = text.index(
        "$statusOut = git -c windows.appendAtomically=false status --porcelain"
    )
    idx_stash = text.index("stash push --include-untracked")
    assert idx_cleanup < idx_status < idx_stash
    match = re.search(r"function Discard-LockfileChurn \{.*?\n\}", text, re.DOTALL)
    assert match is not None
    function_text = match.group(0)
    assert "checkout --" not in function_text
