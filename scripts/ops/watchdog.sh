#!/usr/bin/env bash
# Check host dependencies and send one aggregated alert when any check fails.
set -euo pipefail

PROGRAM="watchdog.sh"
DEFAULT_ENV_FILE="/root/ops/watchdog.env"
ENV_FILE="${OPS_ENV_FILE:-$DEFAULT_ENV_FILE}"
ENV_FILE_WAS_EXPLICIT=0
[[ -n "${OPS_ENV_FILE:-}" ]] && ENV_FILE_WAS_EXPLICIT=1

ALERT_URL="${ALERT_URL:-}"
SLACK_BOT_TOKEN="${SLACK_BOT_TOKEN:-}"
SLACK_CHANNEL="${SLACK_CHANNEL:-}"
DISK_PATH="${DISK_PATH:-/}"
DISK_USED_PERCENT_THRESHOLD="${DISK_USED_PERCENT_THRESHOLD:-85}"
TAILSCALE_EXPIRY_WARN_DAYS="${TAILSCALE_EXPIRY_WARN_DAYS:-14}"
CLOUDFLARED_HEALTH_URL="${CLOUDFLARED_HEALTH_URL:-http://127.0.0.1:20241/ready}"
CLOUDFLARED_SERVICE="${CLOUDFLARED_SERVICE:-cloudflared.service}"
GATEWAY_SERVICE="${GATEWAY_SERVICE:-hermes-gateway.service}"
CHECK_TIMEOUT_SECONDS="${CHECK_TIMEOUT_SECONDS:-5}"
ALERT_TIMEOUT_SECONDS="${ALERT_TIMEOUT_SECONDS:-10}"
ALERT_RESEND_SECONDS="${ALERT_RESEND_SECONDS:-3600}"
INCIDENT_STATE_FILE="${INCIDENT_STATE_FILE:-/var/lib/opencomputer-watchdog/incident.json}"

CURL_BIN="${OPS_CURL_BIN:-curl}"
DF_BIN="${OPS_DF_BIN:-df}"
SYSTEMCTL_BIN="${OPS_SYSTEMCTL_BIN:-systemctl}"
TAILSCALE_BIN="${OPS_TAILSCALE_BIN:-tailscale}"
PYTHON_BIN="${OPS_PYTHON_BIN:-python3}"
STAT_BIN="${OPS_STAT_BIN:-stat}"
TIMEOUT_BIN="${OPS_TIMEOUT_BIN:-timeout}"
EXPECTED_ENV_UID="${OPS_ENV_OWNER_UID:-0}"
NOW_EPOCH="${OPS_NOW_EPOCH:-}"
DRY_RUN=0
READINESS=0
SERVICE_BUDGET_SECONDS=45
RUNTIME_RESERVE_SECONDS=10
ORIGINAL_ARGS=("$@")
declare -a FAILURES=()
declare -a FAILURE_KEYS=()
INCIDENT_STATE_JSON=""

die() {
  printf '%s: %s\n' "$PROGRAM" "$1" >&2
  exit "${2:-64}"
}

usage() {
  printf 'Usage: %s [--dry-run|--readiness] [--env-file PATH]\n' "$PROGRAM"
}

assign_config() {
  local key="$1" value="$2"
  case "$key" in
    ALERT_URL|SLACK_BOT_TOKEN|SLACK_CHANNEL|DISK_PATH|DISK_USED_PERCENT_THRESHOLD|TAILSCALE_EXPIRY_WARN_DAYS|CLOUDFLARED_HEALTH_URL|CLOUDFLARED_SERVICE|GATEWAY_SERVICE|CHECK_TIMEOUT_SECONDS|ALERT_TIMEOUT_SECONDS|ALERT_RESEND_SECONDS|INCIDENT_STATE_FILE)
      printf -v "$key" '%s' "$value"
      ;;
    *) die "unsupported key in environment file: $key" 78 ;;
  esac
}

load_env_file() {
  local line key value contents read_status
  set +e
  contents="$(secure_owner_only_file_contents "$ENV_FILE" "$EXPECTED_ENV_UID" 2>/dev/null)"
  read_status=$?
  set -e
  if ((read_status == 3 && ENV_FILE_WAS_EXPLICIT == 0)); then
    return 0
  fi
  ((read_status == 0)) || die "environment file is missing, unsafe, or unreadable" 78

  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    [[ "$line" =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]] || die "invalid environment-file entry" 78
    key="${BASH_REMATCH[1]}"
    value="${BASH_REMATCH[2]}"
    if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then
      value="${BASH_REMATCH[1]}"
    fi
    assign_config "$key" "$value"
  done <<<"$contents"
}

secure_owner_only_file_contents() {
  "$PYTHON_BIN" -I - "$1" "$2" <<'PY'
import os
import stat
import sys
from pathlib import PurePath

path = PurePath(sys.argv[1])
expected_uid = int(sys.argv[2])
if not path.is_absolute() or ".." in path.parts or path.name in {"", ".", ".."}:
    raise SystemExit(1)
try:
    directory_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            next_fd = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
            os.close(directory_fd)
            directory_fd = next_fd
            metadata = os.fstat(directory_fd)
            if metadata.st_uid not in {0, expected_uid}:
                raise ValueError
            writable = metadata.st_mode & 0o022
            if writable and not (
                metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
            ):
                raise ValueError
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=directory_fd,
        )
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != expected_uid
                or stat.S_IMODE(metadata.st_mode) & 0o077
                or metadata.st_nlink != 1
            ):
                raise ValueError
            chunks = []
            while chunk := os.read(descriptor, 64 * 1024):
                chunks.append(chunk)
            payload = b"".join(chunks)
            if b"\0" in payload:
                raise ValueError
            payload.decode("utf-8")
            os.write(1, payload)
        finally:
            os.close(descriptor)
    finally:
        os.close(directory_fd)
except FileNotFoundError:
    raise SystemExit(3)
except (OSError, UnicodeDecodeError, ValueError):
    raise SystemExit(1)
PY
}

command_available() {
  if [[ "$1" == */* ]]; then
    [[ -x "$1" ]]
  else
    command -v "$1" >/dev/null 2>&1
  fi
}

run_bounded_check() {
  "$TIMEOUT_BIN" --signal=TERM --kill-after=1s "${CHECK_TIMEOUT_SECONDS}s" "$@"
}

add_failure() {
  FAILURE_KEYS+=("$1")
  FAILURES+=("$2")
}

validate_slack_webhook_url() {
  if ! printf '%s' "$1" | "$PYTHON_BIN" -c '
import re
import sys
from urllib.parse import urlsplit

url = sys.stdin.read()
parsed = urlsplit(url)
if (
    parsed.scheme != "https"
    or parsed.hostname != "hooks.slack.com"
    or parsed.query
    or parsed.fragment
    or not re.fullmatch(r"/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", parsed.path)
):
    raise SystemExit(1)
'; then
    die "ALERT_URL must be a Slack incoming-webhook HTTPS URL" 78
  fi
}

probe_slack_alert_route() {
  local response body status
  if [[ -n "$SLACK_BOT_TOKEN" ]]; then
    response="$(write_slack_api_config "https://slack.com/api/auth.test" | \
      "$CURL_BIN" --disable --silent --show-error --max-time "$CHECK_TIMEOUT_SECONDS" \
        --proxy '' --proto '=https' --proto-redir '=https' --max-redirs 0 \
        --request POST --config - --write-out $'\n%{http_code}')" || return 1
    status="${response##*$'\n'}"
    body="${response%$'\n'*}"
    [[ "$status" == "200" ]] || return 1
    "$PYTHON_BIN" -c '
import json
import sys
try:
    value = json.load(sys.stdin)
except (OSError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if value.get("ok") is True else 1)
' <<<"$body"
    return
  fi
  response="$(write_curl_url_config "$ALERT_URL" | \
    "$CURL_BIN" --disable --silent --show-error --max-time "$CHECK_TIMEOUT_SECONDS" \
      --proxy '' --proto '=https' --proto-redir '=https' --max-redirs 0 \
      --request POST --header 'Content-Type: application/json' --config - \
      --data-binary '{}' --write-out $'\n%{http_code}')" || return 1
  status="${response##*$'\n'}"
  body="${response%$'\n'*}"
  [[ "$status" == "400" && "$body" == "no_text" ]]
}

write_slack_api_config() {
  local url="$1"
  printf '%s\n%s' "$url" "$SLACK_BOT_TOKEN" | "$PYTHON_BIN" -c '
import sys

url, token = sys.stdin.read().split("\n", 1)
escaped_url = url.replace("\\", "\\\\").replace("\"", "\\\"")
escaped_token = token.replace("\\", "\\\\").replace("\"", "\\\"")
print(f"url = \"{escaped_url}\"")
print(f"header = \"Authorization: Bearer {escaped_token}\"")
'
}

write_curl_url_config() {
  printf '%s' "$1" | "$PYTHON_BIN" -c '
import sys

url = sys.stdin.read()
escaped = url.replace("\\", "\\\\").replace("\"", "\\\"")
print(f"url = \"{escaped}\"")
'
}

acquire_incident_lock() {
  local expected_uid lock_dir lock_fd
  expected_uid="$(id -u)"
  lock_dir="$(dirname -- "$INCIDENT_STATE_FILE")"
  if [[ -n "${OPENCOMPUTER_WATCHDOG_LOCK_FD:-}" ]]; then
    lock_fd="$OPENCOMPUTER_WATCHDOG_LOCK_FD"
    if ! "$PYTHON_BIN" - "$lock_dir" "$expected_uid" "$lock_fd" <<'PY'
import fcntl
import os
import stat
import sys

directory, expected_uid, descriptor = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
try:
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory_stat = os.fstat(directory_fd)
        lock_stat = os.fstat(descriptor)
        path_stat = os.stat("watchdog.lock", dir_fd=directory_fd, follow_symlinks=False)
        if directory_stat.st_uid != expected_uid or stat.S_IMODE(directory_stat.st_mode) != 0o700:
            raise ValueError
        if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != expected_uid:
            raise ValueError
        if stat.S_IMODE(lock_stat.st_mode) != 0o600 or lock_stat.st_nlink != 1:
            raise ValueError
        if (lock_stat.st_dev, lock_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
            raise ValueError
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(directory_fd)
except (OSError, ValueError):
    raise SystemExit(1)
PY
    then
      die "inherited incident-state lock is invalid" 78
    fi
    return
  fi
  exec "$PYTHON_BIN" - "$lock_dir" "$expected_uid" "$0" ${ORIGINAL_ARGS[@]+"${ORIGINAL_ARGS[@]}"} <<'PY'
import fcntl
import os
import stat
import sys

directory, expected_uid, script, *arguments = sys.argv[1:]
expected_uid = int(expected_uid)
try:
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory_stat = os.fstat(directory_fd)
        if directory_stat.st_uid != expected_uid or stat.S_IMODE(directory_stat.st_mode) != 0o700:
            raise ValueError("incident-state directory must be owned by the watchdog uid with mode 700")
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
        descriptor = os.open("watchdog.lock", flags, 0o600, dir_fd=directory_fd)
        lock_stat = os.fstat(descriptor)
        path_stat = os.stat("watchdog.lock", dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != expected_uid:
            raise ValueError("incident-state lock must be a regular file owned by the watchdog uid")
        if stat.S_IMODE(lock_stat.st_mode) != 0o600 or lock_stat.st_nlink != 1:
            raise ValueError("incident-state lock must have mode 600 and one link")
        if (lock_stat.st_dev, lock_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
            raise ValueError("incident-state lock changed while opening")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("watchdog.sh: another watchdog run holds the incident-state lock", file=sys.stderr)
            raise SystemExit(75)
        os.set_inheritable(descriptor, True)
        environment = os.environ.copy()
        environment["OPENCOMPUTER_WATCHDOG_LOCK_FD"] = str(descriptor)
        os.execve("/bin/bash", ["bash", script, *arguments], environment)
    finally:
        os.close(directory_fd)
except (OSError, ValueError) as error:
    print(f"watchdog.sh: could not secure incident-state lock: {error}", file=sys.stderr)
    raise SystemExit(78)
PY
}

validate_incident_state_storage() {
  local expected_uid state_dir
  expected_uid="$(id -u)"
  state_dir="$(dirname -- "$INCIDENT_STATE_FILE")"
  "$PYTHON_BIN" - "$state_dir" "$expected_uid" <<'PY' \
    || die "incident-state storage is invalid or unsafe" 78
import os
import stat
import sys
from pathlib import PurePath

path = PurePath(sys.argv[1])
expected_uid = int(sys.argv[2])
if not path.is_absolute() or ".." in path.parts:
    raise SystemExit(1)
directory_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
try:
    for index, component in enumerate(path.parts[1:], start=1):
        next_fd = os.open(
            component,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=directory_fd,
        )
        os.close(directory_fd)
        directory_fd = next_fd
        metadata = os.fstat(directory_fd)
        if index == len(path.parts) - 1:
            if metadata.st_uid != expected_uid or stat.S_IMODE(metadata.st_mode) != 0o700:
                raise ValueError
        else:
            if metadata.st_uid not in {0, expected_uid}:
                raise ValueError
            if metadata.st_mode & 0o022 and not (
                metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
            ):
                raise ValueError
    try:
        descriptor = os.open(
            "watchdog.lock",
            os.O_RDONLY | os.O_NOFOLLOW,
            dir_fd=directory_fd,
        )
    except FileNotFoundError:
        descriptor = None
    if descriptor is not None:
        try:
            lock = os.fstat(descriptor)
            named = os.stat(
                "watchdog.lock", dir_fd=directory_fd, follow_symlinks=False
            )
            if (
                not stat.S_ISREG(lock.st_mode)
                or lock.st_uid != expected_uid
                or stat.S_IMODE(lock.st_mode) != 0o600
                or lock.st_nlink != 1
                or (lock.st_dev, lock.st_ino) != (named.st_dev, named.st_ino)
            ):
                raise ValueError
        finally:
            os.close(descriptor)
finally:
    os.close(directory_fd)
PY
}

simulate_post_delivery_crash_for_test() {
  if [[ "${OPS_WATCHDOG_TEST_CRASH_AFTER_DELIVERY:-0}" == 1 ]]; then
    kill -KILL "$$"
  fi
}

load_incident_state() {
  [[ -e "$INCIDENT_STATE_FILE" || -L "$INCIDENT_STATE_FILE" ]] || return 0
  [[ ! -L "$INCIDENT_STATE_FILE" && -f "$INCIDENT_STATE_FILE" ]] \
    || die "incident state must be a regular, non-symlink file" 78
  INCIDENT_STATE_JSON="$($PYTHON_BIN -c '
import json
import os
import stat
import sys

path = sys.argv[1]
try:
    metadata = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError
    if metadata.st_uid != os.geteuid():
        raise ValueError
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
    required = {
        "version": int,
        "active": bool,
        "incident_id": str,
        "failures": list,
        "first_failure_at": int,
        "last_alert_at": int,
    }
    if any(not isinstance(state.get(key), expected) for key, expected in required.items()):
        raise ValueError
    if state["version"] != 1 or state["active"] is not True:
        raise ValueError
    if not state["incident_id"] or not all(isinstance(item, str) for item in state["failures"]):
        raise ValueError
except (OSError, ValueError, json.JSONDecodeError):
    raise SystemExit(1)
print(json.dumps(state, separators=(",", ":")))
' "$INCIDENT_STATE_FILE")" || die "incident state is invalid or unsafe" 78
}

write_incident_state() {
  local incident_id="$1" first_failure_at="$2" last_alert_at="$3"
  shift 3
  "$PYTHON_BIN" -c '
import json
import os
from pathlib import Path
import tempfile
import sys

path = Path(sys.argv[1])
state = {
    "version": 1,
    "active": True,
    "incident_id": sys.argv[2],
    "failures": sys.argv[5:],
    "first_failure_at": int(sys.argv[3]),
    "last_alert_at": int(sys.argv[4]),
}
path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod(path.parent, 0o700)
if path.is_symlink():
    raise SystemExit(1)
fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(state, handle, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
' "$INCIDENT_STATE_FILE" "$incident_id" "$first_failure_at" "$last_alert_at" "$@" \
    || die "could not persist incident state" 2
}

clear_incident_state() {
  "$PYTHON_BIN" -c '
import os
from pathlib import Path
import sys

path = Path(sys.argv[1])
path.unlink()
directory_fd = os.open(path.parent, os.O_RDONLY)
try:
    os.fsync(directory_fd)
finally:
    os.close(directory_fd)
' "$INCIDENT_STATE_FILE" || die "recovery sent but incident state could not be cleared" 2
}

deliver_alert() {
  local payload="$1" response
  if [[ -n "$SLACK_BOT_TOKEN" ]]; then
    payload="$("$PYTHON_BIN" -c '
import json
import sys

value = json.load(sys.stdin)
print(json.dumps({"channel": sys.argv[1], "text": value["text"]}, separators=(",", ":")))
' "$SLACK_CHANNEL" <<<"$payload")" || return 1
    response="$(write_slack_api_config "https://slack.com/api/chat.postMessage" | \
      "$CURL_BIN" --disable --fail --silent --show-error --max-time "$ALERT_TIMEOUT_SECONDS" \
        --proxy '' --proto '=https' --proto-redir '=https' --max-redirs 0 \
        --request POST --header 'Content-Type: application/json' --config - \
        --data-binary @/dev/fd/3 3<<<"$payload")" || return 1
    "$PYTHON_BIN" -c '
import json
import sys
try:
    value = json.load(sys.stdin)
except (OSError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if value.get("ok") is True else 1)
' <<<"$response"
    return
  fi
  [[ -n "$ALERT_URL" ]] || die "no Slack alert destination is configured; alert was not sent" 2
  if ! write_curl_url_config "$ALERT_URL" | \
    "$CURL_BIN" --disable --fail --silent --show-error --max-time "$ALERT_TIMEOUT_SECONDS" \
      --proxy '' --proto '=https' --proto-redir '=https' --max-redirs 0 --output /dev/null \
      --request POST --header 'Content-Type: application/json' --config - --data-binary @/dev/fd/3 3<<<"$payload"; then
    return 1
  fi
}

while (( $# > 0 )); do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --readiness) READINESS=1; shift ;;
    --env-file)
      [[ $# -ge 2 && -n "$2" ]] || die "--env-file requires a path"
      ENV_FILE="$2"; ENV_FILE_WAS_EXPLICIT=1; shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

load_env_file
(( DRY_RUN == 0 || READINESS == 0 )) || die "--dry-run and --readiness are mutually exclusive" 78
for numeric_name in DISK_USED_PERCENT_THRESHOLD TAILSCALE_EXPIRY_WARN_DAYS CHECK_TIMEOUT_SECONDS ALERT_TIMEOUT_SECONDS ALERT_RESEND_SECONDS; do
  numeric_value="${!numeric_name}"
  [[ "$numeric_value" =~ ^[0-9]+$ ]] || die "$numeric_name must be a non-negative integer" 78
done
(( DISK_USED_PERCENT_THRESHOLD >= 1 && DISK_USED_PERCENT_THRESHOLD <= 100 )) || die "DISK_USED_PERCENT_THRESHOLD must be between 1 and 100" 78
(( CHECK_TIMEOUT_SECONDS >= 1 && ALERT_TIMEOUT_SECONDS >= 1 )) || die "timeouts must be positive" 78
normal_worst_case_seconds=$((5 * CHECK_TIMEOUT_SECONDS + ALERT_TIMEOUT_SECONDS + RUNTIME_RESERVE_SECONDS))
readiness_worst_case_seconds=$((6 * CHECK_TIMEOUT_SECONDS + RUNTIME_RESERVE_SECONDS))
worst_case_seconds=$((normal_worst_case_seconds > readiness_worst_case_seconds ? normal_worst_case_seconds : readiness_worst_case_seconds))
(( worst_case_seconds <= SERVICE_BUDGET_SECONDS )) \
  || die "configured probe and alert timeouts exceed the ${SERVICE_BUDGET_SECONDS}s service budget" 78
(( ALERT_RESEND_SECONDS >= 60 && ALERT_RESEND_SECONDS <= 86400 )) || die "ALERT_RESEND_SECONDS must be between 60 and 86400" 78
[[ -n "$INCIDENT_STATE_FILE" && "$INCIDENT_STATE_FILE" == /* ]] || die "INCIDENT_STATE_FILE must be an absolute path" 78
if [[ -n "$NOW_EPOCH" ]]; then
  [[ "$NOW_EPOCH" =~ ^[0-9]+$ ]] || die "OPS_NOW_EPOCH must be a non-negative integer" 78
  CURRENT_EPOCH="$NOW_EPOCH"
else
  CURRENT_EPOCH="$(date +%s)"
fi
case "$CLOUDFLARED_HEALTH_URL" in
  http://127.0.0.1/*|http://127.0.0.1:*/*|http://localhost/*|http://localhost:*/*|http://\[::1\]/*|http://\[::1\]:*/*) ;;
  *) die "CLOUDFLARED_HEALTH_URL must use HTTP on a loopback host" 78 ;;
esac
if [[ -n "$ALERT_URL" ]]; then
  validate_slack_webhook_url "$ALERT_URL"
fi
if [[ -n "$SLACK_BOT_TOKEN" || -n "$SLACK_CHANNEL" ]]; then
  [[ -z "$ALERT_URL" ]] || die "configure either ALERT_URL or Slack bot credentials, not both" 78
  [[ "$SLACK_BOT_TOKEN" =~ ^xoxb-[A-Za-z0-9-]+$ ]] \
    || die "SLACK_BOT_TOKEN has an invalid shape" 78
  [[ "$SLACK_CHANNEL" =~ ^[CGD][A-Z0-9]{5,}$ ]] \
    || die "SLACK_CHANNEL must be a Slack channel or conversation id" 78
fi
if (( READINESS == 1 )); then
  [[ -n "$ALERT_URL" || -n "$SLACK_BOT_TOKEN" ]] \
    || die "readiness requires a configured Slack alert destination" 78
fi
command_available "$TIMEOUT_BIN" || die "timeout is required to bound watchdog probes" 78
if (( DRY_RUN == 0 && READINESS == 0 )); then acquire_incident_lock; fi

disk_output="$(run_bounded_check "$DF_BIN" -P "$DISK_PATH" 2>/dev/null)" || disk_output=""
disk_line="$(printf '%s\n' "$disk_output" | tail -n 1)"
read -r _ _ _ _ disk_used _ <<<"$disk_line"
disk_used="${disk_used%%%}"
if [[ ! "$disk_used" =~ ^[0-9]+$ ]]; then
  add_failure "disk" "disk usage unavailable"
elif (( disk_used >= DISK_USED_PERCENT_THRESHOLD )); then
  add_failure "disk" "disk usage is ${disk_used}% (threshold ${DISK_USED_PERCENT_THRESHOLD}%)"
fi

probe_dir="$(mktemp -d /tmp/opencomputer-watchdog.XXXXXX)" \
  || die "could not create bounded-probe workspace" 78
chmod 700 "$probe_dir"
cleanup_probe_dir() { rm -rf -- "$probe_dir"; }
trap cleanup_probe_dir EXIT

declare -a probe_pids=()
if command_available "$TAILSCALE_BIN"; then
  (
    set +e
    run_bounded_check "$TAILSCALE_BIN" status --json >"$probe_dir/tailscale.out" 2>/dev/null
    printf '%s\n' "$?" >"$probe_dir/tailscale.rc"
  ) &
  probe_pids+=("$!")
fi
(
  set +e
  run_bounded_check "$SYSTEMCTL_BIN" is-active --quiet "$CLOUDFLARED_SERVICE" \
    >"$probe_dir/cloud-service.out" 2>/dev/null
  printf '%s\n' "$?" >"$probe_dir/cloud-service.rc"
) &
probe_pids+=("$!")
(
  set +e
  "$CURL_BIN" --disable --fail --silent --show-error --max-time "$CHECK_TIMEOUT_SECONDS" \
    --proxy '' --proto '=http' --proto-redir '=http' --max-redirs 0 \
    "$CLOUDFLARED_HEALTH_URL" >"$probe_dir/cloud-ready.out" 2>/dev/null
  printf '%s\n' "$?" >"$probe_dir/cloud-ready.rc"
) &
probe_pids+=("$!")
(
  set +e
  run_bounded_check "$SYSTEMCTL_BIN" is-active --quiet "$GATEWAY_SERVICE" \
    >"$probe_dir/gateway-service.out" 2>/dev/null
  printf '%s\n' "$?" >"$probe_dir/gateway-service.rc"
) &
probe_pids+=("$!")
for probe_pid in "${probe_pids[@]}"; do
  wait "$probe_pid" || true
done

if command_available "$TAILSCALE_BIN"; then
  tailscale_json="$(cat "$probe_dir/tailscale.out" 2>/dev/null || true)"
  tailscale_rc="$(cat "$probe_dir/tailscale.rc" 2>/dev/null || true)"
  if [[ "$tailscale_rc" != 0 ]]; then tailscale_json=""; fi
  if [[ -z "$tailscale_json" ]]; then
    add_failure "tailscale" "tailscale status unavailable"
  else
    tailscale_result="$($PYTHON_BIN -c '
import datetime, json, sys, time
try:
    data = json.load(sys.stdin)
    if not isinstance(data, dict) or data.get("BackendState") != "Running":
        print("state")
        raise SystemExit
    self_status = data.get("Self")
    if not isinstance(self_status, dict) or not self_status:
        print("self")
        raise SystemExit
    value = self_status.get("KeyExpiry")
    if not value:
        print("none")
    else:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        now = int(sys.argv[1]) if sys.argv[1] else int(time.time())
        print(int(parsed.timestamp()) - now)
except Exception:
    print("invalid")
' "$NOW_EPOCH" <<<"$tailscale_json")"
    if [[ "$tailscale_result" == "state" ]]; then
      add_failure "tailscale" "tailscale backend is not running"
    elif [[ "$tailscale_result" == "self" ]]; then
      add_failure "tailscale" "tailscale self status is unavailable"
    elif [[ "$tailscale_result" == "invalid" ]]; then
      add_failure "tailscale" "tailscale key expiry unavailable"
    elif [[ "$tailscale_result" =~ ^-?[0-9]+$ ]] && (( tailscale_result < TAILSCALE_EXPIRY_WARN_DAYS * 86400 )); then
      days_remaining=$(( tailscale_result / 86400 ))
      add_failure "tailscale" "tailscale key expires in less than ${TAILSCALE_EXPIRY_WARN_DAYS} days (${days_remaining} days remaining)"
    fi
  fi
else
  add_failure "tailscale" "tailscale executable is unavailable"
fi

if [[ "$(cat "$probe_dir/cloud-service.rc" 2>/dev/null || true)" != 0 ]]; then
  add_failure "cloudflared-service" "cloudflared service is not active"
fi
cloudflared_ready="$(cat "$probe_dir/cloud-ready.out" 2>/dev/null || true)"
if [[ "$(cat "$probe_dir/cloud-ready.rc" 2>/dev/null || true)" != 0 ]]; then
  cloudflared_ready=""
fi
if [[ -z "$cloudflared_ready" ]] || ! "$PYTHON_BIN" -c '
import json, sys
try:
    data = json.load(sys.stdin)
    ok = isinstance(data, dict) and int(data.get("readyConnections", 0)) > 0
except Exception:
    ok = False
raise SystemExit(0 if ok else 1)
' <<<"$cloudflared_ready"; then
  add_failure "cloudflared-connectivity" "cloudflared connectivity check failed"
fi
if [[ "$(cat "$probe_dir/gateway-service.rc" 2>/dev/null || true)" != 0 ]]; then
  add_failure "gateway-service" "hermes gateway service is not active"
fi
cleanup_probe_dir
trap - EXIT

if (( READINESS == 1 )); then
  if ! probe_slack_alert_route 2>/dev/null; then
    add_failure "alert-readiness" "Slack alert route readiness probe failed"
  fi
fi

if (( READINESS == 1 )); then
  validate_incident_state_storage
  load_incident_state
  if (( ${#FAILURES[@]} == 0 )); then
    printf '%s: readiness passed; checks, alert destination, lock, and incident state are valid\n' "$PROGRAM"
    exit 0
  fi
  printf '%s: %d readiness check(s) failed\n' "$PROGRAM" "${#FAILURES[@]}" >&2
  printf ' - %s\n' "${FAILURES[@]}" >&2
  printf '%s: readiness did not send an alert or change incident state\n' "$PROGRAM" >&2
  exit 1
fi

if (( DRY_RUN == 1 )); then
  if (( ${#FAILURES[@]} == 0 )); then
    printf '%s: dry-run; all checks passed and no state or alert was changed\n' "$PROGRAM"
    exit 0
  fi
  printf '%s: %d check(s) failed\n' "$PROGRAM" "${#FAILURES[@]}" >&2
  printf ' - %s\n' "${FAILURES[@]}" >&2
  printf '%s: dry-run; alert was not sent\n' "$PROGRAM" >&2
  exit 1
fi

load_incident_state
if (( ${#FAILURES[@]} == 0 )); then
  if [[ -z "$INCIDENT_STATE_JSON" ]]; then
    printf '%s: all checks passed\n' "$PROGRAM"
    exit 0
  fi
  payload="$(printf '%s' "$INCIDENT_STATE_JSON" | "$PYTHON_BIN" -c '
import json
import sys

state = json.load(sys.stdin)
payload = {
    "source": "opencomputer-watchdog",
    "status": "recovery",
    "text": "OpenComputer watchdog recovered: all checks passed",
    "resolved_failures": state["failures"],
    "incident_id": state["incident_id"],
    "first_failure_at": state["first_failure_at"],
    "recovered_at": int(sys.argv[1]),
}
print(json.dumps(payload, separators=(",", ":")))
' "$CURRENT_EPOCH")"
  deliver_alert "$payload" || die "configured recovery delivery failed" 2
  # Delivery is committed before state removal to preserve at-least-once semantics.
  # A process crash in this boundary can resend recovery on the next run.
  simulate_post_delivery_crash_for_test
  clear_incident_state
  printf '%s: all checks passed; recovery alert sent\n' "$PROGRAM"
  exit 0
fi

printf '%s: %d check(s) failed\n' "$PROGRAM" "${#FAILURES[@]}" >&2
printf ' - %s\n' "${FAILURES[@]}" >&2

incident_id="$($PYTHON_BIN -c '
import hashlib
import json
import sys
encoded = json.dumps(sys.argv[1:], ensure_ascii=True, separators=(",", ":")).encode()
print(hashlib.sha256(encoded).hexdigest())
' "${FAILURE_KEYS[@]}")"
first_failure_at="$CURRENT_EPOCH"
if [[ -n "$INCIDENT_STATE_JSON" ]]; then
  state_incident_id="$(printf '%s' "$INCIDENT_STATE_JSON" | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["incident_id"])')"
  if [[ "$state_incident_id" == "$incident_id" ]]; then
    first_failure_at="$(printf '%s' "$INCIDENT_STATE_JSON" | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["first_failure_at"])')"
    last_alert_at="$(printf '%s' "$INCIDENT_STATE_JSON" | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["last_alert_at"])')"
    if (( CURRENT_EPOCH < last_alert_at + ALERT_RESEND_SECONDS )); then
      printf '%s: duplicate alert suppressed until resend interval elapses\n' "$PROGRAM" >&2
      exit 1
    fi
  fi
fi

payload="$($PYTHON_BIN -c '
import json
import sys

failures = sys.argv[3:]
payload = {
    "source": "opencomputer-watchdog",
    "status": "alert",
    "text": "OpenComputer watchdog alert:\n- " + "\n- ".join(failures),
    "failures": failures,
    "incident_id": sys.argv[1],
    "first_failure_at": int(sys.argv[2]),
}
print(json.dumps(payload, separators=(",", ":")))
' "$incident_id" "$first_failure_at" "${FAILURES[@]}")"
deliver_alert "$payload" || die "configured alert delivery failed" 2
# Persisting only after accepted delivery avoids losing an alert. A process crash
# in this boundary can resend once the serialized next run acquires the lock.
simulate_post_delivery_crash_for_test
write_incident_state "$incident_id" "$first_failure_at" "$CURRENT_EPOCH" "${FAILURES[@]}"
exit 1
