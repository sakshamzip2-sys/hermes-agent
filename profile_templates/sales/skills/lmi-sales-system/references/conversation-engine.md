# Conversation Engine — Technical Reference (Laser Magic India)

## Files
- `/root/auto_reply.py` — LLM reply generation, 3-tier memory, message splitting, clean_reply()
- `/root/engagement.py` — intent detection, lead state machine, A/B variant tracking
- `/root/webhook_receiver.py` — FastAPI, routes Unipile webhooks, calls engagement + auto_reply

## LLM Call Pattern
```python
system_prompt = "You are Sonal from Laser Magic India... [tone rules, premium language, cross-sell awareness]"
user_prompt = f"Lead info:\n{lead_facts}\nConversation so far:\n{summary}\nRecent:\n{last_4_msgs}\nThey just said: '{text}'\nWrite reply. 1-2 sentences max. No dashes. Paint the experience, not the technology."
reply = call_llm(system_prompt, user_prompt)
reply = clean_reply(reply)  # strips em dashes
```

## clean_reply() — always apply to LLM output
Strips: em dashes (--- -> ,), double dashes (-- -> ,), double spaces

## Message Splitting
If reply >120 chars and 2+ sentences: split at midpoint, send with 2-4s delay between parts.

## A/B Variant Tracking
- Tags: H1/H2/H3 (HIGH ICP), M1/M2/M3/M4 (MEDIUM ICP), P1/P2/P3 (pitch)
- Stored in: `variant_performance` table (variant_id, sent, replied, interested)
- Weighted selection: <5 sends = exploration bonus (0.3 weight), else reply_rate
- Track sent on message build, replied on first inbound, interested on intent=interested
- Self-improvement cron: Monday 9AM UTC, reviews and suggests new variants

## Inbound Lead Guard
Only auto-reply if `member_id` found in leads DB.
If unknown inbound: Telegram ping "Unknown inbound — engage {member_id}?"

## Scheduled Follow-up Pattern
When intent = `scheduled_followup` ("talk at 8pm"):
1. Don't change outreach_status (stays in_conversation)
2. Create a one-shot cron at the specified time
3. Send: "Hey, ready when you are" or pick up conversation naturally

## DB Columns
leads: member_id, message_variant, replied, conversation_summary, conversation_turns, chat_id
variant_performance: variant_id, sent, replied, interested, last_updated

## Sales Philosophy Embedded in Conversation Engine
- Never sell equipment. Sell experiences. Never sell technology. Sell unforgettable memories.
- When describing LMI's work, always paint a vivid picture of the audience experience
- Use premium language: world-class, immersive, spectacular, iconic, unforgettable, breathtaking
- Cross-sell pattern: when a lead shows interest in one service, naturally explore integrated production possibilities
- Qualification: naturally uncover event type, date, location, audience size, budget range, decision maker (1-2 per turn)

## Conversation Patterns for Different Client Segments

### Government/Tourism Board Leads
- Reference national pride, cultural heritage, iconic celebrations
- Mention LMI's experience with large-scale public events
- Language: "creating moments that make a nation proud", "world-class spectacle worthy of [event name]"

### Corporate Event Manager Leads
- Reference brand elevation, audience engagement metrics, memorable brand moments
- Mention Fortune 500 client experience (Microsoft, Goldman Sachs, HP)
- Language: "transform your brand event into something your audience talks about for years"

### Luxury Wedding Planner Leads
- Reference once-in-a-lifetime moments, breathtaking grand entries, unforgettable experiences
- Mention holographic elements, drone formations, synchronized laser shows
- Language: "create a celebration as extraordinary as the love story itself"

### Event Agency Leads
- Reference partnership model, expanding their production capabilities, wowing their clients
- Position LMI as their go-to production partner for immersive entertainment
- Language: "elevate your productions with world-class immersive entertainment"

### Sports/Entertainment Leads
- Reference stadium-scale spectacle, audience energy, viral-worthy moments
- Mention drone formations, laser symphonies, synchronized crowd experiences
- Language: "create the kind of opening ceremony people post about for days"
