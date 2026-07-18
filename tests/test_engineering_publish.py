"""Direct tests for scripts/engineering_publish.py, the symlink-safe, transactional
publisher for the engineering control plane.

These tests exercise the publisher module in-process against throwaway pytest
``tmp_path`` trees. They NEVER touch a real ~/.hermes/profiles tree: every
``dest``/``staging`` root is a tmp_path directory. They prove the security
property the module exists for -- full ancestor pinning against symlink
redirection -- plus transactional rollback and idempotent recovery.

The subprocess/end-to-end behaviour of scripts/install_profiles.sh (preflight,
staging, migration, exact skill set) is covered separately by
tests/test_install_profiles.py; this file focuses on the publication core.
"""

import errno
import importlib.util
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform == "win32":
    pytest.skip(
        "Engineering publication requires POSIX dir_fd and signals",
        allow_module_level=True,
    )

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO_ROOT / "scripts" / "engineering_publish.py"

_spec = importlib.util.spec_from_file_location("engineering_publish", MODULE_PATH)
engineering_publish = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(engineering_publish)

Publisher = engineering_publish.Publisher
UnsafeTarget = engineering_publish.UnsafeTarget
run_transaction = engineering_publish.run_transaction
DurableTransaction = engineering_publish._DurableTransaction
SKILLS = engineering_publish.SKILLS
DIRECTORIES = engineering_publish.DIRECTORIES
OPS_SKILLS = engineering_publish.PROFILE_SKILLS["engineering-ops"]

CRASH_DRIVER = r"""
import importlib.util
import os
import signal
import sys

module_path, phase, engineering, engineering_staging, operations, operations_staging = sys.argv[1:]
spec = importlib.util.spec_from_file_location("engineering_publish_crash", module_path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

if phase == "after-first-profile":
    real_publish = module.Publisher.publish
    def crash_after_first_profile(self, *args, **kwargs):
        result = real_publish(self, *args, **kwargs)
        if self.profile_kind == "engineering":
            os._exit(71)
        return result
    module.Publisher.publish = crash_after_first_profile
elif phase == "before-commit":
    def crash_before_commit(self):
        os._exit(72)
    module._DurableTransaction.mark_committed = crash_before_commit
elif phase == "after-commit":
    real_mark_committed = module._DurableTransaction.mark_committed
    def crash_after_commit(self):
        result = real_mark_committed(self)
        os.kill(os.getpid(), signal.SIGKILL)
        return result
    module._DurableTransaction.mark_committed = crash_after_commit
elif phase == "during-recovery":
    real_rename = module.os.rename
    def crash_during_recovery(src, dst, *args, **kwargs):
        result = real_rename(src, dst, *args, **kwargs)
        if str(src).startswith(".") and ".rollback." in str(src):
            os._exit(73)
        return result
    module.os.rename = crash_during_recovery
elif phase == "during-absence-recovery":
    real_unlink = module.os.unlink
    def crash_during_absence_recovery(path, *args, **kwargs):
        result = real_unlink(path, *args, **kwargs)
        if ".rollback." in str(path):
            os._exit(74)
        return result
    module.os.unlink = crash_during_absence_recovery

publishers = (
    module.Publisher(engineering, engineering_staging, with_config=True),
    module.Publisher(
        operations,
        operations_staging,
        with_config=False,
        profile_kind="engineering-ops",
    ),
)
raise SystemExit(module.run_transaction(publishers))
"""

# Canonical staged content/mode per destination-relative leaf. _build_staging
# writes exactly this, and the success assertions read it back.
STAGED_SPEC = {
    "runtime/eng_review_workflow": (b"staged review launcher\n", 0o755),
    "runtime/eng_eval": (b"staged eval launcher\n", 0o755),
    "runtime/operator-root": (b"/staged/root\n", 0o600),
    "runtime/review-runtime.json": (b'{"staged":1}\n', 0o600),
    "skills/eng-review/workflows/engineering-review.js": (b"staged workflow\n", 0o644),
    "skills/eng-pipeline/SKILL.md": (b"staged eng-pipeline\n", 0o644),
    "skills/eng-plan/SKILL.md": (b"staged eng-plan\n", 0o644),
    "skills/eng-build/SKILL.md": (b"staged eng-build\n", 0o644),
    "skills/eng-review/SKILL.md": (b"staged eng-review\n", 0o644),
    "skills/eng-security/SKILL.md": (b"staged eng-security\n", 0o644),
    "skills/eng-eval/SKILL.md": (b"staged eng-eval\n", 0o644),
    "skills/eng-pipeline/references/operator-procedures.md": (b"staged operator procedures\n", 0o644),
    "skills/eng-review/references/checklist.md": (b"staged review checklist\n", 0o644),
    "skills/eng-eval/references/checklist.md": (b"staged eval checklist\n", 0o644),
    "skills/eng-deploy/SKILL.md": (b"staged eng-deploy\n", 0o644),
    "skills/eng-monitor/SKILL.md": (b"staged eng-monitor\n", 0o644),
    "skills/eng-incident/SKILL.md": (b"staged eng-incident\n", 0o644),
    "config.yaml": (b"model: staged\n", 0o640),
}

PUBS = engineering_publish._publications(True)
LEAF_LABELS = [dest_rel for _src, dest_rel in PUBS]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _write(path: Path, data: bytes, mode: int) -> None:
    path.write_bytes(data)
    os.chmod(path, mode)


def _build_staging(dest: Path, name: str = ".engineering-control-plane.test",
                   with_config: bool = True, profile_kind: str = "engineering") -> Path:
    """Create a staging tree mirroring what install_profiles.sh stages."""
    staging = dest / name
    staging.mkdir(parents=True)
    for src_rel, dest_rel in engineering_publish._publications(with_config, profile_kind):
        content, mode = STAGED_SPEC[dest_rel]
        target = staging / src_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        _write(target, content, mode)
    return staging


def _seed_operator(dest: Path, with_dirs: bool = True, with_config: bool = True) -> Path:
    """Seed an operator-owned engineering profile tree."""
    dest.mkdir(parents=True, exist_ok=True)
    _write(dest / "SOUL.md", b"operator soul\n", 0o644)
    if with_config:
        _write(dest / "config.yaml", b"model: operator\n", 0o640)
    if not with_dirs:
        return dest
    runtime = dest / "runtime"
    runtime.mkdir()
    _write(runtime / "eng_review_workflow", b"OPERATOR review launcher\n", 0o755)
    _write(runtime / "eng_eval", b"OPERATOR eval launcher\n", 0o755)
    _write(runtime / "operator-root", b"OPERATOR root\n", 0o600)
    _write(runtime / "review-runtime.json", b'{"operator":1}\n', 0o600)
    workflows = dest / "skills" / "eng-review" / "workflows"
    workflows.mkdir(parents=True)
    _write(workflows / "engineering-review.js", b"OPERATOR workflow\n", 0o644)
    for skill in SKILLS:
        skill_dir = dest / "skills" / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        _write(skill_dir / "SKILL.md", f"OPERATOR {skill}\n".encode(), 0o644)
    for relpath in (
        "skills/eng-pipeline/references/operator-procedures.md",
        "skills/eng-review/references/checklist.md",
        "skills/eng-eval/references/checklist.md",
    ):
        target = dest / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        _write(target, f"OPERATOR {target.name}\n".encode(), 0o644)
    # An operator-owned skill outside the refresh manifest must survive untouched.
    operator_skill = dest / "skills" / "operator-custom"
    operator_skill.mkdir(parents=True, exist_ok=True)
    _write(operator_skill / "SKILL.md", b"OPERATOR custom skill\n", 0o644)
    _write(dest / "operator-notes.md", b"OPERATOR notes\n", 0o600)
    return dest


def _seed_ops_operator(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    _write(dest / "SOUL.md", b"operator ops soul\n", 0o644)
    _write(dest / "config.yaml", b"model: operator ops\n", 0o640)
    for skill in OPS_SKILLS:
        skill_dir = dest / "skills" / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        _write(skill_dir / "SKILL.md", f"OPERATOR {skill}\n".encode(), 0o644)
    custom = dest / "skills" / "operator-custom"
    custom.mkdir(parents=True)
    _write(custom / "SKILL.md", b"OPERATOR ops custom skill\n", 0o644)
    _write(dest / "operator-notes.md", b"OPERATOR ops notes\n", 0o600)
    return dest


def _snapshot(root: Path, exclude: tuple[str, ...] = ()) -> dict:
    snapshot: dict = {}
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root)
        if rel.parts and rel.parts[0] in exclude:
            continue
        metadata = path.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISLNK(metadata.st_mode):
            snapshot[str(rel)] = ("link", mode, os.readlink(path))
        elif stat.S_ISREG(metadata.st_mode):
            snapshot[str(rel)] = ("file", mode, path.read_bytes())
        elif stat.S_ISDIR(metadata.st_mode):
            snapshot[str(rel)] = ("dir", mode, None)
        elif stat.S_ISFIFO(metadata.st_mode):
            snapshot[str(rel)] = ("fifo", mode, None)
        elif stat.S_ISSOCK(metadata.st_mode):
            snapshot[str(rel)] = ("sock", mode, None)
        else:
            snapshot[str(rel)] = ("other", mode, None)
    return snapshot


def _rollback_temps(root: Path) -> list[str]:
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if ".rollback." in name:
                found.append(os.path.join(dirpath, name))
    return found


def _transaction_debris(parent: Path) -> list[Path]:
    return [
        path
        for path in parent.rglob("*")
        if ".rollback." in path.name
        or path.name.startswith(".engineering-publish.transaction")
    ]


def _run_pair_process(
    phase: str,
    engineering: Path,
    engineering_staging: Path,
    operations: Path,
    operations_staging: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            CRASH_DRIVER,
            str(MODULE_PATH),
            phase,
            str(engineering),
            str(engineering_staging),
            str(operations),
            str(operations_staging),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def _assert_published(dest: Path, with_config: bool = True) -> None:
    for _src_rel, dest_rel in engineering_publish._publications(with_config):
        content, mode = STAGED_SPEC[dest_rel]
        target = dest / dest_rel
        assert target.is_file() and not target.is_symlink(), f"{dest_rel} not published"
        assert target.read_bytes() == content, f"{dest_rel} content wrong"
        assert stat.S_IMODE(target.lstat().st_mode) == mode, f"{dest_rel} mode wrong"


def _assert_operator_preserved(dest: Path) -> None:
    assert (dest / "SOUL.md").read_bytes() == b"operator soul\n"
    assert (dest / "skills" / "operator-custom" / "SKILL.md").read_bytes() == b"OPERATOR custom skill\n"
    assert (dest / "operator-notes.md").read_bytes() == b"OPERATOR notes\n"


def _assert_ops_operator_preserved(dest: Path) -> None:
    assert (dest / "SOUL.md").read_bytes() == b"operator ops soul\n"
    assert (dest / "config.yaml").read_bytes() == b"model: operator ops\n"
    assert (dest / "skills" / "operator-custom" / "SKILL.md").read_bytes() == b"OPERATOR ops custom skill\n"
    assert (dest / "operator-notes.md").read_bytes() == b"OPERATOR ops notes\n"


def _assert_ops_published(dest: Path) -> None:
    for _source, destination in engineering_publish._publications(
        False,
        "engineering-ops",
    ):
        content, mode = STAGED_SPEC[destination]
        target = dest / destination
        assert target.read_bytes() == content
        assert stat.S_IMODE(target.stat().st_mode) == mode


# --------------------------------------------------------------------------- #
# success + idempotency
# --------------------------------------------------------------------------- #


def test_success_publishes_all_and_preserves_modes(tmp_path):
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    staging = _build_staging(dest)

    rc = Publisher(dest, staging, with_config=True).run()

    assert rc == 0
    _assert_published(dest)
    _assert_operator_preserved(dest)
    assert _rollback_temps(dest) == [], "rollback slots must be cleaned on success"


def test_publishes_into_freshly_created_dirs(tmp_path):
    dest = tmp_path / "engineering"
    _seed_operator(dest, with_dirs=False)  # only SOUL.md + config.yaml exist
    staging = _build_staging(dest)

    rc = Publisher(dest, staging, with_config=True).run()

    assert rc == 0
    _assert_published(dest)
    for relpath in DIRECTORIES:
        target = dest / relpath
        assert target.is_dir() and not target.is_symlink()
    assert _rollback_temps(dest) == []


def test_idempotent_reruns_preserve_content_and_operator_files(tmp_path):
    dest = tmp_path / "engineering"
    _seed_operator(dest)

    first = Publisher(dest, _build_staging(dest, name=".stg-1"), with_config=True).run()
    assert first == 0
    _assert_published(dest)

    second = Publisher(dest, _build_staging(dest, name=".stg-2"), with_config=True).run()
    assert second == 0
    _assert_published(dest)
    _assert_operator_preserved(dest)
    assert _rollback_temps(dest) == []


def test_no_live_profile_paths_referenced(tmp_path):
    """Guard: the module never resolves a real home/profiles path on its own."""
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    publisher = Publisher(dest, _build_staging(dest), with_config=True)
    assert str(tmp_path) in publisher.dest
    assert str(tmp_path) in publisher.staging


def test_profile_manifests_cover_every_stage_skill():
    engineering_destinations = {
        destination for _source, destination in engineering_publish._publications(False, "engineering")
    }
    ops_destinations = {
        destination for _source, destination in engineering_publish._publications(False, "engineering-ops")
    }

    assert {
        f"skills/{skill}/SKILL.md" for skill in engineering_publish.PROFILE_SKILLS["engineering"]
    }.issubset(engineering_destinations)
    assert {
        f"skills/{skill}/SKILL.md" for skill in engineering_publish.PROFILE_SKILLS["engineering-ops"]
    } == ops_destinations


def test_engineering_ops_publishes_all_and_preserves_operator_files(tmp_path):
    dest = _seed_ops_operator(tmp_path / "engineering-ops")
    staging = _build_staging(
        dest,
        with_config=False,
        profile_kind="engineering-ops",
    )

    result = Publisher(
        dest,
        staging,
        with_config=False,
        profile_kind="engineering-ops",
    ).run()

    assert result == 0
    for _source, destination in engineering_publish._publications(False, "engineering-ops"):
        content, mode = STAGED_SPEC[destination]
        target = dest / destination
        assert target.read_bytes() == content
        assert stat.S_IMODE(target.lstat().st_mode) == mode
    _assert_ops_operator_preserved(dest)
    assert _rollback_temps(dest) == []


@pytest.mark.parametrize("fail_step", range(1, len(OPS_SKILLS) + 1))
def test_engineering_ops_failure_rolls_back_every_skill(
    tmp_path,
    monkeypatch,
    fail_step,
):
    dest = _seed_ops_operator(tmp_path / "engineering-ops")
    before = _snapshot(dest)
    staging = _build_staging(
        dest,
        with_config=False,
        profile_kind="engineering-ops",
    )
    real_move = Publisher._atomic_move
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == fail_step:
            raise OSError(errno.EIO, "injected ops move failure")
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", flaky)

    result = Publisher(
        dest,
        staging,
        with_config=False,
        profile_kind="engineering-ops",
    ).run()

    assert result == 1
    assert calls["n"] == fail_step
    assert _snapshot(dest, exclude=(staging.name,)) == before
    assert _rollback_temps(dest) == []


def test_two_profile_transaction_commits_only_after_both_publish(tmp_path):
    engineering = _seed_operator(tmp_path / "engineering")
    operations = _seed_ops_operator(tmp_path / "engineering-ops")
    engineering_staging = _build_staging(engineering, name=".eng-staging")
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )

    result = run_transaction((
        Publisher(engineering, engineering_staging, with_config=True),
        Publisher(
            operations,
            operations_staging,
            with_config=False,
            profile_kind="engineering-ops",
        ),
    ))

    assert result == 0
    _assert_published(engineering)
    for _source, destination in engineering_publish._publications(False, "engineering-ops"):
        assert (operations / destination).read_bytes() == STAGED_SPEC[destination][0]
    assert _rollback_temps(engineering) == []
    assert _rollback_temps(operations) == []


def test_two_profile_second_publish_failure_restores_existing_bytes(
    tmp_path,
    monkeypatch,
):
    engineering = _seed_operator(tmp_path / "engineering")
    operations = _seed_ops_operator(tmp_path / "engineering-ops")
    engineering_before = _snapshot(engineering)
    operations_before = _snapshot(operations)
    engineering_staging = _build_staging(engineering, name=".eng-staging")
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )
    real_move = Publisher._atomic_move
    ops_calls = {"n": 0}

    def fail_second_profile(self, *args, **kwargs):
        if self.profile_kind == "engineering-ops":
            ops_calls["n"] += 1
            if ops_calls["n"] == 2:
                raise OSError(errno.EIO, "injected second-profile failure")
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", fail_second_profile)

    result = run_transaction((
        Publisher(engineering, engineering_staging, with_config=True),
        Publisher(
            operations,
            operations_staging,
            with_config=False,
            profile_kind="engineering-ops",
        ),
    ))

    assert result == 1
    assert ops_calls["n"] == 2
    assert _snapshot(engineering, exclude=(engineering_staging.name,)) == engineering_before
    assert _snapshot(operations, exclude=(operations_staging.name,)) == operations_before
    assert _rollback_temps(engineering) == []
    assert _rollback_temps(operations) == []


def test_two_profile_second_publish_failure_restores_prior_absence(
    tmp_path,
    monkeypatch,
):
    engineering = _seed_operator(
        tmp_path / "engineering",
        with_dirs=False,
        with_config=False,
    )
    operations = tmp_path / "engineering-ops"
    operations.mkdir()
    _write(operations / "SOUL.md", b"operator ops soul\n", 0o644)
    engineering_before = _snapshot(engineering)
    operations_before = _snapshot(operations)
    engineering_staging = _build_staging(
        engineering,
        name=".eng-staging",
        with_config=False,
    )
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )
    real_move = Publisher._atomic_move

    def fail_operations(self, *args, **kwargs):
        if self.profile_kind == "engineering-ops":
            raise OSError(errno.EIO, "injected second-profile failure")
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", fail_operations)

    result = run_transaction((
        Publisher(engineering, engineering_staging, with_config=False),
        Publisher(
            operations,
            operations_staging,
            with_config=False,
            profile_kind="engineering-ops",
        ),
    ))

    assert result == 1
    assert _snapshot(engineering, exclude=(engineering_staging.name,)) == engineering_before
    assert _snapshot(operations, exclude=(operations_staging.name,)) == operations_before
    assert _rollback_temps(engineering) == []
    assert _rollback_temps(operations) == []


def test_two_profile_restore_failure_preserves_durable_recovery_state(
    tmp_path,
    monkeypatch,
    capfd,
):
    engineering = _seed_operator(tmp_path / "engineering")
    operations = _seed_ops_operator(tmp_path / "engineering-ops")
    engineering_staging = _build_staging(engineering, name=".eng-staging")
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )
    original = (engineering / "runtime" / "eng_eval").read_bytes()
    real_move = Publisher._atomic_move
    real_rename = engineering_publish.os.rename

    def fail_second_profile(self, *args, **kwargs):
        if self.profile_kind == "engineering-ops":
            raise OSError(errno.EIO, "injected second-profile failure")
        return real_move(self, *args, **kwargs)

    def fail_engineering_restore(src, dst, *args, **kwargs):
        if str(src).startswith(".eng_eval.rollback."):
            raise OSError(errno.EIO, "injected rollback restore failure")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", fail_second_profile)
    monkeypatch.setattr(engineering_publish.os, "rename", fail_engineering_restore)

    result = run_transaction((
        Publisher(engineering, engineering_staging, with_config=True),
        Publisher(
            operations,
            operations_staging,
            with_config=False,
            profile_kind="engineering-ops",
        ),
    ))

    assert result == 1
    error = capfd.readouterr().err
    assert "recovery incomplete" in error
    assert "rolled back to the pre-refresh state" not in error
    slots = [Path(path) for path in _rollback_temps(engineering)]
    matching = [path for path in slots if ".eng_eval.rollback." in path.name]
    assert len(matching) == 1
    assert matching[0].read_bytes() == original
    assert not (engineering / "runtime" / "eng_eval").exists()
    assert (engineering_staging / "runtime" / "eng_eval").read_bytes() == (
        STAGED_SPEC["runtime/eng_eval"][0]
    )
    assert (tmp_path / ".engineering-publish.transaction.json").is_file()

    monkeypatch.undo()
    retry = run_transaction((
        Publisher(engineering, engineering_staging, with_config=True),
        Publisher(
            operations,
            operations_staging,
            with_config=False,
            profile_kind="engineering-ops",
        ),
    ))
    assert retry == 0
    _assert_published(engineering)
    _assert_ops_published(operations)
    assert _transaction_debris(tmp_path) == []


def test_interrupt_before_durable_commit_restores_both_profiles(
    tmp_path,
    monkeypatch,
):
    engineering = _seed_operator(tmp_path / "engineering")
    operations = _seed_ops_operator(tmp_path / "engineering-ops")
    engineering_staging = _build_staging(engineering, name=".eng-staging")
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )

    engineering_before = _snapshot(engineering, exclude=(engineering_staging.name,))
    operations_before = _snapshot(operations, exclude=(operations_staging.name,))
    def interrupt_before_commit(self):
        raise KeyboardInterrupt()

    monkeypatch.setattr(DurableTransaction, "mark_committed", interrupt_before_commit)

    with pytest.raises(KeyboardInterrupt):
        run_transaction((
            Publisher(engineering, engineering_staging, with_config=True),
            Publisher(
                operations,
                operations_staging,
                with_config=False,
                profile_kind="engineering-ops",
            ),
        ))

    assert _snapshot(engineering, exclude=(engineering_staging.name,)) == engineering_before
    assert _snapshot(operations, exclude=(operations_staging.name,)) == operations_before
    assert _transaction_debris(tmp_path) == []


def test_root_transaction_rejects_non_root_owned_profiles_parent(tmp_path, monkeypatch):
    engineering = _seed_operator(tmp_path / "engineering")
    operations = _seed_ops_operator(tmp_path / "engineering-ops")
    engineering_staging = _build_staging(engineering, name=".eng-staging")
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )
    publishers = (
        Publisher(engineering, engineering_staging, with_config=True),
        Publisher(
            operations,
            operations_staging,
            with_config=False,
            profile_kind="engineering-ops",
        ),
    )
    parent_metadata = list(tmp_path.stat())
    parent_metadata[4] = 65534
    monkeypatch.setattr(engineering_publish.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        engineering_publish.os,
        "fstat",
        lambda _fd: os.stat_result(parent_metadata),
    )

    with pytest.raises(engineering_publish.PublishError, match="transaction state is unsafe"):
        DurableTransaction(publishers)


def _paired_crash_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    engineering = _seed_operator(tmp_path / "engineering")
    operations = _seed_ops_operator(tmp_path / "engineering-ops")
    engineering_staging = _build_staging(engineering, name=".eng-staging")
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )
    return engineering, engineering_staging, operations, operations_staging


def test_sigkill_after_first_profile_and_again_during_recovery_is_idempotent(
    tmp_path,
):
    pair = _paired_crash_fixture(tmp_path)

    first = _run_pair_process("after-first-profile", *pair)
    assert first.returncode == 71
    assert (tmp_path / ".engineering-publish.transaction.json").is_file()

    recovery_crash = _run_pair_process("during-recovery", *pair)
    assert recovery_crash.returncode == 73
    assert (tmp_path / ".engineering-publish.transaction.json").is_file()

    recovered = _run_pair_process("normal", *pair)
    assert recovered.returncode == 0, recovered.stderr
    _assert_published(pair[0])
    _assert_ops_published(pair[2])
    assert _transaction_debris(tmp_path) == []


@pytest.mark.parametrize(
    ("phase", "crash_returncode"),
    (
        ("before-commit", 72),
        ("after-commit", -signal.SIGKILL),  # windows-footgun: ok - POSIX crash test
    ),
)
def test_crash_around_durable_commit_recovers_coherent_new_pair(
    tmp_path,
    phase,
    crash_returncode,
):
    pair = _paired_crash_fixture(tmp_path)

    crashed = _run_pair_process(phase, *pair)
    assert crashed.returncode == crash_returncode
    assert (tmp_path / ".engineering-publish.transaction.json").is_file()

    recovered = _run_pair_process("normal", *pair)
    assert recovered.returncode == 0, recovered.stderr
    _assert_published(pair[0])
    _assert_ops_published(pair[2])
    assert _transaction_debris(tmp_path) == []


def test_absent_files_and_directories_recover_idempotently_after_process_exit(
    tmp_path,
):
    engineering = _seed_operator(
        tmp_path / "engineering",
        with_dirs=False,
        with_config=False,
    )
    operations = tmp_path / "engineering-ops"
    operations.mkdir()
    _write(operations / "SOUL.md", b"operator ops soul\n", 0o644)
    engineering_staging = _build_staging(engineering, name=".eng-staging")
    operations_staging = _build_staging(
        operations,
        name=".ops-staging",
        with_config=False,
        profile_kind="engineering-ops",
    )
    pair = (engineering, engineering_staging, operations, operations_staging)

    crashed = _run_pair_process("before-commit", *pair)
    assert crashed.returncode == 72
    recovery_crash = _run_pair_process("during-absence-recovery", *pair)
    assert recovery_crash.returncode == 74

    recovered = _run_pair_process("normal", *pair)
    assert recovered.returncode == 0, recovered.stderr
    _assert_published(engineering)
    _assert_ops_published(operations)
    assert _transaction_debris(tmp_path) == []


def test_symlink_transaction_journal_is_rejected_without_deletion(tmp_path):
    pair = _paired_crash_fixture(tmp_path)
    crashed = _run_pair_process("after-first-profile", *pair)
    assert crashed.returncode == 71
    journal = tmp_path / ".engineering-publish.transaction.json"
    attacker = tmp_path / "attacker-journal"
    attacker.write_text("not a journal")
    journal.unlink()
    journal.symlink_to(attacker)
    before = _snapshot(tmp_path)

    retry = _run_pair_process("normal", *pair)

    assert retry.returncode == 1
    assert str(tmp_path) not in retry.stderr
    assert journal.is_symlink()
    assert _snapshot(tmp_path) == before


def test_non_regular_transaction_backup_is_rejected_without_deletion(tmp_path):
    pair = _paired_crash_fixture(tmp_path)
    crashed = _run_pair_process("after-first-profile", *pair)
    assert crashed.returncode == 71
    backups = [
        path for path in tmp_path.rglob("*") if ".rollback." in path.name
    ]
    assert backups
    poisoned = backups[0]
    poisoned.unlink()
    os.mkfifo(poisoned)
    before = _snapshot(tmp_path)

    retry = _run_pair_process("normal", *pair)

    assert retry.returncode == 1
    assert "recovery incomplete" in retry.stderr
    assert str(tmp_path) not in retry.stderr
    assert stat.S_ISFIFO(poisoned.lstat().st_mode)
    assert _snapshot(tmp_path) == before


def test_hardlinked_transaction_backup_is_rejected_without_deletion(tmp_path):
    pair = _paired_crash_fixture(tmp_path)
    crashed = _run_pair_process("after-first-profile", *pair)
    assert crashed.returncode == 71
    poisoned = next(
        path for path in tmp_path.rglob("*") if ".rollback." in path.name
    )
    alias = tmp_path / "attacker-backup-alias"
    os.link(poisoned, alias)
    before = _snapshot(tmp_path)

    retry = _run_pair_process("normal", *pair)

    assert retry.returncode == 1
    assert "recovery incomplete" in retry.stderr
    assert poisoned.stat().st_nlink == 2
    assert _snapshot(tmp_path) == before


def test_replaced_profile_root_does_not_redirect_journal_recovery(tmp_path):
    pair = _paired_crash_fixture(tmp_path)
    crashed = _run_pair_process("before-commit", *pair)
    assert crashed.returncode == 72
    displaced = tmp_path / "displaced-operations"
    pair[2].rename(displaced)
    replacement = _seed_ops_operator(pair[2])
    before = _snapshot(replacement)

    retry = _run_pair_process("normal", *pair)

    assert retry.returncode == 1
    assert str(tmp_path) not in retry.stderr
    assert _snapshot(replacement) == before
    assert (tmp_path / ".engineering-publish.transaction.json").is_file()


def test_writable_profiles_parent_is_rejected_before_journal_creation(tmp_path):
    dest = _seed_operator(tmp_path / "engineering")
    staging = _build_staging(dest)
    before = _snapshot(dest, exclude=(staging.name,))
    os.chmod(tmp_path, 0o777)
    try:
        result = Publisher(dest, staging, with_config=True).run()
    finally:
        os.chmod(tmp_path, 0o700)

    assert result == 1
    assert _snapshot(dest, exclude=(staging.name,)) == before
    assert _transaction_debris(tmp_path) == []


# --------------------------------------------------------------------------- #
# ancestor pinning (the P2 fix)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ancestor", DIRECTORIES)
def test_ancestor_symlink_rejected_at_every_depth_without_mutation(tmp_path, ancestor):
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    attacker = tmp_path / "attacker" / ancestor.replace("/", "_")
    attacker.mkdir(parents=True)
    # Pre-build the sub-structure an attacker would need to capture writes, so a
    # naive immediate-parent check could be fooled if the ancestor were followed.
    if ancestor in ("skills", "skills/eng-review"):
        (attacker / "workflows").mkdir(parents=True, exist_ok=True)

    victim = dest / ancestor
    shutil.rmtree(victim)
    victim.symlink_to(attacker, target_is_directory=True)

    staging = _build_staging(dest)
    before = _snapshot(dest, exclude=(staging.name,))

    result = Publisher(dest, staging, with_config=True).run()

    assert result == 1
    assert _snapshot(dest, exclude=(staging.name,)) == before, "ancestor symlink caused mutation"
    # Nothing was written through the symlink into the attacker-controlled tree
    # (only the empty scaffold dirs pre-created above may exist).
    assert not any(p.is_file() for p in attacker.rglob("*")), (
        "publication was redirected through an ancestor symlink"
    )
    assert _rollback_temps(dest) == []


def test_ancestor_symlink_emits_unsafe_label(tmp_path, capfd):
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    attacker = tmp_path / "attacker"
    attacker.mkdir()
    victim = dest / "skills" / "eng-review"
    shutil.rmtree(victim)
    victim.symlink_to(attacker, target_is_directory=True)

    result = Publisher(dest, _build_staging(dest), with_config=True).run()

    assert result == 1
    err = capfd.readouterr().err
    assert "unsafe" in err
    assert "skills/eng-review" in err
    assert str(dest) not in err, "absolute paths must not leak into the error message"


def test_dest_root_symlink_rejected(tmp_path, capfd):
    real_root = tmp_path / "real-engineering"
    _seed_operator(real_root)
    staging = _build_staging(real_root)
    symlinked_dest = tmp_path / "engineering"
    symlinked_dest.symlink_to(real_root, target_is_directory=True)

    # Pass the staging path via the symlinked dest; open_roots must refuse dest.
    result = Publisher(symlinked_dest, symlinked_dest / staging.name, with_config=True).run()

    assert result == 1
    err = capfd.readouterr().err
    assert "unsafe" in err
    assert "engineering profile directory" in err
    # The real tree behind the symlink must be untouched.
    for _src_rel, dest_rel in PUBS:
        content, _mode = STAGED_SPEC[dest_rel]
        assert (real_root / dest_rel).read_bytes() != content


def test_symlink_swap_after_validation_is_defeated_by_fd_pinning(tmp_path):
    """A TOCTOU swap of a validated ancestor cannot redirect a pinned write."""
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    staging = _build_staging(dest)
    attacker = tmp_path / "attacker"
    attacker.mkdir()

    publisher = Publisher(dest, staging, with_config=True)
    publisher.open_roots()
    publisher.ensure_dirs()
    publisher.validate_targets()

    # Swap the already-validated `runtime` directory for a symlink to an
    # attacker-controlled tree, mid-publication. Rename the real directory aside
    # (as a real attacker would) so its inode stays live and pinned.
    moved = dest / "runtime_moved"
    os.rename(dest / "runtime", moved)
    (dest / "runtime").symlink_to(attacker, target_is_directory=True)

    publisher.publish()
    publisher.close()

    # The launcher landed in the ORIGINAL (pinned) inode, now reached via the
    # renamed path -- never through the attacker symlink.
    published, _mode = STAGED_SPEC["runtime/eng_eval"]
    assert (moved / "eng_eval").read_bytes() == published
    assert not any(p.is_file() for p in attacker.rglob("*")), (
        "write was redirected by a mid-run symlink swap"
    )
    assert (dest / "runtime").is_symlink()


# --------------------------------------------------------------------------- #
# unsafe target leaves
# --------------------------------------------------------------------------- #


def _plant_unsafe_leaf(dest: Path, relpath: str, kind: str, tmp_path: Path):
    victim = dest / relpath
    if victim.is_symlink() or victim.is_file():
        victim.unlink()
    elif victim.is_dir():
        shutil.rmtree(victim)
    victim.parent.mkdir(parents=True, exist_ok=True)
    keep = None
    if kind == "directory":
        victim.mkdir()
    elif kind == "resolving_symlink":
        target = tmp_path / "leaf-targets" / relpath.replace("/", "_")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"redirected\n")
        victim.symlink_to(target)
    elif kind == "dangling_symlink":
        victim.symlink_to(victim.parent / f"{victim.name}.missing")
    elif kind == "fifo":
        os.mkfifo(victim)
    elif kind == "socket":
        # AF_UNIX paths are capped (~104 bytes on macOS); bind by a short
        # relative name from the leaf's own directory so the socket node lands
        # exactly at ``victim`` without a live symlink or temp file elsewhere.
        sock = socket.socket(socket.AF_UNIX)
        cwd = os.getcwd()
        os.chdir(victim.parent)
        try:
            sock.bind(victim.name)
        finally:
            os.chdir(cwd)
        keep = sock
    elif kind == "device":
        try:
            os.mknod(victim, stat.S_IFCHR | 0o600, os.makedev(1, 3))
        except (PermissionError, OSError):
            pytest.skip("device nodes require elevated privileges")
    else:  # pragma: no cover - guard
        raise AssertionError(kind)
    return keep


@pytest.mark.parametrize("relpath", LEAF_LABELS)
@pytest.mark.parametrize(
    "kind",
    ["directory", "resolving_symlink", "dangling_symlink", "fifo", "socket", "device"],
)
def test_unsafe_target_leaf_rejected_without_mutation(tmp_path, relpath, kind):
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    keep = _plant_unsafe_leaf(dest, relpath, kind, tmp_path)
    try:
        staging = _build_staging(dest)
        before = _snapshot(dest, exclude=(staging.name,))

        result = Publisher(dest, staging, with_config=True).run()

        assert result == 1
        assert _snapshot(dest, exclude=(staging.name,)) == before
        assert _rollback_temps(dest) == []
    finally:
        if keep is not None:
            keep.close()


def test_unsafe_leaf_emits_regular_file_message(tmp_path, capfd):
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    _plant_unsafe_leaf(dest, "runtime/eng_eval", "resolving_symlink", tmp_path)

    result = Publisher(dest, _build_staging(dest), with_config=True).run()

    assert result == 1
    err = capfd.readouterr().err
    assert "unsafe" in err
    assert "runtime/eng_eval" in err
    assert "regular file" in err
    assert str(dest) not in err


# --------------------------------------------------------------------------- #
# transactional rollback + recovery
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("fail_step", range(1, len(PUBS) + 1))
def test_move_failure_at_each_step_rolls_back_fully(tmp_path, monkeypatch, fail_step):
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    before = _snapshot(dest)
    staging = _build_staging(dest)

    real_move = Publisher._atomic_move
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == fail_step:
            raise OSError(errno.EIO, "injected move failure")
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", flaky)

    result = Publisher(dest, staging, with_config=True).run()

    assert result == 1
    assert calls["n"] == fail_step, "injection did not fire on the expected step"
    assert _snapshot(dest, exclude=(staging.name,)) == before, "partial published state after failure"
    assert _rollback_temps(dest) == []


def test_move_failure_rolls_back_created_directories(tmp_path, monkeypatch):
    dest = tmp_path / "engineering"
    _seed_operator(dest, with_dirs=False)  # only SOUL.md + config.yaml
    before = _snapshot(dest)
    staging = _build_staging(dest)

    real_move = Publisher._atomic_move
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 5:  # fail on the deep workflow publish
            raise OSError(errno.EIO, "injected move failure")
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", flaky)

    result = Publisher(dest, staging, with_config=True).run()

    assert result == 1
    # Every directory the publisher created must be removed again on rollback.
    assert _snapshot(dest, exclude=(staging.name,)) == before
    for relpath in DIRECTORIES:
        assert not (dest / relpath).exists(), f"created dir {relpath} not rolled back"
    assert _rollback_temps(dest) == []


def test_reverts_then_recovers_on_a_clean_rerun(tmp_path, monkeypatch):
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    operator = _snapshot(dest)

    real_move = Publisher._atomic_move
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:  # fail mid-run on the first attempt only
            raise OSError(errno.EIO, "injected move failure")
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", flaky)

    failed = Publisher(dest, _build_staging(dest, name=".stg-fail"), with_config=True).run()
    assert failed == 1
    assert _snapshot(dest, exclude=(".stg-fail",)) == operator, "first run left partial state"

    # A fresh, un-injected rerun must recover to the fully published tree.
    recovered = Publisher(dest, _build_staging(dest, name=".stg-ok"), with_config=True).run()
    assert recovered == 0
    _assert_published(dest)
    _assert_operator_preserved(dest)
    assert _rollback_temps(dest) == []


# --------------------------------------------------------------------------- #
# interrupt rollback (SIGINT / SystemExit mid-publication)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_interrupt_mid_publish_rolls_back_and_reraises(tmp_path, monkeypatch, interrupt):
    """A signal landing mid-publication rolls every step back, then propagates.

    ``run()`` must not swallow a ``KeyboardInterrupt``/``SystemExit`` (both are
    ``BaseException`` but not ``Exception``): it undoes the completed moves to
    restore the exact pre-refresh tree, leaves no rollback slot stranded, and
    re-raises so the interruption is never silently converted to a success.
    """
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    operator = _snapshot(dest)
    staging = _build_staging(dest)

    real_move = Publisher._atomic_move
    calls = {"n": 0}

    def interrupting(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:  # signal after two leaves have been published
            raise interrupt()
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", interrupting)

    with pytest.raises(interrupt):
        Publisher(dest, staging, with_config=True).run()

    assert calls["n"] == 3, "interrupt did not fire on the expected step"
    assert _snapshot(dest, exclude=(staging.name,)) == operator, "interrupt left partial state"
    assert _rollback_temps(dest) == [], "interrupt stranded a rollback slot"


def test_interrupt_then_clean_rerun_recovers_fully(tmp_path, monkeypatch):
    """After an interrupted run rolls back, a fresh rerun publishes cleanly."""
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    operator = _snapshot(dest)

    real_move = Publisher._atomic_move
    calls = {"n": 0}

    def interrupting(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 4:
            raise KeyboardInterrupt()
        return real_move(self, *args, **kwargs)

    monkeypatch.setattr(Publisher, "_atomic_move", interrupting)
    with pytest.raises(KeyboardInterrupt):
        Publisher(dest, _build_staging(dest, name=".stg-int"), with_config=True).run()
    assert _snapshot(dest, exclude=(".stg-int",)) == operator, "interrupt left partial state"

    monkeypatch.undo()  # restore the real move for the recovery run
    recovered = Publisher(dest, _build_staging(dest, name=".stg-ok"), with_config=True).run()
    assert recovered == 0
    _assert_published(dest)
    _assert_operator_preserved(dest)
    assert _rollback_temps(dest) == []


# --------------------------------------------------------------------------- #
# stale rollback-slot recovery (a prior run stranded a pid-scoped slot)
# --------------------------------------------------------------------------- #


def _drive_to_sweep(publisher: Publisher) -> None:
    """Run the pinning phases and the stale-slot sweep in isolation."""
    publisher.open_roots()
    publisher.ensure_dirs()
    publisher._sweep_stale_rollback_slots()


def test_stale_rollback_slot_restored_when_leaf_missing(tmp_path):
    """A leaf is never lost: a stranded slot is atomically restored to it.

    Reproduces the state a run interrupted *after* the backup rename but
    *before* the staged move would leave -- the operator original sitting in a
    foreign-pid ``.<name>.rollback.<pid>`` slot with the target leaf absent --
    and proves the next run's sweep puts the operator file back at the leaf.
    """
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    staging = _build_staging(dest)

    leaf = dest / "runtime" / "eng_eval"
    operator_bytes = leaf.read_bytes()
    slot = dest / "runtime" / ".eng_eval.rollback.99999"
    os.rename(leaf, slot)
    assert not leaf.exists()

    publisher = Publisher(dest, staging, with_config=True)
    try:
        _drive_to_sweep(publisher)
    finally:
        publisher.close()

    assert leaf.is_file() and not leaf.is_symlink()
    assert leaf.read_bytes() == operator_bytes, "operator original not restored from slot"
    assert _rollback_temps(dest) == [], "stale slot survived the sweep"


def test_stale_rollback_slot_with_leaf_present_fails_closed(tmp_path):
    """An ambiguous target plus original backup preserves both and fails closed."""
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    staging = _build_staging(dest)

    leaf = dest / "runtime" / "eng_eval"
    _write(leaf, b"already-published\n", 0o755)
    slot = dest / "runtime" / ".eng_eval.rollback.88888"
    _write(slot, b"superseded operator\n", 0o755)

    publisher = Publisher(dest, staging, with_config=True)
    try:
        with pytest.raises(UnsafeTarget):
            _drive_to_sweep(publisher)
    finally:
        publisher.close()

    assert leaf.read_bytes() == b"already-published\n"
    assert slot.read_bytes() == b"superseded operator\n"


def test_stale_rollback_slot_recovered_on_next_full_run(tmp_path):
    """End-to-end: a stranded slot from a prior run is recovered, then republished."""
    dest = tmp_path / "engineering"
    _seed_operator(dest)

    # An interrupted prior run left the operator original in a foreign-pid slot
    # with the leaf missing.
    leaf = dest / "runtime" / "operator-root"
    slot = dest / "runtime" / ".operator-root.rollback.4242"
    os.rename(leaf, slot)
    assert not leaf.exists()

    rc = Publisher(dest, _build_staging(dest), with_config=True).run()

    assert rc == 0
    _assert_published(dest)
    _assert_operator_preserved(dest)
    assert _rollback_temps(dest) == [], "a completed run must strand no rollback slot"


def test_non_regular_rollback_slot_rejected_without_publishing(tmp_path):
    """A non-regular node smuggled under a rollback-slot name fails closed.

    The sweep runs before any publication mutation, so a planted FIFO under a
    ``.<name>.rollback.<pid>`` name aborts the run with no partial state.
    """
    dest = tmp_path / "engineering"
    _seed_operator(dest)
    staging = _build_staging(dest)

    fifo_slot = dest / "runtime" / ".eng_eval.rollback.7777"
    os.mkfifo(fifo_slot)
    before = _snapshot(dest, exclude=(staging.name,))

    result = Publisher(dest, staging, with_config=True).run()

    assert result == 1
    # The sweep aborted before mutating anything; the planted node is untouched.
    assert _snapshot(dest, exclude=(staging.name,)) == before, "publication ran despite unsafe slot"
    assert stat.S_ISFIFO(fifo_slot.lstat().st_mode), "planted FIFO must be left as-is"
