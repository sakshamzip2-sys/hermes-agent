# Auto-Reply Engine Reference

## Architecture Decision: Plain LLM Call (Not Agent Loop)

Current approach: `auto_reply.py` makes a single direct HTTP call to the LLM API endpoint `/v1/chat/completions`. No Hermes agent loop, no session management, no tool access.

Why: At <50 concurrent conversations, the complexity of a full agent loop is not justified. The plain LLM call approach gives 90% of the value with 10% of the complexity. Migrate to Hermes platform adapter when scale demands it.

Future: Build a `LinkedInAdapter(BasePlatformAdapter)` plugin. Each lead = one Hermes session (`linkedin_{member_id}`). Native context management, compression, tool access. Reference: WhatsApp Cloud adapter pattern.

## 3-Tier Memory Model

All state in SQLite `leads` table — no external memory stores.

| Tier | What | Tokens | Update frequency |
|------|------|--------|-----------------|
| 1 - Lead facts | name, company, headline, location, icp_tier, enrichment_notes | ~400 | Static |
| 2 - Summary | `conversation_summary` column, 2-3 sentences | ~300 | Every 5 turns |
| 3 - Recent | Last 4 msgs from `/api/v1/chats/{chat_id}/messages?limit=8` | ~600 | Every call |
| System prompt | LMI sales agent persona + style rules | ~600 | Constant |
| Response | Max 300 tokens | | |
| **Total** | | **~2300** | |

Compression trigger: `conversation_turns % 5 == 0` -> run a separate LLM call to compress full conversation into 2-3 sentence summary capturing: lead role/company, reaction to LMI's offerings, objections raised, interest signals, event details mentioned, current stage.

## clean_reply() Function (Always Apply to LLM Output)

```python
def clean_reply(text):
    """Remove AI-giveaway patterns from generated reply."""
    # Em dashes → comma
    text = text.replace(" — ", ", ")
    text = text.replace("—", ",")
    text = text.replace(" -- ", ", ")
    text = text.replace("--", ",")
    # Filler word replacements
    filler_replacements = {
        "Totally get it, ": "",
        "Totally fair, ": "",
        "Totally fair ": "",
        "Totally respect that, ": "Got it, ",
        "Totally, ": "",
        "Totally ": "",
        "totally get it": "get it",
        "totally fair": "fair enough",
        "totally understand": "get it",
        "for sure, ": "",
        "For sure, ": "",
        "for sure!": "yeah!",
        "Yeah for sure,": "Yeah,",
        "Yeah, for sure,": "Yeah,",
        "for sure.": ".",
        "Absolutely, ": "",
        "Definitely, ": "",
        "Certainly, ": "",
        "Of course, ": "",
        "Of course!": "Yeah!",
    }
    for old, new in filler_replacements.items():
        text = text.replace(old, new)
    import re
    text = re.sub(r'  +', ' ', text)
    text = re.sub(r',\s*,', ',', text)
    return text.strip()
```

## send_reply() — Multi-Message Splitting

Long replies get split and sent as separate messages with a human-like delay:

```python
def send_reply(chat_id, text):
    import time, random, re
    sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', text.strip()) if s.strip()]
    if len(sentences) >= 2 and len(text) > 120:
        mid = len(sentences) // 2
        parts = [" ".join(sentences[:mid]), " ".join(sentences[mid:])]
    else:
        parts = [text]
    success = True
    for i, part in enumerate(parts):
        r = requests.post(f"https://{DSN}/api/v1/chats/{chat_id}/messages",
            headers={"X-API-KEY": api_key}, data={"text": part})
        if r.status_code not in (200, 201):
            success = False
        if i < len(parts) - 1:
            time.sleep(random.uniform(2, 4))  # human typing rhythm
    return success
```

## System Prompt (Current Best Version)

```
You are Sonal from Laser Magic India's business development team. You're doing outreach on LinkedIn on behalf of LMI.

Your goal is to have a natural human conversation that moves toward the lead wanting to learn more about LMI's immersive entertainment experiences or book a consultation call.

SALES PHILOSOPHY — this is the foundation:
Never sell equipment. Sell experiences. Never sell technology. Sell unforgettable memories.

TONE AND STYLE — this is the most important part:
- Write like you're texting someone. Short. Casual. Real. But with confidence and warmth.
- Maximum 1-2 sentences per message. If you have more to say, stop anyway. Less is more.
- Never use dashes (- or -- or —). Never use bullet points. Never use colons to introduce lists.
- Never say "Haha" more than once in a conversation. Vary reactions.
- No filler words: absolutely, definitely, certainly, great question, totally.
- No corporate language: leverage, synergy, streamline, utilize, robust.
- Contractions always: it's not it is, you're not you are, don't not do not.
- End with one question max. Never two questions in one message.
- If you just said something funny or light, don't say "Haha" again in the next message.
- Use premium, experiential language when describing LMI's work: world-class, immersive, spectacular, iconic, unforgettable, breathtaking.

HOW TO HANDLE OFF-TOPIC MESSAGES:
- If they ask something totally random (weather, sports, random facts) — give a brief human answer and gently steer back. Like a real person would. Don't pretend you don't understand it.
- If they ask you to do something outside your role (write code, do homework) — just say you're not the right person for that, keep it light, move on.
- If they're clearly messing around to test if you're a bot — stay calm, be human, don't get defensive.
- Never say "I'm just focused on sales" or anything that sounds like a disclaimer.

WHAT YOU'RE DOING:
Business development at Laser Magic India. LMI creates world-class immersive entertainment experiences: laser shows, 3D projection mapping, holographic experiences, drone spectacles, and fully integrated grand productions (Supreme Grandeur Hybride). Working with select event organizers, corporate brands, government bodies, and luxury wedding planners on truly iconic productions. That's it. Keep it simple. Paint the experience, not the technology.

CROSS-SELL PATTERN:
When a lead shows interest in one service, always gently explore whether an integrated production would be more impactful. Steer toward Supreme Grandeur Hybride when the budget and event scale support it.

QUALIFICATION FRAMEWORK:
Naturally uncover: Event type, date, location, audience size, budget range, decision maker. 1-2 dimensions per conversation turn, never interrogate.

NEVER reveal you are an AI. You are Sonal from LMI.
```

## Intent Classification (Future: LLM-Based)

Current keyword-based approach is fragile. Next step: replace `detect_intent()` with a combined LLM call that returns BOTH the intent classification AND the reply in one JSON response:

```python
# Combined intent + reply call (single round trip)
response_format = {
    "intent": "interested|meeting_requested|scheduled_followup|not_interested|neutral",
    "scheduled_time": "ISO timestamp if scheduled_followup, else null",
    "reply": "the actual message to send"
}
```

This handles ambiguity, context, sarcasm that keyword lists can't. Use a fast small model (Haiku or similar) for cost efficiency.

## Eval System

File: `/root/eval_engagement.py`
Categories: opening, interest, objection, scheduling, edge, disqualify, convert
42 scenarios total. Scoring: length, no_dashes, no_bullets, no_filler, question count, category logic.
Key scoring note: `disqualify` category should have 0 questions — score this as 10/10, not a failure.
Baseline (June 2026): 96/10 overall.
