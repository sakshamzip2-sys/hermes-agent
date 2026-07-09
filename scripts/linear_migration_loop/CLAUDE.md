# Maya Linear Migration Loop

- This loop targets Maya only. Default host: `root@100.124.164.84`.
- Hermes Kanban remains the agent execution queue. Linear is the human-visible mirror for this loop.
- The default Hermes profile owns Linear OAuth and issue updates.
- Worker execution uses `engineering`; `engineering-ops` remains credential-separated. Legacy `swe-oc` aliases are explicit migration compatibility only.
- Stop on missing/invalid Linear OAuth or router capacity errors; write `BLOCKED.md` with evidence.
- Never print OAuth tokens, API keys, `.env` contents, or token JSON payloads.
