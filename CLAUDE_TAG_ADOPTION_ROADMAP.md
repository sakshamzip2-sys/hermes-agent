# Claude Tag → OpenComputer v2: Adoption Roadmap

Source: a 10-persona max-effort panel (45 agents) that read Anthropic's Claude Tag
docs (introducing-claude-tag, agent-identity-access-model, claude-tag/overview) and
proposed what OpenComputer should adopt — each proposal then verified against the
**real v2 codebase** (already-exists / partial / genuine-gap).

Panel result: 40 proposals → 34 unique → 0 already-exist, 18 partial, 16 genuine gaps.
The proposals cluster into 5 themes. Ranked by cross-persona consensus + value.

## ✅ #1 — Multi-stage task checklist in chat  (BUILT)

Claude Tag #4 ("breaks the task into stages, shows a checklist"). Backed by 7 personas
— the clear winner. **Shipped** as `gateway/task_checklist.py` (engine) +
`tools/task_checklist_tool.py` (agent tool, edge-gated to messaging), commit b95c57e4e.
Posts a checklist and edits it in place (☐/▶️/✅/❌) as the agent advances stages.

## #2 — Per-channel Access Bundles / permission compartments  (gap/partial, ~8 backers)

Claude Tag #7/#9: bundle repos + connectors + skills + standing instructions + identity
into ONE admin-governed per-channel unit; "what can this agent do in this compartment?"
v2 has the *pieces* scattered (`channel_prompts`, `channel_skill_bindings`,
`allowed_channels`, toolsets). UNIFY them into a declarative `ChannelAccessBundle`.
- Build: `ChannelAccessBundle` dataclass + `channel_access_bundles` in `gateway/config.py`
  (mirror `channel_skill_bindings` loading); `resolve_channel_access()` in
  `platforms/base.py` (mirror `resolve_channel_skills`); a tool-availability gate in the
  dispatch path keyed on channel + `SessionSource.role_authorized`; admin CRUD skill.
- Effort: M–L. Highest *architectural* leverage — makes #3/#5 compose cleanly.

## #3 — Spend limits + audit trails / activity logging  (gap, ~6 backers)

Claude Tag #11: org spend limits + activity logging / audit trails.
- Build: `gateway/audit_logger.py` writing append-only JSONL (ts, platform,
  workspace_id/guild_id, user_id, tokens, cost, tool_calls) on an `agent:end` hook,
  redacting args (mirror `gate_audit.py` `_redact`); SQLite cache for range queries; an
  `oc audit` CLI; per-org spend cap in config with an 80%-budget warning before send.
- Effort: M–L. Pairs naturally with the dashboard control-plane effort already underway.

## #4 — Proactive / ambient updates + self-scheduling  (partial, ~5 backers)

Claude Tag #5/#6: schedule tasks for itself; proactively keep the channel updated.
v2 has cron + background tasks; the GAP is *ambient* push (standing tasks that post
updates without being asked) and self-rescheduling recovery.
- Build: a `standing_task`/ambient plugin over the existing cron + `send_message`
  surface; opt-in per channel; throttled.
- Effort: M.

## #5 — Per-private-channel identity isolation + role-based invocation gating  (partial, ~4 backers)

Claude Tag #10/#12: distinct identity per private channel (knowledge never leaks across
channels); role-based controls on who can invoke. v2 isolates per-profile/per-chat/per-user
and gates by user allowlist; the GAP is a first-class per-private-channel memory compartment
and *role*-based (not just user-id) invocation gating.
- Build: extend `binding_key` with a private-channel dimension; role check (via
  platform role metadata) in the pre-dispatch gate; auto-provisioned per-channel profile.
- Effort: M–L. Note: v2's auto-routing is already per-user and gating already precedes
  routing (verified) — this extends, not fixes.

## Already covered by v2 (skip)

- @tag activation in Slack (`@oc`/`@OpenComputer`) — shipped.
- Agent acts as itself, never impersonates the user — verified (`chat_postMessage`, no `as_user`).
- Automatic routing to specialist profiles + "know when not to route" — shipped.
- Per-user / per-chat persona binding, `/agent` switch — shipped.
- Multi-workspace Slack, per-channel prompts/skills, user-allowlist gating — present.

## How to regenerate this panel

Workflow script: `claude-tag-adoption-panel` (run id wf_58dc0b46-f35). Re-run to refresh
against a changed codebase; each proposal is re-verified against real files.
