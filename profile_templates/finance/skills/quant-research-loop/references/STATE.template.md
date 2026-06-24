# Loop state (human-readable mirror)

This markdown is the human's view of the loop. The machine spine is the JSON file
written by `scripts/quant_loop.py` - that is the source of truth the gate reads.
Keep this file in sync at the end of each run, or regenerate it from the JSON.

The agent forgets between runs. This file does not. Read it at the start of every
run; write back what happened at the end. It sounds too dumb to matter - it is the
spine of the whole loop.

## Pinned goal (never edit during the run)
- Strategy / mandate:
- Universe:
- Data source + as-of vintage:
- Stop condition for the outer /goal (must be checkable, not "agent says done"):

## Signals
| id | proposed_by | checker | verdict | metrics | gate | human sign-off |
|----|-------------|---------|---------|---------|------|----------------|
| mom-001 | maker-… | checker-… | pass/fail/- | sharpe=…, max_dd=… | BLOCKED / AWAITING_SIGNOFF / CLEARED / REJECTED | approver, date or - |

## Open items / what the next run should do
-

## Lessons recorded this run (promote durable ones into alpha-research-rules.md)
-

## Risk state (Stage 5)
- Current gross / net exposure:
- Drawdown vs. limit:
- Any breach + action taken:
