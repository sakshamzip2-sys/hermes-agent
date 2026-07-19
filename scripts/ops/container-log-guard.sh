#!/usr/bin/env bash
# Bound runaway Docker JSON logs before they can exhaust the root filesystem.
set -euo pipefail

LOG_ROOT="${CONTAINER_LOG_ROOT:-/var/lib/docker/containers}"
MAX_BYTES="${CONTAINER_LOG_MAX_BYTES:-262144000}"
DRY_RUN=0

while (($#)); do
  case "$1" in
    --root) LOG_ROOT="${2:?missing value for --root}"; shift 2 ;;
    --max-bytes) MAX_BYTES="${2:?missing value for --max-bytes}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) printf 'Usage: container-log-guard.sh [--root PATH] [--max-bytes N] [--dry-run]\n'; exit 0 ;;
    *) printf 'container-log-guard: unknown argument: %s\n' "$1" >&2; exit 64 ;;
  esac
done

[[ "$MAX_BYTES" =~ ^[1-9][0-9]*$ ]] || { printf 'container-log-guard: max bytes must be positive\n' >&2; exit 64; }

python3 - "$LOG_ROOT" "$MAX_BYTES" "$DRY_RUN" <<'PY'
import errno
import os
import stat
import sys

root, threshold_text, dry_run_text = sys.argv[1:]
threshold = int(threshold_text)
dry_run = dry_run_text == "1"
directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

try:
    root_fd = os.open(root, directory_flags)
except OSError as exc:
    print(f"container-log-guard: invalid log root: {exc}", file=sys.stderr)
    raise SystemExit(1)

matched = 0
try:
    with os.scandir(root_fd) as containers:
        for container in containers:
            if not container.is_dir(follow_symlinks=False):
                continue
            try:
                container_fd = os.open(container.name, directory_flags, dir_fd=root_fd)
            except OSError:
                continue
            try:
                for name in os.listdir(container_fd):
                    if not name.endswith("-json.log"):
                        continue
                    try:
                        fd = os.open(
                            name,
                            os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=container_fd,
                        )
                    except OSError as exc:
                        if exc.errno in {errno.ENOENT, errno.ELOOP}:
                            continue
                        raise
                    try:
                        metadata = os.fstat(fd)
                        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= threshold:
                            continue
                        action = "would-trim" if dry_run else "trimming"
                        path = os.path.join(root, container.name, name)
                        print(f"container-log-guard: {action} log {metadata.st_size} bytes: {path}")
                        if not dry_run:
                            os.ftruncate(fd, 0)
                        matched += 1
                    finally:
                        os.close(fd)
            finally:
                os.close(container_fd)
finally:
    os.close(root_fd)

print(f"container-log-guard: matched={matched} threshold={threshold}")
PY
