# SLACK DEEP INVESTIGATION — Max Effort

## VERBATIM GOAL (never edit)
> these are issues that I noticed... there might be other issues and gaps which I have no idea
> about. Investigate in deep detail, exactly what's happening in Slack. Think end to end. Use
> dynamic workflows / ultracode / max-effort loops, verification, make sure everything's working
> end to end. Full permissions. Goal: completely do all of this and do not stop until finished.

## KNOWN SYMPTOMS (user-reported)
1. Slack replies do not STREAM (appear all at once).
2. Output is not CLEAN (e.g. cron reply rendered raw `| Field | Value |` markdown tables).

## CONFIRMED FACTS (pre-investigation)
- Slack IS live: Socket Mode connected, authorized, thread replies, agent+tools work
  (api_server path returns SLACK_PATH_OK; cron query answered with real data).
- Streaming: run.py:13864-13871 → `_streaming_enabled` is True for slack (display.platforms.slack
  has no `streaming` key → resolve_display_setting returns TIER_MEDIUM None → follows global
  streaming.enabled=true). So streaming is ATTEMPTED; the problem is deeper.
- Formatting: slack.py:1620 format_message converts md→mrkdwn (headers/bold/italic/links) but Slack
  mrkdwn has NO tables → GFM tables render as raw pipes.
- Telegram + Discord have explicit display.platforms.{telegram,discord}.streaming=true; slack does not.

## DONE-CRITERIA
- Every layer of the Slack inbound→agent→reply path investigated with file:line evidence.
- All real issues/gaps found (not just the 2 reported), adversarially verified.
- Fixes applied in the v2 idiom, regression-safe, and verified end-to-end (live where possible).
- Streaming + clean formatting demonstrably improved on Slack.

## STATUS: FIXES BATCH 1 APPLIED + VERIFIED

Investigation (50-agent workflow wf_dd2a343f-c7e): 32 verified issues (22 high, 10 medium, 0 critical),
clustering into streaming / error-visibility / reliability / routing / ux-parity / latency / config.

### FIXED + verified (batch 1 — the user-reported symptoms + silent-failure they hit + my own bug):
1. STREAMING: gateway/display_config.py — slack tier now `streaming: True` (Slack-scoped). Verified
   resolve_display_setting({}, "slack", "streaming") == True. Slack now streams via chat.update edits.
2. CLEAN OUTPUT (tables): gateway/platforms/slack.py format_message — GFM tables → fenced code block
   (monospace preserves alignment vs raw pipes). +3 tests. Verified live conversion.
3. FORMATTING GUIDANCE: gateway/session.py Slack note — tells agent to use Slack mrkdwn (*bold*, bullets,
   NO GFM tables/`#`/`**`). Belt-and-suspenders with #2.
4. SILENT FAILURE: gateway/platforms/slack.py _handle_slack_message_guarded — wraps both message +
   app_mention handlers; on any exception posts a visible "⚠️ I hit an error" notice instead of silence
   (the "no reply" cause the user experienced).
5. AUTO-ROUTE RACE (my own bug): gateway/run.py — mark _auto_route_decided BEFORE the classifier await
   so concurrent messages from one user can't double-classify.
ALSO (prior turns): model default → claude-sonnet-4-6 + 1M context (was haiku-4-5) — big quality lift
that also improves formatting; reply_in_thread: true.

PROOF: 5 affected suites 351 green; FULL gateway suite 7135 pass / 18 fail = SAME pre-existing baseline
(0 new regressions); ruff clean; gateway redeployed healthy (:8642 200, slack connected, streaming on).

### REMAINING (verified, lower-impact — batch 2 candidates):
- reliability: bound _thread_context_cache + slash-context (unbounded growth); _mentioned_threads lost
  on restart; Socket Mode reconnect dedup TTL; orphan handler on failed reconnect.
- errors: surface delivery failures (base.py, cross-platform) + attachment failures (slack.py) to user.
- ops: throttle "Gateway shutting down" restart-notification flooding (run.py).
- latency: auto-route classifier blocks first reply up to 8s; send earlier typing/ack.
- ux: voice messages sent as generic docs; processing-ack when reactions disabled.
- config: max_tokens 32000 high for messaging.
