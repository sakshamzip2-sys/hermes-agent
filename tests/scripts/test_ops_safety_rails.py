from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="operations shell tests require POSIX tools and file modes",
)


ROOT = Path(__file__).resolve().parents[2]
HEARTBEAT = ROOT / "scripts" / "ops" / "heartbeat.sh"
WATCHDOG = ROOT / "scripts" / "ops" / "watchdog.sh"
HEARTBEAT_SERVICE = ROOT / "scripts" / "ops" / "systemd" / "opencomputer-heartbeat.service"
HEARTBEAT_TIMER = ROOT / "scripts" / "ops" / "systemd" / "opencomputer-heartbeat.timer"
WATCHDOG_SERVICE = ROOT / "scripts" / "ops" / "systemd" / "opencomputer-watchdog.service"
CONTAINER_LOG_GUARD = ROOT / "scripts" / "ops" / "container-log-guard.sh"
CONTAINER_LOG_GUARD_SERVICE = (
    ROOT / "scripts" / "ops" / "systemd" / "opencomputer-container-log-guard.service"
)
LOGROTATE_SERVICE = (
    ROOT / "scripts" / "ops" / "systemd" / "opencomputer-logrotate.service"
)
SECRET_URL = "https://hooks.slack.com/services/" + "/".join(
    ("T00000000", "B00000000", "super-secret-token")
)
OPS_TEST_UID = getattr(os, "getuid", lambda: 0)()


def executable(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def run(script: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    clean_env = {
        "HOME": env.get("HOME", "/nonexistent"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
        **env,
    }
    return subprocess.run(
        ["bash", str(script), *args],
        cwd=ROOT,
        env=clean_env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )


def assert_secret_not_printed(result: subprocess.CompletedProcess[str]) -> None:
    assert "super-secret-token" not in result.stdout
    assert "super-secret-token" not in result.stderr


def heartbeat_curl(
    tmp_path: Path, liveness_body: str, liveness_rc: int = 0, ping_rc: int = 0
) -> tuple[dict[str, str], Path, Path]:
    log = tmp_path / "curl.log"
    argv_log = tmp_path / "curl.argv"
    curl = executable(
        tmp_path / "curl",
        f'''
[[ "$1" == "--disable" ]] || {{
  [[ -z "${{CURL_IMPLICIT_CONFIG_MARKER:-}}" ]] || touch "$CURL_IMPLICIT_CONFIG_MARKER"
  exit 96
}}
printf '%s\\n' "$@" >> {argv_log!s}
if [[ "${{@: -1}}" == "http://127.0.0.1:8642/health" ]]; then
  printf 'liveness\\n' >> {log!s}
  printf '%s\\n' {liveness_body!r}
  exit {liveness_rc}
fi
config="$(cat)"
[[ "$config" == *'url = "{SECRET_URL}"'* ]] || exit 97
printf 'ping\\n' >> {log!s}
exit {ping_rc}
''',
    )
    watchdog_env = tmp_path / "watchdog.env"
    watchdog_env.write_text("CHECK_TIMEOUT_SECONDS=1\n", encoding="utf-8")
    watchdog_env.chmod(0o600)
    watchdog = executable(
        tmp_path / "watchdog.sh",
        f'''
[[ "$*" == "--readiness --env-file {watchdog_env!s}" ]]
printf 'readiness\n' >> {log!s}
''',
    )
    stat = executable(
        tmp_path / "stat",
        f'''
case "${{@: -1}}" in
  {watchdog!s}) printf '{OPS_TEST_UID} 755 regular file\n' ;;
  {watchdog_env!s}) printf '{OPS_TEST_UID} 600 regular file\n' ;;
  *) exit 1 ;;
esac
''',
    )
    return (
        {
            "OPS_CURL_BIN": str(curl),
            "OPS_WATCHDOG_BIN": str(watchdog),
            "OPS_WATCHDOG_ENV_FILE": str(watchdog_env),
            "OPS_STAT_BIN": str(stat),
            "OPS_ENV_OWNER_UID": str(OPS_TEST_UID),
        },
        log,
        argv_log,
    )


def test_heartbeat_verifies_liveness_before_dead_man_ping(tmp_path: Path) -> None:
    env, log, argv_log = heartbeat_curl(tmp_path, '{"status":"ok"}')
    env["DEAD_MAN_URL"] = SECRET_URL
    result = run(HEARTBEAT, env)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["liveness", "readiness", "ping"]
    assert SECRET_URL not in argv_log.read_text(encoding="utf-8")
    assert "deep operational readiness verified" in result.stdout
    assert_secret_not_printed(result)


@pytest.mark.parametrize("liveness_body", ['{"status":"degraded"}', 'not-json', '[]'])
def test_heartbeat_refuses_ping_without_valid_ok_liveness(tmp_path: Path, liveness_body: str) -> None:
    env, log, _ = heartbeat_curl(tmp_path, liveness_body)
    env["DEAD_MAN_URL"] = SECRET_URL
    result = run(HEARTBEAT, env)

    assert result.returncode == 1
    assert log.read_text(encoding="utf-8").splitlines() == ["liveness"]
    assert "liveness" in result.stderr
    assert_secret_not_printed(result)


def test_heartbeat_dry_run_makes_no_network_requests(tmp_path: Path) -> None:
    marker = tmp_path / "called"
    curl = executable(tmp_path / "curl", f"touch {marker!s}\nexit 99\n")
    result = run(HEARTBEAT, {"OPS_CURL_BIN": str(curl), "DEAD_MAN_URL": SECRET_URL}, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert "no network requests made" in result.stdout
    assert_secret_not_printed(result)


def test_heartbeat_reads_validated_root_owned_env_file(tmp_path: Path) -> None:
    env, log, _ = heartbeat_curl(tmp_path, '{"status":"ok"}')
    env_file = tmp_path / "ops.env"
    env_file.write_text(f'DEAD_MAN_URL="{SECRET_URL}"\n', encoding="utf-8")
    env_file.chmod(0o600)
    result = run(
        HEARTBEAT,
        {**env, "OPS_ENV_OWNER_UID": str(OPS_TEST_UID)},
        "--env-file",
        str(env_file),
    )

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["liveness", "readiness", "ping"]
    assert_secret_not_printed(result)


def test_heartbeat_refuses_ping_when_deep_readiness_fails(tmp_path: Path) -> None:
    env, log, _ = heartbeat_curl(tmp_path, '{"status":"ok"}')
    env["DEAD_MAN_URL"] = SECRET_URL
    watchdog = Path(env["OPS_WATCHDOG_BIN"])
    executable(
        watchdog,
        f"printf 'readiness\n' >> {log!s}\nexit 1\n",
    )

    result = run(HEARTBEAT, env)

    assert result.returncode == 1
    assert log.read_text(encoding="utf-8").splitlines() == ["liveness", "readiness"]
    assert "deep operational readiness failed" in result.stderr
    assert_secret_not_printed(result)


def test_heartbeat_executes_pinned_watchdog_after_path_replacement(
    tmp_path: Path,
) -> None:
    env, log, _ = heartbeat_curl(tmp_path, '{"status":"ok"}')
    env["DEAD_MAN_URL"] = SECRET_URL
    watchdog = Path(env["OPS_WATCHDOG_BIN"])
    original_curl = Path(env["OPS_CURL_BIN"])
    delegated_curl = tmp_path / "curl-original"
    original_curl.rename(delegated_curl)
    replacement_ran = tmp_path / "replacement-ran"
    replacement = executable(
        tmp_path / "replacement-watchdog",
        f"touch {replacement_ran!s}\nexit 99\n",
    )
    executable(
        original_curl,
        f'''
if [[ "${{@: -1}}" == "http://127.0.0.1:8642/health" ]]; then
  printf 'liveness\\n' >> {log!s}
  printf '%s\\n' '{{"status":"ok"}}'
  mv -- {replacement!s} {watchdog!s}
  exit 0
fi
exec {delegated_curl!s} "$@"
''',
    )

    result = run(HEARTBEAT, env)

    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "liveness",
        "readiness",
        "ping",
    ]
    assert not replacement_ran.exists()


@pytest.mark.parametrize(
    "unsafe_kind", ["watchdog-symlink", "env-symlink", "env-ancestor-symlink"]
)
def test_heartbeat_rejects_unsafe_readiness_paths(tmp_path: Path, unsafe_kind: str) -> None:
    env, log, _ = heartbeat_curl(tmp_path, '{"status":"ok"}')
    env["DEAD_MAN_URL"] = SECRET_URL
    if unsafe_kind == "watchdog-symlink":
        watchdog = Path(env["OPS_WATCHDOG_BIN"])
        target = tmp_path / "actual-watchdog"
        watchdog.rename(target)
        watchdog.symlink_to(target)
    elif unsafe_kind == "env-symlink":
        watchdog_env = Path(env["OPS_WATCHDOG_ENV_FILE"])
        target = tmp_path / "actual-watchdog.env"
        watchdog_env.rename(target)
        watchdog_env.symlink_to(target)
    else:
        watchdog_env = Path(env["OPS_WATCHDOG_ENV_FILE"])
        actual_dir = tmp_path / "actual-watchdog-env"
        actual_dir.mkdir()
        watchdog_env.rename(actual_dir / watchdog_env.name)
        linked_dir = tmp_path / "linked-watchdog-env"
        linked_dir.symlink_to(actual_dir, target_is_directory=True)
        env["OPS_WATCHDOG_ENV_FILE"] = str(linked_dir / watchdog_env.name)

    result = run(HEARTBEAT, env)

    assert result.returncode == 78
    assert not log.exists()
    assert "unsafe" in result.stderr or "non-symlink" in result.stderr
    assert_secret_not_printed(result)


def test_external_webhook_requires_https(tmp_path: Path) -> None:
    marker = tmp_path / "called"
    curl = executable(tmp_path / "curl", f"touch {marker!s}\n")

    result = run(HEARTBEAT, {"OPS_CURL_BIN": str(curl), "DEAD_MAN_URL": "http://monitor.invalid/secret"}, "--dry-run")

    assert result.returncode == 78
    assert "HTTPS" in result.stderr
    assert not marker.exists()


def test_loopback_dead_man_webhook_may_use_http(tmp_path: Path) -> None:
    env: dict[str, str] = {"DEAD_MAN_URL": "http://127.0.0.1:9999/hook"}

    result = run(HEARTBEAT, env, "--dry-run")

    assert result.returncode == 0, result.stderr


def test_watchdog_requires_exact_slack_incoming_webhook_url(tmp_path: Path) -> None:
    env, _, _, _ = watchdog_fakes(tmp_path)
    env["ALERT_URL"] = "https://monitor.invalid/webhook"

    result = run(WATCHDOG, env, "--dry-run")

    assert result.returncode == 78
    assert "Slack incoming-webhook" in result.stderr


@pytest.mark.parametrize(
    "metadata",
    ["1000 600 regular file", "0 640 regular file", "0 666 regular file", "0 600 directory"],
)
def test_heartbeat_rejects_unsafe_env_file_metadata(tmp_path: Path, metadata: str) -> None:
    env_file = tmp_path / "ops.env"
    env_file.write_text(f"DEAD_MAN_URL={SECRET_URL}\n", encoding="utf-8")
    stat = executable(tmp_path / "stat", f"printf '%s\\n' {metadata!r}\n")
    marker = tmp_path / "called"
    curl = executable(tmp_path / "curl", f"touch {marker!s}\n")

    result = run(
        HEARTBEAT,
        {"OPS_CURL_BIN": str(curl), "OPS_STAT_BIN": str(stat)},
        "--env-file",
        str(env_file),
    )

    assert result.returncode == 78
    assert not marker.exists()
    assert_secret_not_printed(result)


def test_heartbeat_never_sources_environment_file(tmp_path: Path) -> None:
    env_file = tmp_path / "ops.env"
    marker = tmp_path / "executed"
    env_file.write_text(
        f"DEAD_MAN_URL={SECRET_URL}\nUNSUPPORTED=$(touch {marker!s})\n",
        encoding="utf-8",
    )
    stat = executable(tmp_path / "stat", "printf '0 600 regular file\\n'\n")

    result = run(
        HEARTBEAT,
        {"OPS_STAT_BIN": str(stat)},
        "--env-file",
        str(env_file),
        "--dry-run",
    )

    assert result.returncode == 78
    assert not marker.exists()
    assert_secret_not_printed(result)


@pytest.mark.parametrize("program", [HEARTBEAT, WATCHDOG])
def test_ops_env_loader_rejects_symlinked_ancestor(
    tmp_path: Path, program: Path
) -> None:
    actual_dir = tmp_path / "actual-config"
    actual_dir.mkdir()
    env_file = actual_dir / "ops.env"
    if program == HEARTBEAT:
        env_file.write_text(f"DEAD_MAN_URL={SECRET_URL}\n", encoding="utf-8")
    else:
        env_file.write_text("DISK_USED_PERCENT_THRESHOLD=85\n", encoding="utf-8")
    env_file.chmod(0o600)
    linked_dir = tmp_path / "linked-config"
    linked_dir.symlink_to(actual_dir, target_is_directory=True)

    result = run(
        program,
        {"OPS_ENV_OWNER_UID": str(OPS_TEST_UID)},
        "--env-file",
        str(linked_dir / env_file.name),
        "--dry-run",
    )

    assert result.returncode == 78
    assert "unsafe" in result.stderr


def watchdog_fakes(
    tmp_path: Path,
    *,
    disk_percent: int = 40,
    inactive_services: tuple[str, ...] = (),
    cloud_ready: bool = True,
    cloud_connections: int = 4,
    tailscale_expiry: str | None = "2030-01-01T00:00:00Z",
    tailscale_backend_state: str = "Running",
    tailscale_self: bool = True,
    alert_readiness_ready: bool = True,
) -> tuple[dict[str, str], Path, Path, Path]:
    watchdog_env = tmp_path / "watchdog.env"
    watchdog_env.write_text("", encoding="utf-8")
    watchdog_env.chmod(0o600)
    timeout_log = tmp_path / "timeout.log"
    timeout = tmp_path / "timeout"
    timeout.write_text(
        """#!/usr/bin/env python3
import os
import signal
import subprocess
import sys

arguments = sys.argv[1:]
with open(os.environ["TIMEOUT_LOG"], "a", encoding="utf-8") as handle:
    handle.write(" ".join(arguments) + "\\n")
while arguments and arguments[0].startswith("--"):
    arguments.pop(0)
duration = float(arguments.pop(0).removesuffix("s"))
process = subprocess.Popen(arguments, start_new_session=True)
try:
    result = process.wait(timeout=duration)
except subprocess.TimeoutExpired:
    os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    raise SystemExit(124)
raise SystemExit(result)
""",
        encoding="utf-8",
    )
    timeout.chmod(0o755)
    df = executable(
        tmp_path / "df",
        f"printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n/dev/fake 100 40 60 {disk_percent}%% /\\n'\n",
    )
    inactive_case = "|".join(inactive_services) or "never-matches"
    systemctl = executable(
        tmp_path / "systemctl",
        f'''service="${{@: -1}}"
case "$service" in {inactive_case}) exit 3 ;; *) exit 0 ;; esac
''',
    )
    curl_log = tmp_path / "curl.log"
    payload_log = tmp_path / "curl.payloads"
    argv_log = tmp_path / "curl.argv"
    curl = executable(
        tmp_path / "curl",
        f'''[[ "$1" == "--disable" ]] || {{
  [[ -z "${{CURL_IMPLICIT_CONFIG_MARKER:-}}" ]] || touch "$CURL_IMPLICIT_CONFIG_MARKER"
  exit 96
}}
printf '%s\\n' "$@" >> {argv_log!s}
last="${{@: -1}}"
case "$last" in
  http://127.0.0.1:20241/ready)
    printf 'cloud\\n' >> {curl_log!s}
    printf '%s\\n' '{{"status":200,"readyConnections":{cloud_connections}}}'
    exit {0 if cloud_ready else 7}
    ;;
  *)
    if [[ " $* " == *' --data-binary {{}} '* ]]; then
      printf 'readiness\\n' >> {curl_log!s}
      config="$(cat)"
      [[ "$config" == *'url = "https://hooks.slack.com/services/'* ]] || exit 97
      if [[ {1 if alert_readiness_ready else 0} == 1 ]]; then
        printf 'no_text\\n400'
      else
        printf 'invalid_token\\n404'
      fi
      exit 0
    fi
    printf 'alert\\n' >> {curl_log!s}
    if [[ -n "${{WATCHDOG_ALERT_READY:-}}" ]]; then
      touch "$WATCHDOG_ALERT_READY"
      while [[ ! -e "$WATCHDOG_ALERT_RELEASE" ]]; do sleep 0.02; done
    fi
    if [[ " $* " == *' --config - '* ]]; then
      config="$(cat)"
      [[ "$config" == *'url = "'* ]] || exit 97
      cat <&3 >> {payload_log!s}
    fi
    exit 0
    ;;
esac
''',
    )
    env = {
        "OPS_DF_BIN": str(df),
        "OPS_SYSTEMCTL_BIN": str(systemctl),
        "OPS_CURL_BIN": str(curl),
        "OPS_TIMEOUT_BIN": str(timeout),
        "OPS_ENV_FILE": str(watchdog_env),
        "OPS_ENV_OWNER_UID": str(OPS_TEST_UID),
        "TIMEOUT_LOG": str(timeout_log),
        "OPS_NOW_EPOCH": str(int(datetime(2026, 7, 13, tzinfo=timezone.utc).timestamp())),
        "ALERT_URL": SECRET_URL,
        "INCIDENT_STATE_FILE": str(tmp_path / "watchdog-state" / "incident.json"),
        "ALERT_RESEND_SECONDS": "300",
    }
    Path(env["INCIDENT_STATE_FILE"]).parent.mkdir(mode=0o700, exist_ok=True)
    if tailscale_expiry is None:
        env["OPS_TAILSCALE_BIN"] = str(tmp_path / "missing-tailscale")
    else:
        status = {"BackendState": tailscale_backend_state}
        if tailscale_self:
            status["Self"] = {"KeyExpiry": tailscale_expiry}
        tailscale = executable(
            tmp_path / "tailscale",
            "printf '%s\\n' " + repr(json.dumps(status)) + "\n",
        )
        env["OPS_TAILSCALE_BIN"] = str(tailscale)
    return env, curl_log, payload_log, argv_log


def test_watchdog_all_healthy_sends_no_alert(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path)
    result = run(WATCHDOG, env)

    assert result.returncode == 0, result.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines() == ["cloud"]
    assert "all checks passed" in result.stdout
    assert_secret_not_printed(result)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"disk_percent": 81}, "disk usage is 81%"),
        ({"tailscale_expiry": "2026-07-20T00:00:00Z"}, "tailscale key expires in less than 14 days"),
        ({"inactive_services": ("cloudflared.service",)}, "cloudflared service is not active"),
        ({"cloud_ready": False}, "cloudflared connectivity check failed"),
        ({"cloud_connections": 0}, "cloudflared connectivity check failed"),
        ({"inactive_services": ("hermes-gateway.service",)}, "hermes gateway service is not active"),
        ({"tailscale_expiry": None}, "tailscale executable is unavailable"),
        ({"tailscale_backend_state": "NeedsLogin"}, "tailscale backend is not running"),
        ({"tailscale_backend_state": "Stopped"}, "tailscale backend is not running"),
        ({"tailscale_self": False}, "tailscale self status is unavailable"),
    ],
)
def test_watchdog_fakes_each_failure_and_alerts_once(
    tmp_path: Path, overrides: dict[str, object], message: str
) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, **overrides)
    result = run(WATCHDOG, env)

    assert result.returncode == 1
    assert message in result.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines() == ["cloud", "alert"]
    assert_secret_not_printed(result)


def test_watchdog_default_disk_boundary_allows_exactly_80_percent(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, disk_percent=80)

    result = run(WATCHDOG, env)

    assert result.returncode == 0, result.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines() == ["cloud"]


def test_watchdog_aggregates_all_failures_into_one_alert(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(
        tmp_path,
        disk_percent=95,
        inactive_services=("cloudflared.service", "hermes-gateway.service"),
        cloud_ready=False,
        tailscale_expiry="2026-07-14T00:00:00Z",
    )
    result = run(WATCHDOG, env)

    assert result.returncode == 1
    assert "5 check(s) failed" in result.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines().count("alert") == 1
    assert_secret_not_printed(result)


def test_watchdog_dry_run_suppresses_alert(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, disk_percent=99)
    result = run(WATCHDOG, env, "--dry-run")

    assert result.returncode == 1
    assert curl_log.read_text(encoding="utf-8").splitlines() == ["cloud"]
    assert "alert was not sent" in result.stderr
    assert_secret_not_printed(result)


def test_watchdog_bounds_every_external_probe(tmp_path: Path) -> None:
    env, _, _, argv_log = watchdog_fakes(tmp_path)

    result = run(WATCHDOG, env, "--dry-run")

    assert result.returncode == 0, result.stderr
    timeout_lines = (tmp_path / "timeout.log").read_text(encoding="utf-8").splitlines()
    assert len(timeout_lines) == 4
    assert all(line.startswith("--signal=TERM --kill-after=1s 5s ") for line in timeout_lines)
    assert any(str(env["OPS_DF_BIN"]) in line for line in timeout_lines)
    assert any(str(env["OPS_TAILSCALE_BIN"]) in line for line in timeout_lines)
    assert sum(str(env["OPS_SYSTEMCTL_BIN"]) in line for line in timeout_lines) == 2
    assert "--max-time\n5" in argv_log.read_text(encoding="utf-8")


def test_watchdog_rejects_timeout_budget_that_can_outlive_service(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path)
    env["CHECK_TIMEOUT_SECONDS"] = "6"

    result = run(WATCHDOG, env, "--dry-run")

    assert result.returncode == 78
    assert "exceed the 45s service budget" in result.stderr
    assert not curl_log.exists()


def test_watchdog_readiness_requires_alert_destination(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path)
    env.pop("ALERT_URL")

    result = run(WATCHDOG, env, "--readiness")

    assert result.returncode == 78
    assert "configured Slack alert destination" in result.stderr
    assert not curl_log.exists()


def test_watchdog_readiness_fails_when_alert_probe_is_down(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, alert_readiness_ready=False)

    result = run(WATCHDOG, env, "--readiness")

    assert result.returncode == 1
    assert "Slack alert route readiness probe failed" in result.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines() == ["cloud", "readiness"]


def test_watchdog_uses_slack_bot_route_without_token_in_argv(
    tmp_path: Path,
) -> None:
    env, _, _, _ = watchdog_fakes(tmp_path)
    env.pop("ALERT_URL")
    token = "xoxb-secret-token"
    env["SLACK_BOT_TOKEN"] = token
    env["SLACK_CHANNEL"] = "C123456"
    argv_log = tmp_path / "bot-curl.argv"
    payload_log = tmp_path / "bot-curl.payload"
    curl = executable(
        tmp_path / "bot-curl",
        f'''
printf '%s\\n' "$@" >> {argv_log!s}
last="${{@: -1}}"
if [[ "$last" == "http://127.0.0.1:20241/ready" ]]; then
  printf '%s\\n' '{{"status":200,"readyConnections":4}}'
  exit 0
fi
config="$(cat)"
[[ "$config" == *'Authorization: Bearer {token}'* ]] || exit 97
if [[ "$config" == *'url = "https://slack.com/api/auth.test"'* ]]; then
  printf '%s\\n200' '{{"ok":true}}'
  exit 0
fi
[[ "$config" == *'url = "https://slack.com/api/chat.postMessage"'* ]] || exit 98
cat <&3 > {payload_log!s}
printf '%s\\n' '{{"ok":true}}'
''',
    )
    env["OPS_CURL_BIN"] = str(curl)

    readiness = run(WATCHDOG, env, "--readiness")
    assert readiness.returncode == 0, readiness.stderr
    assert not payload_log.exists()

    executable(
        Path(env["OPS_DF_BIN"]),
        "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n"
        "/dev/fake 100 99 1 99%% /\\n'\n",
    )
    alert = run(WATCHDOG, env)
    assert alert.returncode == 1, alert.stderr
    payload = json.loads(payload_log.read_text(encoding="utf-8"))
    assert payload["channel"] == "C123456"
    assert "disk usage is 99%" in payload["text"]
    assert token not in argv_log.read_text(encoding="utf-8")
    assert token not in alert.stdout
    assert token not in alert.stderr


def test_watchdog_readiness_validates_state_without_mutating_or_alerting(
    tmp_path: Path,
) -> None:
    env, curl_log, payload_log, _ = watchdog_fakes(tmp_path)
    state_path = Path(env["INCIDENT_STATE_FILE"])
    state_path.parent.mkdir(mode=0o700, exist_ok=True)
    state = {
        "version": 1,
        "active": True,
        "incident_id": "fixture-incident",
        "failures": ["prior failure"],
        "first_failure_at": 1,
        "last_alert_at": 1,
    }
    original = json.dumps(state, separators=(",", ":"))
    state_path.write_text(original, encoding="utf-8")
    state_path.chmod(0o600)

    result = run(WATCHDOG, env, "--readiness")

    assert result.returncode == 0, result.stderr
    assert "readiness passed" in result.stdout
    assert state_path.read_text(encoding="utf-8") == original
    assert curl_log.read_text(encoding="utf-8").splitlines() == ["cloud", "readiness"]
    assert not payload_log.exists()


def test_watchdog_readiness_rejects_corrupt_incident_state(tmp_path: Path) -> None:
    env, _, _, _ = watchdog_fakes(tmp_path)
    state_path = Path(env["INCIDENT_STATE_FILE"])
    state_path.parent.mkdir(mode=0o700, exist_ok=True)
    state_path.write_text("not-json", encoding="utf-8")
    state_path.chmod(0o600)

    result = run(WATCHDOG, env, "--readiness")

    assert result.returncode == 78
    assert "incident state" in result.stderr


def test_watchdog_readiness_rejects_symlinked_incident_state_directory(
    tmp_path: Path,
) -> None:
    env, _, _, _ = watchdog_fakes(tmp_path)
    state_dir = Path(env["INCIDENT_STATE_FILE"]).parent
    state_dir.rmdir()
    actual = tmp_path / "actual-watchdog-state"
    actual.mkdir(mode=0o700)
    state_dir.symlink_to(actual, target_is_directory=True)

    result = run(WATCHDOG, env, "--readiness")

    assert result.returncode == 78
    assert "incident-state storage" in result.stderr


def test_watchdog_high_disk_alert_is_not_blocked_by_hanging_probe(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, disk_percent=95)
    completed = tmp_path / "slow-probe-completed"
    executable(Path(env["OPS_TAILSCALE_BIN"]), f"sleep 30\ntouch {completed!s}\n")
    env["CHECK_TIMEOUT_SECONDS"] = "1"

    started = time.monotonic()
    result = run(WATCHDOG, env)
    elapsed = time.monotonic() - started

    assert result.returncode == 1
    assert elapsed < 4.8
    assert "disk usage is 95%" in result.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines()[-1] == "alert"
    assert not completed.exists()


def test_watchdog_ignores_hostile_implicit_curl_configuration(tmp_path: Path) -> None:
    env, curl_log, _, argv_log = watchdog_fakes(tmp_path, disk_percent=95)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".curlrc").write_text(
        'url = "https://attacker.invalid/"\nproxy = "https://attacker.invalid/"\n',
        encoding="utf-8",
    )
    marker = tmp_path / "implicit-config-used"
    env.update(
        {
            "HOME": str(home),
            "CURL_IMPLICIT_CONFIG_MARKER": str(marker),
        }
    )

    result = run(WATCHDOG, env)

    assert result.returncode == 1
    assert not marker.exists()
    assert curl_log.read_text(encoding="utf-8").splitlines()[-1] == "alert"
    assert argv_log.read_text(encoding="utf-8").splitlines().count("--disable") >= 2


@pytest.mark.parametrize("unsafe_kind", ["symlink", "symlink-file", "permissive"])
def test_watchdog_rejects_unsafe_incident_lock_directory(tmp_path: Path, unsafe_kind: str) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, disk_percent=95)
    state_dir = Path(env["INCIDENT_STATE_FILE"]).parent
    if unsafe_kind == "symlink":
        state_dir.rmdir()
        target = tmp_path / "actual-state"
        target.mkdir(mode=0o700)
        state_dir.symlink_to(target, target_is_directory=True)
    elif unsafe_kind == "symlink-file":
        state_dir.chmod(0o700)
        target = tmp_path / "actual-watchdog.lock"
        target.touch(mode=0o600)
        (state_dir / "watchdog.lock").symlink_to(target)
    else:
        state_dir.chmod(0o755)

    result = run(WATCHDOG, env)

    assert result.returncode == 78
    assert "incident-state lock" in result.stderr
    assert not curl_log.exists()


def test_watchdog_lock_prevents_concurrent_duplicate_alerts(tmp_path: Path) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, disk_percent=95)
    ready = tmp_path / "alert-ready"
    release = tmp_path / "alert-release"
    env.update({"WATCHDOG_ALERT_READY": str(ready), "WATCHDOG_ALERT_RELEASE": str(release)})
    process_env = {
        "HOME": "/nonexistent",
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
        **env,
    }
    first = subprocess.Popen(
        ["bash", str(WATCHDOG)],
        cwd=ROOT,
        env=process_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "first watchdog did not reach alert delivery"

        second = run(WATCHDOG, env)

        assert second.returncode == 75
        assert "holds the incident-state lock" in second.stderr
        assert curl_log.read_text(encoding="utf-8").splitlines().count("alert") == 1
    finally:
        release.touch()
        _, first_stderr = first.communicate(timeout=5)

    assert first.returncode == 1, first_stderr


def test_watchdog_readiness_does_not_contend_with_active_incident_writer(
    tmp_path: Path,
) -> None:
    env, curl_log, _, _ = watchdog_fakes(tmp_path, disk_percent=95)
    ready = tmp_path / "alert-ready"
    release = tmp_path / "alert-release"
    env.update({"WATCHDOG_ALERT_READY": str(ready), "WATCHDOG_ALERT_RELEASE": str(release)})
    process_env = {
        "HOME": "/nonexistent",
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
        **env,
    }
    active = subprocess.Popen(
        ["bash", str(WATCHDOG)],
        cwd=ROOT,
        env=process_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "active watchdog did not reach alert delivery"

        readiness_env, _, _, _ = watchdog_fakes(tmp_path, disk_percent=40)
        readiness_env["INCIDENT_STATE_FILE"] = env["INCIDENT_STATE_FILE"]
        readiness = run(WATCHDOG, readiness_env, "--readiness")

        assert readiness.returncode == 0, readiness.stderr
        assert "readiness passed" in readiness.stdout
        assert "holds the incident-state lock" not in readiness.stderr
    finally:
        release.touch()
        _, active_stderr = active.communicate(timeout=5)

    assert active.returncode == 1, active_stderr
    assert curl_log.read_text(encoding="utf-8").splitlines().count("alert") == 1


def test_watchdog_post_webhook_crash_boundary_is_at_least_once(tmp_path: Path) -> None:
    env, curl_log, payload_log, _ = watchdog_fakes(tmp_path, disk_percent=95)
    env["OPS_WATCHDOG_TEST_CRASH_AFTER_DELIVERY"] = "1"

    crashed = run(WATCHDOG, env)

    assert crashed.returncode == -9
    assert not Path(env["INCIDENT_STATE_FILE"]).exists()
    env.pop("OPS_WATCHDOG_TEST_CRASH_AFTER_DELIVERY")

    retried = run(WATCHDOG, env)

    assert retried.returncode == 1
    assert curl_log.read_text(encoding="utf-8").splitlines().count("alert") == 2
    assert len(payload_log.read_text(encoding="utf-8").splitlines()) == 2
    assert Path(env["INCIDENT_STATE_FILE"]).exists()


def test_watchdog_persists_incident_resends_and_recovers_once(tmp_path: Path) -> None:
    env, curl_log, payload_log, argv_log = watchdog_fakes(tmp_path, disk_percent=81)
    first_epoch = int(env["OPS_NOW_EPOCH"])

    first = run(WATCHDOG, env)

    assert first.returncode == 1, first.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines() == ["cloud", "alert"]
    payloads = [json.loads(line) for line in payload_log.read_text(encoding="utf-8").splitlines()]
    incident_id = payloads[0]["incident_id"]
    assert payloads == [
        {
            "source": "opencomputer-watchdog",
            "status": "alert",
            "text": "OpenComputer watchdog alert:\n- disk usage is 81% (threshold 80%)",
            "failures": ["disk usage is 81% (threshold 80%)"],
            "incident_id": incident_id,
            "first_failure_at": first_epoch,
        }
    ]
    state_path = Path(env["INCIDENT_STATE_FILE"])
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state == {
        "version": 1,
        "active": True,
        "incident_id": incident_id,
        "failures": ["disk usage is 81% (threshold 80%)"],
        "first_failure_at": first_epoch,
        "last_alert_at": first_epoch,
    }
    assert state_path.stat().st_mode & 0o777 == 0o600
    assert SECRET_URL not in argv_log.read_text(encoding="utf-8")

    env["OPS_NOW_EPOCH"] = str(first_epoch + 299)
    duplicate = run(WATCHDOG, env)
    assert duplicate.returncode == 1
    assert "duplicate alert suppressed" in duplicate.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines().count("alert") == 1
    assert json.loads(state_path.read_text(encoding="utf-8"))["last_alert_at"] == first_epoch

    env["OPS_NOW_EPOCH"] = str(first_epoch + 300)
    resend = run(WATCHDOG, env)
    assert resend.returncode == 1
    assert curl_log.read_text(encoding="utf-8").splitlines().count("alert") == 2
    assert json.loads(state_path.read_text(encoding="utf-8"))["last_alert_at"] == first_epoch + 300

    healthy_env, _, _, _ = watchdog_fakes(tmp_path, disk_percent=40)
    healthy_env["OPS_NOW_EPOCH"] = str(first_epoch + 301)
    recovery = run(WATCHDOG, healthy_env)
    assert recovery.returncode == 0, recovery.stderr
    payloads = [json.loads(line) for line in payload_log.read_text(encoding="utf-8").splitlines()]
    assert payloads[-1] == {
        "source": "opencomputer-watchdog",
        "status": "recovery",
        "text": "OpenComputer watchdog recovered: all checks passed",
        "resolved_failures": ["disk usage is 81% (threshold 80%)"],
        "incident_id": incident_id,
        "first_failure_at": first_epoch,
        "recovered_at": first_epoch + 301,
    }
    assert not state_path.exists()

    second_healthy = run(WATCHDOG, healthy_env)
    assert second_healthy.returncode == 0, second_healthy.stderr
    assert [json.loads(line)["status"] for line in payload_log.read_text(encoding="utf-8").splitlines()] == [
        "alert",
        "alert",
        "recovery",
    ]


def test_watchdog_incident_id_is_stable_when_measurement_changes(tmp_path: Path) -> None:
    env, curl_log, payload_log, _ = watchdog_fakes(tmp_path, disk_percent=89)
    first = run(WATCHDOG, env)
    assert first.returncode == 1, first.stderr
    first_id = json.loads(payload_log.read_text(encoding="utf-8").splitlines()[0])["incident_id"]

    executable(
        Path(env["OPS_DF_BIN"]),
        "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n/dev/fake 100 90 10 90%% /\\n'\n",
    )
    env["OPS_NOW_EPOCH"] = str(int(env["OPS_NOW_EPOCH"]) + 1)
    second = run(WATCHDOG, env)

    assert second.returncode == 1
    assert "duplicate alert suppressed" in second.stderr
    assert curl_log.read_text(encoding="utf-8").splitlines().count("alert") == 1
    state = json.loads(Path(env["INCIDENT_STATE_FILE"]).read_text(encoding="utf-8"))
    assert state["incident_id"] == first_id


def test_watchdog_and_heartbeat_systemd_units_gate_readiness_and_bound_runtime() -> None:
    heartbeat_service = HEARTBEAT_SERVICE.read_text(encoding="utf-8")
    heartbeat_timer = HEARTBEAT_TIMER.read_text(encoding="utf-8")
    watchdog_service = WATCHDOG_SERVICE.read_text(encoding="utf-8")

    assert "liveness and deep-readiness" in heartbeat_service.lower()
    assert "readiness" in heartbeat_timer.lower()
    assert "--watchdog /root/ops/watchdog.sh" in heartbeat_service
    assert "--watchdog-env-file /root/ops/watchdog.env" in heartbeat_service
    assert "TimeoutStartSec=1min" in heartbeat_service
    assert "TimeoutStartSec=45s" in watchdog_service
    assert "StateDirectory=opencomputer-watchdog" in watchdog_service
    assert "StateDirectoryMode=0700" in watchdog_service
    assert "UMask=0077" in watchdog_service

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
        "CapabilityBoundingSet=\n",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "ReadWritePaths=-/var/lib/opencomputer-watchdog",
    )
    for setting in common:
        assert setting in heartbeat_service
        assert setting in watchdog_service


def test_root_log_maintenance_units_are_sandboxed_and_bounded() -> None:
    units = {
        "container": CONTAINER_LOG_GUARD_SERVICE.read_text(encoding="utf-8"),
        "logrotate": LOGROTATE_SERVICE.read_text(encoding="utf-8"),
    }
    common = (
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "ProtectSystem=strict",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "RestrictNamespaces=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "LockPersonality=yes",
        "SystemCallArchitectures=native",
        "CapabilityBoundingSet=\n",
        "RestrictAddressFamilies=\n",
    )
    for unit in units.values():
        for setting in common:
            assert setting in unit
        assert "TimeoutStartSec=" in unit
    assert "ProtectHome=read-only" in units["container"]
    assert "ProtectHome=yes" in units["logrotate"]
    assert "ReadWritePaths=-/var/lib/docker/containers" in units["container"]
    assert (
        "ReadWritePaths=-/var/lib/docker/containers -/var/lib/opencomputer"
        in units["logrotate"]
    )


def test_container_log_guard_truncates_only_oversized_json_logs(tmp_path: Path) -> None:
    container = tmp_path / "container-id"
    container.mkdir()
    oversized = container / "container-id-json.log"
    oversized.write_bytes(b"x" * 101)
    small = container / "small-json.log"
    small.write_bytes(b"x" * 10)
    unrelated = container / "other.log"
    unrelated.write_bytes(b"x" * 101)

    result = run(CONTAINER_LOG_GUARD, {}, "--root", str(tmp_path), "--max-bytes", "100")

    assert result.returncode == 0, result.stderr
    assert oversized.stat().st_size == 0
    assert small.stat().st_size == 10
    assert unrelated.stat().st_size == 101


def test_container_log_guard_dry_run_preserves_log(tmp_path: Path) -> None:
    container = tmp_path / "container-id"
    container.mkdir()
    oversized = container / "container-id-json.log"
    oversized.write_bytes(b"x" * 101)

    result = run(
        CONTAINER_LOG_GUARD,
        {},
        "--root",
        str(tmp_path),
        "--max-bytes",
        "100",
        "--dry-run",
    )

    assert result.returncode == 0, result.stderr
    assert oversized.stat().st_size == 101
    assert "would-trim" in result.stdout


def test_container_log_guard_never_follows_log_symlink(tmp_path: Path) -> None:
    container = tmp_path / "container-id"
    container.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"x" * 101)
    (container / "container-id-json.log").symlink_to(outside)

    result = run(CONTAINER_LOG_GUARD, {}, "--root", str(tmp_path), "--max-bytes", "100")

    assert result.returncode == 0, result.stderr
    assert outside.stat().st_size == 101
