# Advisor Completion Loop Rules

- Read `advisor_completion_loop/STATE.md` first.
- Work only in `/Users/saksham/OpenComputerV2/wt-adv-integration`.
- Do not push, deploy, touch Maya, restart services, run migrations, or edit the
  original dirty checkout.
- Prefer deterministic tests over judgement.
- Each iteration updates `STATE.md`; if state changed, commit it.
- If the stall key is unchanged for 3 iterations, write `BLOCKED.md` and stop.
