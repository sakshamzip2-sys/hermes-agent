# Immutable Runtime Hotfix Verification

Tested product and test commit:
`d09e33b48c82069df824a02f151a21fd457aec4d`

Host: Maya (`root@100.124.164.84`)

Root checkout: `/root/release-candidate-d09e33b48`

The checkout was a clean detached worktree created from a Git bundle. The
commands below did not change production paths, services, configuration,
release links, or deployment ledgers.

## Root CI-Parity Gate

```bash
cd /root/release-candidate-d09e33b48
git rev-parse HEAD
.venv/bin/ruff check \
  scripts/eng_deploy_release.py tools/lazy_deps.py \
  tests/scripts/test_eng_deploy_release.py \
  tests/tools/test_lazy_deps_durable_target.py
.venv/bin/python scripts/check-windows-footguns.py \
  scripts/eng_deploy_release.py tools/lazy_deps.py \
  tests/scripts/test_eng_deploy_release.py \
  tests/tools/test_lazy_deps_durable_target.py
scripts/run_tests.sh -j 1 \
  tests/scripts/test_eng_deploy_release.py \
  tests/scripts/test_eng_release_launcher.py \
  tests/scripts/test_eng_release_manifest.py \
  tests/tools/test_lazy_deps_durable_target.py -q
```

```text
d09e33b48c82069df824a02f151a21fd457aec4d
All checks passed!
No Windows footguns found (4 file(s) scanned).
Summary: 4 files, 166 tests passed, 0 failed (100% complete) in 30.9s
```

## Exact Detached-Commit Build

```bash
cd /root/release-candidate-d09e33b48
git rev-parse HEAD
scripts/run_tests.sh -j 1 \
  tests/scripts/test_eng_deploy_release.py -q -m integration
```

```text
d09e33b48c82069df824a02f151a21fd457aec4d
tests/scripts/test_eng_deploy_release.py (1 passed)
Summary: 1 files, 1 tests passed, 0 failed (100% complete) in 63.4s
```

The integration test builds the approved wheel from a new detached worktree of
the exact commit, prepares the final-path environment, injects a hostile
inherited `PYTHONPATH`, and proves smoke imports and the console entrypoint
resolve inside the prepared release.

## Non-Root Durable Store

A second detached worktree at the same commit was created under `/tmp`, synced,
and owned by `ocworker`. It was deleted after the run. The UV interpreter path
received a temporary execute ACL for the run, which was removed afterward.

```bash
cd /root/release-candidate-d09e33b48
git rev-parse HEAD
sudo -u ocworker sh -c '
  cd /tmp/release-candidate-d09-ocworker
  umask 077
  HOME=/tmp/ocworker-test scripts/run_tests.sh -j 1 \
    tests/tools/test_lazy_deps_durable_target.py -q
'
```

```text
d09e33b48c82069df824a02f151a21fd457aec4d
tests/tools/test_lazy_deps_durable_target.py (72 passed, 1 skipped)
Summary: 1 files, 72 tests passed, 0 failed (100% complete) in 6.3s
```

## Review-Finding Regression

The global duplicate-metadata regression ran through the canonical wrapper
before the exact-SHA suite:

```bash
scripts/run_tests.sh -j 1 \
  tests/tools/test_lazy_deps_durable_target.py -q \
  -k 'duplicate_transitive_metadata or staged_validation_rejects_duplicate_metadata'
```

```text
tests/tools/test_lazy_deps_durable_target.py (2 passed)
Summary: 1 files, 2 tests passed, 0 failed (100% complete) in 1.5s
```

The product now rejects duplicate metadata for requested and transitive staged
distributions before publishing a generation.
