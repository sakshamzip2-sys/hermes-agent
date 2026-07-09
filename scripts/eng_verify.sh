#!/usr/bin/env bash
# eng_verify.sh — the engineering pipeline's DETERMINISTIC acceptance gate.
#
# This is the model-independent truth the eval stage (eng-eval) re-runs itself, and the
# pre_verify hook the engineering profile fires on a coordinator self-edit. It does NOT
# trust any worker's self-report. It enforces three things and exits non-zero on any:
#
#   1. Test-tamper guard (the oc_orchestrator/verify.py doctrine): if the change weakened
#      or deleted a test (fewer `def test_`/`async def test_` or fewer `assert` in a
#      changed test file, or a deleted test file), that is an automatic REJECT.
#   2. Targeted tests: the changed test files run green via scripts/run_tests.sh (the
#      canonical entry; never the full suite, never bare pytest).
#   3. Changed-path lint: `ruff check` scoped to the changed Python paths only — NEVER a
#      bare `ruff check .` (the repo has ~1300 pre-existing PLW1514 errors in vendored
#      packs that would false-fail a naive gate; see docs/capabilities-report.md section 5).
#
# Modes:
#   --changed-paths-only        Diff the working tree against HEAD (used by the pre_verify hook).
#   --base <ref> --head <ref>   Diff two refs (used by eng-eval on the build branch).
#   --spec <path>               Optional: name the SPEC.md for the log (acceptance commands
#                               are run by the eval worker itself; this gate is the
#                               deterministic core).
#
# Exit: 0 = gate PASS. Non-zero = gate FAIL (with a reason on stderr).
set -euo pipefail

BASE=""
HEAD_REF="HEAD"
WORKING_TREE=0
SPEC=""
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

while [ $# -gt 0 ]; do
  case "$1" in
    --changed-paths-only) WORKING_TREE=1; shift ;;
    --base) BASE="${2:-}"; shift 2 ;;
    --head) HEAD_REF="${2:-HEAD}"; shift 2 ;;
    --spec) SPEC="${2:-}"; shift 2 ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "eng_verify.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

# Resolve repo root (git first, else the script's parent-of-scripts dir).
if REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)"; then :; else
  REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
fi
cd "$REPO_ROOT"

if ! command -v git >/dev/null 2>&1 || [ ! -d .git ]; then
  echo "eng_verify.sh: not a git repo at $REPO_ROOT — cannot compute a change set" >&2
  exit 65
fi

# --- Compute the changed file set -------------------------------------------------
if [ "$WORKING_TREE" -eq 1 ]; then
  # Working tree vs HEAD: tracked changes + staged + untracked.
  CHANGED="$( { git diff --name-only HEAD; git diff --name-only --cached; \
                git ls-files --others --exclude-standard; } | sort -u )"
  DIFF_BASE="HEAD"
else
  if [ -z "$BASE" ]; then
    # Default base = merge-base with the default branch, else HEAD~1.
    BASE="$(git merge-base HEAD "$HEAD_REF" 2>/dev/null || echo "${HEAD_REF}~1")"
  fi
  CHANGED="$(git diff --name-only "$BASE" "$HEAD_REF" | sort -u)"
  DIFF_BASE="$BASE"
fi

if [ -z "$CHANGED" ]; then
  echo "eng_verify.sh: no changed files detected (base=$DIFF_BASE head=$HEAD_REF) — nothing to gate"
  echo "GATE: PASS (empty change set)"
  exit 0
fi

echo "eng_verify.sh: gating change set (base=$DIFF_BASE):"
echo "$CHANGED" | sed 's/^/  /'
[ -n "$SPEC" ] && echo "  (spec: $SPEC)"

# --- 1. Test-tamper guard ----------------------------------------------------------
# Match pytest's DEFAULT discovery convention — a file named test_*.py or *_test.py
# ANYWHERE in the tree — not only files under a tests/ directory. The tests/-only form
# silently skipped the tamper guard AND the targeted-test run on any target repo that
# keeps its tests at the root or beside the code (pytest's common layout), making the
# gate pass vacuously on a broken change. Matching by basename fixes that.
is_test_file() {
  case "${1##*/}" in
    test_*.py|*_test.py) return 0 ;;
  esac
  return 1
}

count_in_ref() { # count_in_ref <ref> <path> <pattern> ; ref="WT" means working tree
  # Always print exactly ONE integer. `grep -c` already prints 0 on no match and
  # exits 1; we must swallow that exit WITHOUT re-emitting a second 0 (the earlier
  # `|| echo 0` produced "0\n0", which broke the numeric comparisons and let an
  # all-asserts-stripped test file slip through — a tamper false-negative).
  local ref="$1" path="$2" pat="$3" n=0
  if [ "$ref" = "WT" ]; then
    if [ -f "$path" ]; then n=$(grep -cE "$pat" "$path" 2>/dev/null) || n=0; fi
  else
    n=$(git show "${ref}:${path}" 2>/dev/null | grep -cE "$pat" 2>/dev/null) || n=0
  fi
  printf '%s' "${n:-0}"
}

TEST_PAT='^[[:space:]]*(async[[:space:]]+)?def[[:space:]]+test_'
ASSERT_PAT='(^|[[:space:]])assert([[:space:]]|\()'
HEAD_SIDE="$HEAD_REF"; [ "$WORKING_TREE" -eq 1 ] && HEAD_SIDE="WT"
tamper=0

while IFS= read -r f; do
  [ -z "$f" ] && continue
  is_test_file "$f" || continue
  base_tests="$(count_in_ref "$DIFF_BASE" "$f" "$TEST_PAT")"
  base_asserts="$(count_in_ref "$DIFF_BASE" "$f" "$ASSERT_PAT")"
  # File deleted entirely?
  if [ "$HEAD_SIDE" = "WT" ]; then head_exists=$([ -f "$f" ] && echo 1 || echo 0)
  else head_exists=$(git cat-file -e "${HEAD_REF}:${f}" 2>/dev/null && echo 1 || echo 0); fi
  if [ "$head_exists" -eq 0 ] && [ "$base_tests" -gt 0 ]; then
    echo "TAMPER: test file deleted with $base_tests test(s): $f" >&2; tamper=1; continue
  fi
  head_tests="$(count_in_ref "$HEAD_SIDE" "$f" "$TEST_PAT")"
  head_asserts="$(count_in_ref "$HEAD_SIDE" "$f" "$ASSERT_PAT")"
  if [ "$head_tests" -lt "$base_tests" ]; then
    echo "TAMPER: test count dropped ${base_tests}->${head_tests} in $f" >&2; tamper=1
  fi
  if [ "$head_asserts" -lt "$base_asserts" ]; then
    echo "TAMPER: assert count dropped ${base_asserts}->${head_asserts} in $f" >&2; tamper=1
  fi
done <<EOF
$CHANGED
EOF

if [ "$tamper" -ne 0 ]; then
  echo "GATE: FAIL (tests were weakened or deleted — automatic REJECT)" >&2
  exit 1
fi

# --- 2. Targeted tests -------------------------------------------------------------
# Build the changed-test list via a heredoc loop (a `$(echo | while …)` pipeline under
# `set -euo pipefail` inherits the loop's non-zero exit when the last iteration is a
# non-test path, killing the script with no GATE line on any source-only change).
CHANGED_TESTS=""
while IFS= read -r f; do
  [ -z "$f" ] && continue
  if is_test_file "$f" && [ -f "$f" ]; then
    CHANGED_TESTS="${CHANGED_TESTS:+$CHANGED_TESTS }$f"
  fi
done <<EOF
$CHANGED
EOF
if [ -n "$CHANGED_TESTS" ]; then
  echo "eng_verify.sh: running targeted tests:"
  echo "$CHANGED_TESTS" | sed 's/^/  /'
  TEST_PATH="$PATH"
  if [ -n "${VIRTUAL_ENV:-}" ] && [ -d "$VIRTUAL_ENV/bin" ]; then
    TEST_PATH="$VIRTUAL_ENV/bin:$TEST_PATH"
  fi
  for candidate in "$REPO_ROOT/.venv/bin" "$REPO_ROOT/venv/bin" \
                   "$SCRIPT_REPO_ROOT/.venv/bin" "$SCRIPT_REPO_ROOT/venv/bin"; do
    if [ -x "$candidate/python3" ] || [ -x "$candidate/python" ]; then
      TEST_PATH="$candidate:$TEST_PATH"
      break
    fi
  done
  # shellcheck disable=SC2086
  if ! PATH="$TEST_PATH" scripts/run_tests.sh $CHANGED_TESTS -q; then
    echo "GATE: FAIL (targeted tests red)" >&2
    exit 1
  fi
else
  echo "eng_verify.sh: no changed test files to run (source-only change; acceptance commands are the eval worker's job)"
fi

# --- 3. Changed-path lint (scoped, NEVER bare) -------------------------------------
# Build the changed-Python list via a heredoc loop (a `case` inside $(...) breaks on
# some bash builds), keeping only .py files that still exist.
CHANGED_PY=""
while IFS= read -r f; do
  [ -z "$f" ] && continue
  case "$f" in
    *.py) [ -f "$f" ] && CHANGED_PY="${CHANGED_PY:+$CHANGED_PY }$f" ;;
  esac
done <<EOF
$CHANGED
EOF
if [ -n "$CHANGED_PY" ]; then
  # Resolve a ruff runner portably. Lint is a SECONDARY check (tests + the tamper guard
  # are the critical gate), so if no ruff runner exists in this environment we WARN and
  # continue rather than hard-failing every gate on a host without `uv`/`ruff`.
  RUFF=""
  if command -v uv >/dev/null 2>&1 && uv run ruff --version >/dev/null 2>&1; then
    RUFF="uv run ruff"
  elif command -v ruff >/dev/null 2>&1; then
    RUFF="ruff"
  elif python3 -m ruff --version >/dev/null 2>&1; then
    RUFF="python3 -m ruff"
  fi
  if [ -n "$RUFF" ]; then
    echo "eng_verify.sh: ruff check (changed paths only) via '$RUFF':"
    echo "$CHANGED_PY" | sed 's/^/  /'
    # shellcheck disable=SC2086
    if ! $RUFF check $CHANGED_PY; then
      echo "GATE: FAIL (ruff on changed paths)" >&2
      exit 1
    fi
  else
    echo "eng_verify.sh: WARN — no ruff runner (uv/ruff/python -m ruff) available; skipping lint (tests + tamper guard still enforced)." >&2
  fi
fi

echo "GATE: PASS"
exit 0
