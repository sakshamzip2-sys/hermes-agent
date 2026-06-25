# B2B SDR Skill Research Notes — Adapted for Immersive Entertainment B2B Sales
# Source: github.com/iPythoning/b2b-sdr-hermes-skill + dev.to/nimay_04 article
# Adapted for: Laser Magic India (LMI) — premium immersive entertainment experiences

## Key Principles (from dev.to article)

Agent should handle: research, enrichment, filtering, scoring, structured output
Human should own: final outreach priority, strategic account selection, nuanced judgment on edge cases, messaging that depends on context the public web doesn't show

"This is the difference between useful automation and lazy automation."

Score with a REASON, not just a number. Output should be:
  company, contact, role, industry_fit, size_fit, signal, score, confidence, reason[], review_required
NOT just a flat CSV with 60 names and zero context.

## B2B Sales Pipeline (10 Stages from SKILL.md) — Adapted for LMI

Stage 1: Lead Capture — source detection (event industry contacts, government RFP portals, wedding planning platforms, corporate event directories), duplicate check, CRM record creation
Stage 2: Qualification — natural conversation, uncover event type, date, location, audience size, budget range, decision maker. 1-2 dimensions per turn
Stage 3: CRM Entry — structured record with all required fields
Stage 4: Research & Enrichment — 3-layer: organization website/social media, event history signals, contact enrichment
Stage 5: Quotation — LMI team approval required before sending ANY pricing (starting prices: Laser Shows ₹1,00,000+, 3D Projection Mapping ₹3,00,000+, Holographic Experiences ₹3,50,000+, Drone Shows ₹15,00,000+, Supreme Grandeur Hybride ₹60,00,000+)
Stage 6: Negotiation — handle objections, escalate beyond authorization matrix. Key objection patterns: "we've never done laser shows before" (educate on impact), "budget is tight" (start with a single service, upsell later), "we need to see it first" (offer past event portfolio + video reels)
Stage 7: Reporting — daily pipeline table, weekly funnel analysis
Stage 8: Nurture — cold leads monthly, won quarterly, lost quarterly re-engagement
Stage 9: Email Outreach — Day 0/3/7/14 sequence, reply breaks sequence
Stage 10: Multi-Channel Orchestration — market-adaptive channel priority

## Qualification Scoring Thresholds (adapted from BANT for LMI)

Qualification framework: Event Type + Date + Location + Audience Size + Budget + Decision Maker

Qualification >= 4/6 AND ICP >= 7 -> hot_lead, prioritize
Qualification 2-3/6 OR ICP 4-6 -> warm_lead, continue advancing
Qualification <= 1/6 AND ICP <= 3 -> cold_lead, enter nurture pool

## Dynamic ICP Score Adjustments

+1 fast reply (< 1 hour)
+2 asks for quote/pricing/budget discussion
+2 mentions competitor (other event production companies)
+1 sends event brief or RFP
+1 asks about timelines/logistics/venue details
+1 mentions past large-scale events
+2 mentions government or corporate brand name
-1 no reply 7 days
-3 requests removal
-5 marked as spam
-2 bounced email

## Email Sequence Timing

Day 1: Personalized intro (reference their event history/organization + relevant LMI capability)
Day 3: Value-add (past event portfolio highlight, industry insight on immersive entertainment trends)
Day 7: Direct ask (specific recommendation based on their upcoming event type)
Day 14: Final follow-up (urgency or new angle, e.g. "We just completed a spectacular drone show for [brand] — thought this might inspire something for your upcoming event")
-> If reply at any step: update CRM status, enter conversation mode
-> If no reply after 4 touches: move to nurture pool

## Quotation Authorization Protocol

Triggers requiring LMI team approval before responding:
- Customer asks "how much", "price", "cost", "quote", "budget", "what would it cost"
- Response would contain specific numbers + currency
- Delivery/event date commitment (specific dates, not general ranges)
- Payment terms discussion
- Custom production scope changes

Lock conversation ("Let me put together a detailed concept note and estimate for you") -> send draft to LMI team -> wait for [APPROVE]
Timeout: 2 hours. At 1hr send reminder. At 2hrs escalate urgently.
Never fabricate/estimate while waiting.

## Negotiation Authorization Matrix

| Parameter | Agent Can Offer | Requires LMI Team |
|-----------|----------------|----------------|
| Price discount | Up to 5% | > 5% |
| Payment terms | Standard (50% advance, 50% post-event) | Non-standard/extended |
| Event date change | Standard +/- 5 days | > 5 days deviation |
| Scope additions | Minor additions within same category | New service categories or integrated productions |
| Multi-event packages | Acknowledge interest | All package pricing |

## Message Length Rules (applies to our outreach)

LinkedIn message: 3-5 sentences, under 100 words
Email body: under 200 words, subject < 10 words
Lead with the value in sentence 1 — greetings max 5 words

Anti-verbosity:
- Never repeat what they said back
- Never explain your reasoning process
- Never stack more than 1 question per message
- Never use: "I'd be happy to", "Absolutely!", "Great question!"

## ICP for Laser Magic India (translated from generic template)

Tight ICP definition:
- Government/tourism boards planning national celebrations, cultural festivals, Republic Day, Independence Day events, state-level ceremonies
- Corporate event managers at Fortune 500 / top-tier companies (Microsoft, Goldman Sachs, HP, Google, Amazon-level)
- Luxury wedding planners and high-net-worth family event coordinators
- Event management agencies handling large-scale productions (500+ audience)
- Sports and entertainment organizers (IPL, award ceremonies, concerts, stadium events)
- Brand activation and product launch managers

Disqualifiers: Individual hobbyists, small birthday/house party planners, students, budget events under ₹50,000, vendors selling competing services, recruitment/job seekers

## Research Enrichment Layers

Layer 1 — Website/Social: organization size, event history, past productions, venue partnerships, social media following, contact info
Layer 2 — Event signals: upcoming events (LinkedIn posts, news articles, tender announcements), team growth in events division, past collaborations with entertainment/production companies
Layer 3 — Contact enrichment: decision maker names, emails, roles (Event Head, CMO, Wedding Planner Lead, Tourism Board Secretary)

Save research findings to CRM notes so next cron run doesn't re-research same company.

## Cron Schedule Pattern (from SKILL.md)

New leads: every 4 hours
Stalled leads: weekdays 9:00 (> 5 business days no contact)
Quote follow-up: weekdays 10:00 (> 3 days since sent)
Email sequences: daily 11:00 (Day 3/7/14 due messages)
Lead discovery: daily 10:00
Weekly report: Monday 9:00
Nurture check: Monday 9:00

## Key LMI Services and Starting Prices

| Service | Starting Price |
|---------|---------------|
| Laser Shows | ₹1,00,000+ |
| 3D Projection Mapping | ₹3,00,000+ |
| Holographic Experiences | ₹3,50,000+ |
| Drone Shows | ₹15,00,000+ |
| Supreme Grandeur Hybride (flagship integrated production) | ₹60,00,000+ |
| Intelligent Lighting | Custom quote |
| Water Screen Shows | Custom quote |
| Fountain Shows | Custom quote |
| Fireworks Integration | Custom quote |

**Cross-sell pattern:** Always push toward integrated productions (Supreme Grandeur Hybride) when event scale and budget allow. A laser show lead could become a ₹60L+ integrated production client.

## Immersive Entertainment B2B Sales Context

Unlike SaaS or consulting sales, immersive entertainment B2B has unique dynamics:
- **Visual proof is everything** — portfolio videos, past event footage, and concept renders close deals faster than any pitch deck
- **Seasonality matters** — wedding season (Oct-Feb), festival season (Sep-Nov), corporate event clusters (Q4/Q1), Republic Day/Independence Day cycles
- **Venue constraints drive scope** — indoor vs outdoor, power availability, ceiling height, weather exposure all affect what's possible
- **Decision cycles are event-driven** — leads have hard deadlines (the event date), creating natural urgency
- **Word of mouth is king** — one spectacular government event can generate 10+ referrals
- **Budget anchoring** — always lead with the experience vision, then work backward to budget. Never lead with price.
- **Premium positioning** — LMI competes on spectacle and execution quality, not price. Never discount to compete with budget production houses.

## Source Repo Notes

github.com/iPythoning/b2b-sdr-hermes-skill
Key files:
- SKILL.md: Full 10-stage pipeline, cron patterns, security protocols
- workspace/AGENTS.md: Detailed per-stage operating manual, negotiation matrix, ICP scoring
- workspace/SOUL.md: Identity, communication style, memory protocol, anti-verbosity rules
- cron/sdr-schedules.yaml: Pre-built cron schedule definitions
- examples/: Industry-specific configurations

Install: hermes skills install github:iPythoning/b2b-sdr-hermes-skill
(We are NOT installing this directly — we're adapting its patterns for LMI's system)
