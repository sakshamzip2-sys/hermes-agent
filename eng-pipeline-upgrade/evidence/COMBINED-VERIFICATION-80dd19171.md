# Combined Release and Operations Verification

Tested combined commit:
`80dd19171d4a0b409ddade5fbef8f065152fe835`

Host: Maya (`root@100.124.164.84`)

Clean detached checkout: `/root/release-candidate-80dd19171`

The commit combines the independently reviewed immutable-runtime hotfix and
the operations safety branch. No production path, service, configuration,
release link, or deploy ledger was changed by these tests.

Final test-only follow-up:
`d679e290941711a87e14febaf847e156d1e76418`

That follow-up increases the operations fixture subprocess timeout from 10 to
30 seconds. The production scripts are byte-identical to `80dd19171`; only
`tests/scripts/test_ops_backup_snapshot.py` changed.

## Combined CI-Parity Gate

```bash
cd /root/release-candidate-80dd19171
git rev-parse HEAD
changed=$(
  git diff --name-only \
    4ed254da151ff7146074609a9ccf5864870de61b...HEAD -- '*.py'
)
.venv/bin/ruff check $changed
.venv/bin/python scripts/check-windows-footguns.py \
  --diff 4ed254da151ff7146074609a9ccf5864870de61b
scripts/run_tests.sh -j 1 \
  tests/scripts/test_eng_deploy_release.py \
  tests/scripts/test_eng_release_launcher.py \
  tests/scripts/test_eng_release_manifest.py \
  tests/tools/test_lazy_deps_durable_target.py \
  tests/scripts/test_ops_backup_snapshot.py \
  tests/scripts/test_ops_safety_rails.py -q
```

```text
80dd19171d4a0b409ddade5fbef8f065152fe835
All checks passed!
No Windows footguns found (9 file(s) scanned).
Summary: 6 files, 333 tests passed, 0 failed (100% complete) in 134.1s
```

The nine statically checked changed Python files were:

```text
scripts/eng_deploy_release.py
scripts/eng_release_manifest.py
tests/scripts/test_eng_deploy_release.py
tests/scripts/test_eng_release_launcher.py
tests/scripts/test_eng_release_manifest.py
tests/scripts/test_ops_backup_snapshot.py
tests/scripts/test_ops_safety_rails.py
tests/tools/test_lazy_deps_durable_target.py
tools/lazy_deps.py
```

Per-file results:

```text
tests/scripts/test_eng_deploy_release.py: 83 passed
tests/scripts/test_eng_release_launcher.py: 2 passed
tests/scripts/test_eng_release_manifest.py: 9 passed
tests/tools/test_lazy_deps_durable_target.py: 72 passed, 1 skipped
tests/scripts/test_ops_backup_snapshot.py: 110 passed
tests/scripts/test_ops_safety_rails.py: 57 passed
```

## Exact Detached-Commit Build

```bash
cd /root/release-candidate-80dd19171
git rev-parse HEAD
scripts/run_tests.sh -j 1 \
  tests/scripts/test_eng_deploy_release.py -q -m integration
```

```text
80dd19171d4a0b409ddade5fbef8f065152fe835
tests/scripts/test_eng_deploy_release.py (1 passed)
Summary: 1 files, 1 tests passed, 0 failed (100% complete) in 50.0s
```

## Non-Root Durable Store

A second detached worktree at the same commit was created under `/tmp`, synced,
owned by `ocworker`, tested, and deleted. The UV interpreter received a
temporary execute ACL that was removed afterward.

```bash
cd /root/release-candidate-80dd19171
git rev-parse HEAD
sudo -u ocworker sh -c '
  cd /tmp/release-candidate-80dd-ocworker
  umask 077
  HOME=/tmp/ocworker-test scripts/run_tests.sh -j 1 \
    tests/tools/test_lazy_deps_durable_target.py -q
'
```

```text
80dd19171d4a0b409ddade5fbef8f065152fe835
tests/tools/test_lazy_deps_durable_target.py (72 passed, 1 skipped)
Summary: 1 files, 72 tests passed, 0 failed (100% complete) in 6.4s
```

## Final Full Maya Suite

The first eight-worker run found two load-sensitive timing failures after
43,011 tests passed:

- the new backup fixture exceeded its 10-second subprocess timeout;
- an unchanged TUI concurrency assertion took 0.58 seconds against a
  0.50-second threshold.

Both exact failures then passed five consecutive isolated reproductions. The
backup fixture completed in 4.49-4.87 seconds inside pytest and the TUI case
completed in 0.88-1.03 seconds. The backup test timeout was widened to 30
seconds at `d679e290`; the TUI code and test were not changed.

The complete suite was then rerun from a clean detached checkout at the exact
follow-up commit with six workers:

```bash
cd /root/release-candidate-80dd19171
git rev-parse HEAD
scripts/run_tests.sh -j 6 -q
```

```text
d679e290941711a87e14febaf847e156d1e76418
Summary: 2195 files, 43092 tests passed, 0 failed (100% complete)
Runner wall time: 2357.0s
```

The focused release and operations gate was also repeated at `d679e290`:

```text
Ruff: All checks passed
Summary: 6 files, 333 tests passed, 0 failed (100% complete) in 143.1s
```
