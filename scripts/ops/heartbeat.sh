#!/usr/bin/env bash
# Verify local gateway liveness before notifying an off-host dead-man switch.
set -euo pipefail

PROGRAM="heartbeat.sh"
DEFAULT_ENV_FILE="/root/ops/heartbeat.env"
ENV_FILE="${OPS_ENV_FILE:-$DEFAULT_ENV_FILE}"
ENV_FILE_WAS_EXPLICIT=0
[[ -n "${OPS_ENV_FILE:-}" ]] && ENV_FILE_WAS_EXPLICIT=1

LIVENESS_URL="${LIVENESS_URL:-http://127.0.0.1:8642/health}"
DEAD_MAN_URL="${DEAD_MAN_URL:-}"
LIVENESS_TIMEOUT_SECONDS="${LIVENESS_TIMEOUT_SECONDS:-5}"
PING_TIMEOUT_SECONDS="${PING_TIMEOUT_SECONDS:-10}"
WATCHDOG_BIN="${OPS_WATCHDOG_BIN:-/root/ops/watchdog.sh}"
WATCHDOG_ENV_FILE="${OPS_WATCHDOG_ENV_FILE:-/root/ops/watchdog.env}"

CURL_BIN="${OPS_CURL_BIN:-curl}"
PYTHON_BIN="${OPS_PYTHON_BIN:-python3}"
EXPECTED_ENV_UID="${OPS_ENV_OWNER_UID:-0}"
DRY_RUN=0

die() {
  printf '%s: %s\n' "$PROGRAM" "$1" >&2
  exit "${2:-64}"
}

usage() {
  printf 'Usage: %s [--dry-run] [--env-file PATH] [--watchdog PATH] [--watchdog-env-file PATH]\n' "$PROGRAM"
}

assign_config() {
  local key="$1" value="$2"
  case "$key" in
    LIVENESS_URL|DEAD_MAN_URL|LIVENESS_TIMEOUT_SECONDS|PING_TIMEOUT_SECONDS)
      printf -v "$key" '%s' "$value"
      ;;
    *) die "unsupported key in environment file: $key" 78 ;;
  esac
}

validate_webhook_url() {
  local label="$1" url="$2"
  if ! printf '%s' "$url" | "$PYTHON_BIN" -c '
import ipaddress
import sys
from urllib.parse import urlsplit

label = sys.argv[1]
url = sys.stdin.read()
try:
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host or parsed.scheme not in {"http", "https"} or "\r" in url or "\n" in url:
        raise ValueError
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"
    if parsed.scheme != "https" and not loopback:
        raise ValueError
except ValueError:
    print(f"{label} must use HTTPS unless its host is loopback", file=sys.stderr)
    raise SystemExit(1)
' "$label"; then
    die "$label must use HTTPS unless its host is loopback" 78
  fi
}

write_curl_url_config() {
  printf '%s' "$1" | "$PYTHON_BIN" -c '
import sys

url = sys.stdin.read()
escaped = url.replace("\\", "\\\\").replace("\"", "\\\"")
print(f"url = \"{escaped}\"")
'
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

validate_readiness_paths() {
  local watchdog_fd="$1"
  [[ "$WATCHDOG_BIN" == /* ]] || die "watchdog path must be absolute" 78
  "$PYTHON_BIN" - "$WATCHDOG_BIN" "$EXPECTED_ENV_UID" "$watchdog_fd" <<'PY' \
    || die "watchdog executable or an ancestor is unsafe" 78
import os
import stat
import sys
from pathlib import PurePath

path = PurePath(sys.argv[1])
expected_uid = int(sys.argv[2])
descriptor = int(sys.argv[3])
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
            raise ValueError
        if metadata.st_mode & 0o022 and not (
            metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
        ):
            raise ValueError
    opened = os.fstat(descriptor)
    named = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
    if (
        not stat.S_ISREG(opened.st_mode)
        or opened.st_uid != expected_uid
        or opened.st_mode & 0o022
        or not opened.st_mode & stat.S_IXUSR
        or opened.st_nlink != 1
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise ValueError
finally:
    os.close(directory_fd)
PY

  [[ "$WATCHDOG_ENV_FILE" == /* ]] || die "watchdog environment-file path must be absolute" 78
  secure_owner_only_file_contents "$WATCHDOG_ENV_FILE" "$EXPECTED_ENV_UID" >/dev/null 2>&1 \
    || die "watchdog environment file is missing, unsafe, or unreadable" 78
}

while (( $# > 0 )); do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --env-file)
      [[ $# -ge 2 && -n "$2" ]] || die "--env-file requires a path"
      ENV_FILE="$2"; ENV_FILE_WAS_EXPLICIT=1; shift 2
      ;;
    --watchdog)
      [[ $# -ge 2 && -n "$2" ]] || die "--watchdog requires a path"
      WATCHDOG_BIN="$2"; shift 2
      ;;
    --watchdog-env-file)
      [[ $# -ge 2 && -n "$2" ]] || die "--watchdog-env-file requires a path"
      WATCHDOG_ENV_FILE="$2"; shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

load_env_file
[[ "$LIVENESS_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || die "LIVENESS_TIMEOUT_SECONDS must be a positive integer" 78
[[ "$PING_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || die "PING_TIMEOUT_SECONDS must be a positive integer" 78
case "$LIVENESS_URL" in
  http://127.0.0.1/*|http://127.0.0.1:*/*|http://localhost/*|http://localhost:*/*|http://\[::1\]/*|http://\[::1\]:*/*) ;;
  *) die "LIVENESS_URL must use HTTP on a loopback host" 78 ;;
esac
[[ -n "$DEAD_MAN_URL" ]] || die "DEAD_MAN_URL must be configured" 78
validate_webhook_url "DEAD_MAN_URL" "$DEAD_MAN_URL"

if (( DRY_RUN == 1 )); then
  printf '%s: dry-run configuration valid; no network requests made\n' "$PROGRAM"
  exit 0
fi

exec 8<"$WATCHDOG_BIN" || die "cannot open watchdog executable" 78
validate_readiness_paths 8

liveness_json="$($CURL_BIN --disable --fail --silent --show-error --max-time "$LIVENESS_TIMEOUT_SECONDS" \
  --proxy '' --proto '=http' --proto-redir '=http' --max-redirs 0 "$LIVENESS_URL")" \
  || die "local liveness request failed; dead-man switch not notified" 1

if ! "$PYTHON_BIN" -c '
import json, sys
try:
    data = json.load(sys.stdin)
    ok = isinstance(data, dict) and data.get("status") == "ok"
except Exception:
    ok = False
raise SystemExit(0 if ok else 1)
' <<<"$liveness_json"; then
  die "local liveness response did not contain status=ok; dead-man switch not notified" 1
fi

if ! /bin/bash /dev/fd/8 --readiness --env-file "$WATCHDOG_ENV_FILE"; then
  die "deep operational readiness failed; dead-man switch not notified" 1
fi
exec 8<&-

if ! write_curl_url_config "$DEAD_MAN_URL" | \
  "$CURL_BIN" --disable --fail --silent --show-error --max-time "$PING_TIMEOUT_SECONDS" \
    --proxy '' --proto '=https,http' --proto-redir '=https,http' --max-redirs 0 --output /dev/null --config -; then
  die "dead-man notification failed" 2
fi

printf '%s: local liveness and deep operational readiness verified; dead-man switch notified\n' "$PROGRAM"
