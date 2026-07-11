from __future__ import annotations

import subprocess
from pathlib import Path

from tests.docker import conftest as docker_conftest
from tests.docker.conftest import _docker_context_digest, _repo_source_id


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


def test_repo_source_id_changes_for_gitignored_docker_context_contents(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    (repo / ".gitignore").write_text("config/mcporter.json\n", encoding="utf-8")
    (repo / ".dockerignore").write_text(".git\n.gitignore\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", ".gitignore", ".dockerignore", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    config = repo / "config"
    config.mkdir()
    mcporter = config / "mcporter.json"
    mcporter.write_text('{"dsn":"first"}\n', encoding="utf-8")
    first_source = _repo_source_id(str(repo))
    mcporter.write_text('{"dsn":"second"}\n', encoding="utf-8")
    second_source = _repo_source_id(str(repo))

    assert first_source != second_source


def test_repo_source_id_changes_for_gitignored_docker_context_mode(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    (repo / ".gitignore").write_text("config/mcporter.json\n", encoding="utf-8")
    (repo / ".dockerignore").write_text(".git\n.gitignore\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", ".gitignore", ".dockerignore", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    config = repo / "config"
    config.mkdir()
    mcporter = config / "mcporter.json"
    mcporter.write_text('{"dsn":"same"}\n', encoding="utf-8")
    mcporter.chmod(0o600)
    first_source = _repo_source_id(str(repo))
    mcporter.chmod(0o755)
    second_source = _repo_source_id(str(repo))

    assert first_source != second_source


def test_repo_source_id_changes_for_gitignored_empty_docker_context_dir(
    tmp_path: Path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    (repo / ".gitignore").write_text("config/\n", encoding="utf-8")
    (repo / ".dockerignore").write_text(".git\n.gitignore\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", ".gitignore", ".dockerignore", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    clean_source = _repo_source_id(str(repo))
    (repo / "config").mkdir()
    dirty_source = _repo_source_id(str(repo))

    assert clean_source != dirty_source


def test_docker_context_double_star_ignore_matches_root_and_nested_dirs(
    tmp_path: Path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    (repo / ".dockerignore").write_text("**/node_modules\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", ".dockerignore", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    root_modules = repo / "node_modules"
    nested_modules = repo / "pkg" / "node_modules"
    root_modules.mkdir()
    nested_modules.mkdir(parents=True)
    (root_modules / "root.txt").write_text("first root\n", encoding="utf-8")
    (nested_modules / "nested.txt").write_text("first nested\n", encoding="utf-8")
    first_source = _repo_source_id(str(repo))
    (root_modules / "root.txt").write_text("second root\n", encoding="utf-8")
    (nested_modules / "nested.txt").write_text("second nested\n", encoding="utf-8")
    second_source = _repo_source_id(str(repo))

    assert first_source == second_source


def test_docker_context_double_star_negation_reincludes_descendants(
    tmp_path: Path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    (repo / ".dockerignore").write_text("**\n!**/keep.txt\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", ".dockerignore", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    (repo / "ignored.txt").write_text("first ignored\n", encoding="utf-8")
    (repo / "keep.txt").write_text("first root keep\n", encoding="utf-8")
    nested = repo / "nested"
    nested.mkdir()
    (nested / "keep.txt").write_text("first nested keep\n", encoding="utf-8")
    first_source = _repo_source_id(str(repo))
    (repo / "ignored.txt").write_text("second ignored\n", encoding="utf-8")
    assert _repo_source_id(str(repo)) == first_source
    (repo / "keep.txt").write_text("second root keep\n", encoding="utf-8")
    second_source = _repo_source_id(str(repo))
    assert second_source != first_source
    (nested / "keep.txt").write_text("second nested keep\n", encoding="utf-8")
    assert _repo_source_id(str(repo)) != second_source


def test_docker_context_directory_only_pattern_does_not_ignore_same_named_file(
    tmp_path: Path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.name", "Docker Source Test", cwd=repo)
    _run("git", "config", "user.email", "docker-source@example.invalid", cwd=repo)
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    (repo / ".dockerignore").write_text("runtime/\n.git\n", encoding="utf-8")
    _run("git", "add", "Dockerfile", ".dockerignore", cwd=repo)
    _run("git", "commit", "-qm", "base", cwd=repo)

    runtime_file = repo / "runtime"
    runtime_file.write_text("first file\n", encoding="utf-8")
    first_source = _repo_source_id(str(repo))
    runtime_file.write_text("second file\n", encoding="utf-8")
    assert _repo_source_id(str(repo)) != first_source

    runtime_file.unlink()
    runtime_dir = repo / "runtime"
    runtime_dir.mkdir()
    (runtime_dir / "ignored.txt").write_text("first ignored\n", encoding="utf-8")
    ignored_source = _repo_source_id(str(repo))
    (runtime_dir / "ignored.txt").write_text("second ignored\n", encoding="utf-8")
    assert _repo_source_id(str(repo)) == ignored_source


def test_docker_context_digest_is_stable_for_walk_order(
    tmp_path: Path,
    monkeypatch,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    (repo / "a").mkdir()
    (repo / "b").mkdir()
    (repo / "a" / "one.txt").write_text("one\n", encoding="utf-8")
    (repo / "b" / "two.txt").write_text("two\n", encoding="utf-8")

    first_digest = _docker_context_digest(str(repo))
    real_walk = docker_conftest.os.walk

    def reversed_walk(root, topdown=True, followlinks=False):
        for current, dirs, files in real_walk(
            root,
            topdown=topdown,
            followlinks=followlinks,
        ):
            dirs[:] = list(reversed(dirs))
            yield current, dirs, list(reversed(files))

    monkeypatch.setattr(docker_conftest.os, "walk", reversed_walk)

    assert _docker_context_digest(str(repo)) == first_digest
