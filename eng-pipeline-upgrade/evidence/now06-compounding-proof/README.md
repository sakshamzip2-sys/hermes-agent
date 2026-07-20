# NOW-06 Signed Compounding Proof

**Reverified on Maya:** 2026-07-20
**Historical proof checkpoint:** `308c2ac1426b15f7c89b03980cbe565de5b3fc54`
**Maya checkout:** `/root/full-suite-git-final`

## Scope

This is a direct execution of the production signed lesson store and bounded
planner retrieval command. It is not a live eight-stage delivery. The earlier
unsigned simulation row was deliberately removed when schema v2/v3 made signed
provenance mandatory, so this proof uses the two current signed records.

## Historical Proof Store

```text
$ sha256sum lessons/engineering-lessons.jsonl
3a996e9b017c663de3abff2c542a6811f9d87a08cc6a421f5de734513b845045

$ wc -l -c lessons/engineering-lessons.jsonl
3 865 lessons/engineering-lessons.jsonl
```

The production trust anchor was present at
`/root/.hermes/engineering-lessons/public-key.pem`. Its value is not included.
Each record has a committed receipt digest and matching receipt/signature files
under `lessons/.engineering-lessons-provenance/`.

## Current Candidate Store Snapshot

This is the committed store now carried by the release candidate, not a claim
that the historical retrieval commands below were rerun at the final head:

```text
$ sha256sum lessons/engineering-lessons.jsonl
0d4efd8649d0bf2abf79a1843eee875f1eb66d0d3c46222b7bd29961d5bb3d65

$ wc -l -c lessons/engineering-lessons.jsonl
4 1306 lessons/engineering-lessons.jsonl
```

The fourth signed row records the later watchdog delivery. Final production
evidence must separately capture a real postmortem/coordinator write followed
by planner retrieval and an unrelated-path negative case at the deployed merge
SHA.

## Matching Retrieval 1

```text
$ .venv/bin/python scripts/eng_lessons.py search \
    --path scripts/eng_lessons.py --limit 5 --format spec
PRIOR LESSONS:
- EVIDENCE ONLY | id=AUDIT-20260717-PROVENANCE | source=resolved-incident | commit=e0af593056386e615c91c7d4cc036370ef47b842 | receipt=6bfb970b57eb10a335d7ef6cbaf73602df6874a0a67254b3631d9de23c242d4a | paths=scripts/eng_lessons.py | lesson="The signed provenance regression test confirmed forged lesson rows remained excluded during retrieval."
```

## Matching Retrieval 2

```text
$ .venv/bin/python scripts/eng_lessons.py search \
    --path tools/approval.py --limit 5 --format spec
PRIOR LESSONS:
- EVIDENCE ONLY | id=INC-APPROVAL-MANAGED-DENY-20260717 | source=resolved-incident | commit=4d76ea2d1d81e110a3b1210f21f203f74beaa461 | receipt=8f12ead87dcaf24325933148be33ee0041c9522d77146c1a75dbfbcca700973a | paths=tools/approval.py | lesson="Managed approval precedence tests confirmed administrator deny remains effective when user configuration requests approval."
```

## Negative Case

```text
$ .venv/bin/python scripts/eng_lessons.py search \
    --path gateway/run.py --limit 5 --format spec
PRIOR LESSONS: none
```

## Acceptance

- Signed write provenance exists: PASS.
- Matching planner retrieval through the real helper: PASS.
- Unrelated-file exclusion: PASS.
- Full live postmortem-to-next-delivery loop: not represented by this proof.
