from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


def _test_effective_uid() -> int:
    getter = getattr(os, "geteuid", None)
    return int(getter()) if getter is not None else -1


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Release activation requires POSIX process controls"
)
requires_root_activation = pytest.mark.skipif(
    _test_effective_uid() != 0,
    reason="Production crash recovery replaces sealed root-owned profile trees",
)

ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "scripts" / "eng_deploy_release.py"
DEPLOY_PATH = ROOT / "scripts" / "eng_deploy.sh"

SPEC = importlib.util.spec_from_file_location("eng_deploy_release", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8642/health",
        "http://localhost:8642/health",
        "http://[::1]:8642/health",
    ],
)
def test_health_url_accepts_only_exact_loopback_targets(url: str) -> None:
    release._validate_health_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8642@attacker.example/health",
        "http://127.0.0.1:8642@attacker.example/health",
        "http://attacker.example:8642/health",
        "https://127.0.0.1:8642/health",
        "http://127.0.0.1:9999/health",
        "http://127.0.0.1:8642/not-health",
        "http://127.0.0.1:8642/health?redirect=1",
        "http://127.0.0.1:8642/health#fragment",
    ],
)
def test_health_url_rejects_userinfo_off_host_and_non_exact_targets(url: str) -> None:
    with pytest.raises(SystemExit, match="exact loopback HTTP"):
        release._validate_health_url(url)


def test_health_reader_uses_fixed_no_proxy_opener(monkeypatch) -> None:
    class Response:
        status = 200

        def geturl(self):
            return "http://127.0.0.1:8642/health"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"status":"ok"}'

    calls = []

    class Opener:
        def open(self, url, *, timeout):
            calls.append((url, timeout))
            return Response()

    monkeypatch.setattr(release, "_NO_PROXY_OPENER", Opener())
    monkeypatch.setenv("HTTP_PROXY", "http://attacker.example:8080")

    assert release._read_health("http://127.0.0.1:8642/health") == (
        200,
        {"status": "ok"},
    )
    assert calls == [("http://127.0.0.1:8642/health", 10)]


def test_main_rejects_all_caller_selected_production_activation_paths(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(release, "_effective_uid", lambda: 0)
    base = dict(
        command="activate",
        public_key=release.DEFAULT_PUBLIC_KEY,
        systemctl="/usr/bin/systemctl",
        release_root=release.DEFAULT_RELEASE_ROOT,
        lock_path=release.DEFAULT_LOCK,
        current_link=release.DEFAULT_CURRENT_LINK,
        previous_link=release.DEFAULT_PREVIOUS_LINK,
        launcher_install=release.DEFAULT_LAUNCHER_INSTALL,
        verifier_install=release.DEFAULT_VERIFIER_INSTALL,
        unit_install=release.DEFAULT_UNIT_INSTALL,
        ledger_root=release.DEFAULT_LEDGER_ROOT,
        lazy_install_root=release.DEFAULT_LAZY_INSTALL_ROOT,
        service=release.DEFAULT_SERVICE,
        health_url=release.DEFAULT_HEALTH_URL,
    )
    mutations = {
        "release_root": tmp_path / "release-root",
        "lock_path": tmp_path / "lock",
        "public_key": tmp_path / "key",
        "current_link": tmp_path / "current",
        "previous_link": tmp_path / "previous",
        "launcher_install": tmp_path / "launcher",
        "verifier_install": tmp_path / "verifier",
        "unit_install": tmp_path / "unit",
        "ledger_root": tmp_path / "ledger",
        "lazy_install_root": tmp_path / "lazy",
        "service": "other.service",
        "health_url": "http://localhost:8642/health",
        "systemctl": "/tmp/systemctl",
        "profile_roots": (tmp_path / "profiles",),
    }
    for field, replacement in mutations.items():
        args = argparse.Namespace(**base)
        setattr(args, field, replacement)

        class Parser:
            def parse_args(self, _argv):
                return args

        with pytest.raises(SystemExit, match=field.replace("_", " ")):
            release._activate(args)
        monkeypatch.setattr(release, "_parser", lambda: Parser())
        with pytest.raises(SystemExit, match=field.replace("_", " ")):
            release.main([])


def test_production_activation_requires_root(tmp_path: Path, monkeypatch) -> None:
    args = argparse.Namespace(
        public_key=release.DEFAULT_PUBLIC_KEY,
        systemctl="/usr/bin/systemctl",
        release_root=release.DEFAULT_RELEASE_ROOT,
        lock_path=release.DEFAULT_LOCK,
        current_link=release.DEFAULT_CURRENT_LINK,
        previous_link=release.DEFAULT_PREVIOUS_LINK,
        launcher_install=release.DEFAULT_LAUNCHER_INSTALL,
        verifier_install=release.DEFAULT_VERIFIER_INSTALL,
        unit_install=release.DEFAULT_UNIT_INSTALL,
        ledger_root=release.DEFAULT_LEDGER_ROOT,
        lazy_install_root=release.DEFAULT_LAZY_INSTALL_ROOT,
        service=release.DEFAULT_SERVICE,
        health_url=release.DEFAULT_HEALTH_URL,
    )
    monkeypatch.setattr(release, "_effective_uid", lambda: 1000)
    monkeypatch.setattr(
        release,
        "_activate_impl",
        lambda _args: pytest.fail("non-root production activation reached mutation"),
    )

    with pytest.raises(SystemExit, match="production activation requires root"):
        release._activate(args)


def test_health_reader_rejects_a_changed_response_url(monkeypatch) -> None:
    class Response:
        status = 200

        def geturl(self):
            return "http://attacker.example/health"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Opener:
        def open(self, _url, *, timeout):
            assert timeout == 10
            return Response()

    monkeypatch.setattr(release, "_NO_PROXY_OPENER", Opener())

    with pytest.raises(RuntimeError, match="escaped the approved loopback URL"):
        release._read_health("http://127.0.0.1:8642/health")


def test_health_reader_does_not_follow_redirects_off_the_approved_url(monkeypatch) -> None:
    target_requests: list[str] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            target_requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, _format, *_args):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target.server_address[1]

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{target_port}/health")
            self.end_headers()

        def log_message(self, _format, *_args):
            pass

    redirect = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    redirect_port = redirect.server_address[1]
    target_thread = threading.Thread(target=target.serve_forever, daemon=True)
    redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
    target_thread.start()
    redirect_thread.start()
    monkeypatch.setattr(release, "HEALTH_PORT", redirect_port)
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            release._read_health(f"http://127.0.0.1:{redirect_port}/health")
        assert error.value.code == 302
        assert target_requests == []
    finally:
        redirect.shutdown()
        target.shutdown()
        redirect.server_close()
        target.server_close()
        redirect_thread.join(timeout=2)
        target_thread.join(timeout=2)


def test_probe_distinguishes_unavailable_from_explicit_unhealthy(
    monkeypatch,
) -> None:
    attempts = 0

    def unavailable(_url):
        nonlocal attempts
        attempts += 1
        raise urllib.error.URLError("temporary connection failure")

    monkeypatch.setattr(release, "_read_health", unavailable)
    monkeypatch.setattr(release.time, "sleep", lambda _seconds: None)

    with pytest.raises(
        release._HealthProbeUnavailable, match="unavailable for every"
    ):
        release._probe("http://127.0.0.1:8642/health", "a" * 40, attempts=2)
    assert attempts == 2

    responses = iter(
        (
            urllib.error.URLError("temporary connection failure"),
            (503, {"status": "starting"}),
        )
    )

    def eventually_unhealthy(_url):
        response = next(responses)
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(release, "_read_health", eventually_unhealthy)
    assert not release._probe(
        "http://127.0.0.1:8642/health", "a" * 40, attempts=2
    )


def test_release_worktree_ignores_replace_refs_and_inherited_git_env(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *arguments],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

    git("init", "--quiet")
    git("config", "user.email", "release-test@example.invalid")
    git("config", "user.name", "Release Test")
    payload = repo / "payload.txt"
    payload.write_text("approved\n", encoding="ascii")
    git("add", "payload.txt")
    git("commit", "--quiet", "-m", "approved")
    approved = git("rev-parse", "HEAD").stdout.strip()
    payload.write_text("substituted\n", encoding="ascii")
    git("commit", "--quiet", "-am", "replacement")
    replacement = git("rev-parse", "HEAD").stdout.strip()
    git("replace", approved, replacement)
    assert git("show", f"{approved}:payload.txt").stdout == "substituted\n"

    hook_marker = tmp_path / "hook-ran"
    fsmonitor_marker = tmp_path / "fsmonitor-ran"
    hooks = tmp_path / "hostile-hooks"
    hooks.mkdir()
    post_checkout = hooks / "post-checkout"
    post_checkout.write_text(
        f'#!/bin/sh\nprintf hook > "{hook_marker}"\n', encoding="utf-8"
    )
    post_checkout.chmod(0o700)
    fsmonitor = tmp_path / "hostile-fsmonitor"
    fsmonitor.write_text(
        f'#!/bin/sh\nprintf fsmonitor > "{fsmonitor_marker}"\n', encoding="utf-8"
    )
    fsmonitor.chmod(0o700)
    home = tmp_path / "hostile-home"
    xdg = tmp_path / "hostile-xdg"
    home.mkdir()
    (xdg / "git").mkdir(parents=True)
    subprocess.run(
        ["git", "config", "--file", str(home / ".gitconfig"), "core.hooksPath", str(hooks)],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "config",
            "--file",
            str(xdg / "git" / "config"),
            "core.fsmonitor",
            str(fsmonitor),
        ],
        check=True,
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    git("status", "--porcelain")
    git("checkout", "--detach", "HEAD")
    assert hook_marker.is_file()
    assert fsmonitor_marker.is_file()
    hook_marker.unlink()
    fsmonitor_marker.unlink()

    monkeypatch.setenv("GIT_DIR", os.fspath(tmp_path / "attacker-git-dir"))
    monkeypatch.setenv("GIT_WORK_TREE", os.fspath(tmp_path / "attacker-work-tree"))
    with release._commit_worktree(repo, approved, tmp_path / "worktree-parent") as worktree:
        assert (worktree / "payload.txt").read_text(encoding="ascii") == "approved\n"
    assert not hook_marker.exists()
    assert not fsmonitor_marker.exists()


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


def test_copy_removes_partial_destination_after_fsync_failure(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "candidate.whl"
    source.write_bytes(b"artifact")
    source.chmod(0o400)
    destination = tmp_path / "partial.whl"
    monkeypatch.setattr(
        release.os,
        "fsync",
        lambda _fd: (_ for _ in ()).throw(OSError("injected fsync failure")),
    )

    with pytest.raises(OSError, match="injected fsync failure"):
        release._copy_approved_artifact(
            source,
            destination,
            hashlib.sha256(source.read_bytes()).hexdigest(),
        )

    assert not destination.exists()


def test_copy_preserves_preexisting_destination(tmp_path: Path) -> None:
    source = tmp_path / "candidate.whl"
    source.write_bytes(b"artifact")
    source.chmod(0o400)
    destination = tmp_path / "existing.whl"
    destination.write_bytes(b"operator-owned")

    with pytest.raises(FileExistsError):
        release._copy_approved_artifact(
            source,
            destination,
            hashlib.sha256(source.read_bytes()).hexdigest(),
        )

    assert destination.read_bytes() == b"operator-owned"


def test_signature_install_requires_and_restores_sealed_release_root(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "release"
    release_root.mkdir(mode=0o755)
    signature = tmp_path / "staged.sig"
    signature.write_bytes(b"signed")
    signature.chmod(0o400)
    expected = hashlib.sha256(signature.read_bytes()).hexdigest()
    destination = release_root / release.release_manifest.SIGNATURE_NAME

    with pytest.raises(RuntimeError, match="release root is not sealed"):
        release._install_release_signature(signature, destination, expected)

    release_root.chmod(0o555)
    release._install_release_signature(signature, destination, expected)

    assert destination.read_bytes() == b"signed"
    assert destination.stat().st_mode & 0o777 == 0o400
    assert release_root.stat().st_mode & 0o777 == 0o555


@pytest.mark.parametrize("replacement", ["changed-file", "symlink"])
@requires_root_activation
def test_health_verified_recovery_removes_changed_signature(
    tmp_path: Path, monkeypatch, replacement: str
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    _crash_activation(
        args,
        final_release,
        "health",
        previous_commit=previous_commit,
    )
    signature = final_release / release.release_manifest.SIGNATURE_NAME
    final_release.chmod(0o755)
    signature.unlink()
    if replacement == "changed-file":
        signature.write_bytes(b"changed after health verification")
        signature.chmod(0o400)
    else:
        signature.symlink_to(args.signature)
    final_release.chmod(0o555)

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(
        RuntimeError, match="deployed release signature is unavailable or unsafe"
        if replacement == "symlink"
        else "deployed release signature does not match approval"
    ):
        release._activate_for_test(args)

    assert args.current_link.resolve() == previous
    assert not signature.exists()
    assert all(path.read_bytes() == original for path, original in old_controls.items())
    _assert_profile_trees(args, "old")
    assert not list(args.ledger_root.glob(".*activation*"))


def test_profile_payload_staging_is_hermetic_and_release_bound(tmp_path: Path) -> None:
    release_root = tmp_path / "release"
    operator_root = release_root / "operator-source"
    operator_root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(operator_root)], check=True)
    subprocess.run(
        ["git", "-C", str(operator_root), "config", "user.name", "Release Test"],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(operator_root),
            "config",
            "user.email",
            "release@example.invalid",
        ],
        check=True,
    )
    control_launcher = (
        operator_root
        / "profile_templates"
        / "engineering"
        / "runtime"
        / "eng_review_workflow"
    )
    control_launcher.parent.mkdir(parents=True)
    control_launcher.write_text("approved control launcher\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(operator_root), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(operator_root), "commit", "-qm", "approved control"],
        check=True,
    )
    release_python = release_root / "bin" / "python"
    release_python.parent.mkdir()
    release_python.write_text("python\n", encoding="utf-8")
    release_python.chmod(0o500)
    tools_root = tmp_path / "tools"
    tools_root.mkdir()
    executables: dict[str, Path] = {}
    for name in release.DEFAULT_REVIEW_EXECUTABLES:
        path = tools_root / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o500)
        executables[name] = path

    payload = release._stage_profile_payload(
        ROOT,
        release_root,
        operator_root,
        release_python,
        executables,
    )

    assert set(payload) == release.release_manifest.PROFILE_TREE_KEYS
    runtime = release_root / "profile-control" / "engineering" / "runtime"
    assert (runtime / "operator-root").read_text(encoding="utf-8") == (
        f"{operator_root}\n"
    )
    metadata = json.loads((runtime / "review-runtime.json").read_text(encoding="utf-8"))
    assert metadata["operator_root"] == str(operator_root)
    assert metadata["python_executable"] == str(release_python)
    assert "profile_roots" not in metadata
    assert (runtime / "eng_review_workflow").read_bytes() == control_launcher.read_bytes()
    assert (runtime / "eng_review_workflow").read_bytes() != (
        ROOT
        / "profile_templates"
        / "engineering"
        / "runtime"
        / "eng_review_workflow"
    ).read_bytes()


def test_review_control_commit_must_be_a_strict_ancestor(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    commits = []
    for value in ("base", "candidate"):
        (repo / "value").write_text(value, encoding="ascii")
        for relative in release.REVIEW_CONTROL_PLANE_PATHS:
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            content = "control\n"
            if relative == "scripts/eng_review_workflow.py":
                content = (
                    f"REVIEW_RUNTIME_SCHEMA_VERSION = "
                    f"{release.REVIEW_RUNTIME_SCHEMA_VERSION}\n"
                )
            path.write_text(content, encoding="ascii")
        subprocess.run(["git", "-C", str(repo), "add", "value"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "add", *release.REVIEW_CONTROL_PLANE_PATHS],
            check=True,
        )
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", value], check=True)
        commits.append(
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )

    release._validate_review_control_commit(repo, commits[0], commits[1])
    with pytest.raises(SystemExit, match="strict ancestor"):
        release._validate_review_control_commit(repo, commits[1], commits[1])
    with pytest.raises(SystemExit, match="must be an ancestor"):
        release._validate_review_control_commit(repo, commits[1], commits[0])
    with pytest.raises(SystemExit, match="full lowercase Git SHA"):
        release._validate_review_control_commit(repo, "main", commits[1])
    with pytest.raises(SystemExit, match="unavailable"):
        release._validate_review_control_commit(repo, "f" * 40, commits[1])


def test_review_control_commit_requires_complete_compatible_runtime(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    (repo / "placeholder").write_text("old\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "placeholder"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "old"], check=True)
    incomplete = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    for relative in release.REVIEW_CONTROL_PLANE_PATHS:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        content = "control\n"
        if relative == "scripts/eng_review_workflow.py":
            content = "REVIEW_RUNTIME_SCHEMA_VERSION = 999\n"
        path.write_text(content, encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "incompatible"], check=True)
    incompatible = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "scripts/eng_review_workflow.py").write_text(
        f"REVIEW_RUNTIME_SCHEMA_VERSION = {release.REVIEW_RUNTIME_SCHEMA_VERSION}\n",
        encoding="ascii",
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "compatible"], check=True)
    candidate = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    with pytest.raises(SystemExit, match="missing required runtime paths"):
        release._validate_review_control_commit(repo, incomplete, candidate)
    with pytest.raises(SystemExit, match="schema is incompatible"):
        release._validate_review_control_commit(repo, incompatible, candidate)


@pytest.mark.parametrize(
    "workflow_bytes",
    [
        b'"""REVIEW_RUNTIME_SCHEMA_VERSION = 1"""\n',
        b"REVIEW_RUNTIME_SCHEMA_VERSION = 1\nREVIEW_RUNTIME_SCHEMA_VERSION = 1\n",
        b"REVIEW_RUNTIME_SCHEMA_VERSION = True\n",
        (
            b"REVIEW_RUNTIME_SCHEMA_VERSION = 1\n"
            b"if True:\n    REVIEW_RUNTIME_SCHEMA_VERSION = 999\n"
        ),
        (
            b"REVIEW_RUNTIME_SCHEMA_VERSION = 1\n"
            b"REVIEW_RUNTIME_SCHEMA_VERSION += 998\n"
        ),
        (
            b"REVIEW_RUNTIME_SCHEMA_VERSION = 1\n"
            b"REVIEW_RUNTIME_SCHEMA_VERSION, other = (999, 0)\n"
        ),
        b"\xff\xfe\n",
    ],
    ids=(
        "docstring",
        "duplicate",
        "boolean",
        "conditional-reassignment",
        "augmented-reassignment",
        "tuple-reassignment",
        "invalid-utf8",
    ),
)
def test_review_control_commit_rejects_false_schema_declarations(
    tmp_path: Path,
    workflow_bytes: bytes,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    for relative in release.REVIEW_CONTROL_PLANE_PATHS:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            workflow_bytes
            if relative == "scripts/eng_review_workflow.py"
            else b"control\n"
        )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "control"], check=True)
    control = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "candidate").write_text("candidate\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "candidate"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
    candidate = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    with pytest.raises(SystemExit, match="schema is incompatible"):
        release._validate_review_control_commit(repo, control, candidate)


@pytest.mark.parametrize(
    "oversized_path",
    [
        "scripts/eng_review_workflow.py",
        "plugins/oc_orchestrator/evaluation/core.py",
    ],
)
def test_review_control_commit_rejects_oversized_control_blob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    oversized_path: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Release Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    monkeypatch.setattr(release, "MAX_REVIEW_CONTROL_BLOB_BYTES", 32)
    for relative in release.REVIEW_CONTROL_PLANE_PATHS:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        content = b"control\n"
        if relative == "scripts/eng_review_workflow.py":
            content = b"REVIEW_RUNTIME_SCHEMA_VERSION = 1\n"
        if relative == oversized_path:
            content = b"REVIEW_RUNTIME_SCHEMA_VERSION = 1\n#" + b"x" * 64 + b"\n"
        path.write_bytes(content)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "control"], check=True)
    control = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-qm", "candidate"],
        check=True,
    )
    candidate = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    with pytest.raises(SystemExit, match="blob exceeds the bounded size limit"):
        release._validate_review_control_commit(repo, control, candidate)


def test_operator_source_preserves_candidate_ancestry(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    commits = []
    for value in ("pre-control", "control", "middle", "candidate"):
        (repo / "value").write_text(value, encoding="ascii")
        subprocess.run(["git", "-C", str(repo), "add", "value"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", value], check=True)
        commits.append(
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )

    operator_source = tmp_path / "operator-source"
    release._materialize_operator_source(
        repo, commits[1], commits[3], operator_source
    )

    assert subprocess.run(
        ["git", "-C", str(operator_source), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == commits[1]
    assert subprocess.run(
        [
            "git",
            "-C",
            str(operator_source),
            "merge-base",
            "--is-ancestor",
            commits[1],
            commits[3],
        ],
        check=False,
    ).returncode == 0
    assert (operator_source / ".git" / "shallow").read_text(encoding="ascii").strip() == commits[0]
    assert subprocess.run(
        ["git", "-C", str(operator_source), "cat-file", "-e", f"{commits[0]}^{{tree}}"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode != 0


def test_operator_source_omits_deleted_intermediate_blob(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    (repo / "value").write_text("control\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "value"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "control"], check=True)
    control = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "transient.bin").write_bytes(b"x" * (5 * 1024 * 1024))
    subprocess.run(["git", "-C", str(repo), "add", "transient.bin"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "add transient"], check=True)
    blob = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD:transient.bin"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "transient.bin").unlink()
    subprocess.run(["git", "-C", str(repo), "add", "-u"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
    candidate = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    operator_source = tmp_path / "operator-source"

    release._materialize_operator_source(repo, control, candidate, operator_source)

    assert subprocess.run(
        ["git", "-C", str(operator_source), "cat-file", "-e", blob],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode != 0
    pack_bytes = sum(
        path.stat().st_size
        for path in (operator_source / ".git" / "objects" / "pack").glob("*")
    )
    assert pack_bytes < 1024 * 1024


def test_operator_source_rejects_oversized_pack_and_cleans_partial_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(release, "MAX_REVIEW_CONTROL_PACK_BYTES", 1024)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Release Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    (repo / "value").write_text("control\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "value"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "control"], check=True)
    control = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "payload.bin").write_bytes(os.urandom(16 * 1024))
    subprocess.run(["git", "-C", str(repo), "add", "payload.bin"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "candidate"], check=True)
    candidate = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    operator_source = tmp_path / "operator-source"

    with pytest.raises(RuntimeError, match="pack exceeds the bounded size limit"):
        release._materialize_operator_source(
            repo, control, candidate, operator_source
        )

    assert not any((operator_source / ".git" / "objects" / "pack").iterdir())


def test_operator_source_rejects_unbounded_control_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(release, "MAX_REVIEW_CONTROL_COMMITS", 1)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Release Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    commits = []
    for value in ("control", "middle", "candidate"):
        (repo / "value").write_text(value, encoding="ascii")
        subprocess.run(["git", "-C", str(repo), "add", "value"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", value], check=True)
        commits.append(
            subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )

    with pytest.raises(RuntimeError, match="ancestry exceeds"):
        release._materialize_operator_source(
            repo, commits[0], commits[2], tmp_path / "operator-source"
        )


def test_operator_source_excludes_pre_control_history_across_merge(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Release Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    branch = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "--short", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "base").write_text("pre-control\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "base"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "pre-control"], check=True)
    pre_control = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / "control").write_text("control\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "control"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "control"], check=True)
    control = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-qb", "side", pre_control], check=True
    )
    (repo / "side").write_text("side\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "side"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "side"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", branch], check=True)
    (repo / "main").write_text("main\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-ff", "-qm", "candidate", "side"],
        check=True,
    )
    candidate = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    operator_source = tmp_path / "operator-source"
    release._materialize_operator_source(repo, control, candidate, operator_source)

    assert subprocess.run(
        ["git", "-C", str(operator_source), "merge-base", "--is-ancestor", control, candidate],
        check=False,
    ).returncode == 0
    assert pre_control in (operator_source / ".git" / "shallow").read_text(
        encoding="ascii"
    ).splitlines()
    assert subprocess.run(
        ["git", "-C", str(operator_source), "cat-file", "-e", f"{pre_control}^{{tree}}"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode != 0


def test_operator_source_supports_gitlink_without_submodule_object(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Release Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release@example.invalid"],
        check=True,
    )
    (repo / "base").write_text("base\n", encoding="ascii")
    subprocess.run(["git", "-C", str(repo), "add", "base"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    control = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    gitlink = "1" * 40
    subprocess.run(
        [
            "git", "-C", str(repo), "update-index", "--add", "--cacheinfo",
            f"160000,{gitlink},vendor/sub",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "gitlink"], check=True)
    candidate = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    operator_source = tmp_path / "operator-source"

    release._materialize_operator_source(repo, control, candidate, operator_source)

    listed = subprocess.run(
        ["git", "-C", str(operator_source), "ls-tree", candidate, "vendor/sub"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert gitlink in listed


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
    lazy_root = tmp_path / "lazy-packages"
    lazy_root.mkdir()
    releases = []
    for index in range(5):
        candidate = root / f"{index:040x}-{index:016x}"
        candidate.mkdir()
        os.utime(candidate, ns=(index + 1, index + 1))
        releases.append(candidate)
        lazy_target = lazy_root / candidate.name
        lazy_target.mkdir()
        (lazy_target / release.LAZY_ABI_STAMP).write_text(
            "3.11:.cpython-311-x86_64-linux-gnu.so\n",
            encoding="utf-8",
        )
        (lazy_target / "optional-package").write_text(
            f"release {index}\n", encoding="utf-8"
        )
    unknown_target = lazy_root / "operator-owned-unknown"
    unknown_target.mkdir()
    unverified_target = lazy_root / f"{14:040x}-{14:016x}"
    unverified_target.mkdir()
    unverified_sentinel = unverified_target / "operator-data"
    unverified_sentinel.write_text("preserve\n", encoding="utf-8")
    malformed_target = lazy_root / f"{15:040x}-{15:016x}"
    malformed_target.mkdir()
    (malformed_target / release.LAZY_ABI_STAMP).write_text(
        "not-a-valid-marker\n", encoding="utf-8"
    )
    malformed_sentinel = malformed_target / "operator-data"
    malformed_sentinel.write_text("preserve\n", encoding="utf-8")

    current = tmp_path / "current"
    release._atomic_symlink(releases[0], current)
    release._atomic_symlink(releases[1], current)
    assert current.resolve() == releases[1]

    release._prune_releases(
        root,
        releases[1],
        protected=(releases[0],),
        keep=3,
        lazy_root=lazy_root,
    )
    remaining = {item.name for item in root.iterdir()}
    expected = {releases[0].name, releases[1].name, releases[4].name}
    assert remaining == expected
    assert {
        item.name for item in lazy_root.iterdir() if not item.name.startswith(".")
    } == {
        *expected,
        unknown_target.name,
        unverified_target.name,
        malformed_target.name,
    }
    for removed in {releases[2].name, releases[3].name}:
        assert (lazy_root / f".{removed}{release.LAZY_INSTALL_LOCK}").is_file()
        assert (lazy_root / f".{removed}{release.LAZY_RETIRED_MARKER}").is_file()
    assert unverified_sentinel.read_text(encoding="utf-8") == "preserve\n"
    assert malformed_sentinel.read_text(encoding="utf-8") == "preserve\n"


@pytest.mark.parametrize("retained", [False, True])
def test_lazy_target_retention_rejects_symlinks(
    tmp_path: Path, retained: bool
) -> None:
    lazy_root = tmp_path / "lazy-packages"
    lazy_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    unsafe = lazy_root / f"{0:040x}-{0:016x}"
    unsafe.symlink_to(outside, target_is_directory=True)

    with pytest.raises(RuntimeError, match="unsafe deployment path type"):
        release._prune_lazy_install_targets(
            lazy_root,
            retained_release_names={unsafe.name} if retained else set(),
        )

    assert outside.is_dir()


def test_lazy_target_retention_preserves_store_locked_by_installer(
    tmp_path: Path, capsys
) -> None:
    lazy_root = tmp_path / "lazy-packages"
    lazy_root.mkdir()
    target = lazy_root / f"{16:040x}-{16:016x}"
    target.mkdir()
    (target / release.LAZY_ABI_STAMP).write_text(
        "3.11:.cpython-311-x86_64-linux-gnu.so\n",
        encoding="utf-8",
    )
    sentinel = target / "partial-package"
    sentinel.write_text("installing\n", encoding="utf-8")
    lock_path = lazy_root / f".{target.name}{release.LAZY_INSTALL_LOCK}"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    lock_inode = os.fstat(lock_fd).st_ino
    release.fcntl.flock(lock_fd, release.fcntl.LOCK_EX | release.fcntl.LOCK_NB)
    try:
        release._prune_lazy_install_targets(
            lazy_root, retained_release_names=set()
        )
        assert target.is_dir()
        assert sentinel.read_text(encoding="utf-8") == "installing\n"
        assert "preserving busy or unverifiable" in capsys.readouterr().err
    finally:
        release.fcntl.flock(lock_fd, release.fcntl.LOCK_UN)
        os.close(lock_fd)

    release._prune_lazy_install_targets(
        lazy_root, retained_release_names=set()
    )
    assert not target.exists()
    assert lock_path.stat().st_ino == lock_inode
    assert (
        lazy_root / f".{target.name}{release.LAZY_RETIRED_MARKER}"
    ).is_file()


def test_lazy_target_retention_preserves_generation_with_live_lease(
    tmp_path: Path, capsys
) -> None:
    lazy_root = tmp_path / "lazy-packages"
    lazy_root.mkdir()
    target = lazy_root / f"{17:040x}-{17:016x}"
    target.mkdir()
    (target / release.LAZY_ABI_STAMP).write_text(
        "3.11:.cpython-311-x86_64-linux-gnu.so\n",
        encoding="utf-8",
    )
    generation = target / release.LAZY_GENERATIONS / ("a" * 32)
    generation.mkdir(parents=True)
    lease = generation / release.LAZY_GENERATION_LEASE
    lease_fd = os.open(lease, os.O_RDWR | os.O_CREAT, 0o600)
    release.fcntl.flock(lease_fd, release.fcntl.LOCK_SH)
    try:
        release._prune_lazy_install_targets(
            lazy_root, retained_release_names=set()
        )
        assert target.is_dir()
        assert "active or unverifiable generations" in capsys.readouterr().err
    finally:
        release.fcntl.flock(lease_fd, release.fcntl.LOCK_UN)
        os.close(lease_fd)

    release._prune_lazy_install_targets(
        lazy_root, retained_release_names=set()
    )
    assert not target.exists()


def test_exact_release_redeployment_clears_matching_retirement_marker(
    tmp_path: Path
) -> None:
    lazy_root = tmp_path / "lazy-packages"
    lazy_root.mkdir()
    release_name = f"{18:040x}-{18:016x}"
    retired = lazy_root / f".{release_name}{release.LAZY_RETIRED_MARKER}"
    retired.write_text(f"{release_name}\n", encoding="ascii")
    retired.chmod(0o600)
    partial_target = lazy_root / release_name
    partial_target.mkdir()
    (partial_target / "survived-partial-retention").write_text(
        "must not be reused\n", encoding="utf-8"
    )

    release._unretire_lazy_install_target(lazy_root, release_name)

    assert not retired.exists()
    assert not partial_target.exists()
    assert (
        lazy_root / f".{release_name}{release.LAZY_INSTALL_LOCK}"
    ).is_file()


def test_exact_release_redeployment_rejects_mismatched_retirement_marker(
    tmp_path: Path
) -> None:
    lazy_root = tmp_path / "lazy-packages"
    lazy_root.mkdir()
    release_name = f"{19:040x}-{19:016x}"
    retired = lazy_root / f".{release_name}{release.LAZY_RETIRED_MARKER}"
    retired.write_text("different-release\n", encoding="ascii")
    retired.chmod(0o600)

    with pytest.raises(RuntimeError, match="does not match"):
        release._unretire_lazy_install_target(lazy_root, release_name)

    assert retired.is_file()


def test_ledger_is_published_only_after_complete_temporary_write(
    tmp_path: Path, monkeypatch
) -> None:
    ledger = tmp_path / "ledger" / "release.json"
    payload = {"schema_version": 2, "git_commit": "a" * 40}
    real_link = release.os.link

    def fail_publish(source, destination, *, follow_symlinks):
        assert follow_symlinks is False
        assert Path(source).read_text(encoding="ascii") == (
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        )
        assert Path(destination) == ledger
        raise OSError("injected atomic publish failure")

    monkeypatch.setattr(release.os, "link", fail_publish)
    with pytest.raises(OSError, match="atomic publish failure"):
        release._write_ledger(ledger, payload)

    assert not ledger.exists()
    assert not list(ledger.parent.glob(".*.tmp"))

    monkeypatch.setattr(release.os, "link", real_link)
    release._write_ledger(ledger, payload)
    assert json.loads(ledger.read_text(encoding="ascii")) == payload
    assert ledger.stat().st_mode & 0o777 == 0o444


def test_ledger_publication_and_recovery_ignore_strict_umask(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger" / "release.json"
    payload = {"schema_version": 2, "git_commit": "a" * 40}
    previous_umask = os.umask(0o077)
    try:
        release._write_ledger(ledger, payload)
    finally:
        os.umask(previous_umask)

    assert ledger.stat().st_mode & 0o777 == 0o444
    release._verify_ledger(ledger, payload)


def test_published_ledger_is_redurabilized_after_directory_fsync_failure(
    tmp_path: Path, monkeypatch
) -> None:
    ledger = tmp_path / "ledger" / "release.json"
    payload = {"schema_version": 2, "git_commit": "a" * 40}
    real_fsync_directory = release._fsync_directory
    failed = False

    def fail_first_publish_sync(path: Path) -> None:
        nonlocal failed
        if path == ledger.parent and ledger.exists() and not failed:
            failed = True
            raise OSError("injected ledger directory fsync failure")
        real_fsync_directory(path)

    monkeypatch.setattr(release, "_fsync_directory", fail_first_publish_sync)
    with pytest.raises(OSError, match="ledger directory fsync failure"):
        release._write_ledger(ledger, payload)

    assert failed
    assert json.loads(ledger.read_text(encoding="ascii")) == payload
    assert not list(ledger.parent.glob(".*.tmp"))

    monkeypatch.setattr(release, "_fsync_directory", real_fsync_directory)
    release._verify_ledger(ledger, payload)


def test_ledger_publication_never_clobbers_an_existing_commit_point(
    tmp_path: Path
) -> None:
    ledger = tmp_path / "ledger" / "release.json"
    original = {"schema_version": 2, "git_commit": "a" * 40}
    replacement = {"schema_version": 2, "git_commit": "b" * 40}
    release._write_ledger(ledger, original)

    with pytest.raises(FileExistsError):
        release._write_ledger(ledger, replacement)

    assert json.loads(ledger.read_text(encoding="ascii")) == original
    assert not list(ledger.parent.glob(".*.tmp"))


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


def _write_keypair(tmp_path: Path) -> tuple[Path, Path]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    private_key = tmp_path / "release-private.pem"
    public_key = tmp_path / "release-public.pem"
    private_key.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    public_key.write_bytes(
        key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    private_key.chmod(0o600)
    public_key.chmod(0o400)
    return private_key, public_key


def _profile_trees(release_root: Path, content: str) -> dict[str, Path]:
    trees: dict[str, Path] = {}
    for relative in release.release_manifest.PROFILE_TREE_KEYS:
        path = release_root / "profile-control" / relative
        if relative in release.release_manifest.PROFILE_RUNTIME_FILE_KEYS:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{content} {relative}\n", encoding="utf-8")
            path.chmod(0o555 if path.name in {"eng_review_workflow", "eng_eval"} else 0o444)
        else:
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(f"{content} {relative}\n", encoding="utf-8")
        trees[relative] = path
    return trees


def _live_profile_roots(tmp_path: Path) -> tuple[Path, ...]:
    roots = (tmp_path / "profiles", tmp_path / "agent-profiles")
    for root in roots:
        for profile, skills in release.PROFILE_SKILLS.items():
            for skill in skills:
                tree = root / profile / "skills" / skill
                tree.mkdir(parents=True)
                (tree / "SKILL.md").write_text(
                    f"old {profile}/skills/{skill}\n",
                    encoding="utf-8",
                )
        runtime = root / "engineering" / "runtime"
        runtime.mkdir(parents=True)
        for name in ("eng_review_workflow", "eng_eval", "operator-root", "review-runtime.json"):
            path = runtime / name
            path.write_text(f"old engineering/runtime/{name}\n", encoding="utf-8")
            path.chmod(0o555 if name in {"eng_review_workflow", "eng_eval"} else 0o600)
    return roots


def _activation_fixture(tmp_path: Path) -> tuple[argparse.Namespace, Path, dict[Path, bytes]]:
    commit = "c" * 40
    artifact = tmp_path / "candidate.whl"
    artifact.write_bytes(b"approved-wheel")
    artifact.chmod(0o400)
    artifact_sha256 = hashlib.sha256(artifact.read_bytes()).hexdigest()
    release_root = tmp_path / "releases"
    release_root.mkdir()
    final_release = release_root / release._release_name(commit, artifact_sha256)
    (final_release / "bin").mkdir(parents=True)
    (final_release / "bin" / "python").write_bytes(b"runtime")
    artifact_dir = final_release / "artifact"
    artifact_dir.mkdir()
    release_artifact = artifact_dir / artifact.name
    release_artifact.write_bytes(artifact.read_bytes())
    config = tmp_path / "config.yaml"
    config.write_text("model: pinned\n", encoding="utf-8")
    control_dir = final_release / "control"
    control_dir.mkdir()
    launcher_template = final_release / release.RELEASE_LAUNCHER
    verifier_template = final_release / release.RELEASE_VERIFIER
    unit_template = final_release / release.RELEASE_UNIT
    release_uv = final_release / release.RELEASE_UV
    launcher_template.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    verifier_template.write_text("print('verify')\n", encoding="utf-8")
    unit_template.write_text("[Service]\nExecStart=/launcher\n", encoding="utf-8")
    release_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher_template.chmod(0o555)
    verifier_template.chmod(0o444)
    unit_template.chmod(0o444)
    release_uv.chmod(0o555)
    private_key, public_key = _write_keypair(tmp_path)
    profile_trees = _profile_trees(final_release, "new")
    release._seal_release_files(final_release)
    release._seal_release_directories(final_release)
    payload = release.release_manifest.create_manifest(
        release=final_release,
        release_tag=final_release.name,
        git_commit=commit,
        artifact=release_artifact,
        launcher=launcher_template,
        verifier=verifier_template,
        unit=unit_template,
        runtime_configs=[config],
        profile_trees=profile_trees,
        python_version="3.11.15",
        rollback_safe=True,
        rollback_reason="transaction test",
        db_backup_ref="backup-test",
        created_at="2026-07-13T00:00:00Z",
    )
    manifest_path = final_release / release.release_manifest.MANIFEST_NAME
    release._write_release_manifest(manifest_path, payload)
    staged_signature = tmp_path / "candidate.manifest.sig"
    release.release_manifest.sign_manifest(manifest_path, staged_signature, private_key)
    staged_signature.chmod(0o400)
    control_root = tmp_path / "controls"
    launcher_install = control_root / "launch.sh"
    verifier_install = control_root / "verify.py"
    unit_install = tmp_path / "systemd" / "release.conf"
    old_controls = {
        launcher_install: b"old launcher\n",
        verifier_install: b"old verifier\n",
        unit_install: b"old unit\n",
    }
    for path, content in old_controls.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o444)
    fake_systemctl = tmp_path / "fake-systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o700)
    args = argparse.Namespace(
        artifact=artifact,
        artifact_sha256=artifact_sha256,
        commit=commit,
        repo=tmp_path,
        source_python=Path(sys.executable),
        release_root=release_root,
        lock_path=tmp_path / "deploy.lock",
        signature=staged_signature,
        manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        signature_sha256=hashlib.sha256(staged_signature.read_bytes()).hexdigest(),
        release_public_key_sha256=hashlib.sha256(public_key.read_bytes()).hexdigest(),
        public_key=public_key,
        service="test-hermes-gateway.service",
        health_url="http://127.0.0.1:8642/health",
        current_link=tmp_path / "current",
        previous_link=tmp_path / "previous",
        launcher_install=launcher_install,
        verifier_install=verifier_install,
        unit_install=unit_install,
        ledger_root=tmp_path / "ledger",
        lazy_install_root=tmp_path / "lazy-packages",
        systemctl=os.fspath(fake_systemctl),
        health_attempts=1,
        profile_roots=_live_profile_roots(tmp_path),
    )
    return args, final_release, old_controls


def test_test_activation_refuses_production_service_controls(
    tmp_path: Path,
) -> None:
    args, _final_release, _old_controls = _activation_fixture(tmp_path)
    args.systemctl = "/usr/bin/systemctl"

    with pytest.raises(RuntimeError, match="production service"):
        release._activate_for_test(args)


def test_test_activation_refuses_filesystem_root_boundary(tmp_path: Path) -> None:
    args, _final_release, _old_controls = _activation_fixture(tmp_path)
    args.release_root = Path("/isolated-release-test")

    with pytest.raises(RuntimeError, match="filesystem root"):
        release._activate_for_test(args)


def test_precompile_release_bytecode_covers_every_importable_module(
    tmp_path: Path,
) -> None:
    site = tmp_path / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    (site / "_virtualenv.py").write_text("VALUE = 1\n", encoding="ascii")
    nested = site / "pkg"
    nested.mkdir()
    (nested / "__init__.py").write_text("VALUE = 2\n", encoding="ascii")

    release._precompile_release_bytecode(Path(sys.executable), tmp_path)

    tag = sys.implementation.cache_tag
    assert (site / "__pycache__" / f"_virtualenv.{tag}.pyc").is_file()
    assert (nested / "__pycache__" / f"__init__.{tag}.pyc").is_file()


def test_precompile_release_bytecode_tolerates_uncompilable_vendored_files(
    tmp_path: Path,
) -> None:
    site = tmp_path / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    (site / "broken.py").write_text("def broken(:\n", encoding="ascii")
    (site / "fine.py").write_text("VALUE = 3\n", encoding="ascii")

    release._precompile_release_bytecode(Path(sys.executable), tmp_path)

    tag = sys.implementation.cache_tag
    assert (site / "__pycache__" / f"fine.{tag}.pyc").is_file()
    assert not (site / "__pycache__" / f"broken.{tag}.pyc").exists()


def test_precompile_release_bytecode_heals_a_bulk_pass_miss(
    tmp_path: Path, monkeypatch
) -> None:
    # A completeness guarantee: if the bulk compileall pass silently misses a
    # compilable module (environmental hiccup — OOM, interrupt, transient FS
    # error), the reconciliation pass must still produce its .pyc. Simulate the
    # miss by neutering the bulk compileall invocation so ONLY the reconciliation
    # can create bytecode.
    site = tmp_path / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    (site / "straggler.py").write_text("VALUE = 7\n", encoding="ascii")

    real_run = release.subprocess.run

    def _skip_bulk_compileall(args, **kwargs):
        if any("compileall" in str(a) for a in args):
            return subprocess.CompletedProcess(args, 0)
        return real_run(args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", _skip_bulk_compileall)

    release._precompile_release_bytecode(Path(sys.executable), tmp_path)

    tag = sys.implementation.cache_tag
    assert (site / "__pycache__" / f"straggler.{tag}.pyc").is_file()


def test_precompile_release_bytecode_raises_when_a_module_cannot_be_written(
    tmp_path: Path, monkeypatch
) -> None:
    # A genuine non-syntax failure to produce bytecode (e.g. an unwritable
    # __pycache__) must FAIL the deploy, not be swallowed — otherwise the
    # release ships an incomplete .pyc set and a first-boot import re-arms the
    # 2f5b3e0a self-invalidation. Distinguish this from a tolerated SyntaxError.
    site = tmp_path / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    # A ``*.py`` path that is a DIRECTORY forces py_compile to raise
    # IsADirectoryError (a non-SyntaxError OSError) when it tries to read the
    # source — an injected environmental fault that root cannot bypass, so this
    # exercises the fail-closed path on the Maya root deploy host too.
    (site / "unbuildable.py").mkdir()

    real_run = release.subprocess.run

    def _skip_bulk_compileall(args, **kwargs):
        if any("compileall" in str(a) for a in args):
            return subprocess.CompletedProcess(args, 0)
        return real_run(args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", _skip_bulk_compileall)
    with pytest.raises(RuntimeError, match="bytecode"):
        release._precompile_release_bytecode(Path(sys.executable), tmp_path)


def test_prepared_bytecode_survives_a_scrubbed_cold_import(tmp_path: Path) -> None:
    # The end-to-end regression for the rounds 1-3 outage: after precompile, a
    # cold import from an env-scrubbed ``-I`` subprocess (which IGNORES
    # PYTHONDONTWRITEBYTECODE, like the real _virtualenv.pth loader) must write
    # NOTHING into the sealed tree, so the recorded tree digest stays stable.
    site = tmp_path / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    (site / "coldmod.py").write_text(
        "import sys\nVALUE = 9\n", encoding="ascii"
    )
    pkg = site / "coldpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("import json\nVALUE = 10\n", encoding="ascii")

    release._precompile_release_bytecode(Path(sys.executable), tmp_path)

    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*") if p.is_file()}

    # Bytecode writing is ENABLED (PYTHONDONTWRITEBYTECODE unset) to mimic the
    # scrubbed first-boot subprocess; the module is put on sys.path directly.
    # If precompile shipped the .pyc, import finds it and writes nothing; if it
    # missed one, import would write a new .pyc and this assertion fails.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONNOUSERSITE": "1",
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import coldmod, coldpkg",
            os.fspath(site),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr

    after = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*") if p.is_file()}
    new_files = sorted(str(p) for p in set(after) - set(before))
    assert not new_files, f"cold import wrote into the sealed tree: {new_files}"


def _write_legacy_manifest(release_dir: Path, commit: str) -> None:
    payload = {
        "artifact_basename": "hermes_agent-0.18.8-py3-none-any.whl",
        "created_at": "2026-07-20T15:05:00Z",
        "db_backup_ref": "/root/.hermes/predeploy-backups/legacy",
        "git_commit": commit,
        "launcher_sha256": "c" * 64,
        "profile_tree_digests": {},
        "python_executable_sha256": "a" * 64,
        "python_version": "3.11.15",
        "release_tag": "v0.18.8",
        "rollback_reason": "legacy",
        "rollback_safe": True,
        "runtime_config_digests": {},
        "schema_version": 1,
        "tree_algorithm": "sha256-path-type-mode-content-v2",
        "tree_sha256": "d" * 64,
        "unit_sha256": "9" * 64,
        "verifier_sha256": "e" * 64,
        "wheel_sha256": "f" * 64,
    }
    manifest = release_dir / release.release_manifest.MANIFEST_NAME
    manifest.write_bytes(release.release_manifest.canonical_bytes(payload))


def test_release_commit_reads_a_legacy_tree_algorithm_predecessor(
    tmp_path: Path,
) -> None:
    commit = "b" * 40
    previous = tmp_path / f"{commit}-3f05c5673e8f9fc5"
    previous.mkdir()
    _write_legacy_manifest(previous, commit)

    assert release._release_commit(previous) == commit


def test_release_commit_refuses_a_legacy_manifest_with_a_mismatched_name(
    tmp_path: Path,
) -> None:
    commit = "b" * 40
    previous = tmp_path / "other-release-3f05c5673e8f9fc5"
    previous.mkdir()
    _write_legacy_manifest(previous, commit)

    with pytest.raises(release.release_manifest.ManifestError):
        release._release_commit(previous)


def test_release_commit_refuses_a_current_algorithm_manifest_that_fails_validation(
    tmp_path: Path,
) -> None:
    commit = "b" * 40
    previous = tmp_path / f"{commit}-3f05c5673e8f9fc5"
    previous.mkdir()
    _write_legacy_manifest(previous, commit)
    manifest_path = previous / release.release_manifest.MANIFEST_NAME
    data = json.loads(manifest_path.read_bytes())
    data["tree_algorithm"] = release.release_manifest.TREE_ALGORITHM
    data["schema_version"] = 99
    manifest_path.write_bytes(release.release_manifest.canonical_bytes(data))

    with pytest.raises(release.release_manifest.ManifestError):
        release._release_commit(previous)


def test_schema_v1_activation_journal_recovers_as_active_predecessor(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    args.ledger_root.mkdir()
    previous_commit = "b" * 40
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    payload = release.release_manifest._read_canonical_manifest(
        final_release / release.release_manifest.MANIFEST_NAME
    )
    profile_targets = release._profile_targets(
        final_release / "profile-control", args.profile_roots
    )
    binding = release._activation_binding(
        args, final_release, payload, profile_targets
    )
    journal = release._new_activation_journal(
        args,
        final_release,
        payload,
        binding,
        profile_targets,
        previous,
        "service-v1",
        True,
        None,
        release._LinkSnapshot(False),
    )
    journal["schema_version"] = 1
    del journal["previous_service_active"]

    release._validate_activation_journal(
        journal, args, final_release, binding, profile_targets
    )

    assert journal["schema_version"] == 2
    assert journal["previous_service_active"] is True


@pytest.mark.parametrize(
    ("returncode", "state", "expected"),
    [(0, None, False), (3, "inactive", True), (3, "failed", True)],
)
def test_service_is_inactive_accepts_only_stable_systemd_states(
    monkeypatch, returncode: int, state: str | None, expected: bool
) -> None:
    responses = [subprocess.CompletedProcess([], returncode)]
    if state is not None:
        responses.extend(
            [
                subprocess.CompletedProcess(
                    [], 0, stdout=f"LoadState=loaded\nActiveState={state}\n"
                ),
                subprocess.CompletedProcess([], returncode),
                subprocess.CompletedProcess(
                    [], 0, stdout=f"LoadState=loaded\nActiveState={state}\n"
                ),
            ]
        )
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *_args, **_kwargs: responses.pop(0),
    )

    assert release._service_is_inactive("systemctl", "test.service") is expected


def test_service_is_inactive_refuses_service_that_reactivates(monkeypatch) -> None:
    responses = [
        subprocess.CompletedProcess([], 3),
        subprocess.CompletedProcess(
            [], 0, stdout="LoadState=loaded\nActiveState=inactive\n"
        ),
        subprocess.CompletedProcess([], 0),
    ]
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *_args, **_kwargs: responses.pop(0),
    )

    with pytest.raises(RuntimeError, match="previous service is transitioning"):
        release._service_is_inactive("systemctl", "test.service")


def test_service_identity_refuses_service_that_stops_during_snapshot(monkeypatch) -> None:
    responses = [
        subprocess.CompletedProcess([], 0),
        subprocess.CompletedProcess([], 0, stdout="service-v1\n"),
        subprocess.CompletedProcess([], 3),
    ]
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *_args, **_kwargs: responses.pop(0),
    )

    with pytest.raises(subprocess.CalledProcessError):
        release._service_identity("systemctl", "test.service")


def test_service_is_inactive_refuses_other_systemctl_errors(monkeypatch) -> None:
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 4),
    )

    with pytest.raises(RuntimeError, match="previous service state is unavailable"):
        release._service_is_inactive("systemctl", "test.service")


def test_service_is_inactive_refuses_missing_unit_reported_as_inactive(monkeypatch) -> None:
    active_checks = 0

    def systemctl(command: list[str], **_kwargs) -> subprocess.CompletedProcess:
        nonlocal active_checks
        if command[1] == "is-active":
            active_checks += 1
            return subprocess.CompletedProcess(command, 3)
        if "--property=LoadState" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="LoadState=not-found\nActiveState=inactive\n",
            )
        return subprocess.CompletedProcess(command, 0, stdout="inactive\n")

    monkeypatch.setattr(
        release.subprocess,
        "run",
        systemctl,
    )

    with pytest.raises(RuntimeError, match="previous service state is unavailable"):
        release._service_is_inactive("systemctl", "missing.service")
    assert active_checks == 1


def test_service_is_inactive_refuses_unit_missing_during_confirmation(
    monkeypatch,
) -> None:
    responses = [
        subprocess.CompletedProcess([], 3),
        subprocess.CompletedProcess(
            [], 0, stdout="LoadState=loaded\nActiveState=inactive\n"
        ),
        subprocess.CompletedProcess([], 3),
        subprocess.CompletedProcess(
            [], 0, stdout="LoadState=not-found\nActiveState=inactive\n"
        ),
    ]
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *_args, **_kwargs: responses.pop(0),
    )

    with pytest.raises(RuntimeError, match="previous service state is unavailable"):
        release._service_is_inactive("systemctl", "missing.service")


@pytest.mark.parametrize("state", ["activating", "deactivating", "reloading", "unknown"])
def test_service_is_inactive_refuses_systemd_transitions(monkeypatch, state: str) -> None:
    responses = [
        subprocess.CompletedProcess([], 3),
        subprocess.CompletedProcess(
            [], 0, stdout=f"LoadState=loaded\nActiveState={state}\n"
        ),
    ]
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda *_args, **_kwargs: responses.pop(0),
    )

    with pytest.raises(RuntimeError, match="previous service is transitioning"):
        release._service_is_inactive("systemctl", "test.service")


def test_inactive_recovery_has_no_caller_controlled_bypass(capsys) -> None:
    deploy = DEPLOY_PATH.read_text(encoding="utf-8")
    assert "allow-inactive-previous-service" not in deploy

    with pytest.raises(SystemExit):
        release._parser().parse_args(
            [
                "activate",
                "--artifact",
                "/tmp/release.whl",
                "--artifact-sha256",
                "a" * 64,
                "--commit",
                "b" * 40,
                "--signature",
                "/tmp/release.sig",
                "--manifest-sha256",
                "c" * 64,
                "--signature-sha256",
                "d" * 64,
                "--release-public-key-sha256",
                "e" * 64,
                "--service",
                "test.service",
                "--health-url",
                "http://127.0.0.1:8642/health",
                "--allow-inactive-previous-service",
            ]
        )
    assert (
        "unrecognized arguments: --allow-inactive-previous-service"
        in capsys.readouterr().err
    )


def test_secure_path_components_reject_symlinked_ancestry(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)

    with pytest.raises(RuntimeError, match="contains a symlink"):
        release._assert_secure_owned_path_components(linked / "lazy")


def _assert_profile_trees(args: argparse.Namespace, prefix: str) -> None:
    for root in args.profile_roots:
        for profile, skills in release.PROFILE_SKILLS.items():
            for skill in skills:
                text = (root / profile / "skills" / skill / "SKILL.md").read_text(
                    encoding="utf-8"
                )
                assert text == f"{prefix} {profile}/skills/{skill}\n"
        for name in ("eng_review_workflow", "eng_eval", "operator-root", "review-runtime.json"):
            path = root / "engineering" / "runtime" / name
            assert path.read_text(encoding="utf-8") == f"{prefix} engineering/runtime/{name}\n"
            expected_mode = 0o555 if name in {"eng_review_workflow", "eng_eval"} else 0o600
            assert path.stat().st_mode & 0o777 == expected_mode


def _patch_activation_runtime(
    previous_commit: str | None = None, *, seal_directories: bool = False
) -> None:
    release._validate_artifact = lambda _args: None
    if not seal_directories:
        release._seal_release_directories = lambda _root: None
    release.release_manifest.verify_release = lambda **_kwargs: {}
    release._probe = lambda *_args, **_kwargs: True
    release._service_identity = lambda *_args: "service-v1"
    release._service_is_inactive = lambda *_args: True
    release._capture_health_identity = lambda _url: release._HealthIdentity(
        "open-computer", "0.18.8", None
    )
    release._run = lambda command, **_kwargs: subprocess.CompletedProcess(command, 0)
    if previous_commit is not None:
        release._release_commit = lambda _path: previous_commit


def _wait_for_crash(pid: int) -> None:
    _pid, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) or os.WIFSIGNALED(status)
    if os.WIFEXITED(status):
        assert os.WEXITSTATUS(status) in {91, 92}
    else:
        assert os.WTERMSIG(status) == signal.SIGKILL  # windows-footgun: ok - POSIX crash test


def _mock_inactive_service(monkeypatch) -> None:
    """Model the post-stop systemd state for activation recovery tests."""
    monkeypatch.setattr(release, "_service_is_inactive", lambda *_args: True)


def _crash_activation(
    args: argparse.Namespace,
    final_release: Path,
    phase: str,
    *,
    previous_commit: str,
) -> None:
    pid = os.fork()  # windows-footgun: ok - POSIX crash-recovery test
    if pid == 0:
        _patch_activation_runtime(
            previous_commit,
            seal_directories=os.geteuid() == 0,  # windows-footgun: ok - root recovery proof
        )
        signature_install = final_release / release.release_manifest.SIGNATURE_NAME
        if phase == "signature":
            real_copy = release._copy_approved_artifact

            def crash_after_signature(source, destination, expected):
                real_copy(source, destination, expected)
                if destination == signature_install:
                    os._exit(91)

            release._copy_approved_artifact = crash_after_signature
        elif phase == "control":
            real_install = release._atomic_install
            calls = 0

            def crash_after_control(*install_args, **install_kwargs):
                nonlocal calls
                real_install(*install_args, **install_kwargs)
                calls += 1
                if calls == 1:
                    os._exit(91)

            release._atomic_install = crash_after_control
        elif phase == "profile":
            real_publish = release._ProfileTreeTransaction.publish

            def crash_after_profiles(self):
                real_publish(self)
                os._exit(91)

            release._ProfileTreeTransaction.publish = crash_after_profiles
        elif phase == "link":
            real_link = release._atomic_symlink

            def crash_after_current(target, link):
                real_link(target, link)
                if link == args.current_link:
                    os._exit(91)

            release._atomic_symlink = crash_after_current
        elif phase == "ledger":
            real_ledger = release._write_ledger

            def crash_after_ledger(path, payload):
                real_ledger(path, payload)
                os.kill(os.getpid(), signal.SIGKILL)  # windows-footgun: ok - POSIX crash test

            release._write_ledger = crash_after_ledger
        elif phase == "health":
            real_atomic_json = release._atomic_json

            def crash_after_health(path, payload, mode):
                real_atomic_json(path, payload, mode)
                if payload.get("phase") == "health_verified":
                    os.kill(os.getpid(), signal.SIGKILL)  # windows-footgun: ok - POSIX crash test

            release._atomic_json = crash_after_health
        else:
            raise AssertionError(f"unknown crash phase: {phase}")
        release._activate_for_test(args)
        os._exit(99)
    _wait_for_crash(pid)


def _assert_completed_activation(
    args: argparse.Namespace, final_release: Path, previous: Path
) -> None:
    assert args.current_link.resolve() == final_release
    assert args.previous_link.resolve() == previous
    _assert_profile_trees(args, "new")
    ledgers = [path for path in args.ledger_root.glob("*.json") if not path.name.startswith(".")]
    assert len(ledgers) == 1
    assert ledgers[0].stat().st_mode & 0o777 == 0o444
    ledger = json.loads(ledgers[0].read_text(encoding="ascii"))
    assert ledger["schema_version"] == 2
    assert ledger["git_commit"] == args.commit
    assert ledger["signature_sha256"] == args.signature_sha256
    assert not list(args.ledger_root.glob(".*activation*"))
    for root in args.profile_roots:
        assert not list(root.rglob("*.staged.*"))
        assert not list(root.rglob("*.rollback.*"))
        assert not list(root.rglob("*.restore.*"))


def test_profile_prepare_failure_cleans_partial_staging(tmp_path: Path, monkeypatch) -> None:
    payload = tmp_path / "payload"
    _profile_trees(payload.parent, "new")
    payload = payload.parent / "profile-control"
    roots = _live_profile_roots(tmp_path / "live")
    transaction = release._ProfileTreeTransaction(payload, roots)
    real_copy = release._copy_profile_tree
    calls = 0

    def fail_during_second_copy(source: Path, destination: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            destination.mkdir()
            (destination / "partial").write_text("partial\n", encoding="utf-8")
            raise OSError("injected staging failure")
        real_copy(source, destination)

    monkeypatch.setattr(release, "_copy_profile_tree", fail_during_second_copy)

    with pytest.raises(OSError, match="injected staging failure"):
        transaction.prepare()
    assert transaction.rollback() == []
    assert not list((tmp_path / "live").rglob("*.staged.*"))
    for root in roots:
        assert (
            root / "engineering" / "skills" / "eng-pipeline" / "SKILL.md"
        ).read_text(encoding="utf-8").startswith("old ")


def test_activate_bootstraps_without_existing_current_release(tmp_path: Path, monkeypatch) -> None:
    args, final_release, _ = _activation_fixture(tmp_path)
    commands: list[list[str]] = []
    baseline = release._HealthIdentity("open-computer", "0.18.8", None)
    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_capture_health_identity", lambda _url: baseline)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: commands.append(command)
        or subprocess.CompletedProcess(command, 0),
    )

    assert release._activate_for_test(args) == 0

    assert args.current_link.resolve() == final_release
    assert not args.previous_link.exists()
    assert args.lazy_install_root.stat().st_mode & 0o777 == 0o700
    assert args.launcher_install.read_bytes() == (final_release / release.RELEASE_LAUNCHER).read_bytes()
    assert args.verifier_install.read_bytes() == (final_release / release.RELEASE_VERIFIER).read_bytes()
    assert args.unit_install.read_bytes() == (final_release / release.RELEASE_UNIT).read_bytes()
    assert commands == [
        [os.fspath(tmp_path / "fake-systemctl"), "daemon-reload"],
        [
            os.fspath(tmp_path / "fake-systemctl"),
            "restart",
            "test-hermes-gateway.service",
        ],
    ]
    ledgers = list(args.ledger_root.glob("*.json"))
    assert len(ledgers) == 1
    _assert_profile_trees(args, "new")
    assert not list(args.ledger_root.glob(".*activation*"))


def test_activate_recovers_from_an_inactive_predecessor(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    commands: list[list[str]] = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: "b" * 40)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    identity_calls = 0

    def service_identity(*_args: object) -> str:
        nonlocal identity_calls
        identity_calls += 1
        if identity_calls == 1:
            raise subprocess.CalledProcessError(3, ["systemctl", "is-active"])
        return "candidate-service"

    monkeypatch.setattr(release, "_service_identity", service_identity)
    monkeypatch.setattr(
        release, "_service_definition_identity", lambda *_args: "previous-service"
    )
    monkeypatch.setattr(release, "_service_is_inactive", lambda *_args: True)
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: commands.append(command)
        or subprocess.CompletedProcess(command, 0),
    )

    assert release._activate_for_test(args) == 0

    assert args.current_link.resolve() == final_release
    assert args.previous_link.resolve() == previous
    assert identity_calls >= 3
    assert [command[1] for command in commands].count("restart") == 1


def test_inactive_predecessor_is_not_accepted_before_signature_verification(
    tmp_path: Path, monkeypatch
) -> None:
    args, _final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    systemd_checks = 0

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: "b" * 40)

    def service_identity(*_args: object) -> str:
        nonlocal systemd_checks
        systemd_checks += 1
        raise subprocess.CalledProcessError(3, ["systemctl", "is-active"])

    monkeypatch.setattr(release, "_service_identity", service_identity)
    monkeypatch.setattr(release, "_service_is_inactive", lambda *_args: True)
    monkeypatch.setattr(release, "_verify_prior_state", lambda *_args: None)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(
        release.release_manifest,
        "verify_release",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("invalid signature")),
    )

    with pytest.raises(RuntimeError, match="invalid signature"):
        release._activate_for_test(args)

    assert systemd_checks == 0
    assert args.current_link.resolve() == previous
    assert not list(args.ledger_root.glob(".*activation.json"))


@pytest.mark.parametrize(
    "prerequisite_failure",
    [None, "stop", "active", "transitioning"],
    ids=["stop-confirmed", "stop-failed", "still-active", "transitioning"],
)
def test_inactive_predecessor_recovery_requires_confirmed_candidate_stop(
    tmp_path: Path, monkeypatch, prerequisite_failure: str | None
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    events: list[tuple[str, object]] = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: "b" * 40)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    identity_calls = 0

    def service_identity(*_args: object) -> str:
        nonlocal identity_calls
        identity_calls += 1
        if identity_calls == 1:
            raise subprocess.CalledProcessError(3, ["systemctl", "is-active"])
        return "candidate-service"

    inactive_checks = 0

    def service_is_inactive(*_args: object) -> bool:
        nonlocal inactive_checks
        inactive_checks += 1
        if inactive_checks <= 2 or prerequisite_failure is None:
            return True
        if prerequisite_failure == "transitioning":
            raise RuntimeError("previous service is transitioning")
        return False

    monkeypatch.setattr(release, "_service_identity", service_identity)
    monkeypatch.setattr(
        release, "_service_definition_identity", lambda *_args: "previous-service"
    )
    monkeypatch.setattr(release, "_service_is_inactive", service_is_inactive)
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: False)

    def tracked_restore_snapshot(*restore_args, **restore_kwargs):
        events.append(("restore", restore_args[0]["target"]))

    monkeypatch.setattr(release, "_restore_snapshot", tracked_restore_snapshot)
    monkeypatch.setattr(release, "_verify_prior_state", lambda *_args: None)

    def run(command: list[str], **_kwargs) -> subprocess.CompletedProcess:
        events.append(("command", command))
        if command[1] == "stop" and prerequisite_failure == "stop":
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(release, "_run", run)

    expected_error = (
        "commit-bound health"
        if prerequisite_failure is None
        else "durable recovery was incomplete"
    )
    with pytest.raises(RuntimeError, match=expected_error):
        release._activate_for_test(args)

    commands = [value for kind, value in events if kind == "command"]
    assert [command[1] for command in commands].count("restart") == 1
    assert [command[1] for command in commands].count("stop") == 1
    stop_index = next(
        index
        for index, event in enumerate(events)
        if event[0] == "command" and event[1][1] == "stop"
    )
    journals = list(args.ledger_root.glob(".*activation.json"))
    if prerequisite_failure is None:
        restore_index = next(
            index for index, event in enumerate(events) if event[0] == "restore"
        )
        assert stop_index < restore_index
        assert args.current_link.resolve() == previous
        assert journals == []
    else:
        assert not any(kind == "restore" for kind, _value in events)
        assert args.current_link.resolve() == final_release
        assert len(journals) == 1


def test_active_predecessor_recovery_stops_candidate_before_restoration(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    events: list[tuple[str, object]] = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: "b" * 40)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_service_is_inactive", lambda *_args: True)
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(release, "_verify_prior_state", lambda *_args: None)

    def tracked_restore_snapshot(*restore_args, **_kwargs):
        events.append(("restore", restore_args[0]["target"]))

    def run(command: list[str], **_kwargs) -> subprocess.CompletedProcess:
        events.append(("command", command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(release, "_restore_snapshot", tracked_restore_snapshot)
    monkeypatch.setattr(release, "_run", run)

    with pytest.raises(RuntimeError, match="commit-bound health"):
        release._activate_for_test(args)

    stop_index = next(
        index
        for index, event in enumerate(events)
        if event[0] == "command" and event[1][1] == "stop"
    )
    restore_index = next(
        index for index, event in enumerate(events) if event[0] == "restore"
    )
    assert stop_index < restore_index
    assert sum(
        event[0] == "command" and event[1][1] == "restart" for event in events
    ) == 2


def test_inactive_prior_state_verification_compares_systemd_identity(
    tmp_path: Path, monkeypatch
) -> None:
    previous = tmp_path / "previous-release"
    previous.mkdir()
    current = tmp_path / "current"
    release._atomic_symlink(previous, current)
    args = argparse.Namespace(
        current_link=current,
        systemctl="systemctl",
        service="test.service",
        health_url="http://127.0.0.1/health",
        health_attempts=1,
    )
    journal = {
        "previous_service_identity": "expected-service",
        "previous_service_active": False,
        "previous_commit": "b" * 40,
    }
    monkeypatch.setattr(
        release, "_inactive_service_identity", lambda *_args: "changed-service"
    )

    with pytest.raises(RuntimeError, match="systemd service identity did not recover"):
        release._verify_prior_state(args, journal, previous, None, [], [])


def test_profile_backup_cleanup_failure_resumes_healthy_release(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _ = _activation_fixture(tmp_path)
    baseline = release._HealthIdentity("open-computer", "0.18.8", None)
    real_rmtree = release.shutil.rmtree
    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_capture_health_identity", lambda _url: baseline)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    def fail_backup_cleanup(path: Path, *args, **kwargs) -> None:
        if ".rollback." in Path(path).name:
            raise OSError("injected backup cleanup failure")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(release.shutil, "rmtree", fail_backup_cleanup)

    with pytest.raises(OSError, match="injected backup cleanup failure"):
        release._activate_for_test(args)
    assert args.current_link.resolve() == final_release
    _assert_profile_trees(args, "new")
    assert list(args.ledger_root.glob(".*activation.json"))

    monkeypatch.setattr(release.shutil, "rmtree", real_rmtree)
    assert release._activate_for_test(args) == 0
    assert not list(args.ledger_root.glob(".*activation*"))


@requires_root_activation
def test_failed_first_activation_restores_original_controls(tmp_path: Path, monkeypatch) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    baseline = release._HealthIdentity("open-computer", "0.18.8", None)
    probe_results = iter((False, True))
    probes: list[tuple[str | None, release._HealthIdentity | None]] = []
    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_capture_health_identity", lambda _url: baseline)
    monkeypatch.setattr(
        release,
        "_probe",
        lambda _url, commit, **kwargs: probes.append(
            (commit, kwargs.get("expected_identity"))
        )
        or next(probe_results),
    )
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(RuntimeError, match="commit-bound health"):
        release._activate_for_test(args)

    assert not args.current_link.exists()
    assert not args.previous_link.exists()
    assert not (final_release / release.release_manifest.SIGNATURE_NAME).exists()
    for path, original in old_controls.items():
        assert path.read_bytes() == original
    _assert_profile_trees(args, "old")
    assert probes == [(args.commit, None), (None, baseline)]
    assert not list(args.ledger_root.glob("*.json")) if args.ledger_root.exists() else True


def test_failed_first_activation_accepts_restarted_service_with_same_unit(
    tmp_path: Path, monkeypatch
) -> None:
    args, _final_release, _old_controls = _activation_fixture(tmp_path)
    baseline = release._HealthIdentity("open-computer", "0.18.8", None)
    show_calls = 0
    restart_calls = 0

    def run(command: list[str], **_kwargs) -> subprocess.CompletedProcess:
        nonlocal restart_calls, show_calls
        if command[1:4] == ["is-active", "--quiet", args.service]:
            return subprocess.CompletedProcess(command, 0)
        if command[1] == "show":
            show_calls += 1
            stdout = (
                "ExecStart={ path=/old/python ; argv[]=/old/python -m gateway ; "
                "ignore_errors=no ; start_time=[now] ; stop_time=[n/a] ; "
                f"pid={100 + show_calls} ; code=(null) ; status=0/0 }}\n"
                "FragmentPath=/etc/systemd/system/hermes-gateway.service\n"
                "DropInPaths=/etc/systemd/system/hermes-gateway.service.d/old.conf\n"
            )
            return subprocess.CompletedProcess(command, 0, stdout=stdout)
        if command[1:3] == ["restart", args.service]:
            restart_calls += 1
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release, "_capture_health_identity", lambda _url: baseline)
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(release, "_service_is_inactive", lambda *_args: True)
    monkeypatch.setattr(release, "_run", run)

    verify_calls = 0

    def reject_stale_runtime_config_after_preflight(**_kwargs) -> dict:
        nonlocal verify_calls
        verify_calls += 1
        if verify_calls == 2:
            raise release.release_manifest.ManifestError(
                "runtime config digest mismatch: /root/.hermes/config.yaml"
            )
        return {}

    monkeypatch.setattr(
        release.release_manifest,
        "verify_release",
        reject_stale_runtime_config_after_preflight,
    )

    with pytest.raises(
        release.release_manifest.ManifestError,
        match="runtime config digest mismatch",
    ):
        release._activate_for_test(args)

    assert show_calls == 2
    assert restart_calls == 1
    assert not list(args.ledger_root.glob(".*activation*"))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("start_time=[before]", "start_time=[after]"),
        ("stop_time=[before]", "stop_time=[after]"),
        ("pid=101", "pid=202"),
        ("code=(exited)", "code=(killed)"),
        ("status=0/0", "status=1/FAILURE"),
    ],
)
def test_service_identity_normalization_ignores_process_metadata(
    old: str, new: str
) -> None:
    identity = (
        "ExecStart={ path=/old/python ; argv[]=/old/python -m gateway ; "
        "ignore_errors=no ; start_time=[before] ; stop_time=[before] ; "
        "pid=101 ; code=(exited) ; status=0/0 }\n"
        "FragmentPath=/etc/systemd/system/hermes-gateway.service\n"
        "DropInPaths=/etc/systemd/system/hermes-gateway.service.d/old.conf\n"
    )

    assert release._same_service_identity(identity.replace(old, new), identity)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("path=/old/python", "path=/attacker/python"),
        ("argv[]=/old/python -m gateway", "argv[]=/attacker/python -m gateway"),
        ("ignore_errors=no", "ignore_errors=yes"),
        (
            "FragmentPath=/etc/systemd/system/hermes-gateway.service",
            "FragmentPath=/tmp/attacker.service",
        ),
        ("old.conf", "attacker.conf"),
    ],
)
def test_service_identity_normalization_retains_configuration(
    old: str, new: str
) -> None:
    identity = (
        "ExecStart={ path=/old/python ; argv[]=/old/python -m gateway ; "
        "ignore_errors=no ; start_time=[before] ; stop_time=[n/a] ; "
        "pid=101 ; code=(null) ; status=0/0 }\n"
        "FragmentPath=/etc/systemd/system/hermes-gateway.service\n"
        "DropInPaths=/etc/systemd/system/hermes-gateway.service.d/old.conf\n"
    )

    assert not release._same_service_identity(identity.replace(old, new), identity)


@requires_root_activation
def test_failed_first_activation_rejects_changed_systemd_identity(
    tmp_path: Path, monkeypatch
) -> None:
    args, _final_release, _old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    service_identities = iter(("service-v1", "attacker-service"))
    baseline = release._HealthIdentity("open-computer", "0.18.8", None)
    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(
        release, "_service_identity", lambda *_args: next(service_identities)
    )
    monkeypatch.setattr(release, "_capture_health_identity", lambda _url: baseline)
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(RuntimeError, match="systemd service identity did not recover"):
        release._activate_for_test(args)


def test_profile_rollback_error_does_not_skip_service_recovery(
    tmp_path: Path, monkeypatch
) -> None:
    args, _final_release, _old_controls = _activation_fixture(tmp_path)
    baseline = release._HealthIdentity("open-computer", "0.18.8", None)
    probe_results = iter((False, True))
    commands: list[list[str]] = []
    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_capture_health_identity", lambda _url: baseline)
    monkeypatch.setattr(release, "_service_is_inactive", lambda *_args: True)
    monkeypatch.setattr(
        release,
        "_probe",
        lambda *_args, **_kwargs: next(probe_results),
    )
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: commands.append(command)
        or subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(
        release,
        "_restore_snapshot",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("injected profile restore failure")
        ),
    )

    with pytest.raises(RuntimeError, match="durable recovery was incomplete"):
        release._activate_for_test(args)

    assert commands[-2:] == [
        [os.fspath(tmp_path / "fake-systemctl"), "daemon-reload"],
        [
            os.fspath(tmp_path / "fake-systemctl"),
            "restart",
            "test-hermes-gateway.service",
        ],
    ]


def test_post_health_ledger_failure_finalizes_same_candidate_on_retry(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    older = args.release_root / "older-release"
    older.mkdir()
    release._atomic_symlink(older, args.previous_link)
    previous_commit = "b" * 40
    probes: list[str | None] = []
    real_write_ledger = release._write_ledger

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(
        release,
        "_probe",
        lambda _url, commit, **_kwargs: probes.append(commit) or True,
    )
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(
        release,
        "_write_ledger",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        release._activate_for_test(args)

    assert args.current_link.resolve() == final_release
    assert args.previous_link.resolve() == previous
    assert probes == [args.commit, args.commit]
    assert (final_release / release.release_manifest.SIGNATURE_NAME).exists()
    assert all(path.read_bytes() != original for path, original in old_controls.items())
    _assert_profile_trees(args, "new")
    assert list(args.ledger_root.glob(".*activation.json"))

    monkeypatch.setattr(release, "_write_ledger", real_write_ledger)
    assert release._activate_for_test(args) == 0
    _assert_completed_activation(args, final_release, previous)


@requires_root_activation
def test_post_health_candidate_integrity_failure_rolls_back(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    older = args.release_root / "older-release"
    older.mkdir()
    release._atomic_symlink(older, args.previous_link)
    previous_commit = "b" * 40
    verify_calls = 0
    probes: list[str | None] = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)

    def fail_final_candidate_verification(**_kwargs) -> dict:
        nonlocal verify_calls
        verify_calls += 1
        if verify_calls == 4:
            raise release.release_manifest.ReleaseIntegrityMismatch(
                "release tree digest mismatch"
            )
        return {}

    monkeypatch.setattr(
        release.release_manifest,
        "verify_release",
        fail_final_candidate_verification,
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(
        release,
        "_probe",
        lambda _url, commit, **_kwargs: probes.append(commit) or True,
    )
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(RuntimeError, match="candidate activation validation failed"):
        release._activate_for_test(args)

    assert verify_calls == 4
    assert args.current_link.resolve() == previous
    assert args.previous_link.resolve() == older
    assert probes == [args.commit, previous_commit]
    assert not (final_release / release.release_manifest.SIGNATURE_NAME).exists()
    assert all(path.read_bytes() == original for path, original in old_controls.items())
    _assert_profile_trees(args, "old")
    assert not list(args.ledger_root.glob(".*activation*"))
    assert not list(args.ledger_root.glob("*.json"))


@requires_root_activation
def test_post_health_deleted_candidate_tree_rolls_back(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    verify_calls = 0

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)

    def delete_final_candidate(**_kwargs) -> dict:
        nonlocal verify_calls
        verify_calls += 1
        if verify_calls == 4:
            release.shutil.rmtree(final_release)
            raise release.release_manifest.ReleaseIntegrityViolation(
                "release tree disappeared"
            )
        return {}

    monkeypatch.setattr(
        release.release_manifest, "verify_release", delete_final_candidate
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(RuntimeError, match="candidate activation validation failed"):
        release._activate_for_test(args)

    assert verify_calls == 4
    assert args.current_link.resolve() == previous
    assert not final_release.exists()
    assert all(path.read_bytes() == original for path, original in old_controls.items())
    _assert_profile_trees(args, "old")
    assert not list(args.ledger_root.glob(".*activation*"))
    assert not list(args.ledger_root.glob("*.json"))


@pytest.mark.parametrize("mutation", ["delete", "symlink"])
@requires_root_activation
def test_post_health_structural_control_violation_rolls_back(
    tmp_path: Path, monkeypatch, mutation: str
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    mutated = False
    probes: list[str | None] = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")

    def probe(_url, commit, **_kwargs) -> bool:
        nonlocal mutated
        probes.append(commit)
        if commit == args.commit and not mutated:
            args.launcher_install.unlink()
            if mutation == "symlink":
                args.launcher_install.symlink_to(final_release / "bin" / "python")
            mutated = True
        return True

    monkeypatch.setattr(release, "_probe", probe)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(
        RuntimeError, match="deployed release control is unavailable or unsafe"
    ):
        release._activate_for_test(args)

    assert mutated
    assert args.current_link.resolve() == previous
    assert not args.previous_link.exists()
    assert probes == [args.commit, previous_commit]
    assert all(path.read_bytes() == original for path, original in old_controls.items())
    _assert_profile_trees(args, "old")
    assert not list(args.ledger_root.glob(".*activation*"))
    assert not list(args.ledger_root.glob("*.json"))


@requires_root_activation
def test_final_health_probe_mutation_is_caught_before_ledger(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    candidate_probes = 0
    probes: list[str | None] = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")

    def probe(_url, commit, **_kwargs) -> bool:
        nonlocal candidate_probes
        probes.append(commit)
        if commit == args.commit:
            candidate_probes += 1
            if candidate_probes == 2:
                args.launcher_install.unlink()
        return True

    monkeypatch.setattr(release, "_probe", probe)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(
        RuntimeError, match="deployed release control is unavailable or unsafe"
    ):
        release._activate_for_test(args)

    assert candidate_probes == 2
    assert probes == [args.commit, args.commit, previous_commit]
    assert args.current_link.resolve() == previous
    assert all(path.read_bytes() == original for path, original in old_controls.items())
    assert not list(args.ledger_root.glob("*.json"))


@pytest.mark.skipif(_test_effective_uid() != 0, reason="ownership mutation requires root")
def test_post_health_release_owner_violation_rolls_back_before_ledger(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    runtime = final_release / "bin" / "python"
    mutated = False

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")

    def probe(_url, commit, **_kwargs) -> bool:
        nonlocal mutated
        if commit == args.commit and not mutated:
            os.chown(runtime, 65534, -1)
            mutated = True
        return True

    monkeypatch.setattr(release, "_probe", probe)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    try:
        with pytest.raises(
            RuntimeError, match="candidate activation validation failed"
        ):
            release._activate_for_test(args)

        assert mutated
        assert args.current_link.resolve() == previous
        assert not args.previous_link.exists()
        assert all(
            path.read_bytes() == original for path, original in old_controls.items()
        )
        _assert_profile_trees(args, "old")
        assert not list(args.ledger_root.glob(".*activation*"))
        assert not list(args.ledger_root.glob("*.json"))
    finally:
        os.chown(runtime, _test_effective_uid(), -1)


@requires_root_activation
def test_crash_retry_reads_health_verified_journal_before_damaged_candidate(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40

    _crash_activation(
        args,
        final_release,
        "health",
        previous_commit=previous_commit,
    )
    journal = next(args.ledger_root.glob(".*activation.json"))
    assert json.loads(journal.read_text(encoding="ascii"))["phase"] == "health_verified"
    (final_release / release.RELEASE_LAUNCHER).unlink()

    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    with pytest.raises(
        RuntimeError, match="candidate activation validation failed"
    ):
        release._activate_for_test(args)

    assert args.current_link.resolve() == previous
    assert not args.previous_link.exists()
    assert all(path.read_bytes() == original for path, original in old_controls.items())
    _assert_profile_trees(args, "old")
    assert not list(args.ledger_root.glob(".*activation*"))
    assert not list(args.ledger_root.glob("*.json"))


@pytest.mark.parametrize("failure", ["service", "integrity_io", "health_io"])
def test_post_health_operational_failure_preserves_resumable_candidate(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    identity_calls = 0
    probe_calls = 0
    verify_calls = 0

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    def verify_release(**_kwargs) -> dict:
        nonlocal verify_calls
        verify_calls += 1
        if failure == "integrity_io" and verify_calls == 4:
            raise OSError("temporary release read failure")
        return {}

    monkeypatch.setattr(release.release_manifest, "verify_release", verify_release)

    def service_identity(*_args) -> str:
        nonlocal identity_calls
        identity_calls += 1
        if failure == "service" and identity_calls == 3:
            raise RuntimeError("systemctl temporarily unavailable")
        return "service-v1"

    def probe(*_args, **_kwargs) -> bool:
        nonlocal probe_calls
        probe_calls += 1
        if failure == "health_io" and probe_calls == 2:
            raise release._HealthProbeUnavailable(
                "health endpoint temporarily unavailable"
            )
        return True

    monkeypatch.setattr(release, "_service_identity", service_identity)
    monkeypatch.setattr(release, "_probe", probe)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    expected_error = (
        "commit-bound health"
        if failure == "health"
        else (
            "systemctl temporarily unavailable"
            if failure == "service"
            else (
                "temporary release read failure"
                if failure == "integrity_io"
                else "health endpoint temporarily unavailable"
            )
        )
    )
    expected_type = (
        OSError
        if failure == "integrity_io"
        else (
            release._HealthProbeUnavailable
            if failure == "health_io"
            else RuntimeError
        )
    )
    with pytest.raises(expected_type, match=expected_error):
        release._activate_for_test(args)

    assert args.current_link.resolve() == final_release
    assert not args.previous_link.exists()
    assert (final_release / release.release_manifest.SIGNATURE_NAME).exists()
    assert list(args.ledger_root.glob(".*activation.json"))
    assert not [
        path
        for path in args.ledger_root.glob("*.json")
        if not path.name.startswith(".")
    ]

    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    assert release._activate_for_test(args) == 0
    _assert_completed_activation(args, final_release, previous)


@requires_root_activation
@pytest.mark.parametrize("failure", ["health", "service-identity"])
def test_post_health_invalid_candidate_runtime_rolls_back(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    probe_calls = 0
    identity_calls = 0

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    def service_identity(*_args) -> str:
        nonlocal identity_calls
        identity_calls += 1
        if failure == "service-identity" and identity_calls == 3:
            return "attacker-service"
        return "service-v1"

    monkeypatch.setattr(release, "_service_identity", service_identity)

    def probe(*_args, **_kwargs) -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return not (failure == "health" and probe_calls == 2)

    monkeypatch.setattr(release, "_probe", probe)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    expected_error = (
        "commit-bound health"
        if failure == "health"
        else "systemd service identity changed"
    )
    with pytest.raises(RuntimeError, match=expected_error):
        release._activate_for_test(args)

    assert args.current_link.resolve() == previous
    assert not (final_release / release.release_manifest.SIGNATURE_NAME).exists()
    assert all(path.read_bytes() == original for path, original in old_controls.items())
    _assert_profile_trees(args, "old")
    assert not list(args.ledger_root.glob(".*activation*"))


def test_completed_transaction_integrity_failure_is_not_rolled_back(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    real_cleanup = release._cleanup_committed_debris

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(
        release,
        "_cleanup_committed_debris",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("injected cleanup failure")
        ),
    )

    with pytest.raises(OSError, match="injected cleanup failure"):
        release._activate_for_test(args)

    journal = next(args.ledger_root.glob(".*activation.json"))
    assert json.loads(journal.read_text(encoding="ascii"))["phase"] == "completed"
    assert list(args.ledger_root.glob("*.json"))

    monkeypatch.setattr(release, "_cleanup_committed_debris", real_cleanup)
    monkeypatch.setattr(
        release.release_manifest,
        "verify_release",
        lambda **_kwargs: (_ for _ in ()).throw(
            release.release_manifest.ReleaseIntegrityMismatch(
                "release tree digest mismatch"
            )
        ),
    )
    with pytest.raises(RuntimeError, match="candidate activation validation failed"):
        release._activate_for_test(args)

    assert args.current_link.resolve() == final_release
    assert args.previous_link.resolve() == previous
    assert (final_release / release.release_manifest.SIGNATURE_NAME).exists()
    assert journal.exists()
    assert list(args.ledger_root.glob("*.json"))


def test_written_ledger_prevents_rollback_if_completed_phase_write_crashes(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    real_atomic_json = release._atomic_json
    retention_calls = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(
        release,
        "_prune_releases",
        lambda *call_args, **call_kwargs: retention_calls.append(
            (call_args, call_kwargs)
        ),
    )

    def fail_completed_phase_write(path: Path, payload: dict, mode: int) -> None:
        if payload.get("phase") == "completed":
            raise OSError("injected completed phase write failure")
        real_atomic_json(path, payload, mode)

    monkeypatch.setattr(release, "_atomic_json", fail_completed_phase_write)
    with pytest.raises(OSError, match="completed phase write failure"):
        release._activate_for_test(args)

    journal = next(args.ledger_root.glob(".*activation.json"))
    assert json.loads(journal.read_text(encoding="ascii"))["phase"] == "health_verified"
    ledger = next(
        path
        for path in args.ledger_root.glob("*.json")
        if not path.name.startswith(".")
    )
    assert ledger.stat().st_mode & 0o777 == 0o444

    monkeypatch.setattr(release, "_atomic_json", real_atomic_json)
    monkeypatch.setattr(
        release.release_manifest,
        "verify_release",
        lambda **_kwargs: (_ for _ in ()).throw(
            release.release_manifest.ReleaseIntegrityMismatch(
                "release tree digest mismatch"
            )
        ),
    )
    with pytest.raises(RuntimeError, match="candidate activation validation failed"):
        release._activate_for_test(args)

    assert args.current_link.resolve() == final_release
    assert (final_release / release.release_manifest.SIGNATURE_NAME).exists()
    assert journal.exists()
    assert ledger.exists()

    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    assert release._activate_for_test(args) == 0
    _assert_completed_activation(args, final_release, previous)
    assert len(retention_calls) == 1


def test_valid_ledger_dominates_a_stale_prepared_journal(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    real_atomic_json = release._atomic_json
    retention_calls = []

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(
        release.release_manifest, "verify_release", lambda **_kwargs: {}
    )
    monkeypatch.setattr(
        release.release_manifest,
        "assert_secure_runtime_paths",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(
        release,
        "_prune_releases",
        lambda *call_args, **call_kwargs: retention_calls.append(
            (call_args, call_kwargs)
        ),
    )

    def fail_completed_phase_write(path: Path, payload: dict, mode: int) -> None:
        if payload.get("phase") == "completed":
            raise OSError("injected completed phase write failure")
        real_atomic_json(path, payload, mode)

    monkeypatch.setattr(release, "_atomic_json", fail_completed_phase_write)
    with pytest.raises(OSError, match="completed phase write failure"):
        release._activate_for_test(args)

    journal_path = next(args.ledger_root.glob(".*activation.json"))
    ledger_path = next(
        path
        for path in args.ledger_root.glob("*.json")
        if not path.name.startswith(".")
    )
    journal = json.loads(journal_path.read_text(encoding="ascii"))
    journal["phase"] = "prepared"
    journal["candidate_service_identity"] = None
    real_atomic_json(journal_path, journal, 0o600)

    monkeypatch.setattr(release, "_atomic_json", real_atomic_json)
    assert release._activate_for_test(args) == 0

    assert args.current_link.resolve() == final_release
    assert args.previous_link.resolve() == previous
    assert all(path.read_bytes() != original for path, original in old_controls.items())
    _assert_profile_trees(args, "new")
    assert ledger_path.exists()
    assert not list(args.ledger_root.glob(".*activation*"))
    assert len(retention_calls) == 1


@pytest.mark.parametrize("phase", ["signature", "control", "profile", "link", "ledger"])
@requires_root_activation
def test_crash_stopped_activation_recovers_and_completes_exact_release(
    tmp_path: Path, monkeypatch, phase: str
) -> None:
    args, final_release, old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    older = args.release_root / "older-release"
    older.mkdir()
    release._atomic_symlink(older, args.previous_link)
    previous_commit = "b" * 40

    _crash_activation(
        args,
        final_release,
        phase,
        previous_commit=previous_commit,
    )
    assert list(args.ledger_root.glob(".*activation.json"))

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    if os.geteuid() != 0:  # windows-footgun: ok - root-only directory sealing
        monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )

    assert release._activate_for_test(args) == 0
    _assert_completed_activation(args, final_release, previous)
    if os.geteuid() == 0:  # windows-footgun: ok - production crash-recovery proof
        assert all(
            directory.stat().st_mode & 0o777 == 0o555
            for directory in (
                final_release,
                *(path for path in final_release.rglob("*") if path.is_dir()),
            )
        )
    assert all(path.read_bytes() != original for path, original in old_controls.items())
    assert release._activate_for_test(args) == 0
    _assert_completed_activation(args, final_release, previous)


@requires_root_activation
def test_durable_recovery_survives_a_second_process_crash(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    _crash_activation(
        args,
        final_release,
        "profile",
        previous_commit=previous_commit,
    )

    pid = os.fork()  # windows-footgun: ok - POSIX crash-recovery test
    if pid == 0:
        _patch_activation_runtime(previous_commit)
        real_restore = release._restore_snapshot
        calls = 0

        def crash_during_recovery(*restore_args, **restore_kwargs):
            nonlocal calls
            real_restore(*restore_args, **restore_kwargs)
            calls += 1
            if calls == 1:
                os._exit(92)

        release._restore_snapshot = crash_during_recovery
        release._activate_for_test(args)
        os._exit(99)
    _wait_for_crash(pid)
    assert list(args.ledger_root.glob(".*activation.json"))

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_seal_release_directories", lambda _root: None)
    monkeypatch.setattr(release.release_manifest, "verify_release", lambda **_kwargs: {})
    monkeypatch.setattr(release, "_probe", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    monkeypatch.setattr(
        release,
        "_run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0),
    )
    assert release._activate_for_test(args) == 0
    _assert_completed_activation(args, final_release, previous)


def test_in_progress_journal_refuses_a_different_service_binding(
    tmp_path: Path, monkeypatch
) -> None:
    args, final_release, _old_controls = _activation_fixture(tmp_path)
    _mock_inactive_service(monkeypatch)
    previous = args.release_root / "previous-release"
    previous.mkdir()
    release._atomic_symlink(previous, args.current_link)
    previous_commit = "b" * 40
    _crash_activation(
        args,
        final_release,
        "signature",
        previous_commit=previous_commit,
    )

    monkeypatch.setattr(release, "_validate_artifact", lambda _args: None)
    monkeypatch.setattr(release, "_release_commit", lambda _path: previous_commit)
    monkeypatch.setattr(release, "_service_identity", lambda *_args: "service-v1")
    changed = argparse.Namespace(**vars(args))
    changed.service = "different.service"
    with pytest.raises(RuntimeError, match="does not match the approved deployment"):
        release._activate_for_test(changed)

    assert args.current_link.resolve() == previous
    assert list(args.ledger_root.glob(".*activation.json"))


@pytest.mark.integration
def test_prepare_builds_lock_bound_runtime_at_its_final_path(
    tmp_path: Path, monkeypatch
) -> None:
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    epoch = subprocess.run(
        ["git", "show", "-s", "--format=%ct", commit],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    wheel_dir = tmp_path / "wheel"
    wheel_dir.mkdir()
    source = tmp_path / "source"
    subprocess.run(
        ["git", "-C", str(ROOT), "worktree", "add", "--detach", str(source), commit],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        subprocess.run(
            [
                str(release.DEFAULT_UV_BIN),
                "build",
                "--wheel",
                "--no-build-isolation",
                "--offline",
                "--python",
                str(ROOT / ".venv" / "bin" / "python"),
                "--out-dir",
                str(wheel_dir),
                str(source),
            ],
            check=True,
            cwd=source,
            env={**os.environ, "SOURCE_DATE_EPOCH": epoch, "UV_OFFLINE": "1"},
        )
    finally:
        subprocess.run(
            ["git", "-C", str(ROOT), "worktree", "remove", "--force", str(source)],
            check=True,
            capture_output=True,
            text=True,
        )
    artifact = next(wheel_dir.glob("*.whl"))
    artifact.chmod(0o400)
    config = tmp_path / "config.yaml"
    config.write_text("model: pinned\n", encoding="utf-8")
    release_root = tmp_path / "releases"
    args = release._parser().parse_args(
        [
            "prepare",
            "--artifact",
            str(artifact),
            "--artifact-sha256",
            hashlib.sha256(artifact.read_bytes()).hexdigest(),
            "--commit",
            commit,
            "--repo",
            str(ROOT),
            "--review-control-commit",
            subprocess.run(
                ["git", "rev-parse", f"{commit}^"],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip(),
            "--source-python",
            str(ROOT / ".venv" / "bin" / "python"),
            "--release-root",
            str(release_root),
            "--lock-path",
            str(tmp_path / "prepare.lock"),
            "--runtime-config",
            str(config),
            "--db-backup-ref",
            "backup-test",
            "--rollback-reason",
            "integration test",
            "--created-at",
            "2026-07-13T00:00:00Z",
        ]
    )
    poisoned = tmp_path / "poisoned-pythonpath"
    for module in (
        poisoned / "gateway" / "platforms" / "api_server.py",
        poisoned / "hermes_cli" / "main.py",
    ):
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(
            "raise RuntimeError('prepare imported inherited PYTHONPATH')\n",
            encoding="ascii",
        )
        for package in (module.parent, module.parent.parent):
            (package / "__init__.py").touch()
    monkeypatch.setenv("PYTHONPATH", str(poisoned))
    monkeypatch.setenv("PYTHONSTARTUP", str(poisoned / "startup.py"))

    assert release._prepare(args) == 0

    final_release = release_root / release._release_name(
        commit, hashlib.sha256(artifact.read_bytes()).hexdigest()
    )
    python = final_release / "bin" / "python"
    hermes = final_release / "bin" / "hermes"
    assert python.is_file()
    assert release._entrypoint_is_bound(hermes, python)
    observed_prefix = subprocess.run(
        [str(python), "-c", "import sys; print(sys.prefix)"],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"},
    ).stdout.strip()
    assert observed_prefix == str(final_release)
    operator_source = final_release / "operator-source"
    expected_control_commit = subprocess.run(
        ["git", "rev-parse", f"{commit}^"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert subprocess.run(
        ["git", "-C", str(operator_source), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == expected_control_commit
    runtime = final_release / "profile-control" / "engineering" / "runtime"
    metadata = json.loads((runtime / "review-runtime.json").read_text(encoding="utf-8"))
    assert metadata["operator_root"] == str(operator_source)
    assert metadata["approved_control_plane_commit"] == expected_control_commit
    assert metadata["python_executable"] == str(python)
    assert (runtime / "eng_review_workflow").read_bytes() == (
        operator_source
        / "profile_templates"
        / "engineering"
        / "runtime"
        / "eng_review_workflow"
    ).read_bytes()
    manifest_path = final_release / release.release_manifest.MANIFEST_NAME
    assert manifest_path.is_file()
    assert all(
        path.stat().st_mode & 0o222 == 0
        for path in (final_release, *final_release.rglob("*"))
        if not path.is_symlink()
    )

    private_key, public_key = _write_keypair(tmp_path)
    signature = tmp_path / "prepared-release.sig"
    release.release_manifest.sign_manifest(manifest_path, signature, private_key)
    signature.chmod(0o400)
    verified = release.release_manifest.verify_release(
        release=final_release,
        manifest_path=manifest_path,
        signature_path=signature,
        public_key_path=public_key,
        launcher=final_release / release.RELEASE_LAUNCHER,
        verifier=final_release / release.RELEASE_VERIFIER,
        unit=final_release / release.RELEASE_UNIT,
    )
    assert verified["git_commit"] == commit
    assert not (final_release / release.release_manifest.SIGNATURE_NAME).exists()


def _runner_policy():
    from hermes_cli import runner_policy

    return runner_policy


def test_release_extras_ship_an_sdk_for_every_enabled_provider():
    """The sealed release must be able to *start* every provider it may dispatch.

    Policy enablement and runtime availability are separate facts and only the
    first was ever checked. `ENABLED_PROVIDERS` decides what the engineering
    dispatcher may spawn; `RELEASE_VENV_EXTRAS` decides what the production venv
    can import. When those disagree, dispatch passes every policy gate and the
    worker then dies at agent start-up -- a failure that cannot reproduce
    locally, because a developer checkout installs the extra either way.

    Asserting `import anthropic` here would pass in CI and prove nothing about
    production. The invariant has to compare the *build recipe* against the
    *policy*, which is what this does.
    """
    policy = _runner_policy()
    extras = set(release.RELEASE_VENV_EXTRAS)

    missing = {}
    for provider in sorted(policy.ENABLED_PROVIDERS):
        assert provider in policy.PROVIDER_REQUIRED_DISTRIBUTION, (
            f"provider {provider!r} is enabled for dispatch but nothing records "
            "which distribution it needs; add it to PROVIDER_REQUIRED_DISTRIBUTION"
        )
        required = policy.PROVIDER_REQUIRED_DISTRIBUTION[provider]
        if required is not None and required not in extras:
            missing[provider] = required

    assert not missing, (
        "release venv would not be able to start these enabled providers: "
        f"{missing}. Add the extra to RELEASE_VENV_EXTRAS (and confirm it is in "
        "uv.lock, since the release build runs --frozen --offline)."
    )


def test_release_extras_are_declared_in_pyproject():
    """Every release extra must be a real extra, or the offline build breaks.

    `uv sync --frozen --offline` fails on an unknown extra, which would take the
    whole deploy down rather than degrade quietly -- but it would do so on the
    production build host, long after review.
    """
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    declared = set(re.findall(r"^([A-Za-z0-9_.-]+) = \[", pyproject, re.MULTILINE))
    undeclared = [e for e in release.RELEASE_VENV_EXTRAS if e not in declared]
    assert not undeclared, (
        f"release extras not declared in pyproject optional-dependencies: {undeclared}"
    )


def test_release_sync_command_requests_every_declared_extra():
    """The extras constant must actually reach the `uv sync` argv.

    A constant that documents intent but is not wired into the command is worse
    than no constant: it reads as a guarantee while changing nothing.
    """
    source = HELPER_PATH.read_text(encoding="utf-8")
    assert "RELEASE_VENV_EXTRAS" in source
    # The literal pair form `"--extra", "mcp"` must be gone -- if a hardcoded
    # extra is reintroduced alongside the loop, the constant stops being the
    # single source of truth and this test is the only thing that would notice.
    assert '"--extra",\n                            "mcp",' not in source
