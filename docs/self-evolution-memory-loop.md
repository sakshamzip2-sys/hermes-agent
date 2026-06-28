# Self-Evolution Memory Loop

Every session gets smarter than the last: the agent reads its curated memory at the
start of each session, logs what worked / what failed / a rule for next time after each
task, and a weekly job distills the memory into fewer, sharper rules (archiving a dated
backup first).

This is implemented with existing Hermes mechanisms only (no core changes):

1. **Read-at-start** — Hermes auto-loads `<HERMES_HOME>/memories/MEMORY.md` into the
   system prompt every session. Because `HERMES_HOME` is overridden per profile during a
   gallery turn, each profile gets its own `MEMORY.md` automatically. We seed it with four
   sections: `Preferences`, `Corrections`, `Patterns`, `Lessons learned`.
2. **Logging protocol** — a `## Self-Evolution Loop` section appended to each agent's
   `SOUL.md` (the stable identity tier, so it is not truncated by the memory char limit and
   not clobbered by the dreaming plugin). It instructs the agent to read MEMORY at start and
   apply it, and after every task to record what worked + why, what failed + why, and the
   rule to apply next time, never duplicating and rewriting weaker rules.
3. **Weekly distill + archive** — one cron job (`memory-self-evolution-distill`,
   `0 4 * * 1`) that, for each `MEMORY.md`, copies it to `MEMORY.archive-<date>.md` FIRST,
   then merges duplicates into sharper rules, deletes superseded entries and any
   `(dreamed ...)` noise, and keeps it terse.

## Where it lives

- **Profiles**: `profile_templates/<slug>/SOUL.md` (protocol) and
  `profile_templates/<slug>/memories/MEMORY.md` (4-section scaffold). These sync to a
  deployment's `~/.hermes/profiles/<slug>/` and then to the runtime
  `~/.hermes/agent-profiles/<slug>/`.
- **Main agent** (deployment-specific, not in the repo): `~/.hermes/SOUL.md` and
  `~/.hermes/memories/MEMORY.md` on the agent host.

## Reproduce on a host

```bash
# main + the 6 active profiles
python3 - <<'PY'
import os, shutil, time, re
ts = time.strftime("%Y%m%d-%H%M%S")
PROTOCOL = open("/dev/stdin").read() if False else """

## Self-Evolution Loop (always on)
At the START of every session, read your MEMORY notes (shown above under MEMORY) and treat them as authoritative: apply the Preferences, honor the Corrections, follow the Patterns, respect the Lessons learned.

After EVERY task, update your memory (use the memory tool, or edit memories/MEMORY.md):
- record what worked and WHY, as a reusable rule;
- record what failed and WHY, so it is not repeated;
- write or refine the single rule you would apply next time.
Never duplicate an entry. When you learn something better, REWRITE the weaker rule instead of adding a new one. Keep entries terse.

Your MEMORY has four sections: Preferences, Corrections, Patterns, Lessons learned. A weekly routine distills them into fewer, sharper rules and archives a dated backup first; do not bulk-delete history by hand.
"""
def scaffold(slug, preserved):
    L = ["## Preferences", f"- [self-evolution loop active: {slug}]", "",
         "## Corrections", "", "## Patterns"]
    L += [f"- {p}" for p in preserved]
    L += ["", "## Lessons learned", ""]
    return "\n".join(L).rstrip() + "\n"
homes = {"main": os.path.expanduser("~/.hermes")}
for s in ["sales","marketing","deep-research","finance","knowledge-work","legal"]:
    homes[s] = os.path.expanduser(f"~/.hermes/agent-profiles/{s}")
for slug, home in homes.items():
    if not os.path.isdir(home):
        continue
    md = os.path.join(home, "memories"); os.makedirs(md, exist_ok=True)
    mem = os.path.join(md, "MEMORY.md"); preserved = []
    if os.path.exists(mem) and os.path.getsize(mem) > 0:
        shutil.copy2(mem, os.path.join(md, f"MEMORY.archive-{ts}.md"))
        for chunk in re.split(r"\n§\n", open(mem, encoding="utf-8", errors="ignore").read()):
            c = chunk.strip()
            if c and not c.startswith("(dreamed") and not c.startswith("## "):
                preserved.append(c.splitlines()[0][:160])
    open(mem, "w", encoding="utf-8").write(scaffold(slug, preserved))
    soul = os.path.join(home, "SOUL.md")
    cur = open(soul, encoding="utf-8", errors="ignore").read() if os.path.exists(soul) else ""
    if "Self-Evolution Loop" not in cur:
        open(soul, "a", encoding="utf-8").write(PROTOCOL)
    print(slug, "ok")
PY
```

Then register the weekly cron via the `cronjob` tool (or add a `memory-self-evolution-distill`
job to `~/.hermes/cron/jobs.json` with schedule `0 4 * * 1`, `no_agent: false`, and a prompt
that archives each `MEMORY.md` before distilling) and restart the gateway.

## Verify

```bash
# 4 sections injected per home
HERMES_HOME=~/.hermes python3 -c "from tools.memory_tool import MemoryStore; m=MemoryStore(); m.load_from_disk(); o=m.format_for_system_prompt('memory'); print(all(s in o for s in ['Preferences','Corrections','Patterns','Lessons learned']))"
# live recital (proves the model reads it): ask the agent for the bracketed marker in its MEMORY Preferences
```

## Notes

- The `dreaming` plugin also writes into `MEMORY.md`; the weekly distill prunes its
  `(dreamed ...)` entries. The curated rules live in `SOUL.md`, which dreaming never touches.
- Keep `MEMORY.md` terse (the memory char limit is small); rely on `SOUL.md` for the protocol.
