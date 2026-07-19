#!/usr/bin/env bash
# Create a Hetzner snapshot and safely enforce bounded retention.
set -euo pipefail

ENV_FILE="/etc/opencomputer/hetzner-snapshot.env"
FIXTURE_ROOT=""
DRY_RUN=0
EXECUTE_RETENTION=0
RETENTION=""
SERVER=""
PREFIX=""
PROJECT_SCOPE=""
COST_AUTHORIZATION_FILE=""
EUR_PER_GB_MONTH=""
RECEIPT_FILE=""
WAIT_SECONDS=""
POLL_SECONDS=""
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
NOW_EPOCH="${OPS_NOW_EPOCH:-}"
ORIGINAL_ARGS=("$@")

usage() {
  cat <<'EOF'
Usage: snapshot-hetzner.sh [options]
  --env-file PATH       Root-owned mode-600 token/config file
  --server NAME_OR_ID   Server override
  --prefix TEXT         Snapshot description prefix override
  --retention N         Snapshots to retain (must be 3)
  --cost-authorization-file PATH
                        Scoped, expiring authorization required before paid creation
  --execute-retention   Required for every non-dry-run paid snapshot creation
  --execute             Alias for --execute-retention
  --timestamp VALUE     Stable snapshot timestamp
  --fixture-root PATH   Permit fixture-owned config; test use only
  --dry-run             Print create/list/retention plan without calling hcloud
EOF
}

die() { printf 'snapshot-hetzner: ERROR: %s\n' "$*" >&2; exit 1; }
log() { printf 'snapshot-hetzner: %s\n' "$*"; }

while (($#)); do
  case "$1" in
    --env-file) ENV_FILE="${2:?missing value for --env-file}"; shift 2 ;;
    --server) SERVER="${2:?missing value for --server}"; shift 2 ;;
    --prefix) PREFIX="${2:?missing value for --prefix}"; shift 2 ;;
    --retention) RETENTION="${2:?missing value for --retention}"; shift 2 ;;
    --cost-authorization-file) COST_AUTHORIZATION_FILE="${2:?missing value for --cost-authorization-file}"; shift 2 ;;
    --timestamp) TIMESTAMP="${2:?missing value for --timestamp}"; shift 2 ;;
    --fixture-root) FIXTURE_ROOT="${2:?missing value for --fixture-root}"; shift 2 ;;
    --execute-retention|--execute) EXECUTE_RETENTION=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

file_uid() { stat -c '%u' "$1" 2>/dev/null || stat -f '%u' "$1"; }
file_mode() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"; }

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
    key="${line%%=*}"; value="${line#*=}"
    key="${key//[[:space:]]/}"
    value="${value#${value%%[![:space:]]*}}"; value="${value%${value##*[![:space:]]}}"
    if [[ "$value" == \"*\" && "$value" == *\" ]]; then value="${value:1:${#value}-2}"; fi
    if [[ "$value" == \'*\' && "$value" == *\' ]]; then value="${value:1:${#value}-2}"; fi
    case "$key" in
      HCLOUD_TOKEN|HETZNER_SERVER|HETZNER_PROJECT_SCOPE|HETZNER_SNAPSHOT_PREFIX|HETZNER_SNAPSHOT_RETENTION|HETZNER_SNAPSHOT_COST_AUTHORIZATION_FILE|HETZNER_SNAPSHOT_EUR_PER_GB_MONTH|HETZNER_SNAPSHOT_RECEIPT_FILE|HETZNER_SNAPSHOT_WAIT_SECONDS|HETZNER_SNAPSHOT_POLL_SECONDS)
        printf -v "$key" '%s' "$value"
        ;;
      *) die "unsupported config key: $key" ;;
    esac
  done <<< "$config_contents"
}

fixture_path() {
  if [[ -n "$FIXTURE_ROOT" ]]; then printf '%s%s\n' "$FIXTURE_ROOT" "$1"; else printf '%s\n' "$1"; fi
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
            print("snapshot-hetzner: ERROR: another backup or snapshot operation is already running", file=sys.stderr)
            raise SystemExit(1)
        os.set_inheritable(descriptor, True)
        environment = os.environ.copy()
        environment["OPENCOMPUTER_OPS_LOCK_FD"] = str(descriptor)
        os.execve("/bin/bash", ["bash", script, *arguments], environment)
    finally:
        os.close(directory_fd)
except (OSError, ValueError) as error:
    print(f"snapshot-hetzner: ERROR: could not secure host-wide operation lock: {error}", file=sys.stderr)
    raise SystemExit(1)
PY
}

verify_cost_authorization() {
  local expected_uid
  [[ -n "$COST_AUTHORIZATION_FILE" ]] || die "paid snapshot creation requires HETZNER_SNAPSHOT_COST_AUTHORIZATION_FILE"
  [[ "$COST_AUTHORIZATION_FILE" == /* ]] || die "cost authorization file path must be absolute"
  expected_uid=0
  [[ -n "$FIXTURE_ROOT" ]] && expected_uid="$(id -u)"

  if ! /usr/bin/python3 -I - "$COST_AUTHORIZATION_FILE" "$expected_uid" 2>/dev/null <<'PY' | \
    AUTH_SERVER_ID="$server_id" AUTH_SERVER_DISK_GB="$server_disk_gb" \
      AUTH_RETENTION="$RETENTION" AUTH_PREFIX="$PREFIX" AUTH_EUR_PER_GB_MONTH="$EUR_PER_GB_MONTH" \
      AUTH_PROJECT_SCOPE="$PROJECT_SCOPE" AUTH_NOW_EPOCH="$NOW_EPOCH" \
      /usr/bin/python3 -I -c '
import datetime
import decimal
import os
import re
import sys

values = {}
for raw in sys.stdin:
    raw = raw.rstrip("\r\n")
    if not raw or raw.startswith("#"):
        continue
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*=[^\x00-\x1f]*", raw):
        raise SystemExit(1)
    key, value = raw.split("=", 1)
    if key in values:
        raise SystemExit(1)
    values[key] = value
required = {
    "VERSION", "SERVER_ID", "RETENTION", "PREFIX", "PROJECT_SCOPE",
    "MAX_MONTHLY_EUR", "EUR_PER_GB_MONTH", "EXPIRES_AT",
}
if set(values) != required:
    raise SystemExit(1)
if values["VERSION"] != "1" or values["SERVER_ID"] != os.environ["AUTH_SERVER_ID"]:
    raise SystemExit(1)
if values["RETENTION"] != os.environ["AUTH_RETENTION"] or values["PREFIX"] != os.environ["AUTH_PREFIX"]:
    raise SystemExit(1)
if values["PROJECT_SCOPE"] != os.environ["AUTH_PROJECT_SCOPE"] or values["MAX_MONTHLY_EUR"] != "4.95":
    raise SystemExit(1)
if values["EUR_PER_GB_MONTH"] != os.environ["AUTH_EUR_PER_GB_MONTH"]:
    raise SystemExit(1)
try:
    expiry = datetime.datetime.fromisoformat(values["EXPIRES_AT"].replace("Z", "+00:00"))
    if expiry.tzinfo is None or expiry.utcoffset() != datetime.timedelta(0):
        raise ValueError
    now = int(os.environ["AUTH_NOW_EPOCH"] or datetime.datetime.now(datetime.timezone.utc).timestamp())
except (TypeError, ValueError):
    raise SystemExit(1)
if int(expiry.timestamp()) <= now or int(expiry.timestamp()) > now + 31 * 86400:
    raise SystemExit(1)
try:
    disk_gb = decimal.Decimal(os.environ["AUTH_SERVER_DISK_GB"])
    retention = decimal.Decimal(os.environ["AUTH_RETENTION"]) + 1
    rate = decimal.Decimal(values["EUR_PER_GB_MONTH"])
    ceiling = decimal.Decimal(values["MAX_MONTHLY_EUR"])
except decimal.InvalidOperation:
    raise SystemExit(1)
if disk_gb <= 0 or rate <= 0 or disk_gb * retention * rate > ceiling:
    raise SystemExit(1)
'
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
            or stat.S_IMODE(metadata.st_mode) not in {0o400, 0o600}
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
  then
    die "cost authorization is invalid, expired, unsafe, or does not match this operation"
  fi
}

write_operation_receipt() {
  local status="$1" description="$2" image_id="$3" expected_uid
  expected_uid=0
  [[ -n "$FIXTURE_ROOT" ]] && expected_uid="$(id -u)"
  local write_chunk=""
  [[ -n "$FIXTURE_ROOT" ]] && write_chunk="${OPS_SNAPSHOT_TEST_WRITE_CHUNK:-}"
  if ! RECEIPT_STATUS="$status" RECEIPT_DESCRIPTION="$description" RECEIPT_IMAGE_ID="$image_id" \
    RECEIPT_SERVER_ID="$server_id" RECEIPT_PREFIX="$PREFIX" RECEIPT_PROJECT="$PROJECT_SCOPE" \
    RECEIPT_NOW_EPOCH="${NOW_EPOCH:-$(date +%s)}" RECEIPT_WRITE_CHUNK="$write_chunk" \
    python3 - "$RECEIPT_FILE" "$expected_uid" <<'PY'
import json
import os
import stat
import sys

path, expected_uid = sys.argv[1], int(sys.argv[2])
directory = os.path.dirname(path)
try:
    os.makedirs(directory, mode=0o700, exist_ok=True)
    directory_stat = os.stat(directory, follow_symlinks=False)
    if not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_uid != expected_uid:
        raise ValueError
    if stat.S_IMODE(directory_stat.st_mode) != 0o700:
        raise ValueError
    payload = {
        "version": 3,
        "status": os.environ["RECEIPT_STATUS"],
        "server_id": int(os.environ["RECEIPT_SERVER_ID"]),
        "prefix": os.environ["RECEIPT_PREFIX"],
        "project_scope": os.environ["RECEIPT_PROJECT"],
        "description": os.environ["RECEIPT_DESCRIPTION"],
        "image_id": int(os.environ["RECEIPT_IMAGE_ID"]) if os.environ["RECEIPT_IMAGE_ID"] else None,
        "written_at_epoch": int(os.environ["RECEIPT_NOW_EPOCH"]),
    }
    temporary = path + ".tmp." + str(os.getpid())
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode()
        configured_chunk = os.environ.get("RECEIPT_WRITE_CHUNK")
        chunk_size = len(data)
        if configured_chunk:
            chunk_size = int(configured_chunk)
            if chunk_size <= 0:
                raise ValueError
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view[:chunk_size])
            if written <= 0:
                raise OSError("short snapshot receipt write")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)
    os.chmod(path, 0o600, follow_symlinks=False)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
except (OSError, ValueError):
    try:
        os.unlink(temporary)
    except (NameError, OSError):
        pass
    raise SystemExit(1)
PY
  then
    die "could not persist snapshot operation receipt"
  fi
}

load_operation_receipt() {
  local expected_uid
  [[ -e "$RECEIPT_FILE" || -L "$RECEIPT_FILE" ]] || return 1
  expected_uid=0
  [[ -n "$FIXTURE_ROOT" ]] && expected_uid="$(id -u)"
  python3 - "$RECEIPT_FILE" "$expected_uid" "$server_id" "$PREFIX" "$PROJECT_SCOPE" <<'PY'
import json
import os
import stat
import sys

path, expected_uid, server_id, prefix, project = sys.argv[1:]
metadata = os.stat(path, follow_symlinks=False)
if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != int(expected_uid):
    raise SystemExit(2)
if stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1:
    raise SystemExit(2)
descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
try:
    opened = os.fstat(descriptor)
    if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
        raise SystemExit(2)
    with os.fdopen(descriptor, encoding="utf-8") as handle:
        value = json.load(handle)
        descriptor = -1
finally:
    if descriptor >= 0:
        os.close(descriptor)
if set(value) != {"version", "status", "server_id", "prefix", "project_scope", "description", "image_id", "written_at_epoch"}:
    raise SystemExit(2)
if value["version"] not in {2, 3} or value["server_id"] != int(server_id) or value["prefix"] != prefix or value["project_scope"] != project:
    raise SystemExit(2)
status = value["status"]
if value["version"] == 2 and status == "available":
    status = "available-but-unpruned"
if status not in {"prepared", "submitted", "available-but-unpruned", "complete"}:
    raise SystemExit(2)
description = value["description"]
if not isinstance(description, str) or not description or not isinstance(value["written_at_epoch"], int):
    raise SystemExit(2)
image_id = value["image_id"]
if status in {"prepared", "submitted"}:
    if image_id is not None:
        raise SystemExit(2)
    image_id = ""
elif not isinstance(image_id, int) or image_id <= 0:
    raise SystemExit(2)
print(f"{status}\t{description}\t{image_id}")
PY
}

operation_snapshot_state() {
  SNAPSHOT_JSON="$1" SNAPSHOT_PREFIX="$PREFIX" SNAPSHOT_SERVER_ID="$server_id" \
    SNAPSHOT_DESCRIPTION="$2" python3 - <<'PY'
import json
import os

items = json.loads(os.environ["SNAPSHOT_JSON"])
matches = []
for item in items:
    labels = item.get("labels") or {}
    created_from = item.get("created_from") or {}
    if (
        labels.get("opencomputer-managed") == "true"
        and labels.get("opencomputer-server-id") == os.environ["SNAPSHOT_SERVER_ID"]
        and labels.get("opencomputer-snapshot-prefix") == os.environ["SNAPSHOT_PREFIX"]
        and created_from.get("id") == int(os.environ["SNAPSHOT_SERVER_ID"])
        and str(item.get("description") or "") == os.environ["SNAPSHOT_DESCRIPTION"]
    ):
        matches.append(item)
if len(matches) != 1:
    print(f"{len(matches)}\t\t")
else:
    item = matches[0]
    print(f"1\t{item.get('id', '')}\t{item.get('status', '')}")
PY
}

wait_for_snapshot_available() {
  local description="$1" deadline state count image_id status
  deadline=$(( $(date +%s) + WAIT_SECONDS ))
  while :; do
    state="$(operation_snapshot_state "$(hcloud image list --type snapshot --output json)" "$description")" \
      || die "could not inspect snapshot operation status"
    IFS=$'\t' read -r count image_id status <<EOF
$state
EOF
    [[ "$count" == 1 && "$image_id" =~ ^[1-9][0-9]*$ ]] \
      || die "snapshot operation is unresolved; refusing another paid call"
    case "$status" in
      available) printf '%s\n' "$image_id"; return 0 ;;
      creating)
        (( $(date +%s) < deadline )) \
          || die "snapshot remained creating beyond the bounded wait; receipt preserved for retry"
        sleep "$POLL_SECONDS"
        ;;
      error) die "snapshot entered error status; receipt preserved for operator reconciliation" ;;
      *) die "snapshot returned an invalid status; receipt preserved for operator reconciliation" ;;
    esac
  done
}

owned_snapshot_rows() {
  SNAPSHOT_JSON="$1" SNAPSHOT_PREFIX="$PREFIX" SNAPSHOT_SERVER_ID="$server_id" python3 - <<'PY'
import json
import os

items = json.loads(os.environ["SNAPSHOT_JSON"])
prefix = os.environ["SNAPSHOT_PREFIX"]
server_id = int(os.environ["SNAPSHOT_SERVER_ID"])
rows = []
for item in items:
    description = str(item.get("description") or "")
    labels = item.get("labels") or {}
    created_from = item.get("created_from") or {}
    exact_owner = (
        labels.get("opencomputer-managed") == "true"
        and labels.get("opencomputer-server-id") == str(server_id)
        and labels.get("opencomputer-snapshot-prefix") == prefix
        and created_from.get("id") == server_id
    )
    if exact_owner:
        image_id = item.get("id")
        if not isinstance(image_id, int) or image_id <= 0:
            raise ValueError("snapshot id is missing")
        rows.append((str(item.get("created") or ""), str(image_id), description))
for created, image_id, description in sorted(rows):
    print(f"{image_id}\t{created}\t{description}")
PY
}

finalize_available_snapshot() {
  local description="$1" replacement_id="$2" post_create_json post_create_rows_text row
  local post_create_count delete_count deleted_count image_id operation_state
  local operation_count operation_image_id operation_status final_snapshot_json final_verification
  local final_owned_count final_description_matches final_available_matches final_image_id expected_final_count
  local -a post_create_rows=()

  post_create_json="$(hcloud image list --type snapshot --output json)"
  post_create_rows_text="$(owned_snapshot_rows "$post_create_json")" \
    || die "could not verify snapshots before post-create retention"
  while IFS= read -r row; do
    [[ -n "$row" ]] && post_create_rows+=("$row")
  done < <(printf '%s\n' "$post_create_rows_text")
  post_create_count=${#post_create_rows[@]}
  ((post_create_count >= 1 && post_create_count <= RETENTION + 1)) \
    || die "post-create recovery found an unsafe snapshot count: $post_create_count"

  operation_state="$(operation_snapshot_state "$post_create_json" "$description")" \
    || die "could not verify replacement snapshot before retention"
  IFS=$'\t' read -r operation_count operation_image_id operation_status <<EOF
$operation_state
EOF
  [[ "$operation_count" == 1 && "$operation_image_id" == "$replacement_id" && "$operation_status" == "available" ]] \
    || die "replacement snapshot is not uniquely available; refusing retention pruning"

  write_operation_receipt "available-but-unpruned" "$description" "$replacement_id"
  delete_count=$((post_create_count > RETENTION ? post_create_count - RETENTION : 0))
  deleted_count=0
  for row in "${post_create_rows[@]:-}"; do
    [[ -n "$row" ]] || continue
    image_id="${row%%$'\t'*}"
    [[ "$image_id" != "$replacement_id" ]] || continue
    if ((deleted_count < delete_count)); then
      log "deleting expired snapshot id=$image_id after replacement became available"
      hcloud image delete "$image_id"
      deleted_count=$((deleted_count + 1))
    fi
  done
  ((deleted_count == delete_count)) \
    || die "post-create retention could not select enough old snapshots without deleting the replacement"

  final_snapshot_json="$(hcloud image list --type snapshot --output json)"
  final_verification="$(FINAL_SNAPSHOT_JSON="$final_snapshot_json" SNAPSHOT_PREFIX="$PREFIX" SNAPSHOT_SERVER_ID="$server_id" SNAPSHOT_DESCRIPTION="$description" python3 - <<'PY'
import json
import os

items = json.loads(os.environ["FINAL_SNAPSHOT_JSON"])
prefix = os.environ["SNAPSHOT_PREFIX"]
server_id = int(os.environ["SNAPSHOT_SERVER_ID"])
description = os.environ["SNAPSHOT_DESCRIPTION"]
count = 0
description_matches = 0
available_matches = 0
matching_id = None
for item in items:
    labels = item.get("labels") or {}
    created_from = item.get("created_from") or {}
    if (
        labels.get("opencomputer-managed") == "true"
        and labels.get("opencomputer-server-id") == str(server_id)
        and labels.get("opencomputer-snapshot-prefix") == prefix
        and created_from.get("id") == server_id
    ):
        count += 1
        if str(item.get("description") or "") == description:
            description_matches += 1
            if item.get("status") == "available":
                available_matches += 1
                matching_id = item.get("id")
print(f"{count}\t{description_matches}\t{available_matches}\t{matching_id or ''}")
PY
  )" || die "could not verify hcloud snapshot retention"
  IFS=$'\t' read -r final_owned_count final_description_matches final_available_matches final_image_id <<EOF
$final_verification
EOF
  [[ "$final_owned_count" =~ ^[0-9]+$ && "$final_description_matches" =~ ^[0-9]+$ && "$final_available_matches" =~ ^[0-9]+$ ]] \
    || die "verified snapshot result is invalid"
  expected_final_count=$post_create_count
  ((expected_final_count > RETENTION)) && expected_final_count=$RETENTION
  ((final_owned_count == expected_final_count && final_owned_count <= RETENTION)) \
    || die "retention enforcement failed: expected exactly $expected_final_count matching snapshots, found $final_owned_count"
  ((final_description_matches == 1 && final_available_matches == 1)) \
    || die "snapshot creation verification failed: replacement snapshot is not uniquely available"
  [[ "$final_image_id" == "$replacement_id" ]] \
    || die "snapshot creation verification failed: durable receipt image id does not match"
  write_operation_receipt "complete" "$description" "$replacement_id"
  log "verified snapshot id=$replacement_id and enforced exact retention setting=$RETENTION"
}

load_config
: "${HCLOUD_TOKEN:?HCLOUD_TOKEN is required in the config file}"
SERVER="${SERVER:-${HETZNER_SERVER:-}}"
PREFIX="${PREFIX:-${HETZNER_SNAPSHOT_PREFIX:-opencomputer}}"
PROJECT_SCOPE="${HETZNER_PROJECT_SCOPE:-}"
RETENTION="${RETENTION:-${HETZNER_SNAPSHOT_RETENTION:-3}}"
COST_AUTHORIZATION_FILE="${COST_AUTHORIZATION_FILE:-${HETZNER_SNAPSHOT_COST_AUTHORIZATION_FILE:-}}"
EUR_PER_GB_MONTH="${HETZNER_SNAPSHOT_EUR_PER_GB_MONTH:-}"
RECEIPT_FILE="${HETZNER_SNAPSHOT_RECEIPT_FILE:-$(fixture_path /var/lib/opencomputer-snapshot/operation.json)}"
WAIT_SECONDS="${HETZNER_SNAPSHOT_WAIT_SECONDS:-600}"
POLL_SECONDS="${HETZNER_SNAPSHOT_POLL_SECONDS:-5}"
[[ -n "$SERVER" ]] || die "server must be set with --server or HETZNER_SERVER"
[[ "$PROJECT_SCOPE" =~ ^[A-Za-z0-9._-]+$ ]] || die "HETZNER_PROJECT_SCOPE must be a stable project identifier"
[[ "$RETENTION" =~ ^[0-9]+$ ]] || die "retention must be a non-negative integer"
RETENTION=$((10#$RETENTION))
((RETENTION == 3)) || die "snapshot retention must be exactly 3"
[[ "$TIMESTAMP" =~ ^[A-Za-z0-9._-]+$ ]] || die "timestamp contains unsafe characters"
[[ "$PREFIX" =~ ^[A-Za-z0-9._-]+$ ]] || die "prefix contains unsafe characters"
[[ "$WAIT_SECONDS" =~ ^[0-9]+$ && "$POLL_SECONDS" =~ ^[0-9]+$ ]] || die "snapshot wait settings must be non-negative integers"
WAIT_SECONDS=$((10#$WAIT_SECONDS))
POLL_SECONDS=$((10#$POLL_SECONDS))
((WAIT_SECONDS <= 840 && POLL_SECONDS <= 60)) || die "snapshot wait settings exceed service bounds"
[[ "$RECEIPT_FILE" == /* ]] || die "snapshot receipt path must be absolute"
[[ "$EUR_PER_GB_MONTH" =~ ^[0-9]+([.][0-9]{1,6})?$ ]] \
  || die "HETZNER_SNAPSHOT_EUR_PER_GB_MONTH must be a positive decimal"
DESCRIPTION="$PREFIX-$TIMESTAMP"
OWNER_LABEL="opencomputer-server-id"
MANAGED_LABEL="opencomputer-managed"
PREFIX_LABEL="opencomputer-snapshot-prefix"

if ((DRY_RUN)); then
  log "DRY RUN: would create snapshot '$DESCRIPTION' for server '$SERVER'"
  log "DRY RUN: would resolve the immutable server ID, label ownership, and retain $RETENTION exact-owner snapshots"
  log "DRY RUN: paid snapshot creation still requires the separate cost authorization sentinel"
  if ((EXECUTE_RETENTION)); then log "DRY RUN: retention enforcement was authorized but is skipped"; else log "DRY RUN: a live run would require --execute-retention before paid creation"; fi
  exit 0
fi

((EXECUTE_RETENTION == 1)) || die "paid snapshot creation requires --execute-retention so retention=3 is enforced"
acquire_operations_lock
command -v hcloud >/dev/null 2>&1 || die "hcloud is required"
export HCLOUD_TOKEN
server_json="$(hcloud server describe "$SERVER" --output json)"
server_identity="$(SERVER_JSON="$server_json" python3 - <<'PY'
import json
import os

value = json.loads(os.environ["SERVER_JSON"])
server_id = value.get("id")
disk_gb = value.get("primary_disk_size")
if not isinstance(server_id, int) or server_id <= 0 or not isinstance(disk_gb, (int, float)) or disk_gb <= 0:
    raise ValueError("server id or primary disk size is missing")
print(f"{server_id}\t{disk_gb}")
PY
)" || die "could not resolve immutable hcloud server id"
IFS=$'\t' read -r server_id server_disk_gb <<EOF
$server_identity
EOF
[[ "$server_id" =~ ^[1-9][0-9]*$ ]] || die "resolved server id is invalid"

set +e
pending_receipt="$(load_operation_receipt)"
receipt_status=$?
set -e
case "$receipt_status" in
  0)
    IFS=$'\t' read -r pending_phase pending_description pending_image_id <<EOF
$pending_receipt
EOF
    if [[ "$pending_phase" == "complete" ]]; then
      if [[ "$pending_description" == "$DESCRIPTION" ]]; then
        finalize_available_snapshot "$pending_description" "$pending_image_id"
        log "snapshot operation was already complete; no paid call was made"
        exit 0
      fi
      log "prior completed receipt belongs to an older snapshot; starting a new operation"
    elif [[ "$pending_phase" == "available-but-unpruned" ]]; then
      DESCRIPTION="$pending_description"
      finalize_available_snapshot "$pending_description" "$pending_image_id"
      log "reconciled available snapshot and completed retention without another paid call"
      exit 0
    else
      DESCRIPTION="$pending_description"
      pending_state="$(operation_snapshot_state "$(hcloud image list --type snapshot --output json)" "$pending_description")" \
        || die "could not inspect prior snapshot operation"
      IFS=$'\t' read -r pending_count _pending_image_id _pending_status <<EOF
$pending_state
EOF
      if [[ "$pending_count" == 1 ]]; then
        reconciled_image_id="$(wait_for_snapshot_available "$pending_description")"
        write_operation_receipt "available-but-unpruned" "$pending_description" "$reconciled_image_id"
        finalize_available_snapshot "$pending_description" "$reconciled_image_id"
        log "reconciled prior snapshot operation id=$reconciled_image_id without another paid call"
        exit 0
      fi
      [[ "$pending_count" == 0 ]] || die "prior snapshot operation is ambiguous"
      [[ "$pending_phase" == "prepared" ]] \
        || die "submitted snapshot is absent; refusing an ambiguous paid retry"
      log "retrying a prepared operation that was durably recorded before submission"
    fi
    ;;
  1) ;;
  *) die "snapshot operation receipt is unsafe or invalid" ;;
esac

verify_cost_authorization

snapshot_json="$(hcloud image list --type snapshot --output json)"
snapshot_rows_text="$(owned_snapshot_rows "$snapshot_json")" \
  || die "could not parse hcloud snapshot list before paid creation"
declare -a SNAPSHOT_ROWS=()
while IFS= read -r row; do
  [[ -n "$row" ]] && SNAPSHOT_ROWS+=("$row")
done < <(printf '%s\n' "$snapshot_rows_text")

log "snapshots before create (${#SNAPSHOT_ROWS[@]} matching):"
if ((${#SNAPSHOT_ROWS[@]} > 0)); then
  for row in "${SNAPSHOT_ROWS[@]}"; do log "  $row"; done
fi

for row in "${SNAPSHOT_ROWS[@]:-}"; do
  [[ -n "$row" ]] || continue
  row_description="${row#*$'\t'}"
  row_description="${row_description#*$'\t'}"
  [[ "$row_description" != "$DESCRIPTION" ]] \
    || die "refusing paid creation because snapshot description already exists: $DESCRIPTION"
done

observed_count=${#SNAPSHOT_ROWS[@]}
pre_create_limit=$RETENTION
delete_count=$((observed_count > pre_create_limit ? observed_count - pre_create_limit : 0))

for ((i = 0; i < delete_count; i++)); do
  image_id="${SNAPSHOT_ROWS[$i]%%$'\t'*}"
  log "deleting expired snapshot id=$image_id"
  hcloud image delete "$image_id"
done
if ((delete_count == 0)); then
  log "pre-create safety ceiling satisfied; no excess snapshots to delete"
fi

pre_create_json="$(hcloud image list --type snapshot --output json)"
pre_create_rows_text="$(owned_snapshot_rows "$pre_create_json")" \
  || die "could not verify hcloud retention before paid creation"
declare -a PRE_CREATE_ROWS=()
while IFS= read -r row; do
  [[ -n "$row" ]] && PRE_CREATE_ROWS+=("$row")
done < <(printf '%s\n' "$pre_create_rows_text")
pre_create_count=${#PRE_CREATE_ROWS[@]}
((pre_create_count <= pre_create_limit)) \
  || die "pre-create retention failed: expected at most $pre_create_limit matching snapshots, found $pre_create_count"
for row in "${PRE_CREATE_ROWS[@]:-}"; do
  [[ -n "$row" ]] || continue
  row_description="${row#*$'\t'}"
  row_description="${row_description#*$'\t'}"
  [[ "$row_description" != "$DESCRIPTION" ]] \
    || die "refusing paid creation because snapshot description already exists: $DESCRIPTION"
done

write_operation_receipt "prepared" "$DESCRIPTION" ""
write_operation_receipt "submitted" "$DESCRIPTION" ""
hcloud server create-image "$server_id" --type snapshot --description "$DESCRIPTION" \
  --label "$MANAGED_LABEL=true" \
  --label "$OWNER_LABEL=$server_id" \
  --label "$PREFIX_LABEL=$PREFIX" >/dev/null
created_image_id="$(wait_for_snapshot_available "$DESCRIPTION")"
write_operation_receipt "available-but-unpruned" "$DESCRIPTION" "$created_image_id"
if [[ "${OPS_SNAPSHOT_TEST_CRASH_AFTER_AVAILABLE_RECEIPT:-0}" == 1 ]]; then
  kill -KILL "$$"
fi
finalize_available_snapshot "$DESCRIPTION" "$created_image_id"
