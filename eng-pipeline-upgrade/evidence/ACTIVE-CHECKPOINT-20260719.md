# NOW-06 Active Checkpoint

Last updated: 2026-07-19

## Current Position

- Authoritative merged base: `oc-org/main` at
  `4ed254da151ff7146074609a9ccf5864870de61b`.
- Active hotfix branch:
  `codex/release-runtime-immutability-20260719`.
- Local worktree:
  `/Users/saksham/OpenComputerV2/.worktrees/final-main`.
- Maya worktree:
  `/root/release-src-4ed254da151ff7146074609a9ccf5864870de61b`.
- Maya gateway currently serves commit `4ed254da151ff7146074609a9ccf5864870de61b`.
- The activation is not complete: the health-verified transaction journal remains
  because lazy optional dependencies mutated the signed release tree before finalization.

## Hotfix In Progress

The regression tests were red on the unfixed base for both observed failures:

1. The release launcher does not set a durable lazy-install target, so startup
   writes optional packages into the signed virtual environment.
2. A health-verified candidate that later fails integrity validation is left
   active with an unresolvable transaction journal.

The hotfix is committed on the active branch; use `git rev-parse HEAD` for its
exact candidate identity. Independent review rounds found release-safety
blockers, all now resolved in code and tests:

- Exports a release-specific `HERMES_LAZY_INSTALL_TARGET` outside the release
  tree and seals venv-scoped lazy installs.
- Rolls back a health-verified transaction only when candidate validation
  fails; transient ledger/finalization failures remain resumable.
- Preserves a valid candidate and journal through transient health or systemd
  verification failures.
- Never rolls back a transaction after its ledger commit point.
- Prunes stale release-specific lazy-package stores with release retention,
  while refusing unsafe paths.
- Gives test/alternate activations an isolated lazy-package root, so they
  cannot prune production state.
- Uses a typed `ReleaseIntegrityMismatch` boundary: confirmed digest mismatch
  can roll back, while transient integrity I/O remains resumable.
- Treats the durable ledger file as the commit point even if the subsequent
  journal phase write crashes.
- Publishes ledgers atomically so a crash cannot leave a partial final ledger
  that blocks recovery.
- Rejects alternate CLI release and lazy-package roots; test-only direct
  activations remain isolated without gaining authority over production state.
- Uses an explicitly configured, validated `uv` for external lazy installs and
  refuses an `ensurepip` fallback that would mutate the signed runtime.
- Treats deterministic structural violations (missing entries, unexpected
  symlinks, or wrong file types) as rollback-safe while preserving resumability
  for transient filesystem I/O errors.
- Reads and validates the root-owned activation journal before touching
  candidate artifacts, so a crash followed by candidate corruption can still
  restore the prior release.
- Rejects symlinked or replaceable lazy-package targets and validates every
  configured installer path component, including retained package stores.
- Classifies deterministic signature/key failures as candidate integrity
  violations while leaving transient I/O errors resumable.
- Re-syncs an existing valid ledger before accepting it as the irreversible
  commit point and never clobbers an existing ledger.
- Pins every production activation path, service, and health endpoint at the
  privileged CLI boundary.
- Runs the launcher's ownership, writability, and external-symlink ancestry
  checks again after health and before publishing the deployment ledger.
- Makes a valid, re-synced ledger dominant over every journal phase; rollback
  code refuses to remove an existing commit point.
- Enforces production authority inside `_activate()` itself, with isolated
  test activation exposed through a separate test-only entrypoint.
- Sanitizes missing, malformed, or wrong-ABI lazy stores before startup adds
  them to `sys.path`; matching stores remain intact.
- Fails closed when stale lazy-package cleanup or ABI-stamp reads fail; the
  current ABI is never stamped over a partially cleaned store.
- Keeps transient symlink metadata I/O failures resumable instead of
  misclassifying them as candidate corruption.
- Runs retention after verified recovery and idempotent-ledger returns, not
  only after a first successful activation.
- Requires root at the production activation boundary and explicitly marks
  only the sealed-tree crash-recovery integration tests that require root.
- Makes ledger publication independent of process umask by setting and
  syncing the exact immutable mode before atomic publication.
- Fails native Windows durable-target activation closed because this release
  does not yet have a trusted Windows ACL-validation backend.
- Passes the repository Windows-footgun gate and explicitly skips new
  privilege-requiring symlink cases on Windows.
- Refuses filesystem roots, non-empty unstamped directories, and malformed
  ABI markers instead of treating uncertain paths as disposable package
  stores; only an empty target or a valid stamped store may be initialized
  or ABI-cleaned.
- Requires a valid ABI marker before release retention can delete a lazy
  package store; unknown or malformed stores are preserved with a warning.
- Leaves a matching ABI marker untouched, so a crash cannot truncate a valid
  store marker during routine activation.
- Serializes durable-store validation and installation with a root-owned
  per-store interprocess lock whose inode lives beside, not inside, the
  deletable package store.
- Builds installer constraints from the sealed core environment only, excluding
  packages already present in the mutable lazy target.
- Rechecks requirements after acquiring the install lock so concurrent callers
  do not reinstall packages another process already published.
- Creates, validates, chmods, and syncs the configured lazy-package root before
  production activation.
- Publishes ABI markers atomically and safely retries a marker write interrupted
  before publication without deleting unrelated data.
- Installs into a private sibling generation, copies the last published
  packages into it, fsyncs the complete tree, and atomically publishes only an
  active-generation pointer. Failed or interrupted installs leave the previous
  generation active and cannot expose partial modules.
- Appends only the active published generation to `sys.path` without processing
  executable `.pth` lines.
- Uses an explicit retry loop for Windows byte-range lock contention.
- Acquires the same per-store lock non-blockingly before release retention
  removes a lazy target, preserving targets that are busy or unverifiable.
  Retention publishes a persistent sibling retirement marker before deletion,
  so waiters on the stable lock inode cannot recreate a retired store.
- Exact-release activation clears only a matching retirement marker while
  holding that same stable lock, so a legitimately recreated release can use
  lazy packages again.
- Every published generation contains a process-held lease. Startup and
  retention reclaim only inactive generations whose lease can be locked
  exclusively, preserving generations still used by another process.
- POSIX uses shared `flock` generation leases; Windows uses distinct byte-range
  reader slots and an exclusive whole-file GC lock.
- A gateway process may retain at most three complete generations. Further lazy
  installs fail with a restart-required message, after which startup safely
  reclaims inactive generations.
- ABI changes publish a new empty generation and atomically update the ABI
  marker without deleting files that an older process still has leased.
- Unretirement deletes any surviving retired target completely before clearing
  its marker, so interrupted retention cannot reactivate a partial store.
- The compatibility cleanup for the superseded flat-store `.installing` marker
  fails closed whenever generation metadata exists; it cannot delete a leased
  generation.
- A valid final ABI marker safely dominates and clears a validated stale
  `.python-abi.pending` file, so an interrupted ABI rewrite remains retryable.
- Validates control-file POSIX mode bits only on POSIX; the Windows generation
  publication and byte-slot lease algorithm is covered through an emulated
  `msvcrt` test path on Maya, not a native Windows run.
- Releases and closes a Windows generation's exclusive lease handle before
  deleting the generation while the stable per-store lock remains held.
- Treats Python 3.13 `ELOOP` symlink resolution failures as deterministic
  release-integrity violations, preserving rollback behavior.
- Rejects Windows junctions and other reparse points in privileged lazy
  installer paths.
- Installs durable-target packages with upgrade semantics and verifies the
  staged distribution versions before publishing a new generation.
- Restores the previous release link even when the health-verified candidate
  directory has disappeared, by validating the journal-bound symlink target
  without requiring the failed target to exist.
- Installs and validates the complete requested feature spec set, removes
  copied versions through their distribution records before reinstalling, and
  rejects duplicate or mismatched staged metadata before publication.
- Enumerates staged distribution metadata directly instead of relying on
  `importlib.metadata`'s directory cache during same-process installation.
- Fails closed when an explicitly configured durable `uv` path is invalid,
  rather than silently falling back to pip.
- Enforces that the private activation test entrypoint uses one isolated path
  root and cannot invoke the production service or systemctl binary.
- Cleans distribution `RECORD` entries lexically without dereferencing
  symlinks, rejects symlinked record ancestry, and validates every recorded
  staged file before publishing.
- Fails durable installation closed when sealed-core constraints cannot be
  produced.
- Validates every lazy-root path component before and after creation, rejecting
  symlinked or replaceable ancestry.
- Copies the validated `uv` executable into the sealed, signed release tree;
  runtime lazy installs no longer trust a mutable external installer.
- Exercises that installer in the default network-free suite with a real local
  wheel and an actual offline `uv` subprocess.
- Parses wheel `RECORD` paths as platform-neutral POSIX paths, rejects drive,
  root-relative, backslash, traversal, junction, and reparse-point escapes,
  and copies no Windows reparse points between generations.
- Rejects duplicate, incomplete, or conflicting sealed-core metadata instead
  of silently choosing one installation origin.
- Drives the real local-wheel test through the complete durable-store path:
  lock, staging cleanup, validation, publication, lease, and `sys.path`
  activation.
- Revalidates all candidate controls, profiles, ownership, symlinks, and the
  signed tree after the final health probe and immediately before ledger
  publication.
- Treats an explicit final health failure or changed systemd identity as an
  invalid uncommitted candidate and rolls it back, while preserving candidates
  across transient systemctl and filesystem I/O failures.
- Removes a journal-bound failed signature by trusted path and inode metadata,
  so changed signature bytes or a replacement symlink cannot wedge rollback.
- Runs prepare-time imports with isolated Python, a scrubbed import environment,
  an empty working directory, and explicit proof that both imported modules
  live inside the final release.
- Builds core constraints only from the sealed virtual environment and rejects
  every duplicate distribution origin instead of silently collapsing metadata.
- Recursively rejects Windows reparse points and junctions in copied payloads
  and in both leaf and ancestor `RECORD` paths.
- Fails privileged durable-path use closed on native Windows until an ACL
  validation backend exists.
- Tests the real offline installer with an exact wheel pathname and verifies
  both staged and published imports in fresh isolated subprocesses.
- Rejects duplicate staged metadata for every distribution, including copied
  transitive packages that were not named directly in the feature spec.

Maya verification after fixing the disposable checkout prerequisites:

- Root release, manifest, launcher, and lazy-dependency surface:
  `166 passed, 0 failed`.
- Exact detached-commit prepare/build integration:
  `1 passed, 0 failed`.
- Non-root `ocworker` durable lazy-store surface with `umask 077`:
  `72 passed, 1 skipped, 0 failed`.
- Latest review-finding regressions:
  `2 passed, 0 failed`.
- Ruff lint and the Windows-footgun diff gate: passed.
- Ruff whole-file format check: not used as a gate because the three legacy
  files already contain extensive pre-existing formatter drift outside this
  hotfix.

The immutable-runtime repair is an operator-authorized emergency hotfix kept
on its own branch and commits. It is not represented as part of the original
NOW-06 feature scope. It is required because the first authorized production
activation exposed a signed-release mutation and left a health-verified
transaction journal that the original helper could not safely finalize.

Exact commands, the exact tested SHA, and pasted terminal summaries are in
`eng-pipeline-upgrade/evidence/HOTFIX-VERIFICATION-d09e33b48.md`.

The combined release and operations merge was tested at
`80dd19171d4a0b409ddade5fbef8f065152fe835`: 333 canonical-wrapper tests,
the exact-build integration, non-root durable-store tests, Ruff, and the
Windows-footgun gate all passed. Exact commands and output are in
`eng-pipeline-upgrade/evidence/COMBINED-VERIFICATION-80dd19171.md`.

## Next Exact Actions

1. Run a fresh independent review, publish a PR, and merge only on PASS.
2. Install the merged recovery helper, recover the incomplete activation, and
   rebuild/sign/approve/activate a fresh exact-main release.
3. Verify production, the compounding loop, dreaming isolation, watchdog/Slack,
   branch cleanup, final pulls, and comprehensive reports.

## Explicitly Deferred By Operator

- GitHub Actions billing and private-repo branch protection.
- External monitoring scheduler, paid Hetzner snapshots, and off-host disaster
  recovery.
- Telegram operations alerts.
