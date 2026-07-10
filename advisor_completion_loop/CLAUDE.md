# Advisor Completion Loop Rules

- Read `advisor_completion_loop/STATE.md` first.
- Work only in the repository checkout containing this loop.
- Do not push, deploy, touch Maya, restart services, run migrations, or edit the
  original dirty checkout.
- Prefer deterministic tests over judgement.
- Each iteration updates `STATE.md`; review the evidence before committing it.
- If the stall key is unchanged for 3 iterations, write `BLOCKED.md` and stop.
