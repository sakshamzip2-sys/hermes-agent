# eng-eval evidence-plan and handoff checklist

## Predict before execution

For each acceptance criterion, record the exact output that would prove it and the output that would disprove it. Mark it STATIC when read-only evidence can prove it, or BEHAVIORAL when candidate execution is required.

For every top-set risk, inspect and record:

- boundaries: empty/None, zero/negative, maximum/overflow, off-by-one, unicode versus bytes;
- negative behavior: invalid input rejected loudly, permission denied, and asserted error paths;
- state: first versus repeat run, concurrent caller, partial-failure cleanup;
- injection: hostile prompt, tool argument, or path input through the changed surface;
- persisted data: up and down migration, backfill, compatibility, reversibility, and rollback.

Grep candidate tests for each case and record `PRESENT: file::test_name` or `MISSING`. For each top-set changed module, name importer test files as the regression set. Do this before invoking the evaluator.

## Nine-section handoff

Emit these sections in this order on every path; use `none` explicitly and never truncate silently.

1. VERDICT: PASS, PASS-WITH-NAMED-GAPS, FAIL, or BLOCKED with the decisive reason.
2. CANDIDATE: branch, full base/head SHAs, candidate/request/evidence digests, suite, and review/security receipt verification.
3. GATE EVIDENCE: evaluator mode, every command and exit code, operator-owned smoke/ruff/check results, cleanup receipt, readiness, and run IDs. Always state `0 trusted candidate-owned tests`; exit-91 markers are gaps, not results.
4. ACCEPTANCE MATRIX: verbatim criterion, MET/NOT-MET/FLAKY/UNVERIFIABLE, and an existing static or trusted operator-owned evidence pointer. Regeneration rows also say FIXED or STILL-OPEN.
5. RISK ASSESSMENT: full top set with B x L x N factors, covering tests, and PRESENT/MISSING boundary, negative, injection, and migration cases; one line below the cut.
6. COVERAGE DELTA: changed symbol to trusted operator-owned executed check or UNTESTED. Candidate-owned tests never close a row; never report a percentage.
7. FLAKES: reruns used, both outcomes and run IDs, and durable quarantine candidates.
8. NOT TESTED: each uncovered behavioral criterion/risk, missing trusted check, consequence, regression gaps, one-interpreter/platform limits, no staging/canary/soak, migration reversibility gaps, and budget skips.
9. COST: evaluator invocations, rerun count, and conservative-reader cost.
