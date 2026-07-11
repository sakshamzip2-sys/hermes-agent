from __future__ import annotations

import subprocess
from pathlib import Path

from tests.docker.conftest import _repo_source_id


def _run(*command: str, cwd: Path) -> None:
    result = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_repo_source_id_changes_for_dirty_docker_build_context(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    dockerfile = repo / "Dockerfile"
    dockerfile.write_text("FROM scratch\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    clean_source = _repo_source_id(str(repo))
    dockerfile.write_text("FROM scratch\nLABEL dirty=true\n", encoding="utf-8")
    dirty_source = _repo_source_id(str(repo))

    assert clean_source != dirty_source


def test_repo_source_id_changes_for_untracked_build_context_contents(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    dockerfile = repo / "Dockerfile"
    dockerfile.write_text("FROM scratch\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    extra = repo / "extra.txt"
    extra.write_text("first context contents\n", encoding="utf-8")
    first_source = _repo_source_id(str(repo))
    extra.write_text("second context contents\n", encoding="utf-8")
    second_source = _repo_source_id(str(repo))

    assert first_source != second_source
