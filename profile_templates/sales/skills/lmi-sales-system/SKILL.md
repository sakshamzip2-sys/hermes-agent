---
name: lmi-sales-system
description: "Master architecture reference for Laser Magic India B2B sales system. Covers lead gen, engagement, closing, and all sub-systems. Edit this as the system evolves."
version: 2.0.0
---

# Laser Magic India Sales System — Master Architecture

## Context
- Company: Laser Magic India (LMI) — premier immersive entertainment experiences
- Services: Laser Shows (₹1,00,000+), 3D Projection Mapping (₹3,00,000+), Holographic Experiences (₹3,50,000+), Drone Shows (₹15,00,000+), Supreme Grandeur Hybride (₹60,00,000+), plus Intelligent Lighting, Water Screen Shows, Fountain Shows, Fireworks Integration
- Sales Philosophy: Never sell equipment. Sell experiences. Never sell technology. Sell unforgettable memories.
- Target: Government/tourism boards, corporate event managers (Microsoft, Goldman Sachs, HP-level), luxury wedding planners, event agencies, sports/entertainment organizers
- Channels: LinkedIn + Email only (via Unipile MCP)
- CRM: SQLite at /root/unipile_webhooks.db (leads table)
- Daily limits: 50 connection requests, 100 messages total
- Personalized notes: HIGH ICP (8+) only
- Unipile errors: fallback to plain request, log, never crash

## Current System Status (June 2026)

| Component | Status | Key File |
|-----------|--------|----------|
| Network mining | DONE | /root/network_miner.py |
| Profile enrichment | IN PROGRESS | /root/enrich_daily.py |
| Signal discovery cron | LIVE | lead-discovery-daily |
| Connection request cron | LIVE | outreach-connection-requests |
| Webhook receiver | LIVE | /root/webhook_receiver.py :8643 |
| Auto-reply engine | LIVE (confirmed end-to-end) | /root/auto_reply.py |
| Telegram bot | LIVE | Telegram notifications |
| Event Consultation Briefs | LIVE (pending PDF skill) | /root/assessment_generator.py |
| A/B message testing | LIVE | variant_performance table |
| Closing flows (System 3) | PENDING | — |
| PDF rendering | PENDING | Design skill needed |

## Active Crons

| Job ID | Name | UTC | IST | What |
|--------|------|-----|-----|------|
| 13197734db9e | enrich-leads-daily | 06:30 daily | 12:00 PM | 25 profiles, 8-25s delays, no_agent script |
| 7e9ea655b1d7 | lead-discovery-daily | 07:00 daily | 12:30 PM | LinkedIn people search → event professionals |
| e7ddf0ea3588 | outreach-connection-requests | 07:30 daily | 01:00 PM | 50 conn requests, 45-120s delays |
| 3bd14c207b47 | engagement-followups | 08:00 daily | 01:30 PM | First messages, follow-ups, park dead leads |
| 711611d2b40b | consultation-brief-generator | 09:00 daily | 02:30 PM | Draft consultation briefs for interested leads |
| 301f7c458b19 | outreach-self-improvement | Mon 09:00 | Mon 2:30 PM | Weekly A/B variant review |
| 3315530d7aaa | engagement-eval-and-tune | Every 2 days 10:00 | 3:30 PM | Eval + actual code changes |

All crons deliver to origin (this chat / Telegram).

## SYSTEM 1: Lead Generation

### 1A — Signal-Based Discovery
- Daily cron searches LinkedIn for event professionals, government tourism officials, corporate event managers, luxury wedding planners
- Keywords rotate by weekday: event management/production house/wedding planner/tourism board/corporate events/experiential marketing/entertainment production
- Location IDs (numeric — MUST use these, text strings silently fail):
  - India: 102713980, US: 103644278, UK: 101165590, UAE: 104305776
  - Singapore: 102454443, Canada: 101174742, Australia: 101452733, Germany: 101282230
- network_distance: [2, 3] (integers, not strings)
- Filter: ICP score >= 6 only
- Saves to leads with source='signal_discovery'

### 1B — Network Mining (DONE)
- Connections pulled via Unipile REST API direct (MCP cursor pagination was broken)
- ICP scored from headline text — keyword matching with word-boundary fix
- Enrichment: /api/v1/users/{member_id} -> location, email, website, follower_count
- Daily cron at 25/day for remaining enrichment

### 1C — Enrichment
- Triggered for any lead ICP >= 5
- Runs daily at 25 profiles/day max (LinkedIn automated behavior warning received at faster rates)
- Safe delay: 8-25s random between requests
- See references/unipile-api-notes.md for endpoint details

## SYSTEM 2: Lead Engagement

### 2A — Connection Requests
- HIGH ICP (8+): personalized note referencing their specific event/organization context
- MEDIUM/LOW: plain request (no note)
- 50/day max, 45-120s random delays

### 2B — Outreach Conversation Engine

**Flow is conversation-driven, NOT day-based:**

Connection accepted -> first message (5-30 min) -> wait for reply -> converse -> interest detected -> consultation brief

HIGH ICP flow:
1. First message includes the pitch + consultation framing + soft ask
2. Consultation brief drafted immediately in background
3. Consultation brief (PDF) sent as second message after approval

MEDIUM ICP flow:
1. First message: specific observation about their work/events (NOT generic "curious what you're working on")
2. They reply -> auto-reply engine engages (3-tier memory)
3. They ask what we do -> pitch paragraph (paint the experience, not the technology)
4. Interest detected -> consultation brief flow

No reply after 5 days -> one follow-up bump
No reply after 10 days -> park

Message rules (NON-NEGOTIABLE):
- NO em dashes (---), hyphens as separators, bullet points, numbered lists, markdown
- Plain spoken language only — reads like a text from a passionate industry professional
- No filler phrases ("Absolutely!", "Great question!")
- 1-3 sentences max per message
- Never volunteer the pitch — make them ask
- Use premium/luxury language: world-class, immersive, spectacular, iconic, unforgettable
- Cross-sell: always gently steer toward integrated productions when scale allows

See sales-outreach-automation skill references/engagement-engine.md for full template library.

### 2C — Event Consultation Brief
- Generates 1-page experience concept specific to their event type
- 5 sections: About Organization | Where Immersive Entertainment Transforms | What LMI Creates | The Impact | Closing
- NO CTA, NO "book a call" — it's an experience concept, not a pitch
- Detects client type: government_event, corporate_event, luxury_wedding, sports_entertainment, cultural_festival, brand_activation, general
- Drafts to /root/assessments/{member_id}.json
- LMI team approves via Telegram: "approve {member_id}" or "skip {member_id}"
- PDF via LinkedIn DM attachment (confirmed working via multipart POST)
- Pending: design/formatting skill to render JSON -> PDF

### 2D — Auto-Reply Engine
- Fires within ~5 seconds of any inbound message
- 3-tier memory: lead facts (static) + conversation summary (compressed every 5 turns) + last 4 messages (live from Unipile)
- LLM call via OpenAI-compatible router
- Total context: ~2400 tokens per call
- System: acts as Sonal from LMI, follows all message style rules, never reveals AI
- Cross-sell awareness: steers toward integrated productions when appropriate

### A/B Variant Testing
- All templates tagged H1-H3, M1-M4, P1-P3
- Weighted selection by reply_rate (exploration bonus for <5 sends)
- Weekly review: variants with sent>=20 and reply_rate<10% flagged for retirement
- Performance table: variant_performance in SQLite

## SYSTEM 3: Closing (PENDING)

### 3A — Pre-Consultation Brief
Auto-generated before calls: qualification data so far, signal that got them here, organization context, event details, which LMI services to propose, talking points, upsell opportunities (Supreme Grandeur Hybride).

### 3B — Quotation & Follow-up
Proposal drafts after consultation. LMI team approval required before sending.
Starting prices:
- Laser Shows: ₹1,00,000+
- 3D Projection Mapping: ₹3,00,000+
- Holographic Experiences: ₹3,50,000+
- Drone Shows: ₹15,00,000+
- Supreme Grandeur Hybride: ₹60,00,000+
- Intelligent Lighting, Water Screen Shows, Fountain Shows, Fireworks Integration: Custom quote

### 3C — Pipeline Reporting
Daily Telegram summary. Weekly funnel view. Stalled alerts.

## CRM Schema Key Fields

```sql
leads (
  member_id TEXT UNIQUE,
  first_name, last_name, headline, public_profile_url, public_identifier,
  source TEXT,              -- network_mining | signal_discovery
  icp_score INTEGER,        -- 0-10
  icp_tier TEXT,            -- HIGH | MEDIUM | LOW | DISQUALIFIED
  icp_reason TEXT,
  company, role, location, email, phone, website,
  follower_count, connections_count, is_premium, is_creator,
  outreach_status TEXT,     -- pending | connection_requested | connected_pending_message
                            -- messaged | followed_up | in_conversation | interested
                            -- not_interested | consultation_drafted | consultation_sent
                            -- consultation_booked | parked
  connection_status TEXT,   -- connected | not_connected | pending
  message_variant TEXT,     -- H1-H3, M1-M4 for A/B tracking
  replied INTEGER DEFAULT 0,
  conversation_summary TEXT,
  conversation_turns INTEGER DEFAULT 0,
  chat_id TEXT,
  enriched_at TEXT,
  last_contacted_at TEXT, last_reply_at TEXT,
  qual_event_type TEXT,     -- government | corporate | wedding | sports | festival | brand_activation
  qual_event_date TEXT,
  qual_location TEXT,
  qual_audience_size TEXT,
  qual_budget_range TEXT,
  qual_decision_maker TEXT,
  enrichment_notes TEXT,
  consultation_sent INTEGER DEFAULT 0,
  consultation_booked INTEGER DEFAULT 0
)
```

## Message Style Rules (CRITICAL — violating these causes frustration)
- Em dashes (--- or --) = instant bot signal. NEVER use. Post-process all LLM output to strip them via `clean_reply()`.
- Long paragraph = bot. Max 1-2 sentences per message. Split longer replies into 2 messages with 2-4s delay between.
- Repeating reaction words ("Haha" twice) = bot. Vary reactions.
- No bullet points, no colons introducing lists in conversational messages.
- Outreach = texting a smart, passionate event professional, not copywriting.
- Off-topic (weather, code requests) = brief human answer, gently steer back. Never break character.
- "Are you a bot?" = stay calm, be human. "Nope, just someone who's passionate about creating spectacular experiences."
- Use premium language: world-class, immersive, spectacular, iconic, unforgettable, breathtaking.

## Intent Classification (4 states — not just interested/not interested)
- `interested` — asking about services/experiences ("tell me more", "how does it work", "show me your work")
- `meeting_requested` — actual commitment ("book a call", "send calendar invite", "let's set up a consultation")
- `scheduled_followup` — wants to continue later ("talk at 8", "busy now") — NOT consultation_booked, schedule a follow-up message at that time
- `not_interested` — explicit rejection
- `neutral` — everything else
- NEVER conflate `scheduled_followup` with `meeting_requested`. "Can we talk at 8pm" is NOT a consultation booking.

## Webhook Payload (Unipile message_received event)
- Event name: `message_received` (not `MESSAGE.RECEIVED`)
- `chat_id` — direct field
- `is_sender` — bool
- `message.text` — message text
- `sender.attendee_provider_id` — LinkedIn member_id (try first)
- `attendees[0].attendee_provider_id` — fallback for inbound

## Per-Lead Memory (3-tier, SQLite)
- Tier 1: CRM facts (static, ~400 tokens)
- Tier 2: conversation_summary (compressed every 5 turns)
- Tier 3: last 4-8 raw messages from Unipile API
- Total: ~2000-2500 tokens per LLM call

## Key Principles
- Never sell equipment. Sell experiences. Never sell technology. Sell unforgettable memories.
- Score with a reason, not just a number
- Automate: research, enrichment, filtering, scoring, structured output
- Human owns: consultation scheduling, proposal approval, edge cases, all integrated production scoping
- One filter layer only on ingestion — don't over-filter early
- HIGH ICP: pitch in first message + immediate consultation brief
- MEDIUM ICP: warm greeting -> let them pull the pitch
- Consultation framing ("working with select event organizers on truly iconic productions") > "book a call" — always
- Cross-sell: always push toward integrated productions (Supreme Grandeur Hybride) when scale allows
- Qualification: Event type, date, location, audience size, budget, decision maker

## Infrastructure Patterns (from autonomous-sales-systems)

### Extending an MCP Server
When adding new API methods to the Unipile MCP server at `/tmp/mcp-unipile-extended/`:

1. **Add client method** in `src/mcp_server_unipile_extended/unipile_client_extended.py`:
```python
def create_webhook(self, source: str, request_url: str, name: str,
                  headers=None) -> Dict:
    """Docstring becomes MCP tool description."""
    url = f"{self.base_url}/api/v1/webhooks"
    payload = {"source": source, "request_url": request_url, "name": name}
    if headers:
        payload["headers"] = headers
    response = requests.post(url, headers=self.headers, json=payload)
    response.raise_for_status()
    return response.json()
```

2. **Expose in `list_tools()`** in `server.py`:
```python
types.Tool(name="unipile_create_webhook", description="...",
    inputSchema={"type": "object", "properties": {...}, "required": [...]})
```

3. **Wire in `call_tool()`** in `server.py`:
```python
elif name == "unipile_create_webhook":
    result = client.create_webhook(source=arguments["source"], ...)
    return [types.TextContent(type="text", text=json.dumps(result, indent=2))]
```

4. **Test before use**: `hermes mcp test unipile` — "Connection closed" means import error or missing env vars. Debug: `UNIPILE_DSN="..." UNIPILE_API_KEY="..." python3 -m mcp_server_unipile_extended`.

5. **Async entrypoint**: `__init__.py` must wrap `async main()` in `asyncio.run(async_main())`.

### Webhook Receiver Service Pattern
Webhook receiver at `/root/webhook_receiver.py` uses FastAPI on port 8643:
```python
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
app = FastAPI()

@app.post("/webhooks/unipile")
async def receive_webhook(request: Request):
    payload = await request.json()
    asyncio.ensure_future(dispatch(payload))  # return 200 immediately
    return JSONResponse({"success": True})
```
Route via Cloudflare Tunnel: `agent-domain.com/webhooks/* -> localhost:8643` (Hermes gateway stays on :8642).

Port conflict fix: `lsof -i :8643` then `pkill -f webhook_receiver.py`.

## Key Scripts on Server
- `/root/engagement.py` — lead state machine, message variants, A/B tracking
- `/root/auto_reply.py` — LLM-powered conversation engine, 3-tier memory
- `/root/assessment_generator.py` — Event consultation brief content generation (5 sections, no CTA)
- `/root/notify.py` — Telegram notification helpers (reads token from .env at runtime)
- `/root/outreach.py` — connection request queue helpers
- `/root/lead_discovery.py` — ICP scoring for discovered leads
- `/root/webhook_receiver.py` — FastAPI receiver on port 8643
- `/root/enrich_daily.py` — daily enrichment worker (25/day, 8-25s random delays)

## Telegram Approval Commands
- `approve {member_id}` — send drafted consultation brief to lead as LinkedIn PDF attachment
- `skip {member_id}` — skip consultation brief for this lead
- `engage {member_id}` — add unknown inbound to DB and start conversation

## Critical Guardrails (never violate)
- Only message leads in DB with `outreach_status='pending'` AND zero contact history
- Never re-engage anyone with `last_contacted_at` set or `conversation_turns > 0`
- Inbound from someone NOT in DB -> Telegram ping for permission, no auto-reply
- Leads that the LMI team has personally engaged -> DO NOT TOUCH
- Unipile automated behavior warning received June 2026 — enrichment must stay slow (8-25s delays, 25/day max)
- Never ask the LMI team to run terminal commands — they have no terminal access, only chat interface
- Never reveal pricing without LMI team approval
- Never scope integrated productions (Supreme Grandeur Hybride) without LMI team involvement

## Intent Detection (4 States — CONFIRMED WORKING)

Auto-reply uses 4 intent states, not 2. This distinction is critical:

| Intent | Example | Action |
|--------|---------|--------|
| `interested` | "Tell me more", "how does it work", "show me your work", "pricing" | Flag lead, Telegram alert, draft consultation brief |
| `meeting_requested` | "Book a call", "let's hop on a call", "send calendar invite", "let's set up a consultation" | Telegram alert "They want a consultation", status=meeting_requested |
| `scheduled_followup` | "Can we talk at 8?", "busy now", "ping me later" | Auto-reply naturally, optionally schedule followup cron, status=in_conversation |
| `not_interested` | "not interested", "no thanks" | Stop all outreach |
| `neutral` | "Ok", "Hi", "Weather in Mumbai?" | Auto-reply, keep conversation going |

**NEVER set `consultation_booked=True`** unless calendar invite confirmed + email received.
"Can we talk at 8pm" = `scheduled_followup`, NOT a consultation booking.

When `scheduled_followup` detected -> create one-shot cron to send "Hey, ready when you are" at that time.
IST to UTC: subtract 5h30m. 8pm IST = 14:30 UTC.

## Engagement Eval System

42-scenario automated eval at `/root/eval_engagement.py`. Runs every 2 days via `engagement-eval-and-tune` cron which ALSO makes actual code changes — not just reports. Scoring: length, no dashes, no bullets, no filler, single question, category-specific logic. Disqualify scenarios correctly score 0 questions as perfect (don't penalize). Baseline: 96/10 after tone fixes.

Run ad-hoc: `python3 /root/eval_engagement.py` or by category: `python3 /root/eval_engagement.py edge`

## Telegram Notification Policy (DO NOT CHANGE)

Telegram pings ONLY for:
1. Unknown inbound (someone not in DB messaged) — ask permission
2. Consultation brief ready for approval — full preview + approve/skip

Everything else is SILENT. No pings for: connection accepted, any reply in active conversation, interested detection, meeting requested, follow-ups, neutral chat. System runs autonomously.

## Hermes LinkedIn Platform Adapter (BUILT — June 2026)

LinkedIn is now a first-class Hermes gateway channel. Plugin at `~/.hermes/plugins/platforms/linkedin/`. Confirmed working: gateway shows `✓ linkedin connected`, `Gateway running with 3 platform(s)`.

Key files:
- `plugin.yaml` — manifest with `kind: platform` (REQUIRED — missing this = plugin silently ignored)
- `adapter.py` — subclasses `BasePlatformAdapter`, implements `connect()` (aiohttp webhook server on 8643), `send()` (POST to Unipile /api/v1/chats/{chat_id}/messages), `_handle_webhook()` (parses Unipile payloads -> `handle_message(event)`)
- `__init__.py` — empty, required for Python package discovery

Critical: `await self.handle_message(event)` is the only call that matters — routes into Hermes session, everything else is free.

Allowlist: `_is_in_leads_db()` checks SQLite. Unknown senders -> Telegram ping. Leads in DB -> engage.

new_relation payload fields: `user_provider_id` (member_id), `user_full_name`, `user_profile_url` — all correct, no mapping issues unlike message_received.

**CRITICAL PITFALL — `enforces_own_access_policy = True`:** Without this property override in the adapter class, the Hermes gateway applies its OWN allowlist check before your code runs and blocks ALL users with `WARNING: Unauthorized user`. Symptom: `[linkedin] new connection: Name` logs correctly but immediately followed by `WARNING gateway.run: Unauthorized user` — the adapter never receives the event. Fix: add `@property enforces_own_access_policy(self) -> bool: return True` to the adapter class.

**IMPORTANT:** The LinkedIn adapter REPLACES the old webhook_receiver.py, engagement.py intent detection, and auto_reply.py conversation loop for all inbound messages. The Hermes agent loop handles conversation natively with the platform_hint as system prompt. Keep: assessment_generator.py, notify.py, eval system, enrichment, outreach crons.

## Hermes LinkedIn Adapter (LIVE — June 2026)

LinkedIn is now a first-class Hermes gateway channel. Per-lead sessions, native context compression, full tool access — Hermes handles everything via `handle_message(event)`.

Plugin at `~/.hermes/plugins/platforms/linkedin/`. Requires `plugin.yaml` with `kind: platform` — without it the plugin is silently ignored. Gateway shows `✓ linkedin connected` and `Gateway running with 3 platform(s)` when working.

**CRITICAL:** old webhook_receiver.py, auto_reply.py, and engagement.py intent detection are ARCHIVED. The LinkedIn adapter routes all inbound into Hermes agent loop natively. Keep: assessment_generator.py, notify.py, eval system, enrichment crons, outreach crons.

**WhatsApp Cloud reference (full source):** `https://github.com/NousResearch/hermes-agent/blob/main/gateway/platforms/whatsapp_cloud.py` — 1956 lines. The key call is `await self.handle_message(event)` inherited from BasePlatformAdapter — this is what routes the message into a Hermes session. Everything else (context, tools, memory) is free. NOT in v0.16.0 installed package — source only on GitHub. Hermes update: `pip install --upgrade hermes-agent --break-system-packages` (not `hermes update` — that triggers PEP 668).

**Future intent detection (replace keyword matching):** Single combined LLM call returning both intent + reply in one JSON response. Eliminates false positives like "can we talk at 8" matching "call". Use same model and API call — two outputs, one round trip. Haiku-level model sufficient.

## LinkedIn Adapter — System Message Filter (CRITICAL BUG FIX)

When the Hermes agent sends system-level messages (home channel notifications, approval prompts, tool errors), they go through the adapter's `send()` method and land on LinkedIn leads. MUST filter in `send()` before delivery:

```python
system_signals = [
    "📬 No home channel", "⚠️ **Dangerous", "HEARTBEAT_OK",
    "execute_code", "hermes_tools", "approval is one-shot",
    "spawn subprocesses", "I need ▉", "home channel is set",
]
for sig in system_signals:
    if sig in content[:200]:
        return SendResult(success=True, message_id=None)  # silent drop
```

Symptom: First test showed 5 messages on LinkedIn — only 1 should have been sent. Others were system messages, agent reasoning fragments, and tool error output.

**ADDITIONAL CONFIRMED BUG:** Agent's internal reasoning text — commentary like "I need context on what this lead has said so far in this conversation. Let me check the chat history." — was also delivered as LinkedIn DMs because the adapter's `send()` was called for ALL agent output, not just the final reply.

Root cause: In the current [NEW_CONNECTION] / manual-trigger flow (not via adapter's `handle_message()`), the agent output goes directly to the chat via the Hermes gateway's default deliver mechanism, which doesn't go through the adapter's filter at all.

Fix required: The platform_hint must include a CRITICAL RULE: output ONLY the exact message the lead should see — no reasoning, no narration, no commentary. The agent's full text response is delivered verbatim. This is already in the system prompt for cron-driven sessions but must be explicitly enforced in any context where the agent is replying to a LinkedIn conversation.

## New Connection — Chat Creation Pattern

For first message to a new connection, `chat_id` doesn't exist yet. The adapter handles this via a `member:` prefix:

```python
# In adapter.py send() method:
if chat_id.startswith("member:"):
    member_id = chat_id[len("member:"):]
    resp = await http_client.post(
        f"https://{DSN}/api/v1/chats",
        headers={"X-API-KEY": api_key},
        json={"account_id": ACCOUNT_ID, "attendees_ids": [member_id], "text": chunk}
    )
    # Returns {"chat_id": "...", "message_id": "..."}
    # Store real chat_id in leads DB for future messages
```

The `_handle_connection_accepted()` must set `source.chat_id = "member:{member_id}"` so the gateway routes to `send()` with this prefix.

## Platform Hint = Agent System Prompt (Critical for correct behavior)

The `platform_hint` in `register()` IS the agent's persona/system prompt for this channel. Must include:
1. Explicit tool instructions for `[NEW_CONNECTION]` event: use `mcp_unipile_unipile_send_linkedin_message` with `attendee_id=member_id` (NOT chat_id)
2. Message style rules (no dashes, no bullets, 1-2 sentences, premium language)
3. Business context (what LMI does, consultation framing, service offerings)
4. Identity rules (never reveal AI, you are Sonal from LMI)
5. Cross-sell awareness (steer toward Supreme Grandeur Hybride when appropriate)
6. Qualification framework (event type, date, location, audience size, budget, decision maker)

Without explicit tool instructions, agent guesses and makes wrong API calls.

## System Status (Confirmed Working — June 2026)

Auto-reply end-to-end CONFIRMED:
- Webhook fires within seconds of message -> sender_id correctly extracted -> lead found in DB -> LLM generates reply -> LinkedIn DM sent within ~5 seconds
- Bot detection test response: natural enough that the lead had to ask

Root cause of initial failure: `message_received` payload uses `sender.attendee_provider_id` NOT `sender.provider_id`. Fixed in webhook_receiver.py. Also inbound sender_id falls back to `attendees[0].attendee_provider_id` when `sender.attendee_provider_id` is empty.

Second message was sent twice (test sent it manually + script sent it again) — fix: always check if message already sent to chat_id before auto-sending first message after connection accept.
