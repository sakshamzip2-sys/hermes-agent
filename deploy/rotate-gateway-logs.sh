#!/bin/bash
# Size-based rotation for the local launchd gateway logs.
#
# launchd's StandardOutPath/StandardErrorPath fds are opened O_APPEND and are
# held open for the daemon's lifetime, so plain logrotate-style rename+reopen
# never releases the old file. Copy-then-truncate is the safe pattern here:
# the writer keeps its fd and O_APPEND makes the next write land at the new
# EOF (no sparse gap). gateway.err.log was observed at 191MB unrotated
# (2026-07-06), eroding the disk headroom freed in the 2026-07-05 session.
#
# Install (plist in this directory):
#   cp deploy/daemons/ai.opencomputer.log-rotate.plist ~/Library/LaunchAgents/
#   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ai.opencomputer.log-rotate.plist

set -u

LOG_DIR="$HOME/Library/Logs/opencomputer"
MAX_BYTES=$((50 * 1024 * 1024))   # rotate anything over 50MB
KEEP=3                            # compressed archives kept per log

[ -d "$LOG_DIR" ] || exit 0

for f in "$LOG_DIR"/*.log; do
  [ -f "$f" ] || continue
  size=$(stat -f%z "$f" 2>/dev/null || echo 0)
  [ "$size" -gt "$MAX_BYTES" ] || continue

  for ((i = KEEP - 1; i >= 1; i--)); do
    [ -f "$f.$i.gz" ] && mv "$f.$i.gz" "$f.$((i + 1)).gz"
  done
  # gzip straight from the live file, then truncate. A line written between
  # the two steps can be lost; these are diagnostic logs, that's acceptable.
  gzip -c "$f" > "$f.1.gz" && : > "$f"
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] rotated $(basename "$f") ($size bytes)"
done
