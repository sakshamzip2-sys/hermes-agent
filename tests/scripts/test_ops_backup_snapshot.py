import json
import os
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest


fcntl = pytest.importorskip("fcntl", reason="POSIX-only operations shell tests")


ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "scripts" / "ops" / "backup-hermes-state.sh"
SNAPSHOT = ROOT / "scripts" / "ops" / "snapshot-hetzner.sh"
BACKUP_SERVICE = ROOT / "scripts" / "ops" / "systemd" / "opencomputer-backup.service"
SNAPSHOT_SERVICE = (
    ROOT / "scripts" / "ops" / "systemd" / "opencomputer-snapshot.service"
)
WATCHDOG_TIMER = ROOT / "scripts" / "ops" / "systemd" / "opencomputer-watchdog.timer"


def executable(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def secure_env(path: Path, values: dict[str, str]) -> Path:
    path.write_text(
        "".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8"
    )
    path.chmod(0o600)
    return path


def run(
    script: Path, *args: object, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *(str(arg) for arg in args)],
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )


def backup_fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    fixture = tmp_path / "fixture"
    (fixture / "run").mkdir(parents=True)
    (fixture / "etc").mkdir(parents=True)
    (fixture / "etc" / "machine-id").write_text(
        "11111111111111111111111111111111\n", encoding="utf-8"
    )
    home = fixture / "root" / ".hermes"
    (home / "plugins" / "kanban").mkdir(parents=True)
    for database, value in (
        (home / "state.db", "state"),
        (home / "plugins" / "kanban" / "kanban.db", "board"),
    ):
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE records (value TEXT NOT NULL)")
            connection.execute("INSERT INTO records VALUES (?)", (value,))
    units = fixture / "etc" / "systemd" / "system"
    units.mkdir(parents=True)
    (units / "hermes-gateway.service").write_text("[Service]", encoding="utf-8")
    known_hosts = secure_env(
        tmp_path / "backup-known-hosts",
        {"fixture-host-key": "ssh-ed25519 AAAAC3NzaFixtureOnly"},
    )
    env_file = secure_env(
        tmp_path / "backup.env",
        {
            "BACKUP_AGE_RECIPIENT": "age1fixture",
            "BACKUP_OFFHOST_TARGET": "192.0.2.10:/opencomputer/",
            "BACKUP_OFFHOST_IDENTITY": "fixture-remote-backup-id",
            "BACKUP_OFFHOST_KNOWN_HOSTS": str(known_hosts),
            "BACKUP_MIN_FREE_MB": "0",
            "BACKUP_LOCAL_RETENTION": "2",
        },
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "commands.log"
    executable(
        fake_bin / "age",
        """#!/usr/bin/env bash
set -euo pipefail
printf 'age %s\\n' "$*" >> "$COMMAND_LOG"
if [[ -n "${SERVICE_STATE_FILE:-}" ]]; then grep -qx inactive "$SERVICE_STATE_FILE"; fi
if [[ " $* " == *" --decrypt "* ]]; then cat "${@: -1}"; exit; fi
out=""
while (($#)); do [[ "$1" == --output ]] && { out="$2"; shift 2; continue; }; shift; done
cat > "$PLAINTEXT_ARCHIVE"
printf 'age-encryption.org/v1\nfixture ciphertext\n' > "$out"
""",
    )
    executable(
        fake_bin / "ssh",
        """#!/usr/bin/env bash
set -euo pipefail
printf 'ssh %s\\n' "$*" >> "$SSH_LOG"
if [[ " $* " == *" -Nf "* || " $* " == *" -O exit "* ]]; then exit 0; fi
printf '%s\\n' "${REMOTE_BACKUP_ID:-fixture-remote-backup-id}"
printf '%s\\n' "${REMOTE_MACHINE_ID:-22222222222222222222222222222222}"
""",
    )
    executable(
        fake_bin / "rsync",
        """#!/usr/bin/env bash
set -euo pipefail
if [[ -n "${SERVICE_STATE_FILE:-}" ]]; then grep -qx active "$SERVICE_STATE_FILE"; fi
if [[ -n "${RSYNC_STARTED_MARKER:-}" ]]; then touch "$RSYNC_STARTED_MARKER"; fi
printf 'rsync %s\\n' "$*" >> "$COMMAND_LOG"
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [[ "${args[$i]}" == -e ]]; then
    "${args[$((i + 1))]}" 192.0.2.10 true >/dev/null
    break
  fi
done
""",
    )
    executable(
        fake_bin / "timeout",
        """#!/usr/bin/env bash
set -euo pipefail
while [[ "$1" == --* ]]; do shift; done
shift
exec "$@"
""",
    )
    executable(
        fake_bin / "flock",
        """#!/usr/bin/env python3
import fcntl
import sys

try:
    fcntl.flock(int(sys.argv[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(1)
""",
    )
    env = os.environ.copy()
    env.update({
        "PATH": f"{fake_bin}:{env['PATH']}",
        "COMMAND_LOG": str(log),
        "SSH_LOG": str(tmp_path / "ssh.log"),
        "PLAINTEXT_ARCHIVE": str(tmp_path / "plaintext.tar"),
        "OPS_SSH_BIN": str(fake_bin / "ssh"),
        "OPS_TIMEOUT_BIN": str(fake_bin / "timeout"),
        "BACKUP_OFFHOST_KNOWN_HOSTS": str(known_hosts),
    })
    return fixture, env_file, env


def install_systemctl_fixture(env: dict[str, str], tmp_path: Path) -> tuple[Path, Path]:
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    state = tmp_path / "browser-service.state"
    state.write_text("active\n", encoding="utf-8")
    log = tmp_path / "systemctl.log"
    executable(
        fake_bin / "systemctl",
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
case "$1" in
  show) printf 'loaded\n' ;;
  is-active)
    if grep -qx active "$SERVICE_STATE_FILE"; then exit 0; else exit 3; fi
    ;;
  stop) printf 'inactive\n' > "$SERVICE_STATE_FILE" ;;
  start)
    [[ "${SYSTEMCTL_START_FAIL:-0}" == 0 ]] || exit 1
    if [[ -n "${EXPECTED_PUBLISHED_ARCHIVE:-}" ]]; then
      [[ -f "$EXPECTED_PUBLISHED_ARCHIVE" ]]
      [[ ! -e "$RSYNC_STARTED_MARKER" ]]
    fi
    printf 'active\n' > "$SERVICE_STATE_FILE"
    ;;
  *) exit 64 ;;
esac
""",
    )
    env.update({"SERVICE_STATE_FILE": str(state), "SYSTEMCTL_LOG": str(log)})
    return state, log


def test_backup_service_quiesces_all_live_hermes_state_writers() -> None:
    unit = BACKUP_SERVICE.read_text(encoding="utf-8")

    assert (
        "ExecStart=/root/ops/backup-hermes-state.sh "
        "--output-dir /var/backups/opencomputer/ciphertext "
        "--quiesce-service hermes-opencli-browser.service "
        "--quiesce-service hermes-gateway.service"
    ) in unit


def test_ops_services_bound_oneshot_runtime() -> None:
    backup_unit = BACKUP_SERVICE.read_text(encoding="utf-8")
    snapshot_unit = SNAPSHOT_SERVICE.read_text(encoding="utf-8")

    assert "TimeoutStartSec=30min" in backup_unit
    assert "TimeoutStartSec=15min" in snapshot_unit


def test_backup_and_snapshot_units_apply_capability_appropriate_sandboxing() -> None:
    common = (
        "Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectControlGroups=yes",
        "RestrictNamespaces=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "LockPersonality=yes",
        "SystemCallArchitectures=native",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    )
    backup = BACKUP_SERVICE.read_text(encoding="utf-8")
    snapshot = SNAPSHOT_SERVICE.read_text(encoding="utf-8")
    for setting in common:
        assert setting in backup
        assert setting in snapshot
    assert "ReadWritePaths=-/var/backups/opencomputer -/run/opencomputer-ops -/run/systemd" in backup
    assert "StateDirectory=opencomputer-snapshot" in snapshot
    assert "CapabilityBoundingSet=\n" in snapshot
    assert "ReadWritePaths=-/var/lib/opencomputer-snapshot -/run/opencomputer-ops" in snapshot


def test_watchdog_timer_uses_tight_accuracy_window() -> None:
    timer_lines = WATCHDOG_TIMER.read_text(encoding="utf-8").splitlines()

    assert timer_lines.count("AccuracySec=5s") == 1


def test_backup_fails_closed_on_every_required_member_disappearance() -> None:
    script = BACKUP.read_text(encoding="utf-8")

    assert "--ignore-failed-read" not in script
    assert '": Cannot stat: No such file or directory"' not in script
    assert '": File removed before we read it"' not in script
    assert "archive contained a non-transient read failure" in script


def test_backup_never_publishes_when_required_non_sqlite_file_disappears(
    tmp_path: Path,
) -> None:
    fixture, env_file, env = backup_fixture(tmp_path)
    critical = fixture / "root" / ".hermes" / "config.yaml"
    critical.write_text("required: true\n", encoding="utf-8")
    real_tar = shutil.which("tar")
    assert real_tar is not None
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    executable(
        fake_bin / "tar",
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "${{1:-}}" != "--version" ]]; then rm -f -- {shlex.quote(str(critical))}; fi
exec {shlex.quote(real_tar)} "$@"
""",
    )

    output = tmp_path / "backups"
    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        env=env,
    )

    assert result.returncode != 0
    assert not list(output.glob("hermes-state-*.tar.age"))
    command_log = tmp_path / "commands.log"
    assert not command_log.exists() or "rsync " not in command_log.read_text(
        encoding="utf-8"
    )


def test_backup_never_publishes_when_new_state_appears_during_capture(
    tmp_path: Path,
) -> None:
    fixture, env_file, env = backup_fixture(tmp_path)
    late_state = fixture / "root" / ".hermes" / "late-state.json"
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    executable(
        fake_bin / "age",
        f"""#!/usr/bin/env bash
set -euo pipefail
out=""
while (($#)); do [[ "$1" == --output ]] && {{ out="$2"; shift 2; continue; }}; shift; done
cat > "$PLAINTEXT_ARCHIVE"
printf 'late\\n' > {shlex.quote(str(late_state))}
printf 'age-encryption.org/v1\\nfixture ciphertext\\n' > "$out"
""",
    )

    output = tmp_path / "backups"
    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "source-drift",
        env=env,
    )

    assert result.returncode != 0
    assert "source set changed during capture" in result.stderr
    assert not list(output.glob("hermes-state-*.tar.age"))
    command_log = tmp_path / "commands.log"
    assert not command_log.exists() or "rsync " not in command_log.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("backup_fails", [False, True], ids=["success", "failure"])
def test_backup_quiesces_and_restores_service_on_every_exit(tmp_path, backup_fails):
    fixture, env_file, env = backup_fixture(tmp_path)
    state, systemctl_log = install_systemctl_fixture(env, tmp_path)
    if backup_fails:
        fake_bin = Path(env["PATH"].split(":", 1)[0])
        executable(
            fake_bin / "age",
            """#!/usr/bin/env bash
set -euo pipefail
grep -qx inactive "$SERVICE_STATE_FILE"
cat >/dev/null
exit 42
""",
        )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "quiesced-service",
        "--quiesce-service",
        "hermes-opencli-browser.service",
        env=env,
    )

    assert (result.returncode != 0) is backup_fails
    calls = systemctl_log.read_text(encoding="utf-8").splitlines()
    stop_index = calls.index("stop hermes-opencli-browser.service")
    start_index = calls.index("start hermes-opencli-browser.service")
    assert stop_index < start_index
    assert state.read_text(encoding="utf-8") == "active\n"
    if backup_fails:
        assert not (
            tmp_path / "backups" / "hermes-state-quiesced-service.tar.age"
        ).exists()
    else:
        assert (
            tmp_path / "backups" / "hermes-state-quiesced-service.tar.age"
        ).is_file()


def test_backup_restores_browser_after_publication_before_rsync(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    state, _ = install_systemctl_fixture(env, tmp_path)
    archive = tmp_path / "backups" / "hermes-state-restart-order.tar.age"
    rsync_started = tmp_path / "rsync-started"
    env.update({
        "EXPECTED_PUBLISHED_ARCHIVE": str(archive),
        "RSYNC_STARTED_MARKER": str(rsync_started),
    })

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "restart-order",
        "--quiesce-service",
        "hermes-opencli-browser.service",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert archive.is_file()
    assert rsync_started.is_file()
    assert state.read_text(encoding="utf-8") == "active\n"


def test_backup_quiesces_multiple_services_and_restores_in_reverse_order(
    tmp_path: Path,
) -> None:
    fixture, env_file, env = backup_fixture(tmp_path)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    service_state = tmp_path / "service-state"
    service_state.mkdir()
    for service in ("hermes-opencli-browser.service", "hermes-gateway.service"):
        (service_state / service).write_text("active\n", encoding="utf-8")
    systemctl_log = tmp_path / "systemctl-multiple.log"
    executable(
        fake_bin / "systemctl",
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
service="${@: -1}"
state="$SERVICE_STATE_DIR/$service"
case "$1" in
  show) printf 'loaded\n' ;;
  is-active) if grep -qx active "$state"; then exit 0; else exit 3; fi ;;
  stop) printf 'inactive\n' > "$state" ;;
  start) printf 'active\n' > "$state" ;;
  *) exit 64 ;;
esac
""",
    )
    env.update(
        {
            "SERVICE_STATE_DIR": str(service_state),
            "SYSTEMCTL_LOG": str(systemctl_log),
        }
    )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "multiple-services",
        "--quiesce-service",
        "hermes-opencli-browser.service",
        "--quiesce-service",
        "hermes-gateway.service",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    calls = systemctl_log.read_text(encoding="utf-8").splitlines()
    assert calls.index("stop hermes-opencli-browser.service") < calls.index(
        "stop hermes-gateway.service"
    )
    assert calls.index("start hermes-gateway.service") < calls.index(
        "start hermes-opencli-browser.service"
    )
    for service in ("hermes-opencli-browser.service", "hermes-gateway.service"):
        assert (service_state / service).read_text(encoding="utf-8") == "active\n"


def fail_find_traversal(env: dict[str, str], mode: str) -> None:
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    real_find = shutil.which("find", path=os.environ.get("PATH"))
    assert real_find is not None
    executable(
        fake_bin / "find",
        """#!/usr/bin/env bash
set -euo pipefail
if [[ "$FAIL_FIND_TRAVERSAL" == profile-discovery && "$2" == -mindepth ]]; then
  printf '%s\\0' "$1/fixture-user/.hermes"
  exit 70
fi
if [[ "$FAIL_FIND_TRAVERSAL" == systemd-discovery && "$2" == -maxdepth && "$3" == 1 ]]; then
  printf '%s\\0' "$1/hermes-gateway.service"
  exit 71
fi
if [[ "$FAIL_FIND_TRAVERSAL" == kanban-discovery && "$2" == -type && "$3" == f && "$4" == '(' ]]; then
  printf '%s\\0' "$1/plugins/kanban/kanban.db"
  exit 72
fi
if [[ "$FAIL_FIND_TRAVERSAL" == sqlite && "$2" == -type && "$3" == f && "$4" != '(' ]]; then
  printf '%s\\0' "$1/state.db"
  exit 73
fi
if [[ "$FAIL_FIND_TRAVERSAL" == archive && "$#" -ge 2 && "$2" == '(' ]]; then
  printf '%s\\0' "$1"
  exit 74
fi
if [[ "$FAIL_FIND_TRAVERSAL" == retention && "$2" == -maxdepth && "$3" == 1 && "$4" == -type && "$5" == f ]]; then
  printf '%s\\0' "$1/hermes-state-20260701T000000Z.tar.age"
  printf '%s\\0' "$1/hermes-state-20260702T000000Z.tar.age"
  exit 75
fi
exec "$REAL_FIND" "$@"
""",
    )
    env.update({"FAIL_FIND_TRAVERSAL": mode, "REAL_FIND": real_find})


@pytest.mark.parametrize(
    ("mode", "expected_error"),
    [
        ("sqlite", "could not traverse SQLite candidates"),
        ("archive", "could not traverse archive members"),
    ],
)
def test_backup_fails_closed_when_find_traversal_fails(tmp_path, mode, expected_error):
    fixture, env_file, env = backup_fixture(tmp_path)
    fail_find_traversal(env, mode)

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        f"find-{mode}-failure",
        env=env,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not (tmp_path / "commands.log").exists()
    assert not list((tmp_path / "backups").glob("hermes-state-*.tar.age"))


@pytest.mark.parametrize(
    ("mode", "expected_error"),
    [
        ("profile-discovery", "could not traverse Hermes profile discovery"),
        ("systemd-discovery", "could not traverse systemd unit discovery"),
        ("kanban-discovery", "could not traverse kanban database discovery"),
    ],
)
def test_backup_fails_closed_when_discovery_find_traversal_fails(
    tmp_path, mode, expected_error
):
    fixture, env_file, env = backup_fixture(tmp_path)
    if mode == "profile-discovery":
        (fixture / "home").mkdir()
    fail_find_traversal(env, mode)

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        mode,
        env=env,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not (tmp_path / "commands.log").exists()
    assert not (tmp_path / "backups").exists()


def test_backup_discovers_state_units_and_kanban_then_captures_and_transfers(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    output = tmp_path / "backups"

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "fixture",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    archive = output / "hermes-state-fixture.tar.age"
    assert archive.is_file() and archive.stat().st_size > 0
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    assert str(fixture / "root" / ".hermes") in result.stdout
    assert "hermes-gateway.service" in result.stdout
    calls = (tmp_path / "commands.log").read_text(encoding="utf-8").splitlines()
    ssh_calls = (tmp_path / "ssh.log").read_text(encoding="utf-8").splitlines()
    assert "StrictHostKeyChecking=yes" in ssh_calls[0]
    assert "UserKnownHostsFile=" in ssh_calls[0]
    assert "ControlMaster=yes" in ssh_calls[0]
    assert all("ProxyCommand=/bin/false" in call for call in ssh_calls[1:-1])
    control_paths = {
        argument.split("=", 1)[1]
        for call in ssh_calls
        for argument in call.split()
        if argument.startswith("ControlPath=")
    }
    assert len(control_paths) == 1
    assert any(" true" in call for call in ssh_calls)
    assert calls[0].startswith("age --recipient age1fixture --output ")
    assert calls[1].startswith("rsync -e ")
    assert " -a --checksum --protect-args -- " in calls[1]
    assert "age1fixture" not in BACKUP.read_text(encoding="utf-8")
    assert "fixture-remote-backup-id" not in BACKUP.read_text(encoding="utf-8")
    archived = subprocess.run(
        ["tar", "-tf", tmp_path / "plaintext.tar"],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.splitlines()
    assert sum(name.endswith("plugins/kanban/kanban.db") for name in archived) == 1
    extract = tmp_path / "extract"
    extract.mkdir()
    subprocess.run(
        ["tar", "-xf", tmp_path / "plaintext.tar", "-C", extract], check=True
    )
    archived_state = next(extract.rglob("state.db"))
    with sqlite3.connect(archived_state) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert connection.execute("SELECT value FROM records").fetchone() == ("state",)
    assert "restore verification must run off-host" in result.stdout


def test_backup_dry_run_creates_no_archive_or_external_calls(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--dry-run",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "DRY RUN" in result.stdout
    assert not (tmp_path / "commands.log").exists()
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize(
    "target",
    [
        "relative/local",
        "/ordinary/local/path",
        "192.0.2.10:/opencomputer/$(touch-pwned)",
        "192.0.2.10:/opencomputer/;touch-pwned",
        "192.0.2.10:/opencomputer/../escape",
    ],
)
def test_backup_rejects_ordinary_local_path_as_offhost_target(tmp_path, target):
    fixture, env_file, env = backup_fixture(tmp_path)
    secure_env(
        env_file,
        {
            "BACKUP_AGE_RECIPIENT": "age1fixture",
            "BACKUP_OFFHOST_TARGET": target,
            "BACKUP_OFFHOST_IDENTITY": "fixture-remote-backup-id",
            "BACKUP_MIN_FREE_MB": "0",
        },
    )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "remote rsync" in result.stderr
    assert "completed off-host transfer" not in result.stdout
    assert not (tmp_path / "commands.log").exists()


@pytest.mark.parametrize(
    "known_hosts_state",
    ["missing", "symlink", "ancestor-symlink", "writable", "empty"],
)
def test_backup_requires_immutable_pinned_known_hosts(tmp_path, known_hosts_state):
    fixture, env_file, env = backup_fixture(tmp_path)
    known_hosts = Path(env["BACKUP_OFFHOST_KNOWN_HOSTS"])
    if known_hosts_state == "missing":
        known_hosts.unlink()
    elif known_hosts_state == "symlink":
        known_hosts.unlink()
        target = tmp_path / "actual-known-hosts"
        target.write_text("fixture ssh-ed25519 key\n", encoding="utf-8")
        known_hosts.symlink_to(target)
    elif known_hosts_state == "ancestor-symlink":
        actual_dir = tmp_path / "actual-known-hosts-dir"
        actual_dir.mkdir()
        moved = actual_dir / known_hosts.name
        known_hosts.rename(moved)
        linked_dir = tmp_path / "linked-known-hosts-dir"
        linked_dir.symlink_to(actual_dir, target_is_directory=True)
        linked_path = linked_dir / known_hosts.name
        secure_env(
            env_file,
            {
                "BACKUP_AGE_RECIPIENT": "age1fixture",
                "BACKUP_OFFHOST_TARGET": "192.0.2.10:/opencomputer/",
                "BACKUP_OFFHOST_IDENTITY": "fixture-remote-backup-id",
                "BACKUP_OFFHOST_KNOWN_HOSTS": str(linked_path),
                "BACKUP_MIN_FREE_MB": "0",
                "BACKUP_LOCAL_RETENTION": "2",
            },
        )
        env["BACKUP_OFFHOST_KNOWN_HOSTS"] = str(linked_path)
    elif known_hosts_state == "writable":
        known_hosts.chmod(0o622)
    else:
        known_hosts.write_text("", encoding="utf-8")

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "known_hosts" in result.stderr
    assert not (tmp_path / "commands.log").exists()


def test_backup_rejects_legacy_verified_mount_as_offhost_target(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    mount = tmp_path / "mounted-offhost"
    mount.mkdir()
    target = mount / "opencomputer"
    secure_env(
        env_file,
        {
            "BACKUP_AGE_RECIPIENT": "age1fixture",
            "BACKUP_OFFHOST_TARGET": f"{target}/",
            "BACKUP_OFFHOST_IDENTITY": "fixture-remote-backup-id",
            "BACKUP_OFFHOST_MODE": "verified-mount",
            "BACKUP_OFFHOST_MOUNTPOINT": str(mount),
            "BACKUP_MIN_FREE_MB": "0",
        },
    )
    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "verified-mount",
        env=env,
    )

    assert result.returncode != 0
    assert "remote rsync" in result.stderr
    assert "completed off-host transfer" not in result.stdout
    assert not (tmp_path / "commands.log").exists()


@pytest.mark.parametrize(
    "target",
    [
        "localhost:/opencomputer/",
        "127.0.0.1:/opencomputer/",
        "[::1]:/opencomputer/",
        f"{socket.gethostname()}:/opencomputer/",
    ],
)
def test_backup_rejects_loopback_and_current_host_remote_targets(tmp_path, target):
    fixture, env_file, env = backup_fixture(tmp_path)
    secure_env(
        env_file,
        {
            "BACKUP_AGE_RECIPIENT": "age1fixture",
            "BACKUP_OFFHOST_TARGET": target,
            "BACKUP_OFFHOST_IDENTITY": "fixture-remote-backup-id",
            "BACKUP_MIN_FREE_MB": "0",
        },
    )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "remote host" in result.stderr
    assert not (tmp_path / "commands.log").exists()


@pytest.mark.parametrize(
    ("environment_update", "expected_error"),
    [
        (
            {"REMOTE_BACKUP_ID": "different-provisioned-id"},
            "identity marker did not match",
        ),
        (
            {"REMOTE_MACHINE_ID": "11111111111111111111111111111111"},
            "same machine identity",
        ),
    ],
)
def test_backup_proves_remote_identity_before_writing(
    tmp_path, environment_update, expected_error
):
    fixture, env_file, env = backup_fixture(tmp_path)
    env.update(environment_update)

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not (tmp_path / "plaintext.tar").exists()
    assert not (tmp_path / "backups").exists()


def test_backup_rsync_timeout_preserves_published_archive_and_skips_retention(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    output = tmp_path / "backups"
    output.mkdir()
    old_archive = output / "hermes-state-20260701T000000Z.tar.age"
    old_archive.write_text("old", encoding="utf-8")
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    executable(
        fake_bin / "timeout",
        """#!/usr/bin/env bash
set -euo pipefail
while [[ "$1" == --* ]]; do shift; done
shift
if [[ "$1" == *ssh ]]; then exec "$@"; fi
exit 124
""",
    )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "rsync-timeout",
        "--local-retention",
        "1",
        "--rsync-timeout",
        "7",
        env=env,
    )

    assert result.returncode != 0
    assert "off-host rsync timed out after 7 seconds" in result.stderr
    assert old_archive.is_file()
    assert (output / "hermes-state-rsync-timeout.tar.age").is_file()
    assert "removing expired local archive" not in result.stdout
    assert "completed off-host transfer" not in result.stdout


def test_backup_publication_race_never_clobbers_existing_archive(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    output = tmp_path / "backups"
    raced_archive = output / "hermes-state-publication-race.tar.age"
    env["RACE_OUTPUT"] = str(raced_archive)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    executable(
        fake_bin / "age",
        """#!/usr/bin/env bash
set -euo pipefail
out=""
while (($#)); do [[ "$1" == --output ]] && { out="$2"; shift 2; continue; }; shift; done
cat > "$PLAINTEXT_ARCHIVE"
printf 'attacker-won-race\n' > "$RACE_OUTPUT"
printf 'age-encryption.org/v1\nfixture ciphertext\n' > "$out"
""",
    )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "publication-race",
        env=env,
    )

    assert result.returncode != 0
    assert "without clobbering" in result.stderr
    assert raced_archive.read_text(encoding="utf-8") == "attacker-won-race\n"
    assert "completed off-host transfer" not in result.stdout
    assert not (tmp_path / "commands.log").exists()


def test_backup_lock_is_host_wide_across_output_directories(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    ready = tmp_path / "first-backup-ready"
    release = tmp_path / "release-first-backup"
    env.update({"LOCK_TEST_READY": str(ready), "LOCK_TEST_RELEASE": str(release)})
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    executable(
        fake_bin / "age",
        """#!/usr/bin/env bash
set -euo pipefail
touch "$LOCK_TEST_READY"
while [[ ! -e "$LOCK_TEST_RELEASE" ]]; do sleep 0.02; done
out=""
while (($#)); do [[ "$1" == --output ]] && { out="$2"; shift 2; continue; }; shift; done
cat > "$PLAINTEXT_ARCHIVE"
printf 'age-encryption.org/v1\nfixture ciphertext\n' > "$out"
""",
    )
    first = subprocess.Popen(
        [
            "bash",
            str(BACKUP),
            "--fixture-root",
            str(fixture),
            "--env-file",
            str(env_file),
            "--output-dir",
            str(tmp_path / "first-output"),
            "--timestamp",
            "first-concurrent",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        deadline = time.time() + 5
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "first backup did not reach encrypted archive creation"

        second = run(
            BACKUP,
            "--fixture-root",
            fixture,
            "--env-file",
            env_file,
            "--output-dir",
            tmp_path / "second-output",
            "--timestamp",
            "second-concurrent",
            env=env,
        )

        assert second.returncode != 0
        assert (
            "another backup or snapshot operation is already running" in second.stderr
        )
        assert not (tmp_path / "second-output").exists()
    finally:
        release.touch()
        first_stdout, first_stderr = first.communicate(timeout=10)

    assert first.returncode == 0, first_stderr
    assert "completed off-host transfer" in first_stdout


def test_backup_captures_committed_wal_rows_without_stopping_writer(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    database = fixture / "root" / ".hermes" / "state.db"
    writer = sqlite3.connect(database)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("INSERT INTO records VALUES ('committed-in-wal')")
        writer.commit()

        result = run(
            BACKUP,
            "--fixture-root",
            fixture,
            "--env-file",
            env_file,
            "--output-dir",
            tmp_path / "backups",
            "--timestamp",
            "wal-fixture",
            env=env,
        )

        assert result.returncode == 0, result.stderr
        extract = tmp_path / "wal-extract"
        extract.mkdir()
        subprocess.run(
            ["tar", "-xf", tmp_path / "plaintext.tar", "-C", extract], check=True
        )
        archived_state = next(extract.rglob("state.db"))
        with sqlite3.connect(archived_state) as archived:
            values = {row[0] for row in archived.execute("SELECT value FROM records")}
        assert values == {"state", "committed-in-wal"}
        writer.execute("INSERT INTO records VALUES ('writer-still-live')")
        writer.commit()
    finally:
        writer.close()


def test_backup_captures_extensionless_sqlite_database_consistently(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    database = fixture / "root" / ".hermes" / "browser-profile" / "Cookies"
    database.parent.mkdir(parents=True)
    writer = sqlite3.connect(database)
    try:
        writer.execute("CREATE TABLE cookies (value TEXT NOT NULL)")
        writer.execute("INSERT INTO cookies VALUES ('committed')")
        writer.commit()

        result = run(
            BACKUP,
            "--fixture-root",
            fixture,
            "--env-file",
            env_file,
            "--output-dir",
            tmp_path / "backups",
            "--timestamp",
            "extensionless-fixture",
            env=env,
        )

        assert result.returncode == 0, result.stderr
        extract = tmp_path / "extensionless-extract"
        extract.mkdir()
        subprocess.run(
            ["tar", "-xf", tmp_path / "plaintext.tar", "-C", extract], check=True
        )
        archived = next(extract.rglob("Cookies"))
        with sqlite3.connect(archived) as connection:
            assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert connection.execute("SELECT value FROM cookies").fetchone() == (
                "committed",
            )
    finally:
        writer.close()


def test_backup_probes_only_filtered_sqlite_candidates(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    unrelated = fixture / "root" / ".hermes" / "unrelated"
    unrelated.mkdir()
    for index in range(3_000):
        (unrelated / f"artifact-{index}.bin").write_bytes(b"not a database")

    fake_bin = Path(env["PATH"].split(":", 1)[0])
    real_od = shutil.which("od", path=os.environ.get("PATH"))
    assert real_od is not None
    od_log = tmp_path / "od.log"
    executable(
        fake_bin / "od",
        """#!/usr/bin/env bash
set -euo pipefail
printf 'probe\n' >> "$OD_LOG"
exec "$REAL_OD" "$@"
""",
    )
    env.update({"OD_LOG": str(od_log), "REAL_OD": real_od})

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "filtered-discovery-fixture",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    probes = od_log.read_text(encoding="utf-8").splitlines()
    assert 1 <= len(probes) <= 3


def test_backup_preserves_durable_chromium_databases(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    profile = fixture / "root" / ".hermes" / "opencli-chrome-profile" / "Default"
    relative_databases = [
        Path("first_party_sets.db"),
        Path("heavy_ad_intervention_opt_out.db"),
        Path("BrowsingTopicsSiteData"),
        Path("segmentation_platform/ukm_db"),
        Path("Network Action Predictor"),
        Path("Reporting and NEL"),
        Path("Trust Tokens"),
        Path("Safe Browsing Cookies"),
        Path("DIPS"),
        Path("MediaDeviceSalts"),
        Path("ServerCertificate"),
        Path("Shared Dictionary/db"),
    ]
    databases = [profile / relative for relative in relative_databases]
    for index, database in enumerate(databases):
        database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE durable (value TEXT NOT NULL)")
            connection.execute("INSERT INTO durable VALUES (?)", (f"value-{index}",))

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "chromium-durable-state",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    extract = tmp_path / "chromium-extract"
    extract.mkdir()
    subprocess.run(
        ["tar", "-xf", tmp_path / "plaintext.tar", "-C", extract], check=True
    )
    for index, database in enumerate(databases):
        archived = extract / str(database).lstrip("/")
        assert archived.is_file(), database
        with sqlite3.connect(archived) as connection:
            assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert connection.execute("SELECT value FROM durable").fetchone() == (
                f"value-{index}",
            )


def test_backup_retries_transient_sqlite_lock_and_names_database(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    database = fixture / "root" / ".hermes" / "state.db"
    ready = tmp_path / "sqlite-lock-ready"
    attempted = tmp_path / "sqlite-backup-attempted"
    real_sqlite = shutil.which("sqlite3", path=os.environ.get("PATH"))
    assert real_sqlite is not None
    executable(
        fake_bin / "sqlite3",
        """#!/usr/bin/env bash
set -euo pipefail
source_db=""
for argument in "$@"; do
  [[ "$argument" == *"/state.db" ]] && source_db="$argument"
done
if [[ -n "$source_db" ]]; then
  input="$(mktemp)"
  adjusted="$(mktemp)"
  cat > "$input"
  sed 's/^[.]timeout 30000$/.timeout 1/' "$input" > "$adjusted"
  touch "$SQLITE_ATTEMPTED"
  set +e
  "$REAL_SQLITE3" "$@" < "$adjusted"
  rc=$?
  set -e
  rm -f "$input" "$adjusted"
  exit "$rc"
fi
exec "$REAL_SQLITE3" "$@"
""",
    )
    env.update({"SQLITE_ATTEMPTED": str(attempted), "REAL_SQLITE3": real_sqlite})
    locker = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sqlite3,sys,time; from pathlib import Path; "
                "c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN EXCLUSIVE'); "
                "Path(sys.argv[2]).touch(); "
                "deadline=time.time()+5; "
                'exec("while not Path(sys.argv[3]).exists() and time.time() < deadline:\\n time.sleep(0.01)"); '
                "time.sleep(0.2); c.rollback(); c.close()"
            ),
            str(database),
            str(ready),
            str(attempted),
        ],
    )
    deadline = time.time() + 5
    while not ready.exists() and time.time() < deadline:
        time.sleep(0.01)
    assert ready.exists()

    try:
        result = run(
            BACKUP,
            "--fixture-root",
            fixture,
            "--env-file",
            env_file,
            "--output-dir",
            tmp_path / "backups",
            "--timestamp",
            "locked-fixture",
            env=env,
        )
    finally:
        locker.wait(timeout=5)

    assert result.returncode == 0, result.stderr
    assert attempted.exists()
    assert "database is locked" in result.stderr
    assert "SQLite online backup retry attempt=1 database=" in result.stdout
    assert str(database) in result.stdout


def test_backup_rejects_noncanonical_sqlite_source_without_deleting_it(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    database = fixture / "root" / ".hermes" / "state.db"
    noncanonical = fixture / "root" / ".hermes" / ".." / ".hermes"

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--state-path",
        noncanonical,
        "--systemd-dir",
        fixture / "etc" / "systemd" / "system",
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "must be canonical" in result.stderr
    assert database.exists()
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_backup_readonly_sqlite_open_cannot_recreate_disappeared_source(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    database = fixture / "root" / ".hermes" / "state.db"
    real_sqlite = shutil.which("sqlite3", path=os.environ.get("PATH"))
    assert real_sqlite is not None
    sqlite_log = tmp_path / "sqlite-race.log"
    marker = tmp_path / "sqlite-source-removed"
    executable(
        fake_bin / "sqlite3",
        """#!/usr/bin/env bash
set -euo pipefail
is_source=0
for argument in "$@"; do [[ "$argument" == "$SQLITE_RACE_DB" ]] && is_source=1; done
if ((is_source)) && [[ ! -e "$SQLITE_RACE_MARKER" ]]; then
  printf '%q ' "$@" >> "$SQLITE_RACE_LOG"
  printf '\n' >> "$SQLITE_RACE_LOG"
  rm -f -- "$SQLITE_RACE_DB"
  touch "$SQLITE_RACE_MARKER"
fi
exec "$REAL_SQLITE3" "$@"
""",
    )
    env.update({
        "REAL_SQLITE3": real_sqlite,
        "SQLITE_RACE_DB": str(database),
        "SQLITE_RACE_LOG": str(sqlite_log),
        "SQLITE_RACE_MARKER": str(marker),
    })

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "SQLite source identity changed or disappeared" in result.stderr
    calls = sqlite_log.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1
    assert "-readonly" in calls[0]
    assert not database.exists()


def test_backup_rejects_sqlite_source_inode_replacement_during_capture(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    database = fixture / "root" / ".hermes" / "state.db"
    original = tmp_path / "original-state.db"
    marker = tmp_path / "sqlite-source-replaced"
    real_sqlite = shutil.which("sqlite3", path=os.environ.get("PATH"))
    assert real_sqlite is not None
    executable(
        fake_bin / "sqlite3",
        """#!/usr/bin/env bash
set -euo pipefail
is_source=0
for argument in "$@"; do [[ "$argument" == "$SQLITE_RACE_DB" ]] && is_source=1; done
if ((is_source)) && [[ ! -e "$SQLITE_RACE_MARKER" ]]; then
  mv -- "$SQLITE_RACE_DB" "$SQLITE_ORIGINAL_DB"
  "$REAL_SQLITE3" "$SQLITE_RACE_DB" "CREATE TABLE replacement (value TEXT);"
  touch "$SQLITE_RACE_MARKER"
fi
exec "$REAL_SQLITE3" "$@"
""",
    )
    env.update({
        "REAL_SQLITE3": real_sqlite,
        "SQLITE_ORIGINAL_DB": str(original),
        "SQLITE_RACE_DB": str(database),
        "SQLITE_RACE_MARKER": str(marker),
    })

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "SQLite source identity changed or disappeared" in result.stderr
    assert original.is_file()
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT name FROM sqlite_master").fetchone() == (
            "replacement",
        )


@pytest.mark.parametrize(
    "contents",
    [b"", b"x", b"SQLite format 3"],
    ids=["zero-bytes", "one-byte", "fifteen-byte-header-prefix"],
)
def test_backup_fails_closed_on_tiny_damaged_sqlite_like_file(tmp_path, contents):
    fixture, env_file, env = backup_fixture(tmp_path)
    database = fixture / "root" / ".hermes" / "state.db"
    database.write_bytes(contents)

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "invalid or incomplete header" in result.stderr
    assert not (tmp_path / "commands.log").exists()


def test_backup_excludes_active_delete_mode_rollback_journal(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    database = fixture / "root" / ".hermes" / "state.db"
    writer = sqlite3.connect(database)
    try:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE records SET value = 'uncommitted'")
        journal = Path(f"{database}-journal")
        assert journal.exists()

        result = run(
            BACKUP,
            "--fixture-root",
            fixture,
            "--env-file",
            env_file,
            "--output-dir",
            tmp_path / "backups",
            "--timestamp",
            "delete-journal-fixture",
            env=env,
        )

        assert result.returncode == 0, result.stderr
        members = subprocess.run(
            ["tar", "-tf", tmp_path / "plaintext.tar"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert not any(member.endswith("state.db-journal") for member in members)
    finally:
        writer.rollback()
        writer.close()


def test_backup_excludes_locked_browser_cache_database(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    cache = (
        fixture
        / "root"
        / ".hermes"
        / "opencli-chrome-profile"
        / "GPUPersistentCache"
        / "GPUCache"
        / "key"
        / "cache.db"
    )
    cache.parent.mkdir(parents=True)
    writer = sqlite3.connect(cache)
    try:
        writer.execute("CREATE TABLE disposable (value TEXT)")
        writer.commit()
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("INSERT INTO disposable VALUES ('locked cache')")

        result = run(
            BACKUP,
            "--fixture-root",
            fixture,
            "--env-file",
            env_file,
            "--output-dir",
            tmp_path / "backups",
            "--timestamp",
            "cache-fixture",
            env=env,
        )

        assert result.returncode == 0, result.stderr
        members = subprocess.run(
            ["tar", "-tf", tmp_path / "plaintext.tar"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert not any("GPUPersistentCache" in member for member in members)
    finally:
        writer.rollback()
        writer.close()


def test_backup_excludes_cache_when_no_sqlite_database_is_present(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    home = fixture / "root" / ".hermes"
    (home / "state.db").unlink()
    (home / "plugins" / "kanban" / "kanban.db").unlink()
    (home / "durable.txt").write_text("keep", encoding="utf-8")
    cache = home / "opencli-chrome-profile" / "GPUPersistentCache" / "cache.bin"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"discard")

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "no-sqlite-fixture",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    members = subprocess.run(
        ["tar", "-tf", tmp_path / "plaintext.tar"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert any(member.endswith("durable.txt") for member in members)
    assert not any("GPUPersistentCache" in member for member in members)


@pytest.mark.parametrize(
    ("destination", "relationship"),
    [
        ("output", "same"),
        ("output", "inside-source"),
        ("output", "contains-source"),
        ("output", "symlink-inside-source"),
        ("output", "symlinked-source"),
    ],
)
def test_backup_rejects_canonical_source_destination_overlap_before_writes(
    tmp_path, destination, relationship
):
    fixture, env_file, env = backup_fixture(tmp_path)
    source = fixture / "root" / ".hermes"
    output = tmp_path / "backups"
    extra_args: list[object] = []

    if relationship == "same":
        overlapping = source
    elif relationship == "inside-source":
        overlapping = source / "backup-destination"
    elif relationship == "contains-source":
        overlapping = fixture / "root"
    elif relationship == "symlink-inside-source":
        resolved = source / "resolved-backup-destination"
        resolved.mkdir()
        overlapping = tmp_path / "output-link"
        overlapping.symlink_to(resolved, target_is_directory=True)
    elif relationship == "symlinked-source":
        overlapping = source / "backup-destination"
        source_link = tmp_path / "source-link"
        source_link.symlink_to(source, target_is_directory=True)
        extra_args = ["--state-path", source_link]
    else:
        raise AssertionError(f"unknown relationship: {relationship}")

    output = overlapping

    output.mkdir(parents=True, exist_ok=True)
    retention_sentinel = output / "hermes-state-00000000T000000Z.tar.age"
    retention_sentinel.write_text("retain", encoding="utf-8")
    secure_env(
        env_file,
        {
            "BACKUP_AGE_RECIPIENT": "age1fixture",
            "BACKUP_OFFHOST_TARGET": "192.0.2.10:/opencomputer/",
            "BACKUP_OFFHOST_IDENTITY": "fixture-remote-backup-id",
            "BACKUP_MIN_FREE_MB": "0",
            "BACKUP_LOCAL_RETENTION": "1",
        },
    )
    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        *extra_args,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "overlap-check",
        env=env,
    )

    assert result.returncode != 0
    assert "overlaps backup source" in result.stderr
    assert retention_sentinel.read_text(encoding="utf-8") == "retain"
    assert not (tmp_path / "commands.log").exists()
    assert not (output / "hermes-state-overlap-check.tar.age").exists()


@pytest.mark.parametrize("source_kind", ["systemd", "kanban"])
def test_backup_overlap_check_applies_to_every_discovered_source(tmp_path, source_kind):
    fixture, env_file, env = backup_fixture(tmp_path)
    missing_state = tmp_path / "missing-state"
    extra_args: list[object] = ["--state-path", missing_state]

    if source_kind == "systemd":
        output = fixture / "etc" / "systemd" / "system"
    else:
        database = tmp_path / "standalone-kanban" / "board.db"
        database.parent.mkdir()
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE cards (title TEXT NOT NULL)")
        output = database.parent
        extra_args.extend([
            "--systemd-dir",
            tmp_path / "missing-systemd",
            "--kanban-path",
            database,
        ])

    retention_sentinel = output / "hermes-state-00000000T000000Z.tar.age"
    retention_sentinel.write_text("retain", encoding="utf-8")
    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        *extra_args,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        f"{source_kind}-overlap",
        env=env,
    )

    assert result.returncode != 0
    assert "overlaps backup source" in result.stderr
    assert retention_sentinel.read_text(encoding="utf-8") == "retain"
    assert not (tmp_path / "commands.log").exists()


def test_backup_fails_closed_on_low_disk_before_encryption(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    fake_df = Path(env["PATH"].split(":", 1)[0]) / "df"
    executable(
        fake_df,
        "#!/usr/bin/env bash\nprintf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\nfixture 10 9 1 90%% /\\n'\n",
    )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--min-free-mb",
        "1",
        env=env,
    )

    assert result.returncode != 0
    assert "low disk" in result.stderr
    assert not (tmp_path / "commands.log").exists()


def test_backup_rejects_group_readable_secret_config(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    env_file.chmod(0o640)

    result = run(
        BACKUP, "--fixture-root", fixture, "--env-file", env_file, "--dry-run", env=env
    )

    assert result.returncode != 0
    assert "cannot securely read config" in result.stderr


@pytest.mark.parametrize("unsafe_path", ["leaf-symlink", "ancestor-symlink"])
def test_backup_rejects_symlinked_secret_config_path(tmp_path, unsafe_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    if unsafe_path == "leaf-symlink":
        target = tmp_path / "backup-real.env"
        env_file.rename(target)
        env_file.symlink_to(target)
    else:
        target_dir = tmp_path / "backup-real"
        target_dir.mkdir()
        target = target_dir / "backup.env"
        env_file.rename(target)
        linked_dir = tmp_path / "backup-linked"
        linked_dir.symlink_to(target_dir, target_is_directory=True)
        env_file = linked_dir / "backup.env"

    result = run(
        BACKUP, "--fixture-root", fixture, "--env-file", env_file, "--dry-run", env=env
    )

    assert result.returncode != 0
    assert "cannot securely read config" in result.stderr


def test_backup_uses_gpg_when_age_is_not_configured(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    (fake_bin / "age").unlink()
    secure_env(
        env_file,
        {
            "BACKUP_GPG_RECIPIENT": "fixture-gpg-recipient",
            "BACKUP_OFFHOST_TARGET": "192.0.2.10:/opencomputer/",
            "BACKUP_OFFHOST_IDENTITY": "fixture-remote-backup-id",
            "BACKUP_MIN_FREE_MB": "0",
        },
    )
    executable(
        fake_bin / "gpg",
        """#!/usr/bin/env bash
set -euo pipefail
printf 'gpg %s\\n' "$*" >> "$COMMAND_LOG"
if [[ " $* " == *" --list-packets "* ]]; then exit; fi
out=""
while (($#)); do [[ "$1" == --output ]] && { out="$2"; shift 2; continue; }; shift; done
cat > "$PLAINTEXT_ARCHIVE"
printf 'fixture gpg ciphertext\n' > "$out"
""",
    )

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        "--timestamp",
        "gpg-fixture",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "backups" / "hermes-state-gpg-fixture.tar.gpg").is_file()
    calls = (tmp_path / "commands.log").read_text(encoding="utf-8").splitlines()
    assert (tmp_path / "ssh.log").read_text(encoding="utf-8").startswith("ssh -o ")
    assert calls[0].startswith(
        "gpg --batch --yes --encrypt --recipient fixture-gpg-recipient"
    )
    assert calls[1].startswith("gpg --batch --list-packets ")
    assert calls[2].startswith("rsync -e ")


def test_backup_prunes_local_archives_only_after_successful_offhost_transfer(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    output = tmp_path / "backups"
    output.mkdir()
    for stamp in ("20260701T000000Z", "20260702T000000Z", "20260703T000000Z"):
        (output / f"hermes-state-{stamp}.tar.age").write_text("old", encoding="utf-8")

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "20260704T000000Z",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in output.iterdir()) == [
        "hermes-state-20260703T000000Z.tar.age",
        "hermes-state-20260704T000000Z.tar.age",
    ]
    assert result.stdout.index("removing expired local archive") > result.stdout.index(
        "off-host target validated"
    )


def test_backup_does_not_prune_when_offhost_transfer_fails(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    output = tmp_path / "backups"
    output.mkdir()
    old_archives = [
        output / f"hermes-state-2026070{day}T000000Z.tar.age" for day in range(1, 4)
    ]
    for archive in old_archives:
        archive.write_text("old", encoding="utf-8")
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    executable(fake_bin / "rsync", "#!/usr/bin/env bash\nexit 23\n")

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "20260704T000000Z",
        env=env,
    )

    assert result.returncode == 23
    assert all(archive.exists() for archive in old_archives)
    assert len(list(output.glob("hermes-state-*.tar.age"))) == 4
    assert "removing expired local archive" not in result.stdout


def test_backup_retention_find_failure_never_deletes_partial_results(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)
    fail_find_traversal(env, "retention")
    output = tmp_path / "backups"
    output.mkdir()
    old_archives = [
        output / f"hermes-state-2026070{day}T000000Z.tar.age" for day in range(1, 4)
    ]
    for archive in old_archives:
        archive.write_text("old", encoding="utf-8")

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        output,
        "--timestamp",
        "20260704T000000Z",
        "--local-retention",
        "1",
        env=env,
    )

    assert result.returncode != 0
    assert "could not traverse local archive retention" in result.stderr
    assert all(archive.exists() for archive in old_archives)
    assert "removing expired local archive" not in result.stdout


def hcloud_fixture(
    tmp_path: Path, images: list[dict[str, object]]
) -> tuple[Path, dict[str, str]]:
    (tmp_path / "run").mkdir(exist_ok=True)
    authorization = secure_env(
        tmp_path / "allow-paid-snapshots",
        {
            "VERSION": "1",
            "SERVER_ID": "4242",
            "RETENTION": "3",
            "PREFIX": "oc-fixture",
            "PROJECT_SCOPE": "fixture-project",
            "MAX_MONTHLY_EUR": "4.95",
            "EUR_PER_GB_MONTH": "0.03",
            "EXPIRES_AT": "2026-07-23T00:00:00Z",
        },
    )
    env_file = secure_env(
        tmp_path / "hetzner.env",
        {
            "HCLOUD_TOKEN": "fixture-token-never-real",
            "HETZNER_SERVER": "fixture-server",
            "HETZNER_PROJECT_SCOPE": "fixture-project",
            "HETZNER_SNAPSHOT_PREFIX": "oc-fixture",
            "HETZNER_SNAPSHOT_COST_AUTHORIZATION_FILE": str(authorization),
            "HETZNER_SNAPSHOT_EUR_PER_GB_MONTH": "0.03",
            "HETZNER_SNAPSHOT_RECEIPT_FILE": str(tmp_path / "snapshot-operation.json"),
            "HETZNER_SNAPSHOT_WAIT_SECONDS": "0",
            "HETZNER_SNAPSHOT_POLL_SECONDS": "0",
        },
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log = tmp_path / "hcloud.log"
    images_file = tmp_path / "images.json"
    images_file.write_text(json.dumps(images), encoding="utf-8")
    server_file = tmp_path / "server.json"
    server_file.write_text(
        json.dumps({"id": 4242, "name": "fixture-server", "primary_disk_size": 40}),
        encoding="utf-8",
    )
    executable(
        fake_bin / "hcloud",
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$HCLOUD_LOG"
if [[ "$1 $2 $3" == "server describe fixture-server" ]]; then cat "$HCLOUD_SERVER"; fi
if [[ "$1 $2 $3" == "image list --type" ]]; then cat "$HCLOUD_IMAGES"; fi
if [[ "$1 $2" == "server create-image" && "${HCLOUD_SKIP_CREATE_MUTATION:-0}" == 0 ]]; then
  description=""
  args=("$@")
  for ((i = 0; i < ${#args[@]}; i++)); do
    [[ "${args[$i]}" == --description ]] && description="${args[$((i + 1))]}"
  done
  python3 - "$HCLOUD_IMAGES" "$description" <<'PY'
import json
import os
import sys

path, description = sys.argv[1:]
with open(path, encoding="utf-8") as handle:
    images = json.load(handle)
next_id = max((int(image.get("id", 0)) for image in images), default=0) + 1
images.append({
    "id": next_id,
    "description": description,
    "created": "2026-07-16T12:00:00Z",
    "status": os.environ.get("HCLOUD_CREATED_STATUS", "available"),
    "created_from": {"id": 4242, "name": "fixture-server"},
    "labels": {
        "opencomputer-managed": "true",
        "opencomputer-server-id": "4242",
        "opencomputer-snapshot-prefix": "oc-fixture",
    },
})
with open(path, "w", encoding="utf-8") as handle:
    json.dump(images, handle)
PY
fi
if [[ "$1 $2" == "server create-image" && "${HCLOUD_CREATE_EXIT_AFTER_MUTATION:-0}" != 0 ]]; then
  exit "$HCLOUD_CREATE_EXIT_AFTER_MUTATION"
fi
if [[ "$1 $2" == "image delete" && "${HCLOUD_SKIP_DELETE_MUTATION:-0}" == 0 ]]; then
  python3 - "$HCLOUD_IMAGES" "$3" <<'PY'
import json
import sys

path, deleted_id = sys.argv[1], int(sys.argv[2])
with open(path, encoding="utf-8") as handle:
    images = json.load(handle)
with open(path, "w", encoding="utf-8") as handle:
    json.dump([image for image in images if image.get("id") != deleted_id], handle)
PY
fi
""",
    )
    executable(
        fake_bin / "flock",
        """#!/usr/bin/env python3
import fcntl
import sys

try:
    fcntl.flock(int(sys.argv[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(1)
""",
    )
    env = os.environ.copy()
    env.update({
        "PATH": f"{fake_bin}:{env['PATH']}",
        "HCLOUD_LOG": str(log),
        "HCLOUD_IMAGES": str(images_file),
        "HCLOUD_SERVER": str(server_file),
        "OPS_NOW_EPOCH": "1784160000",
    })
    return env_file, env


@pytest.mark.parametrize("unsafe_path", ["leaf-symlink", "ancestor-symlink"])
def test_snapshot_rejects_symlinked_secret_config_path(tmp_path, unsafe_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(3))
    if unsafe_path == "leaf-symlink":
        target = tmp_path / "hetzner-real.env"
        env_file.rename(target)
        env_file.symlink_to(target)
    else:
        target_dir = tmp_path / "hetzner-real"
        target_dir.mkdir()
        target = target_dir / "hetzner.env"
        env_file.rename(target)
        linked_dir = tmp_path / "hetzner-linked"
        linked_dir.symlink_to(target_dir, target_is_directory=True)
        env_file = linked_dir / "hetzner.env"

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--dry-run",
        env=env,
    )

    assert result.returncode != 0
    assert "cannot securely read config" in result.stderr


def snapshots(count: int) -> list[dict[str, object]]:
    rows = [
        {
            "id": i,
            "description": f"oc-fixture-2026070{i}T000000Z",
            "created": f"2026-07-0{i}T00:00:00Z",
            "status": "available",
            "created_from": {"id": 4242, "name": "fixture-server"},
            "labels": {
                "opencomputer-managed": "true",
                "opencomputer-server-id": "4242",
                "opencomputer-snapshot-prefix": "oc-fixture",
            },
        }
        for i in range(1, count + 1)
    ]
    rows.append({
        "id": 99,
        "description": "unrelated",
        "created": "2020-01-01T00:00:00Z",
    })
    return rows


def test_backup_and_snapshot_share_one_host_operations_lock() -> None:
    lock_path = "/run/opencomputer-ops"

    assert lock_path in BACKUP.read_text(encoding="utf-8")
    assert lock_path in SNAPSHOT.read_text(encoding="utf-8")
    assert "O_NOFOLLOW" in BACKUP.read_text(encoding="utf-8")
    assert "O_NOFOLLOW" in SNAPSHOT.read_text(encoding="utf-8")


def test_backup_creates_root_only_no_follow_operations_lock(tmp_path):
    fixture, env_file, env = backup_fixture(tmp_path)

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    lock_dir = fixture / "run" / "opencomputer-ops"
    lock_file = lock_dir / "operations.lock"
    assert lock_dir.stat().st_mode & 0o777 == 0o700
    assert lock_file.stat().st_mode & 0o777 == 0o600
    assert not lock_dir.is_symlink()
    assert not lock_file.is_symlink()


@pytest.mark.parametrize(
    "unsafe_kind", ["symlink-directory", "symlink-file", "permissive-directory"]
)
def test_backup_rejects_unsafe_operations_lock_directory(tmp_path, unsafe_kind):
    fixture, env_file, env = backup_fixture(tmp_path)
    run_dir = fixture / "run"
    run_dir.mkdir(exist_ok=True)
    lock_dir = run_dir / "opencomputer-ops"
    if unsafe_kind == "symlink-directory":
        attacker_dir = tmp_path / "attacker-locks"
        attacker_dir.mkdir(mode=0o700)
        lock_dir.symlink_to(attacker_dir, target_is_directory=True)
    elif unsafe_kind == "symlink-file":
        lock_dir.mkdir(mode=0o700)
        lock_dir.chmod(0o700)
        attacker_file = tmp_path / "attacker-lock"
        attacker_file.touch(mode=0o600)
        (lock_dir / "operations.lock").symlink_to(attacker_file)
    else:
        lock_dir.mkdir(mode=0o755)
        lock_dir.chmod(0o755)

    result = run(
        BACKUP,
        "--fixture-root",
        fixture,
        "--env-file",
        env_file,
        "--output-dir",
        tmp_path / "backups",
        env=env,
    )

    assert result.returncode != 0
    assert "could not secure host-wide operation lock" in result.stderr
    assert not (tmp_path / "commands.log").exists()


def test_snapshot_service_does_not_provision_cost_authorization() -> None:
    unit = SNAPSHOT_SERVICE.read_text(encoding="utf-8")

    assert "cost-authorization" not in unit
    assert "I_ACKNOWLEDGE_HETZNER_SNAPSHOT_COSTS" not in unit


def test_snapshot_host_lock_blocks_concurrent_paid_operation_before_hcloud(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(3))
    lock_path = tmp_path / "run" / "opencomputer-ops" / "operations.lock"
    lock_path.parent.mkdir(parents=True, mode=0o700)
    lock_path.parent.chmod(0o700)
    lock_path.touch(mode=0o600)
    lock_path.chmod(0o600)

    with lock_path.open("w", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run(
            SNAPSHOT,
            "--fixture-root",
            tmp_path,
            "--env-file",
            env_file,
            "--execute-retention",
            env=env,
        )

    assert result.returncode != 0
    assert "another backup or snapshot operation is already running" in result.stderr
    assert not (tmp_path / "hcloud.log").exists()


@pytest.mark.parametrize(
    ("gate_state", "expected_error"),
    [
        ("not-configured", "requires HETZNER_SNAPSHOT_COST_AUTHORIZATION_FILE"),
        ("missing", "unsafe"),
        ("wrong-content", "cost authorization is invalid"),
        ("group-readable", "unsafe"),
        ("symlink", "unsafe"),
        ("ancestor-symlink", "unsafe"),
    ],
)
def test_snapshot_token_alone_never_bypasses_cost_authorization_gate(
    tmp_path, gate_state, expected_error
):
    env_file, env = hcloud_fixture(tmp_path, snapshots(3))
    authorization = tmp_path / "allow-paid-snapshots"
    config = {
        "HCLOUD_TOKEN": "fixture-token-never-real",
        "HETZNER_SERVER": "fixture-server",
            "HETZNER_PROJECT_SCOPE": "fixture-project",
            "HETZNER_SNAPSHOT_PREFIX": "oc-fixture",
            "HETZNER_SNAPSHOT_EUR_PER_GB_MONTH": "0.03",
            "HETZNER_SNAPSHOT_RECEIPT_FILE": str(tmp_path / "snapshot-operation.json"),
        "HETZNER_SNAPSHOT_WAIT_SECONDS": "0",
        "HETZNER_SNAPSHOT_POLL_SECONDS": "0",
    }
    if gate_state != "not-configured":
        config["HETZNER_SNAPSHOT_COST_AUTHORIZATION_FILE"] = str(authorization)
    secure_env(env_file, config)

    if gate_state == "missing":
        authorization.unlink()
    elif gate_state == "wrong-content":
        authorization.write_text("YES\n", encoding="utf-8")
    elif gate_state == "group-readable":
        authorization.chmod(0o640)
    elif gate_state == "symlink":
        authorization.unlink()
        target = secure_env(
            tmp_path / "actual-authorization",
            {"I_ACKNOWLEDGE_HETZNER_SNAPSHOT_COSTS": "YES"},
        )
        authorization.symlink_to(target)
    elif gate_state == "ancestor-symlink":
        actual_dir = tmp_path / "actual-authorization-dir"
        actual_dir.mkdir()
        moved = actual_dir / authorization.name
        authorization.rename(moved)
        linked_dir = tmp_path / "linked-authorization-dir"
        linked_dir.symlink_to(actual_dir, target_is_directory=True)
        config["HETZNER_SNAPSHOT_COST_AUTHORIZATION_FILE"] = str(
            linked_dir / authorization.name
        )
        secure_env(env_file, config)

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert calls == ["server describe fixture-server --output json"]
    assert not any(call.startswith("server create-image") for call in calls)


def test_snapshot_rejects_retention_other_than_three_before_hcloud(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(4))

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--retention",
        "2",
        env=env,
    )

    assert result.returncode != 0
    assert "retention must be exactly 3" in result.stderr
    assert not (tmp_path / "hcloud.log").exists()


def test_snapshot_dry_run_never_calls_hcloud(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(4))

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--dry-run",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "retain 3" in result.stdout
    assert "would require --execute-retention" in result.stdout
    assert not (tmp_path / "hcloud.log").exists()


def test_snapshot_refuses_paid_creation_without_retention_enforcement(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(4))

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--timestamp",
        "fixture",
        env=env,
    )

    assert result.returncode != 0
    assert "requires --execute-retention" in result.stderr
    assert not (tmp_path / "hcloud.log").exists()


def test_snapshot_refuses_duplicate_description_before_paid_creation(tmp_path):
    images = snapshots(1)
    images[0]["description"] = "oc-fixture-duplicate"
    env_file, env = hcloud_fixture(tmp_path, images)

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--timestamp",
        "duplicate",
        "--execute-retention",
        env=env,
    )

    assert result.returncode != 0
    assert "snapshot description already exists" in result.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert not any(call.startswith("server create-image") for call in calls)


def test_snapshot_execute_deletes_oldest_only_after_list(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(5))

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--retention",
        "3",
        "--execute-retention",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert calls[1] == "image list --type snapshot --output json"
    create_index = next(i for i, call in enumerate(calls) if call.startswith("server create-image"))
    assert calls[2:4] == ["image delete 1", "image delete 2"]
    assert calls.index("image delete 3") > create_index
    assert all("99" not in call for call in calls)
    assert "fixture-token-never-real" not in result.stdout + result.stderr
    assert "fixture-token-never-real" not in SNAPSHOT.read_text(encoding="utf-8")


@pytest.mark.parametrize("owned_count", [1, 2, 3])
def test_snapshot_succeeds_while_filling_retention_window(tmp_path, owned_count):
    env_file, env = hcloud_fixture(tmp_path, snapshots(owned_count))

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert sum(call.startswith("image delete") for call in calls) == max(
        owned_count - 2, 0
    )
    create_index = next(i for i, call in enumerate(calls) if call.startswith("server create-image"))
    delete_indexes = [i for i, call in enumerate(calls) if call.startswith("image delete")]
    if owned_count == 3:
        assert delete_indexes and delete_indexes[-1] > create_index
    assert calls[-1] == "image list --type snapshot --output json"


def test_snapshot_fails_when_retention_postcondition_is_not_exactly_three(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(4))
    env["HCLOUD_SKIP_DELETE_MUTATION"] = "1"

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert result.returncode != 0
    assert "expected at most 3 matching snapshots, found 4" in result.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert calls[-2:] == [
        "image delete 1",
        "image list --type snapshot --output json",
    ]
    assert not any(call.startswith("server create-image") for call in calls)


def test_snapshot_never_deletes_same_prefix_owned_by_another_server(tmp_path):
    images = snapshots(4)
    images.extend([
        {
            "id": 90,
            "description": "oc-fixture-other-server",
            "created": "2020-01-01T00:00:00Z",
            "created_from": {"id": 9999},
            "labels": {
                "opencomputer-managed": "true",
                "opencomputer-server-id": "9999",
                "opencomputer-snapshot-prefix": "oc-fixture",
            },
        },
        {
            "id": 91,
            "description": "oc-fixture-forged-label",
            "created": "2020-01-02T00:00:00Z",
            "created_from": {"id": 9999},
            "labels": {
                "opencomputer-managed": "true",
                "opencomputer-server-id": "4242",
                "opencomputer-snapshot-prefix": "oc-fixture",
            },
        },
    ])
    env_file, env = hcloud_fixture(tmp_path, images)

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--retention",
        "3",
        "--execute-retention",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert "image delete 1" in calls
    assert "image delete 90" not in calls
    assert "image delete 91" not in calls
    assert "snapshots before create (4 matching)" in result.stdout


def test_snapshot_fails_if_hcloud_returns_invalid_json(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(3))
    Path(env["HCLOUD_IMAGES"]).write_text("not-json", encoding="utf-8")

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert result.returncode != 0
    assert "could not parse hcloud snapshot list" in result.stderr


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("SERVER_ID", "9999"),
        ("RETENTION", "2"),
        ("PREFIX", "other-prefix"),
        ("PROJECT_SCOPE", "other-project"),
        ("MAX_MONTHLY_EUR", "9.95"),
        ("EUR_PER_GB_MONTH", "0.04"),
        ("EXPIRES_AT", "2020-01-01T00:00:00Z"),
        ("EXPIRES_AT", "2099-01-01T00:00:00Z"),
    ],
)
def test_snapshot_scoped_authorization_mismatch_blocks_paid_call(tmp_path, field, value):
    env_file, env = hcloud_fixture(tmp_path, snapshots(2))
    authorization = tmp_path / "allow-paid-snapshots"
    values = {}
    for line in authorization.read_text(encoding="utf-8").splitlines():
        key, current = line.split("=", 1)
        values[key] = current
    values[field] = value
    secure_env(authorization, values)

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert result.returncode != 0
    assert "cost authorization is invalid" in result.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert calls == ["server describe fixture-server --output json"]


@pytest.mark.parametrize("status", ["creating", "error"])
def test_snapshot_requires_available_status_and_preserves_pending_receipt(tmp_path, status):
    env_file, env = hcloud_fixture(tmp_path, snapshots(2))
    env["HCLOUD_CREATED_STATUS"] = status

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert result.returncode != 0
    assert status in result.stderr
    receipt = json.loads((tmp_path / "snapshot-operation.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "submitted"
    assert receipt["image_id"] is None


def test_snapshot_reconciles_timeout_receipt_without_duplicate_paid_call(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(2))
    env["HCLOUD_CREATE_EXIT_AFTER_MUTATION"] = "124"

    first = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--timestamp",
        "timeout-reconcile",
        "--execute-retention",
        env=env,
    )
    assert first.returncode == 124
    assert json.loads((tmp_path / "snapshot-operation.json").read_text(encoding="utf-8"))["status"] == "submitted"

    env.pop("HCLOUD_CREATE_EXIT_AFTER_MUTATION")
    (tmp_path / "allow-paid-snapshots").unlink()
    second = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert second.returncode == 0, second.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert sum(call.startswith("server create-image") for call in calls) == 1
    receipt = json.loads((tmp_path / "snapshot-operation.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "complete"
    assert isinstance(receipt["image_id"], int)
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert not any(call.startswith("image delete") for call in calls)


def test_snapshot_recovers_available_receipt_prunes_and_skips_new_authorization(
    tmp_path: Path,
) -> None:
    env_file, env = hcloud_fixture(tmp_path, snapshots(3))
    env["OPS_SNAPSHOT_TEST_CRASH_AFTER_AVAILABLE_RECEIPT"] = "1"

    first = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--timestamp",
        "available-crash",
        "--execute-retention",
        env=env,
    )

    assert first.returncode == -9
    receipt_path = tmp_path / "snapshot-operation.json"
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["status"] == (
        "available-but-unpruned"
    )
    images_after_crash = json.loads(
        Path(env["HCLOUD_IMAGES"]).read_text(encoding="utf-8")
    )
    assert (
        sum(
            image.get("labels", {}).get("opencomputer-managed") == "true"
            for image in images_after_crash
        )
        == 4
    )

    env.pop("OPS_SNAPSHOT_TEST_CRASH_AFTER_AVAILABLE_RECEIPT")
    (tmp_path / "allow-paid-snapshots").unlink()
    second = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert second.returncode == 0, second.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert sum(call.startswith("server create-image") for call in calls) == 1
    assert sum(call.startswith("image delete") for call in calls) == 1
    final_images = json.loads(Path(env["HCLOUD_IMAGES"]).read_text(encoding="utf-8"))
    assert (
        sum(
            image.get("labels", {}).get("opencomputer-managed") == "true"
            for image in final_images
        )
        == 3
    )
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["status"] == "complete"


def test_snapshot_completed_receipt_never_repeats_same_paid_operation(
    tmp_path: Path,
) -> None:
    env_file, env = hcloud_fixture(tmp_path, snapshots(3))
    arguments = (
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--timestamp",
        "completed-operation",
        "--execute-retention",
    )
    first = run(SNAPSHOT, *arguments, env=env)
    assert first.returncode == 0, first.stderr

    (tmp_path / "allow-paid-snapshots").unlink()
    second = run(SNAPSHOT, *arguments, env=env)

    assert second.returncode == 0, second.stderr
    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    assert sum(call.startswith("server create-image") for call in calls) == 1
    assert "already complete" in second.stdout


def test_snapshot_receipt_write_loop_handles_partial_writes(tmp_path: Path) -> None:
    env_file, env = hcloud_fixture(tmp_path, snapshots(2))
    env["OPS_SNAPSHOT_TEST_WRITE_CHUNK"] = "3"

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--timestamp",
        "partial-receipt-write",
        "--execute-retention",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    receipt = json.loads(
        (tmp_path / "snapshot-operation.json").read_text(encoding="utf-8")
    )
    assert receipt["status"] == "complete"
    assert receipt["description"] == "oc-fixture-partial-receipt-write"


def test_snapshot_calculates_real_disk_cost_before_paid_call(tmp_path):
    env_file, env = hcloud_fixture(tmp_path, snapshots(2))
    Path(env["HCLOUD_SERVER"]).write_text(
        json.dumps({"id": 4242, "name": "fixture-server", "primary_disk_size": 100}),
        encoding="utf-8",
    )

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    assert result.returncode != 0
    assert "cost authorization is invalid" in result.stderr
    assert (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines() == [
        "server describe fixture-server --output json"
    ]


@pytest.mark.parametrize(("phase", "should_retry"), [("prepared", True), ("submitted", False)])
def test_snapshot_receipt_phase_distinguishes_safe_retry_from_ambiguous_call(
    tmp_path, phase, should_retry
):
    env_file, env = hcloud_fixture(tmp_path, snapshots(2))
    receipt = tmp_path / "snapshot-operation.json"
    receipt.write_text(
        json.dumps(
            {
                "version": 2,
                "status": phase,
                "server_id": 4242,
                "prefix": "oc-fixture",
                "project_scope": "fixture-project",
                "description": "oc-fixture-crash-boundary",
                "image_id": None,
                "written_at_epoch": 1784160000,
            },
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    receipt.chmod(0o600)

    result = run(
        SNAPSHOT,
        "--fixture-root",
        tmp_path,
        "--env-file",
        env_file,
        "--execute-retention",
        env=env,
    )

    calls = (tmp_path / "hcloud.log").read_text(encoding="utf-8").splitlines()
    paid_calls = [call for call in calls if call.startswith("server create-image")]
    if should_retry:
        assert result.returncode == 0, result.stderr
        assert len(paid_calls) == 1
        assert json.loads(receipt.read_text(encoding="utf-8"))["status"] == "complete"
    else:
        assert result.returncode != 0
        assert "ambiguous paid retry" in result.stderr
        assert paid_calls == []
