# Laser Magic India Sales System Architecture

Designed for: Laser Magic India (LMI) immersive entertainment sales
Target: Government/tourism boards, corporate event managers (Fortune 500-level), luxury wedding planners, event agencies, sports/entertainment organizers
Channels: LinkedIn + Email only (Unipile MCP)
CRM: SQLite at /root/unipile_webhooks.db (leads table)
Daily limits: 50 connection requests + 100 messages total
  - ~50 of those 100 messages come from inbound (connection acceptances replying)
  - ~50 are proactive outreach to warm existing network contacts

---

## System 1: Lead Generation

### Sub-system 1A — Signal-Based Discovery (Cron, Daily)
- Monitor LinkedIn for event industry professionals posting about upcoming events, government tenders, corporate event planning, luxury weddings, festival organizing
- These are CANDIDATES, not immediate outreach targets — drop into CRM with signal tag
- Tools: `unipile_search_linkedin_people`, `unipile_search_linkedin_companies`, `unipile_search_linkedin_jobs`

### Sub-system 1B — Existing Network Mining (one-time deep scan)
- Scan all connections via `unipile_get_connections` (paginate with cursor)
- Score each connection against ICP using keyword-based scoring (see references/icp-scoring-logic.md)
- Store ALL in CRM — one filter layer: "could this ever be relevant for immersive entertainment?" if yes, save it
- Output: ranked CRM list by ICP score + reason per person
- Network should contain: event professionals, government officials, corporate marketing leaders, wedding planners, hospitality industry contacts

### Sub-system 1C — Enrichment
- For any lead ICP >= 5: research company/organization website, LinkedIn page, event history signals
- Key principle: score WITH reason (e.g. "Tourism Board Director, manages national celebrations, audience 10,000+")

### ICP Tiers
- HIGH (8-10): immediate outreach, personalized connection note
- MEDIUM (5-7): outreach with slightly different angle, plain connection request
- LOW (2-4): save to CRM, tag "future potential", no outreach yet
- DISQUALIFIED (<2): archived, no action

---

## System 2: Lead Engagement (Outreach)

### Sub-system 2A — Connection Requests
- HIGH ICP (8+): personalized note (max 300 chars), reference their specific event/organization
- MED/LOW: plain connection request (conserve LinkedIn note quota)
- Fallback on Unipile error: plain request, log error, never crash
- Rate: max 50/day

### Sub-system 2B — Outreach & Conversation Engine

CRITICAL DESIGN (corrected from earlier drafts):
- System activates on REPLY — NOT on a fixed timer sequence
- No rigid Day 0/Day 3/Day 7/Day 14 cadence. Conversation-driven.
- The sequence only kicks in if they DON'T reply after connection.

Lead states:
| State | Trigger | Next Action |
|-------|---------|-------------|
| CONNECTED_NO_MESSAGE | Connection accepted | Send first touch once |
| MESSAGED_NO_REPLY | First message sent, no reply | Follow up at day 5 |
| FOLLOW_UP_1_SENT | Day 5 follow-up sent | Final touch at day 10 |
| PARKED_NURTURE | Day 10 no reply | No more outreach, nurture pool |
| IN_CONVERSATION | Any reply received | Agent handles, advances qualification |
| QUALIFIED | Interest signal in conversation | Trigger Event Consultation Brief (2C) |
| CONSULTATION_BOOKED | Consultation confirmed | Hand off to System 3 |

Qualification tracked per lead in CRM: Event Type, Date, Location, Audience Size, Budget Range, Decision Maker
Qualification >= 4/6 AND ICP >= 7 -> hot lead, prioritize
Qualification 2-3/6 OR ICP 4-6 -> warm lead, continue
Qualification <= 1/6 -> cold, park in nurture

### Sub-system 2C — Event Consultation Brief (key differentiator)
- Triggers when prospect shows interest (IN_CONVERSATION -> QUALIFIED)
- Agent researches: organization type, event history, scale, venue, audience profile, brand alignment
- Generates 1-page "Event Experience Concept" specific to their event type
- Shows: what's possible for their event, which LMI services fit, how the experience transforms their audience
- Requires LMI team approval before sending
- Purpose: prospect feels real creative effort was made, sets premium buying frame before consultation

### Cross-Sell Pattern (CRITICAL)
Always push toward integrated productions. A lead interested in laser shows should be shown the vision of Supreme Grandeur Hybride when their event scale and budget support it:
- Laser Show lead -> "Imagine if we combined that with 3D projection mapping on the venue facade..."
- Drone Show lead -> "What if we synchronized the drone formation with a ground-level laser symphony..."
- Wedding lead -> "Picture the grand entry with holographic elements leading into a fireworks and drone finale..."

---

## System 3: Closing & Post-Consultation

### Sub-system 3A — Pre-Consultation Brief
- Auto-generated before each call: qualification data so far, signal that got them here, organization context, event details, talking points, which LMI services to propose
- Delivered to LMI team via Telegram

### Sub-system 3B — Quotation & Follow-up
- Agent drafts proposal after consultation
- Requires LMI team approval before sending (always — no exceptions)
- Follow-up sequence if no response to proposal
- Starting prices reference: Laser Shows ₹1,00,000+, 3D Projection Mapping ₹3,00,000+, Holographic Experiences ₹3,50,000+, Drone Shows ₹15,00,000+, Supreme Grandeur Hybride ₹60,00,000+

### Sub-system 3C — Pipeline Reporting
- Daily Telegram: active conversations, replies, consultations booked
- Weekly: full funnel, conversion per stage
- Stalled alerts: no activity > 5 days on active leads

---

## Human vs. Automation Boundary

Agent owns:
- Research, enrichment, scoring, network mining
- Connection requests
- First-touch messages and follow-ups (if no reply)
- Inbound message responses (conversation handling, qualification advancement)
- CRM updates, daily/weekly reports

LMI team owns:
- Final outreach priority (which HIGH leads to approach first)
- Strategic account selection
- Pricing/quote approval (always, no exceptions)
- Consultation scheduling and conducting
- Event Consultation Brief approval before sending
- Edge cases and messaging requiring private context
- All integrated production (Supreme Grandeur Hybride) scoping

---

## CRM Schema (SQLite — leads table)

Key fields: member_id (UNIQUE), first_name, last_name, headline, public_profile_url, public_identifier,
source, icp_score, icp_tier, icp_reason, role, company, location, industry,
outreach_status, connection_status, last_contacted_at, last_reply_at,
qual_event_type, qual_event_date, qual_location, qual_audience_size, qual_budget_range, qual_decision_maker,
enrichment_notes, consultation_sent, consultation_booked, created_at, updated_at

outreach_status values: pending -> connection_sent -> connected -> first_touch_sent ->
  follow_up_1_sent -> follow_up_2_sent -> in_conversation -> qualified ->
  consultation_booked -> proposal_sent -> closed_won -> closed_lost -> nurture

---

## Cron Schedule Pattern

| Job | Frequency | Purpose |
|-----|-----------|---------|
| Signal discovery | Daily 9am | LinkedIn search for event professionals, new leads to CRM |
| Outreach dispatch | Daily 11am | Send connection requests + due follow-ups |
| Inbound check | Every 4hrs | Process new messages, update CRM, advance qualification |
| Stalled lead alert | Weekdays 9am | Flag active leads with no contact > 5d |
| Weekly report | Monday 9am | Pipeline summary to Telegram |
