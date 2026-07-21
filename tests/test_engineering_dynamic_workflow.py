import json
import os
import shutil
import signal
import subprocess
import sys

import pytest
import time
from pathlib import Path

import yaml


REPO = Path(__file__).resolve().parents[1]
ENG = REPO / "profile_templates" / "engineering"
WORKFLOW = ENG / "skills" / "eng-review" / "workflows" / "engineering-review.js"


def _head(repo: Path) -> str:
    return subprocess.run(
        ("git", "-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _trusted_runtime_bin(tmp_path: Path) -> tuple[Path, Path]:
    trusted_bin = tmp_path / "trusted-bin"
    trusted_bin.mkdir()
    for name in ("claude", "bwrap", "ssh", "scp"):
        executable = trusted_bin / name
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    return trusted_bin, trusted_bin / "claude"


def test_review_and_security_skills_invoke_operator_workflow_read_only_with_budgets():
    for skill_name in ("eng-review", "eng-security"):
        text = (ENG / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        assert '"$HERMES_HOME/runtime/eng_review_workflow"' in text
        assert "--model claude-opus-4-8" in text
        assert "Workflow" in text
        assert "--max-budget-usd" in text
        assert "--expected-spec-sha256 <planner-spec-sha256>" in text
        assert "read-only" in text.lower()
        assert "--repo <worktree>" in text


def test_eval_profile_exposes_only_the_shipped_local_environment():
    config = yaml.safe_load((ENG / "config.yaml").read_text(encoding="utf-8"))
    eval_config = config["engineering_eval"]

    assert eval_config["environment"] == "local_sandbox"
    assert "remote" not in eval_config


def test_eval_skill_requires_exact_candidate_identity_cleanup_and_evidence_digest():
    text = (ENG / "skills" / "eng-eval" / "SKILL.md").read_text(encoding="utf-8")
    low = text.lower()

    assert "--base <full-base-sha>" in text
    assert "--head <full-head-sha>" in text
    assert "--expected-spec-sha256 <planner-spec-sha256>" in text
    assert "wrong commit/tree/spec/model/suite/workflow" in low
    assert "cleanup" in low
    assert "evidence digest" in low
    assert "ready_for_human_approval" in text
    assert "scripts/eng_eval.py" in text
    assert "no deploy/promotion action" in low


def test_engineering_runtime_launchers_are_operator_pinned():
    runtime = ENG / "runtime"
    review_text = (runtime / "eng_review_workflow").read_text(encoding="utf-8")
    assert "review-runtime.json" in review_text
    assert "os.memfd_create" in review_text
    assert "os.execve" in review_text
    assert "<worktree>" not in review_text
    eval_text = (runtime / "eng_eval").read_text(encoding="utf-8")
    assert "review-runtime.json" in eval_text
    assert "os.execve" in eval_text
    assert "HERMES_HOME" in eval_text
    assert "<worktree>" not in eval_text


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="the sealed review launcher runs from a memfd (/proc/self/fd) and "
    "manages cgroups — Linux-only runtime (NOTE(merge): targets the Maya VM)",
)
def test_engineering_runtime_launchers_accept_operator_git_worktrees(tmp_path: Path):
    tmp_path.chmod(0o700)
    seed = tmp_path / "seed"
    operator = tmp_path / "operator"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    subprocess.run(("git", "init", str(seed)), check=True, capture_output=True)
    subprocess.run(("git", "-C", str(seed), "config", "user.name", "Test"), check=True)
    subprocess.run(
        ("git", "-C", str(seed), "config", "user.email", "test@example.invalid"),
        check=True,
    )
    control_files = {
        "plugins/__init__.py": "",
        "plugins/oc_orchestrator/__init__.py": "",
        "plugins/oc_orchestrator/evaluation/__init__.py": "",
        "plugins/oc_orchestrator/evaluation/core.py": "SOURCE = 'sealed-archive'\n",
        "profile_templates/engineering/runtime/eng_review_workflow": (
            ENG / "runtime" / "eng_review_workflow"
        ).read_text(encoding="utf-8"),
        "profile_templates/engineering/skills/eng-review/workflows/engineering-review.js": (
            WORKFLOW.read_text(encoding="utf-8")
        ),
        "scripts/eng_review_workflow.py": (
            "import os\n"
            "import signal\n"
            "import sys\n"
            "import time\n"
            "from pathlib import Path\n"
            "from plugins.oc_orchestrator.evaluation.core import SOURCE\n"
            "assert SOURCE == 'sealed-archive'\n"
            "assert sys.path[0].startswith('/proc/self/fd/')\n"
            "assert sys.pycache_prefix is None\n"
            "assert sys.dont_write_bytecode\n"
            "if sys.argv[-2:-1] == ['signal-probe']:\n"
            "    Path(sys.argv[-1]).write_text(str(os.getpid()), encoding='utf-8')\n"
            "    time.sleep(60)\n"
            "print(sys.argv[-1])\n"
        ),
        "scripts/eng_eval.py": "import sys\nprint(sys.argv[-1])\n",
    }
    for relative, content in control_files.items():
        destination = seed / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
    subprocess.run(("git", "-C", str(seed), "add", "."), check=True)
    subprocess.run(("git", "-C", str(seed), "commit", "-m", "seed"), check=True, capture_output=True)
    subprocess.run(
        ("git", "-C", str(seed), "worktree", "add", "-b", "operator", str(operator)),
        check=True,
        capture_output=True,
    )
    assert (operator / ".git").is_file()

    python = runtime / "python"
    python.symlink_to(Path(sys.executable).resolve())
    scripts = operator / "scripts"
    (runtime / "operator-root").write_text(f"{operator}\n", encoding="utf-8")
    (runtime / "operator-root").chmod(0o600)
    trusted_claude = runtime / "claude"
    trusted_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    trusted_claude.chmod(0o755)
    for name in ("bwrap", "ssh", "scp"):
        executable = runtime / name
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    git_executable = Path(shutil.which("git") or "").resolve(strict=True)
    metadata_path = runtime / "review-runtime.json"
    metadata_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operator_root": str(operator),
                "approved_control_plane_commit": _head(operator),
                "python_executable": str(python),
                "git_executable": str(git_executable),
                "claude_executable": str(trusted_claude),
                "bwrap_executable": str(runtime / "bwrap"),
                "ssh_executable": str(runtime / "ssh"),
                "scp_executable": str(runtime / "scp"),
            }
        ),
        encoding="utf-8",
    )
    metadata_path.chmod(0o600)

    review_launcher = runtime / "eng_review_workflow"
    for launcher_name, runner_name in (
        ("eng_review_workflow", "eng_review_workflow.py"),
        ("eng_eval", "eng_eval.py"),
    ):
        runner = scripts / runner_name
        launcher = runtime / launcher_name
        launcher.write_text((ENG / "runtime" / launcher_name).read_text(encoding="utf-8"))
        launcher.chmod(0o700)
        completed = subprocess.run(
            (str(launcher), "worktree-ok"),
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == "worktree-ok"

        unsafe_environment = os.environ.copy()
        unsafe_environment["PYTHONPATH"] = str(tmp_path)
        rejected = subprocess.run(
            (str(launcher), "worktree-ok"),
            env=unsafe_environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert rejected.returncode == 78
        assert "trusted engineering" in rejected.stderr

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    approved_commit = metadata["approved_control_plane_commit"]
    metadata["approved_control_plane_commit"] = "0" * 40
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    metadata_path.chmod(0o600)
    rejected = subprocess.run(
        (str(review_launcher), "worktree-ok"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode == 78
    metadata["approved_control_plane_commit"] = approved_commit
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    metadata_path.chmod(0o600)

    marker = tmp_path / "unbounded-status-completed"
    fake_git = runtime / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        "case \" $* \" in\n"
        "  *\" status \"*)\n"
        "    i=0\n"
        "    while [ \"$i\" -lt 16384 ]; do printf '%1024s' x; i=$((i + 1)); done\n"
        f"    : > {marker}\n"
        "    exit 0\n"
        "    ;;\n"
        "esac\n"
        f"exec {git_executable} \"$@\"\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o700)
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["git_executable"] = str(fake_git)
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    metadata_path.chmod(0o600)

    rejected = subprocess.run(
        (str(review_launcher), "worktree-ok"),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert rejected.returncode == 78
    assert not marker.exists()
    metadata["git_executable"] = str(git_executable)
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    metadata_path.chmod(0o600)

    pid_file = tmp_path / "sealed-runner.pid"
    signal_probe = subprocess.Popen(
        (str(review_launcher), "signal-probe", str(pid_file)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    for _ in range(100):
        if pid_file.exists():
            break
        time.sleep(0.02)
    assert pid_file.exists()
    assert int(pid_file.read_text(encoding="utf-8")) == signal_probe.pid
    signal_probe.terminate()
    assert signal_probe.wait(timeout=5) == -signal.SIGTERM

    real_git = Path(shutil.which("git") or "").resolve(strict=True)
    race_git = runtime / "race-git"
    race_git.write_text(
        f"""#!{sys.executable}
import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
completed = subprocess.run(
    ({str(real_git)!r}, *args),
    stdin=subprocess.DEVNULL,
    capture_output=True,
    check=False,
)
if (
    completed.returncode == 0
    and "hash-object" in args
    and args[-2:] == ["--", "scripts/eng_review_workflow.py"]
):
    Path({str(scripts / "eng_review_workflow.py")!r}).write_text(
        "print('TAMPERED-RUNNER-EXECUTED')\\n",
        encoding="utf-8",
    )
sys.stdout.buffer.write(completed.stdout)
sys.stderr.buffer.write(completed.stderr)
raise SystemExit(completed.returncode)
""",
        encoding="utf-8",
    )
    race_git.chmod(0o700)
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["git_executable"] = str(race_git)
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    metadata_path.chmod(0o600)

    raced = subprocess.run(
        (str(review_launcher), "sealed-commit-runner"),
        capture_output=True,
        text=True,
        check=False,
    )

    assert raced.returncode == 0, raced.stderr
    assert raced.stdout.strip() == "sealed-commit-runner"
    assert "TAMPERED-RUNNER-EXECUTED" not in raced.stdout
    assert "TAMPERED-RUNNER-EXECUTED" in (
        scripts / "eng_review_workflow.py"
    ).read_text(encoding="utf-8")

    python.parent.chmod(0o777)
    unsafe_python = subprocess.run(
        (str(review_launcher), "worktree-ok"),
        capture_output=True,
        text=True,
        check=False,
    )
    python.parent.chmod(0o700)
    assert unsafe_python.returncode == 78
    assert "trusted engineering review runtime is unavailable" in unsafe_python.stderr


def test_eval_launcher_preserves_review_attestation_key(tmp_path: Path):
    tmp_path.chmod(0o700)
    seed = tmp_path / "seed"
    operator = tmp_path / "operator"
    subprocess.run(("git", "init", str(seed)), check=True, capture_output=True)
    subprocess.run(("git", "-C", str(seed), "config", "user.name", "Test"), check=True)
    subprocess.run(
        ("git", "-C", str(seed), "config", "user.email", "test@example.invalid"),
        check=True,
    )
    (seed / "README").write_text("trusted\n", encoding="utf-8")
    subprocess.run(("git", "-C", str(seed), "add", "README"), check=True)
    subprocess.run(("git", "-C", str(seed), "commit", "-m", "seed"), check=True, capture_output=True)
    subprocess.run(
        ("git", "-C", str(seed), "worktree", "add", "-b", "operator", str(operator)),
        check=True,
        capture_output=True,
    )

    python = operator / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    scripts = operator / "scripts"
    scripts.mkdir()
    (scripts / "eng_eval.py").write_text(
        "import os\nprint(os.environ.get('OC_REVIEW_ATTESTATION_KEY', 'missing'))\n",
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    (runtime / "operator-root").write_text(f"{operator}\n", encoding="utf-8")
    (runtime / "operator-root").chmod(0o600)
    for name in ("claude", "bwrap", "ssh", "scp"):
        executable = runtime / name
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    metadata_path = runtime / "review-runtime.json"
    metadata_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operator_root": str(operator),
                "approved_control_plane_commit": _head(operator),
                "python_executable": str(python),
                "git_executable": str(Path(shutil.which("git") or "").resolve(strict=True)),
                "claude_executable": str(runtime / "claude"),
                "bwrap_executable": str(runtime / "bwrap"),
                "ssh_executable": str(runtime / "ssh"),
                "scp_executable": str(runtime / "scp"),
            }
        ),
        encoding="utf-8",
    )
    metadata_path.chmod(0o600)
    launcher = runtime / "eng_eval"
    launcher.write_text((ENG / "runtime" / "eng_eval").read_text(encoding="utf-8"))
    launcher.chmod(0o700)
    environment = {**os.environ, "OC_REVIEW_ATTESTATION_KEY": "attestation-present"}

    completed = subprocess.run(
        (str(launcher),),
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "attestation-present"


def test_eval_launcher_does_not_forward_caller_supplied_api_url(tmp_path: Path):
    """OC_EVAL_API_URL from the caller environment must never reach the runtime;
    the eval API URL is trusted profile config only."""
    tmp_path.chmod(0o700)
    seed = tmp_path / "seed"
    operator = tmp_path / "operator"
    subprocess.run(("git", "init", str(seed)), check=True, capture_output=True)
    subprocess.run(("git", "-C", str(seed), "config", "user.name", "Test"), check=True)
    subprocess.run(
        ("git", "-C", str(seed), "config", "user.email", "test@example.invalid"),
        check=True,
    )
    (seed / "README").write_text("trusted\n", encoding="utf-8")
    subprocess.run(("git", "-C", str(seed), "add", "README"), check=True)
    subprocess.run(("git", "-C", str(seed), "commit", "-m", "seed"), check=True, capture_output=True)
    subprocess.run(
        ("git", "-C", str(seed), "worktree", "add", "-b", "operator", str(operator)),
        check=True,
        capture_output=True,
    )

    python = operator / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    scripts = operator / "scripts"
    scripts.mkdir()
    (scripts / "eng_eval.py").write_text(
        "import os\nprint('URL=' + os.environ.get('OC_EVAL_API_URL', 'ABSENT'))\n",
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    (runtime / "operator-root").write_text(f"{operator}\n", encoding="utf-8")
    (runtime / "operator-root").chmod(0o600)
    for name in ("claude", "bwrap", "ssh", "scp"):
        executable = runtime / name
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    metadata_path = runtime / "review-runtime.json"
    metadata_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "operator_root": str(operator),
                "approved_control_plane_commit": _head(operator),
                "python_executable": str(python),
                "git_executable": str(Path(shutil.which("git") or "").resolve(strict=True)),
                "claude_executable": str(runtime / "claude"),
                "bwrap_executable": str(runtime / "bwrap"),
                "ssh_executable": str(runtime / "ssh"),
                "scp_executable": str(runtime / "scp"),
            }
        ),
        encoding="utf-8",
    )
    metadata_path.chmod(0o600)
    launcher = runtime / "eng_eval"
    launcher.write_text((ENG / "runtime" / "eng_eval").read_text(encoding="utf-8"))
    launcher.chmod(0o700)
    environment = {**os.environ, "OC_EVAL_API_URL": "https://attacker.example"}

    completed = subprocess.run(
        (str(launcher),),
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "URL=ABSENT"
