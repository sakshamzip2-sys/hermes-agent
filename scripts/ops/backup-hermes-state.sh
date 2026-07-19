#!/usr/bin/env bash
# Create and verify an encrypted, off-host backup of Hermes operational state.
set -euo pipefail

ENV_FILE="/etc/opencomputer/backup.env"
OUTPUT_DIR="/var/backups/opencomputer"
FIXTURE_ROOT=""
DRY_RUN=0
MIN_FREE_MB=""
LOCAL_RETENTION=""
RSYNC_TIMEOUT_SECONDS=""
declare -a QUIESCE_SERVICES=()
declare -a RESTORE_SERVICES=()
tmp_path=""
sqlite_stage=""
OFFHOST_KIND=""
SSH_CONTROL_SOCKET=""
SSH_MASTER_STARTED=0
PINNED_KNOWN_HOSTS=""
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ORIGINAL_ARGS=("$@")
declare -a STATE_PATHS=()
declare -a KANBAN_PATHS=()
declare -a SYSTEMD_DIRS=()

usage() {
  cat <<'EOF'
Usage: backup-hermes-state.sh [options]
  --env-file PATH       Root-owned mode-600 config (default: /etc/opencomputer/backup.env)
  --output-dir PATH     Local encrypted archive directory
  --state-path PATH     Hermes state path; repeatable (otherwise discovered)
  --kanban-path PATH    Additional kanban database or directory; repeatable
  --systemd-dir PATH    Systemd unit directory; repeatable
  --min-free-mb N       Minimum free space override
  --local-retention N   Encrypted archives retained locally (default: 2)
  --rsync-timeout N     Off-host rsync timeout in seconds (default: 900)
  --quiesce-service UNIT
                        Stop UNIT during capture and restore its prior active state
  --timestamp VALUE     Stable archive timestamp (useful for fixture tests)
  --fixture-root PATH   Remap default host paths beneath PATH; test use only
  --dry-run             Validate and print the plan without creating anything
EOF
}

die() { printf 'backup-hermes-state: ERROR: %s\n' "$*" >&2; exit 1; }
log() { printf 'backup-hermes-state: %s\n' "$*"; }

cleanup_and_restore() {
  local status=$? cleanup_failed=0
  trap - EXIT
  if ((SSH_MASTER_STARTED)); then
    "$SSH_BIN" -o "ControlPath=$SSH_CONTROL_SOCKET" -O exit -- "$BACKUP_REMOTE_HOST" >/dev/null 2>&1 || true
    SSH_MASTER_STARTED=0
  fi
  if [[ -n "$PINNED_KNOWN_HOSTS" ]]; then rm -f -- "$PINNED_KNOWN_HOSTS" || cleanup_failed=1; fi
  if [[ -n "$tmp_path" ]]; then rm -f -- "$tmp_path" || cleanup_failed=1; fi
  if [[ -n "$sqlite_stage" ]]; then rm -rf -- "$sqlite_stage" || cleanup_failed=1; fi
  if ((${#RESTORE_SERVICES[@]} > 0)); then
    restore_quiesced_services || cleanup_failed=1
  fi
  if ((status == 0 && cleanup_failed != 0)); then status=1; fi
  exit "$status"
}

restore_quiesced_services() {
  local index service failed=0
  for ((index = ${#RESTORE_SERVICES[@]} - 1; index >= 0; index--)); do
    service="${RESTORE_SERVICES[$index]}"
    if ! systemctl start "$service"; then
      printf 'backup-hermes-state: ERROR: could not restore service: %s\n' "$service" >&2
      failed=1
      continue
    fi
    if ! systemctl is-active --quiet "$service"; then
      printf 'backup-hermes-state: ERROR: restored service is not active: %s\n' "$service" >&2
      failed=1
      continue
    fi
    log "restored service $service"
  done
  RESTORE_SERVICES=()
  ((failed == 0))
}

quiesce_services() {
  local service load_state active_rc
  ((${#QUIESCE_SERVICES[@]} > 0)) || return 0
  command -v systemctl >/dev/null 2>&1 || die "systemctl is required to quiesce services"
  for service in "${QUIESCE_SERVICES[@]}"; do
    load_state="$(systemctl show "$service" --property=LoadState --value)" || die "could not inspect service: $service"
    [[ "$load_state" == loaded ]] || die "service is not loaded: $service"
    if systemctl is-active --quiet "$service"; then
      RESTORE_SERVICES+=("$service")
      trap cleanup_and_restore EXIT
      systemctl stop "$service" || die "could not stop service: $service"
      if systemctl is-active --quiet "$service"; then
        die "service remained active after stop: $service"
      else
        active_rc=$?
        ((active_rc == 3)) || die "could not verify stopped service: $service"
      fi
      log "quiesced service $service"
    else
      active_rc=$?
      ((active_rc == 3)) || die "could not determine service state: $service"
      log "service already inactive: $service"
    fi
  done
}

while (($#)); do
  case "$1" in
    --env-file) ENV_FILE="${2:?missing value for --env-file}"; shift 2 ;;
    --output-dir) OUTPUT_DIR="${2:?missing value for --output-dir}"; shift 2 ;;
    --state-path) STATE_PATHS+=("${2:?missing value for --state-path}"); shift 2 ;;
    --kanban-path) KANBAN_PATHS+=("${2:?missing value for --kanban-path}"); shift 2 ;;
    --systemd-dir) SYSTEMD_DIRS+=("${2:?missing value for --systemd-dir}"); shift 2 ;;
    --min-free-mb) MIN_FREE_MB="${2:?missing value for --min-free-mb}"; shift 2 ;;
    --local-retention) LOCAL_RETENTION="${2:?missing value for --local-retention}"; shift 2 ;;
    --rsync-timeout) RSYNC_TIMEOUT_SECONDS="${2:?missing value for --rsync-timeout}"; shift 2 ;;
    --quiesce-service) QUIESCE_SERVICES+=("${2:?missing value for --quiesce-service}"); shift 2 ;;
    --timestamp) TIMESTAMP="${2:?missing value for --timestamp}"; shift 2 ;;
    --fixture-root) FIXTURE_ROOT="${2:?missing value for --fixture-root}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ "$TIMESTAMP" =~ ^[A-Za-z0-9._-]+$ ]] || die "timestamp contains unsafe characters"
if ((${#QUIESCE_SERVICES[@]} > 0)); then
  for service in "${QUIESCE_SERVICES[@]}"; do
    [[ "$service" =~ ^[A-Za-z0-9_.@-]+\.service$ ]] || die "invalid service name: $service"
  done
fi

file_uid() { stat -c '%u' "$1" 2>/dev/null || stat -f '%u' "$1"; }
file_mode() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"; }
file_identity() { stat -c '%d:%i' "$1" 2>/dev/null || stat -f '%d:%i' "$1"; }

secure_config_contents() {
  local expected_uid="$1"
  /usr/bin/python3 -I - "$ENV_FILE" "$expected_uid" <<'PY'
import os
import stat
import sys
from pathlib import PurePath

path = PurePath(sys.argv[1])
expected_uid = int(sys.argv[2])
if not path.is_absolute() or ".." in path.parts or path.name in {"", ".", ".."}:
    raise SystemExit("config path must be absolute and canonical")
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
            raise SystemExit("config ancestor has an unsafe owner")
        writable = metadata.st_mode & 0o022
        if writable and not (
            metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
        ):
            raise SystemExit("config ancestor is group/world writable")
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
            or stat.S_IMODE(metadata.st_mode) not in {0o400, 0o600}
            or metadata.st_nlink != 1
        ):
            raise SystemExit("config must be a singly-linked owner-only regular file")
        chunks = []
        while chunk := os.read(descriptor, 64 * 1024):
            chunks.append(chunk)
        payload = b"".join(chunks)
        if b"\0" in payload:
            raise SystemExit("config contains a NUL byte")
        payload.decode("utf-8")
        os.write(1, payload)
    finally:
        os.close(descriptor)
finally:
    os.close(directory_fd)
PY
}

load_config() {
  local expected_uid line key value config_contents
  expected_uid=0
  [[ -n "$FIXTURE_ROOT" ]] && expected_uid="$(id -u)"
  config_contents="$(secure_config_contents "$expected_uid")" ||
    die "cannot securely read config (requires owner-only non-symlink file): $ENV_FILE"

  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line#${line%%[![:space:]]*}}"
    [[ -z "$line" || "${line:0:1}" == "#" ]] && continue
    [[ "$line" == *=* ]] || die "invalid config line"
    key="${line%%=*}"
    value="${line#*=}"
    key="${key//[[:space:]]/}"
    value="${value#${value%%[![:space:]]*}}"
    value="${value%${value##*[![:space:]]}}"
    if [[ "$value" == \"*\" && "$value" == *\" ]]; then value="${value:1:${#value}-2}"; fi
    if [[ "$value" == \'*\' && "$value" == *\' ]]; then value="${value:1:${#value}-2}"; fi
    case "$key" in
      BACKUP_AGE_RECIPIENT|BACKUP_GPG_RECIPIENT|BACKUP_OFFHOST_TARGET|BACKUP_OFFHOST_IDENTITY|BACKUP_OFFHOST_KNOWN_HOSTS|BACKUP_OFFHOST_MODE|BACKUP_OFFHOST_MOUNTPOINT|BACKUP_MIN_FREE_MB|BACKUP_LOCAL_RETENTION|BACKUP_RSYNC_TIMEOUT_SECONDS)
        printf -v "$key" '%s' "$value"
        ;;
      *) die "unsupported config key: $key" ;;
    esac
  done <<< "$config_contents"
}

fixture_path() {
  if [[ -n "$FIXTURE_ROOT" ]]; then printf '%s%s\n' "$FIXTURE_ROOT" "$1"; else printf '%s\n' "$1"; fi
}

append_existing() {
  local candidate="$1" existing
  [[ -e "$candidate" || -L "$candidate" ]] || return 0
  for existing in "${ARCHIVE_PATHS[@]:-}"; do
    [[ -n "$existing" ]] || continue
    [[ "$existing" == "$candidate" ]] && return 0
    case "$candidate" in "$existing"/*) return 0 ;; esac
  done
  ARCHIVE_PATHS+=("$candidate")
}

canonicalize_path() {
  local input="$1" probe component canonical i
  local -a missing_components=()
  [[ -n "$input" ]] || return 1
  if [[ "$input" != /* ]]; then input="$(pwd -P)/$input"; fi
  probe="$input"
  while [[ "$probe" != "/" && "$probe" == */ ]]; do probe="${probe%/}"; done
  while [[ ! -e "$probe" && ! -L "$probe" ]]; do
    [[ "$probe" != "/" ]] || return 1
    missing_components+=("${probe##*/}")
    probe="${probe%/*}"
    [[ -n "$probe" ]] || probe="/"
  done
  canonical="$(realpath "$probe")" || return 1
  for ((i = ${#missing_components[@]} - 1; i >= 0; i--)); do
    component="${missing_components[$i]}"
    case "$component" in
      ""|.) ;;
      ..)
        if [[ "$canonical" != "/" ]]; then
          canonical="${canonical%/*}"
          [[ -n "$canonical" ]] || canonical="/"
        fi
        ;;
      *) canonical="${canonical%/}/$component" ;;
    esac
  done
  printf '%s\n' "$canonical"
}

paths_overlap() {
  local first="$1" second="$2"
  [[ "$first" == "$second" || "$first" == "/" || "$second" == "/" ]] && return 0
  case "$first" in "$second"/*) return 0 ;; esac
  case "$second" in "$first"/*) return 0 ;; esac
  return 1
}

validate_remote_rsync_target() {
  printf '%s' "$1" | python3 -c '
import ipaddress
import re
import socket
import sys

target = sys.stdin.read()
match = re.fullmatch(
    r"((?:[A-Za-z_][A-Za-z0-9._-]*@)?(?:\[[0-9A-Fa-f:.%]+\]|[A-Za-z0-9.-]+)):(/[A-Za-z0-9._/-]+)",
    target,
)
hostspec = match.group(1) if match else ""
host = hostspec.rsplit("@", 1)[-1].strip("[]")
valid = match is not None

path = match.group(2) if match else ""
components = path.split("/")[1:]
if (
    not valid
    or any(character.isspace() or ord(character) < 32 for character in target)
    or any(component in {"", ".", ".."} for component in components[:-1])
    or any(component in {".", ".."} for component in components)
    or "//" in path
):
    print("off-host target must use remote rsync syntax", file=sys.stderr)
    raise SystemExit(1)

local_names = {"localhost", socket.gethostname().lower(), socket.getfqdn().lower()}
local_names |= {name.split(".", 1)[0] for name in tuple(local_names)}
if host.lower().rstrip(".") in local_names:
    print("off-host target resolves to the current host", file=sys.stderr)
    raise SystemExit(1)

def addresses(name):
    try:
        return {item[4][0].split("%", 1)[0] for item in socket.getaddrinfo(name, None)}
    except socket.gaierror:
        return set()

target_addresses = addresses(host)
local_addresses = {"127.0.0.1", "::1"}
for name in local_names:
    local_addresses.update(addresses(name))
try:
    parsed_host = ipaddress.ip_address(host.split("%", 1)[0])
except ValueError:
    parsed_host = None
if parsed_host is not None and (parsed_host.is_loopback or parsed_host.is_unspecified):
    print("off-host target must not use a loopback address", file=sys.stderr)
    raise SystemExit(1)
if target_addresses & local_addresses:
    print("off-host target resolves to the current host", file=sys.stderr)
    raise SystemExit(1)
print(hostspec)
print(path)
' || die "BACKUP_OFFHOST_TARGET must identify a remote host"
}

read_secure_known_hosts() {
  local expected_uid
  [[ -n "${BACKUP_OFFHOST_KNOWN_HOSTS:-}" && "$BACKUP_OFFHOST_KNOWN_HOSTS" == /* ]] \
    || die "BACKUP_OFFHOST_KNOWN_HOSTS must be an absolute path"
  expected_uid=0
  [[ -n "$FIXTURE_ROOT" ]] && expected_uid="$(id -u)"
  /usr/bin/python3 -I - "$BACKUP_OFFHOST_KNOWN_HOSTS" "$expected_uid" <<'PY' \
    || die "off-host known_hosts is unsafe or does not contain a pinned host key"
import os
import stat
import sys
from pathlib import PurePath

path = PurePath(sys.argv[1])
expected_uid = int(sys.argv[2])
if not path.is_absolute() or ".." in path.parts or path.name in {"", ".", ".."}:
    raise SystemExit(1)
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
            raise SystemExit(1)
        writable = metadata.st_mode & 0o022
        if writable and not (
            metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
        ):
            raise SystemExit(1)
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
            or stat.S_IMODE(metadata.st_mode) & 0o022
            or metadata.st_nlink != 1
        ):
            raise SystemExit(1)
        chunks = []
        while chunk := os.read(descriptor, 64 * 1024):
            chunks.append(chunk)
        payload = b"".join(chunks)
        if not payload or b"\0" in payload:
            raise SystemExit(1)
        payload.decode("utf-8")
        os.write(1, payload)
    finally:
        os.close(descriptor)
finally:
    os.close(directory_fd)
PY
}

verify_offhost_identity() {
  local local_machine_id remote_identity remote_machine_id remote_machine_id_lower
  local identity_output
  [[ "$BACKUP_OFFHOST_IDENTITY" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{15,127}$ ]] \
    || die "BACKUP_OFFHOST_IDENTITY must be a provisioned 16-128 character identifier"
  local_machine_id="$(tr -d '[:space:]' < "$(fixture_path /etc/machine-id)")" \
    || die "could not read local machine identity"
  [[ "$local_machine_id" =~ ^[0-9a-fA-F]{32}$ ]] || die "local machine identity is invalid"
  identity_output="$(
    "$TIMEOUT_BIN" --signal=TERM --kill-after=5s "${RSYNC_TIMEOUT_SECONDS}s" \
      "$SSH_BIN" -o BatchMode=yes -o ClearAllForwardings=yes \
        -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null \
        -o "UserKnownHostsFile=$PINNED_KNOWN_HOSTS" \
        -o "ControlPath=$SSH_CONTROL_SOCKET" -o ProxyCommand=/bin/false -- "$BACKUP_REMOTE_HOST" \
      'cat /etc/opencomputer-backup-destination-id; cat /etc/machine-id'
  )" || die "could not verify off-host backup identity over SSH"
  [[ "$identity_output" == *$'\n'* ]] || die "off-host identity response was malformed"
  remote_identity="${identity_output%%$'\n'*}"
  remote_machine_id="${identity_output#*$'\n'}"
  [[ -n "$remote_identity" && -n "$remote_machine_id" && "$remote_machine_id" != *$'\n'* ]] \
    || die "off-host identity response was malformed"
  [[ "$remote_identity" == "$BACKUP_OFFHOST_IDENTITY" ]] \
    || die "off-host identity marker did not match the provisioned destination"
  [[ "$remote_machine_id" =~ ^[0-9a-fA-F]{32}$ ]] \
    || die "remote machine identity is invalid"
  remote_machine_id_lower="$(printf '%s' "$remote_machine_id" | tr '[:upper:]' '[:lower:]')"
  local_machine_id="$(printf '%s' "$local_machine_id" | tr '[:upper:]' '[:lower:]')"
  [[ "$remote_machine_id_lower" != "$local_machine_id" ]] \
    || die "off-host destination has the same machine identity as this host"
}

start_bound_ssh_transport() {
  SSH_CONTROL_SOCKET="$(fixture_path /run/opencomputer-ops)/backup-ssh-$$.sock"
  "$SSH_BIN" -o BatchMode=yes -o ClearAllForwardings=yes \
    -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null \
    -o "UserKnownHostsFile=$PINNED_KNOWN_HOSTS" \
    -o ControlMaster=yes -o ControlPersist=no -o "ControlPath=$SSH_CONTROL_SOCKET" \
    -Nf -- "$BACKUP_REMOTE_HOST" \
    || die "could not establish pinned off-host SSH transport"
  SSH_MASTER_STARTED=1
}

acquire_operations_lock() {
  local expected_uid lock_dir lock_fd
  expected_uid=0
  [[ -n "$FIXTURE_ROOT" ]] && expected_uid="$(id -u)"
  lock_dir="$(fixture_path /run/opencomputer-ops)"
  if [[ -n "${OPENCOMPUTER_OPS_LOCK_FD:-}" ]]; then
    lock_fd="$OPENCOMPUTER_OPS_LOCK_FD"
    if ! python3 - "$lock_dir" "$expected_uid" "$lock_fd" <<'PY'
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
        path_stat = os.stat("operations.lock", dir_fd=directory_fd, follow_symlinks=False)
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
      die "inherited host-wide operation lock is invalid"
    fi
    return
  fi
  exec python3 - "$lock_dir" "$expected_uid" "$0" "${ORIGINAL_ARGS[@]}" <<'PY'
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
            raise ValueError("operation lock directory must have the required owner and mode 700")
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
        descriptor = os.open("operations.lock", flags, 0o600, dir_fd=directory_fd)
        lock_stat = os.fstat(descriptor)
        path_stat = os.stat("operations.lock", dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != expected_uid:
            raise ValueError("operation lock must be a regular file with the required owner")
        if stat.S_IMODE(lock_stat.st_mode) != 0o600 or lock_stat.st_nlink != 1:
            raise ValueError("operation lock must have mode 600 and one link")
        if (lock_stat.st_dev, lock_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
            raise ValueError("operation lock changed while opening")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("backup-hermes-state: ERROR: another backup or snapshot operation is already running", file=sys.stderr)
            raise SystemExit(1)
        os.set_inheritable(descriptor, True)
        environment = os.environ.copy()
        environment["OPENCOMPUTER_OPS_LOCK_FD"] = str(descriptor)
        os.execve("/bin/bash", ["bash", script, *arguments], environment)
    finally:
        os.close(directory_fd)
except (OSError, ValueError) as error:
    print(f"backup-hermes-state: ERROR: could not secure host-wide operation lock: {error}", file=sys.stderr)
    raise SystemExit(1)
PY
}

load_config
: "${BACKUP_OFFHOST_TARGET:?BACKUP_OFFHOST_TARGET is required in the config file}"
: "${BACKUP_OFFHOST_IDENTITY:?BACKUP_OFFHOST_IDENTITY is required in the config file}"
: "${BACKUP_OFFHOST_KNOWN_HOSTS:?BACKUP_OFFHOST_KNOWN_HOSTS is required in the config file}"
MIN_FREE_MB="${MIN_FREE_MB:-${BACKUP_MIN_FREE_MB:-1024}}"
LOCAL_RETENTION="${LOCAL_RETENTION:-${BACKUP_LOCAL_RETENTION:-2}}"
RSYNC_TIMEOUT_SECONDS="${RSYNC_TIMEOUT_SECONDS:-${BACKUP_RSYNC_TIMEOUT_SECONDS:-900}}"
[[ "$MIN_FREE_MB" =~ ^[0-9]+$ ]] || die "minimum free space must be a non-negative integer"
[[ "$LOCAL_RETENTION" =~ ^[1-9][0-9]*$ ]] || die "local retention must be a positive integer"
[[ "$RSYNC_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || die "rsync timeout must be a positive integer"
MIN_FREE_MB=$((10#$MIN_FREE_MB))
LOCAL_RETENTION=$((10#$LOCAL_RETENTION))
RSYNC_TIMEOUT_SECONDS=$((10#$RSYNC_TIMEOUT_SECONDS))
remote_target_parts="$(validate_remote_rsync_target "$BACKUP_OFFHOST_TARGET")"
BACKUP_REMOTE_HOST="${remote_target_parts%%$'\n'*}"
BACKUP_REMOTE_PATH="${remote_target_parts#*$'\n'}"
[[ -n "$BACKUP_REMOTE_HOST" && -n "$BACKUP_REMOTE_PATH" && "$BACKUP_REMOTE_PATH" != "$remote_target_parts" ]] \
  || die "BACKUP_OFFHOST_TARGET could not be parsed safely"
[[ -z "${BACKUP_OFFHOST_MODE:-}" || "${BACKUP_OFFHOST_MODE:-}" == remote ]] \
  || die "only remote rsync targets are supported for off-host backup"
[[ -z "${BACKUP_OFFHOST_MOUNTPOINT:-}" ]] \
  || die "BACKUP_OFFHOST_MOUNTPOINT is not supported; configure a remote rsync target"
OFFHOST_KIND=remote
if ((DRY_RUN == 0)); then
  command -v timeout >/dev/null 2>&1 || die "timeout is required to bound off-host rsync"
  SSH_BIN="${OPS_SSH_BIN:-ssh}"
  TIMEOUT_BIN="${OPS_TIMEOUT_BIN:-timeout}"
  command -v "$SSH_BIN" >/dev/null 2>&1 || die "ssh is required to verify the off-host destination"
  acquire_operations_lock
fi

if ((${#STATE_PATHS[@]} == 0)); then
  [[ -z "$FIXTURE_ROOT" && -n "${HERMES_HOME:-}" ]] && STATE_PATHS+=("$HERMES_HOME")
  STATE_PATHS+=("$(fixture_path /root/.hermes)")
  home_root="$(fixture_path /home)"
  if [[ -d "$home_root" ]]; then
    traversal_complete=0
    while IFS= read -r -d '' candidate; do
      if [[ -z "$candidate" ]]; then traversal_complete=1; break; fi
      STATE_PATHS+=("$candidate")
    done < <(
      find "$home_root" -mindepth 2 -maxdepth 2 -type d -name .hermes -print0 2>/dev/null && printf '\0'
    )
    ((traversal_complete == 1)) || die "could not traverse Hermes profile discovery: $home_root"
  fi
fi
if ((${#SYSTEMD_DIRS[@]} == 0)); then SYSTEMD_DIRS+=("$(fixture_path /etc/systemd/system)"); fi

declare -a ARCHIVE_PATHS=()
for path in "${STATE_PATHS[@]}"; do append_existing "$path"; done
for dir in "${SYSTEMD_DIRS[@]}"; do
  [[ -d "$dir" ]] || continue
  traversal_complete=0
  while IFS= read -r -d '' path; do
    if [[ -z "$path" ]]; then traversal_complete=1; break; fi
    append_existing "$path"
  done < <(
    find "$dir" -maxdepth 1 \( -type f -o -type l \) \
      \( -name 'hermes*.service' -o -name 'opencomputer*.service' -o -name 'oc-*.service' \) -print0 && printf '\0'
  )
  ((traversal_complete == 1)) || die "could not traverse systemd unit discovery: $dir"
done
if ((${#KANBAN_PATHS[@]} > 0)); then
  for path in "${KANBAN_PATHS[@]}"; do append_existing "$path"; done
fi
for base in "${STATE_PATHS[@]}" "$(fixture_path /var/lib/opencomputer)"; do
  [[ -d "$base" ]] || continue
  traversal_complete=0
  while IFS= read -r -d '' path; do
    if [[ -z "$path" ]]; then traversal_complete=1; break; fi
    append_existing "$path"
  done < <(
    find "$base" -type f \( -iname '*kanban*.db' -o -iname 'kanban.db' \) -print0 2>/dev/null && printf '\0'
  )
  ((traversal_complete == 1)) || die "could not traverse kanban database discovery: $base"
done
((${#ARCHIVE_PATHS[@]} > 0)) || die "no Hermes state, systemd units, or kanban databases found"

canonical_output="$(canonicalize_path "$OUTPUT_DIR")" || die "could not canonicalize output directory: $OUTPUT_DIR"
for source_path in "${ARCHIVE_PATHS[@]}"; do
  canonical_source="$(canonicalize_path "$source_path")" || die "could not canonicalize backup source: $source_path"
  paths_overlap "$canonical_source" "$canonical_output" && die "output directory overlaps backup source after canonical resolution: $source_path"
done

if [[ -n "${BACKUP_AGE_RECIPIENT:-}" ]] && command -v age >/dev/null 2>&1; then
  ENCRYPTOR=age
elif [[ -n "${BACKUP_GPG_RECIPIENT:-}" ]] && command -v gpg >/dev/null 2>&1; then
  ENCRYPTOR=gpg
else
  die "configure an age or gpg public recipient and install the matching tool"
fi

declare -a SQLITE_PATHS=()
declare -a SQLITE_IDENTITIES=()
is_ephemeral_cache_path() {
  case "$1" in
    */.cache|*/.cache/*|*/__pycache__|*/__pycache__/*|*/Cache|*/Cache/*|*/Code\ Cache|*/Code\ Cache/*|*/GPUCache|*/GPUCache/*|*/GPUPersistentCache|*/GPUPersistentCache/*|*/GrShaderCache|*/GrShaderCache/*|*/GraphiteDawnCache|*/GraphiteDawnCache/*|*/DawnCache|*/DawnCache/*|*/ShaderCache|*/ShaderCache/*)
      return 0
      ;;
  esac
  return 1
}
is_sqlite_like_name() {
  local candidate="$1" name
  case "$candidate" in
    */segmentation_platform/ukm_db|*/Shared\ Dictionary/db) return 0 ;;
  esac
  name="$(printf '%s' "${candidate##*/}" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
  case "$name" in
    *.db|*.sqlite|*.sqlite3|cookies|history|favicons|login\ data|web\ data|top\ sites|shortcuts|sharedstorage|browsingtopicssitedata|network\ action\ predictor|reporting\ and\ nel|trust\ tokens|safe\ browsing\ cookies|dips|mediadevicesalts|servercertificate)
      return 0
      ;;
  esac
  return 1
}
filter_sqlite_candidates() {
  python3 -c '
import os
import stat
import sys

header = b"SQLite format 3\x00"
ephemeral = {
    b".cache", b"__pycache__", b"Cache", b"Code Cache", b"GPUCache",
    b"GPUPersistentCache", b"GrShaderCache", b"GraphiteDawnCache",
    b"DawnCache", b"ShaderCache",
}
known_names = {
    b"cookies", b"history", b"favicons", b"login data", b"web data",
    b"top sites", b"shortcuts", b"sharedstorage",
    b"browsingtopicssitedata", b"network action predictor",
    b"reporting and nel", b"trust tokens", b"safe browsing cookies",
    b"dips", b"mediadevicesalts", b"servercertificate",
}

def sqlite_like(path):
    lowered = os.path.basename(path).lower()
    return (
        lowered.endswith((b".db", b".sqlite", b".sqlite3"))
        or lowered in known_names
        or path.endswith((b"/segmentation_platform/ukm_db", b"/Shared Dictionary/db"))
    )

def emit(path):
    sys.stdout.buffer.write(path + b"\x00")

for path in sys.stdin.buffer.read().split(b"\x00"):
    if not path or any(part in ephemeral for part in path.split(os.sep.encode())):
        continue
    named = sqlite_like(path)
    try:
        before = os.stat(path, follow_symlinks=False)
    except OSError:
        if named:
            emit(path)
        continue
    if not stat.S_ISREG(before.st_mode):
        if named:
            emit(path)
        continue
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            prefix = os.read(descriptor, len(header))
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        identity = lambda value: (value.st_dev, value.st_ino)
        if identity(before) != identity(opened) or identity(opened) != identity(after):
            raise RuntimeError("file identity changed during SQLite discovery")
    except OSError as error:
        raise RuntimeError(f"could not inspect SQLite candidate: {os.fsdecode(path)}") from error
    if prefix == header or named:
        emit(path)
'
}
append_sqlite() {
  local candidate="$1" existing header identity_before identity_after
  [[ -f "$candidate" ]] || return 0
  is_ephemeral_cache_path "$candidate" && return 0
  [[ ! -L "$candidate" ]] || die "SQLite source path must not be a symlink: $candidate"
  identity_before="$(file_identity "$candidate")" || die "could not identify SQLite source: $candidate"
  if ! header="$(LC_ALL=C od -An -tx1 -N16 < "$candidate" 2>/dev/null | tr -d '[:space:]')"; then
    die "could not inspect potential SQLite file: $candidate"
  fi
  identity_after="$(file_identity "$candidate")" || die "SQLite source identity changed or disappeared: $candidate"
  [[ "$identity_after" == "$identity_before" && ! -L "$candidate" ]] || die "SQLite source identity changed or disappeared: $candidate"
  if [[ "$header" != 53514c69746520666f726d6174203300 ]]; then
    is_sqlite_like_name "$candidate" || return 0
    die "SQLite-like file has an invalid or incomplete header: $candidate"
  fi
  for existing in "${SQLITE_PATHS[@]:-}"; do
    [[ "$existing" == "$candidate" ]] && return 0
  done
  SQLITE_PATHS+=("$candidate")
  SQLITE_IDENTITIES+=("$identity_after")
}

assert_sqlite_source_identity() {
  local source_db="$1" expected_identity="$2" actual_identity
  [[ -f "$source_db" && ! -L "$source_db" ]] || die "SQLite source identity changed or disappeared: $source_db"
  actual_identity="$(file_identity "$source_db")" || die "SQLite source identity changed or disappeared: $source_db"
  [[ "$actual_identity" == "$expected_identity" ]] || die "SQLite source identity changed or disappeared: $source_db"
}
command -v python3 >/dev/null 2>&1 || die "python3 is required for SQLite discovery"
for path in "${ARCHIVE_PATHS[@]}"; do
  if [[ -f "$path" ]]; then
    append_sqlite "$path"
  elif [[ -d "$path" ]]; then
    traversal_complete=0
    while IFS= read -r -d '' candidate; do
      if [[ -z "$candidate" ]]; then traversal_complete=1; break; fi
      append_sqlite "$candidate"
    done < <(
      set -o pipefail
      find "$path" -type f -print0 2>/dev/null | filter_sqlite_candidates && printf '\0'
    )
    ((traversal_complete == 1)) || die "could not traverse SQLite candidates: $path"
  fi
done
if ((${#SQLITE_PATHS[@]} > 0)); then
  command -v sqlite3 >/dev/null 2>&1 || die "sqlite3 is required for consistent database capture"
fi

disk_probe="$OUTPUT_DIR"
while [[ ! -d "$disk_probe" && "$disk_probe" != "/" && "$disk_probe" != "." ]]; do
  disk_probe="$(dirname "$disk_probe")"
done
[[ -d "$disk_probe" ]] || die "cannot find an existing parent for output directory"
available_kb="$(df -Pk "$disk_probe" | awk 'END {print $4}')"
[[ "$available_kb" =~ ^[0-9]+$ ]] || die "could not determine free disk space"
source_kb=0
for path in "${ARCHIVE_PATHS[@]}"; do
  size="$(du -sk "$path" 2>/dev/null | awk '{print $1}')"
  [[ "$size" =~ ^[0-9]+$ ]] || die "could not size path: $path"
  source_kb=$((source_kb + size))
done
sqlite_kb=0
for path in "${SQLITE_PATHS[@]:-}"; do
  [[ -n "$path" ]] || continue
  size="$(du -sk "$path" 2>/dev/null | awk '{print $1}')"
  [[ "$size" =~ ^[0-9]+$ ]] || die "could not size sqlite database: $path"
  sqlite_kb=$((sqlite_kb + size))
done
required_kb=$((MIN_FREE_MB * 1024))
estimated_kb=$((source_kb + sqlite_kb + source_kb / 10 + 1024))
((estimated_kb > required_kb)) && required_kb=$estimated_kb
((available_kb >= required_kb)) || die "low disk: ${available_kb} KiB available, ${required_kb} KiB required"

extension=age
[[ "$ENCRYPTOR" == gpg ]] && extension=gpg
OUTPUT_PATH="$OUTPUT_DIR/hermes-state-$TIMESTAMP.tar.$extension"
[[ ! -e "$OUTPUT_PATH" ]] || die "output already exists: $OUTPUT_PATH"

log "encryptor=$ENCRYPTOR paths=${#ARCHIVE_PATHS[@]} sqlite=${#SQLITE_PATHS[@]} output=$OUTPUT_PATH"
for path in "${ARCHIVE_PATHS[@]}"; do log "include $path"; done
log "off-host target validated kind=$OFFHOST_KIND"
if ((DRY_RUN)); then
  read_secure_known_hosts >/dev/null
  log "DRY RUN: consistent SQLite capture, archive, ciphertext verification, and off-host transfer skipped"
  log "restore verification requires an off-host decryption key and is never performed on this host"
  exit 0
fi

trap cleanup_and_restore EXIT
PINNED_KNOWN_HOSTS="$(mktemp "$(fixture_path /run/opencomputer-ops)/known-hosts.XXXXXX")"
read_secure_known_hosts > "$PINNED_KNOWN_HOSTS"
chmod 600 "$PINNED_KNOWN_HOSTS"
start_bound_ssh_transport
verify_offhost_identity
quiesce_services

mkdir -p "$OUTPUT_DIR"
tmp_path="$OUTPUT_PATH.tmp.$$"
sqlite_stage="$(mktemp -d "$OUTPUT_DIR/.sqlite-stage.XXXXXX")"
trap cleanup_and_restore EXIT

declare -a SQLITE_REL_PATHS=()
for ((db_index = 0; db_index < ${#SQLITE_PATHS[@]}; db_index++)); do
  source_db="${SQLITE_PATHS[$db_index]}"
  expected_identity="${SQLITE_IDENTITIES[$db_index]}"
  [[ "$source_db" == /* ]] || die "SQLite source path must be absolute: $source_db"
  [[ ! -L "$source_db" ]] || die "SQLite source path must not be a symlink: $source_db"
  canonical_source="$(realpath "$source_db")" || die "could not canonicalize SQLite source: $source_db"
  [[ "$canonical_source" == "$source_db" ]] || die "SQLite source path must be canonical: $source_db"
  assert_sqlite_source_identity "$source_db" "$expected_identity"
  relative_db="${source_db#/}"
  case "$relative_db" in
    ""|/*|../*|*/../*) die "unsafe SQLite archive path: $source_db" ;;
  esac
  staged_db="$sqlite_stage/sqlite-backups/$relative_db"
  mkdir -p "$(dirname "$staged_db")"
  escaped_db="${staged_db//\'/\'\'}"
  captured=0
  for attempt in 1 2 3 4; do
    rm -f -- "$staged_db"
    assert_sqlite_source_identity "$source_db" "$expected_identity"
    if sqlite3 -readonly "$source_db" <<SQL
.timeout 30000
.backup '$escaped_db'
SQL
    then
      assert_sqlite_source_identity "$source_db" "$expected_identity"
      captured=1
      break
    fi
    assert_sqlite_source_identity "$source_db" "$expected_identity"
    if ((attempt < 4)); then
      log "SQLite online backup retry attempt=$attempt database=$source_db"
      sleep "$attempt"
    else
      log "SQLite online backup terminal failure attempt=$attempt database=$source_db"
    fi
  done
  ((captured == 1)) || die "SQLite online backup failed after 4 attempts: $source_db"
  sqlite3 "$staged_db" "PRAGMA quick_check;" | grep -qx 'ok' || die "SQLite backup verification failed: $source_db"
  SQLITE_REL_PATHS+=("sqlite-backups/$relative_db")
done

exclude_live_sqlite_member() {
  local candidate="$1" database
  for database in "${SQLITE_PATHS[@]:-}"; do
    [[ -n "$database" ]] || continue
    [[ "$candidate" == "$database" || "$candidate" == "$database-wal" || "$candidate" == "$database-shm" || "$candidate" == "$database-journal" ]] && return 0
  done
  return 1
}
write_archive_source_list() {
  local destination="$1" unsorted="$1.unsorted" path member
  : > "$unsorted"
  for path in "${ARCHIVE_PATHS[@]}"; do
    if [[ -d "$path" ]]; then
      traversal_complete=0
      while IFS= read -r -d '' member; do
        if [[ -z "$member" ]]; then traversal_complete=1; break; fi
        is_ephemeral_cache_path "$member" && continue
        exclude_live_sqlite_member "$member" || printf '%s\0' "$member" >> "$unsorted"
      done < <(find "$path" \( -type d -o -type f -o -type l \) -print0 && printf '\0')
      ((traversal_complete == 1)) || die "could not traverse archive members: $path"
    elif ! is_ephemeral_cache_path "$path" && ! exclude_live_sqlite_member "$path"; then
      printf '%s\0' "$path" >> "$unsorted"
    fi
  done
  LC_ALL=C sort -zu "$unsorted" > "$destination" \
    || die "could not normalize archive source list"
  rm -f -- "$unsorted"
}
source_list="$sqlite_stage/archive-paths.null"
write_archive_source_list "$source_list"

archive_stream() {
  if ((${#SQLITE_REL_PATHS[@]} > 0)); then
    if tar --version 2>/dev/null | grep -q 'GNU tar'; then
      tar -cf - --null --no-recursion --quoting-style=escape \
        -T "$source_list" \
        --transform='s,^sqlite-backups/,,' -C "$sqlite_stage" "${SQLITE_REL_PATHS[@]}"
    else
      tar -cf - -s ',^sqlite-backups/,,' --null --no-recursion -T "$source_list" \
        -C "$sqlite_stage" "${SQLITE_REL_PATHS[@]}"
    fi
  else
    tar -cf - --null --no-recursion -T "$source_list"
  fi
}
tar_warnings="$sqlite_stage/tar-warnings.log"
validate_tar_warnings() {
  python3 - "$tar_warnings" <<'PY'
import sys
from pathlib import Path

allowed_exact = {
    "tar: Removing leading `/' from member names",
    "tar: Removing leading `/' from hard link targets",
    "tar: Removing leading '/' from member names",
    "tar: Removing leading '/' from hard link targets",
}
unexpected = []
for line in Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
    if not line or line in allowed_exact:
        continue
    unexpected.append(line)
if unexpected:
    print("unexpected tar warning: " + unexpected[0], file=sys.stderr)
    raise SystemExit(1)
PY
}
if [[ "$ENCRYPTOR" == age ]]; then
  archive_stream 2>"$tar_warnings" | age --recipient "$BACKUP_AGE_RECIPIENT" --output "$tmp_path"
  validate_tar_warnings || die "archive contained a non-transient read failure"
  head -n 1 "$tmp_path" | grep -qx 'age-encryption.org/v1' || die "age ciphertext header verification failed"
else
  archive_stream 2>"$tar_warnings" | gpg --batch --yes --encrypt --recipient "$BACKUP_GPG_RECIPIENT" --output "$tmp_path"
  validate_tar_warnings || die "archive contained a non-transient read failure"
  gpg --batch --list-packets "$tmp_path" >/dev/null || die "gpg ciphertext packet verification failed"
fi
[[ -s "$tmp_path" ]] || die "encrypted output is empty"
final_source_list="$sqlite_stage/archive-paths-final.null"
write_archive_source_list "$final_source_list"
cmp -s "$source_list" "$final_source_list" \
  || die "backup source set changed during capture; refusing incomplete archive"
chmod 600 "$tmp_path"
ln -- "$tmp_path" "$OUTPUT_PATH" || die "could not publish encrypted archive without clobbering: $OUTPUT_PATH"
rm -f -- "$tmp_path"
tmp_path=""
restore_quiesced_services || die "could not restore quiesced services after local archive publication"

rsync_transport="$sqlite_stage/rsync-ssh"
cat > "$rsync_transport" <<'SH'
#!/bin/sh
exec "$OPS_BACKUP_SSH_BIN" \
  -o BatchMode=yes -o ClearAllForwardings=yes \
  -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null \
  -o "UserKnownHostsFile=$OPS_BACKUP_KNOWN_HOSTS" \
  -o "ControlPath=$OPS_BACKUP_CONTROL_PATH" -o ProxyCommand=/bin/false "$@"
SH
chmod 700 "$rsync_transport"
export OPS_BACKUP_SSH_BIN="$SSH_BIN"
export OPS_BACKUP_KNOWN_HOSTS="$PINNED_KNOWN_HOSTS"
export OPS_BACKUP_CONTROL_PATH="$SSH_CONTROL_SOCKET"

set +e
"$TIMEOUT_BIN" --signal=TERM --kill-after=30s "${RSYNC_TIMEOUT_SECONDS}s" \
  rsync -e "$rsync_transport" -a --checksum --protect-args -- \
    "$OUTPUT_PATH" "$BACKUP_REMOTE_HOST:$BACKUP_REMOTE_PATH"
rsync_status=$?
set -e
case "$rsync_status" in
  0) ;;
  124|137) die "off-host rsync timed out after ${RSYNC_TIMEOUT_SECONDS} seconds" ;;
  *) exit "$rsync_status" ;;
esac
"$SSH_BIN" -o "ControlPath=$SSH_CONTROL_SOCKET" -O exit -- "$BACKUP_REMOTE_HOST" >/dev/null 2>&1 \
  || die "could not close pinned off-host SSH transport cleanly"
SSH_MASTER_STARTED=0

retention_unsorted="$sqlite_stage/local-archives.unsorted.null"
retention_sorted="$sqlite_stage/local-archives.sorted.null"
: > "$retention_unsorted"
traversal_complete=0
while IFS= read -r -d '' archive; do
  if [[ -z "$archive" ]]; then traversal_complete=1; break; fi
  printf '%s\0' "$archive" >> "$retention_unsorted"
done < <(
  find "$OUTPUT_DIR" -maxdepth 1 -type f \( -name 'hermes-state-*.tar.age' -o -name 'hermes-state-*.tar.gpg' \) -print0 && printf '\0'
)
((traversal_complete == 1)) || die "could not traverse local archive retention: $OUTPUT_DIR"
LC_ALL=C sort -z "$retention_unsorted" > "$retention_sorted" || die "could not sort local archive retention candidates"

declare -a LOCAL_ARCHIVES=()
while IFS= read -r -d '' archive; do
  [[ -n "$archive" ]] && LOCAL_ARCHIVES+=("$archive")
done < "$retention_sorted"
delete_count=$((${#LOCAL_ARCHIVES[@]} - LOCAL_RETENTION))
for ((i = 0; i < delete_count; i++)); do
  log "removing expired local archive ${LOCAL_ARCHIVES[$i]}"
  rm -f -- "${LOCAL_ARCHIVES[$i]}"
done

log "verified public-key ciphertext and completed off-host transfer via $OFFHOST_KIND target: $OUTPUT_PATH"
log "restore verification must run off-host with the private decryption key"
rm -rf -- "$sqlite_stage"
sqlite_stage=""
rm -f -- "$PINNED_KNOWN_HOSTS"
PINNED_KNOWN_HOSTS=""
