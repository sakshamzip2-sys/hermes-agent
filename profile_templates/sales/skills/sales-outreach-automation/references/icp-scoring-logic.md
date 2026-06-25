# ICP Scoring Logic — Laser Magic India Network Mining

Scripts: `/root/save_batch.py` (scorer + saver), `/root/network_mining_runner.py` (stats + list queries)
DB: `/root/unipile_webhooks.db`, table: `leads`

Note: Earlier sessions referenced `/root/network_miner.py` and `/root/process_batch.py` — those were prior names. Current confirmed scripts as of June 2026 are the two above.

## Keyword Lists — Rewritten for LMI's Client Segments

HIGH_KEYWORDS (each match = +2 points, max 6 from this category):
- Government/Tourism: "government", "tourism board", "ministry of", "cultural department",
  "smart city", "public relations officer", "state government", "central government",
  "tourism director", "cultural affairs", "republic day", "independence day",
  "national celebration", "state tourism"
- Corporate Event Decision Makers: "event head", "event director", "cmo", "chief marketing officer",
  "head of events", "vp events", "director of marketing", "brand manager",
  "head of marketing", "corporate communications", "experiential marketing"
- Luxury Wedding: "luxury wedding planner", "wedding designer", "celebrity wedding",
  "destination wedding", "high-end wedding", "premium wedding planner"
- Event Agencies: "event management company", "event agency", "production house",
  "experiential agency", "event production", "live events", "show production",
  "entertainment agency", "event consultant"
- Sports/Entertainment: "sports management", "entertainment director", "concert promoter",
  "stadium events", "ipl", "award ceremony", "music festival",
  "entertainment production", "live entertainment"
- Decision Maker Roles: "founder", "co-founder", "ceo", "chief executive", "owner",
  "managing director", "director", "head of", "vp of", "general manager"

MEDIUM_KEYWORDS (each match = +1 point, max 3 from this category):
- "event manager", "event coordinator", "event planner", "wedding planner",
  "corporate events", "brand activation", "product launch", "pr agency",
  "hospitality", "hotel management", "resort", "convention center",
  "exhibition", "trade show", "conference organizer", "festival",
  "cultural event", "public event", "celebration", "inauguration",
  "entertainment", "production", "creative director", "art director",
  "venue manager", "banquet manager", "catering", "decor"

DISQUALIFY_KEYWORDS (any match = score 1, tier DISQUALIFIED):
- "student", "intern", "seeking", "job seeker", "looking for", "fresher",
  "entry level", "graduate", "university", "college", "professor", "teacher",
  "lecturer", "academic", "researcher", "hospital", "healthcare", "medical",
  "doctor", "nurse", "nonprofit", "non-profit", "ngo", "charity",
  "freelance photographer", "freelance videographer", "dj services",
  "sound engineer", "light technician", "stagehand"

## Bonus Points

- Event professional + decision maker combo: +2 (is_event_professional AND is_dm)
- Large-scale event signal: +1 (mentions "stadium", "arena", "5000+", "10000+", "national")
- Government/corporate + decision maker: +2 (is_gov_or_corporate AND is_dm)
- Premium wedding signal: +1 (mentions "luxury", "destination", "celebrity", "high-end")

where:
- is_event_professional = any of ["event", "production", "entertainment", "wedding", "festival"] in headline
- is_dm = any of ["founder", "owner", "ceo", "co-founder", "director", "managing director", "head of", "vp"]
- is_gov_or_corporate = any of ["government", "ministry", "corporate", "brand manager", "cmo"] (word-boundary matched)

## Tier Cutoffs

- HIGH: score >= 8
- MEDIUM: score >= 5
- LOW: score >= 2
- DISQUALIFIED: score < 2 OR disqualifier keyword found

Max possible score: 10 (capped)

## Word Boundary Matching

Single short keywords (len <= 4, single word) use regex word boundaries to avoid partial matches:
- "ceo" -> matches "CEO" but not "CEO-level"
- "vp" -> matches "VP" but not "development"
- "ipl" -> matches "IPL" but not "multiplier"
- "dj" -> matches standalone "DJ" but not "adjuster"

Multi-word phrases and longer words use simple substring matching.

```python
def kw_match(text, kw):
    if len(kw.split()) == 1 and len(kw) <= 4:
        return bool(re.search(r'\b' + re.escape(kw) + r'\b', text))
    return kw in text
```

## Example Scored Leads (LMI Target Segments)

### HIGH Tier Examples (score 8-10)
- Tourism Board Director (10) — Director, State Tourism Board | Managing national cultural festivals
- Corporate Event Head (9) — Head of Events @ Microsoft India | 50+ events/year
- Luxury Wedding Planner (9) — Founder @ Luxury Weddings Co | Celebrity destination weddings
- Event Agency CEO (9) — CEO @ Grand Events Pvt Ltd | 15+ years, 500+ productions
- Sports Entertainment Director (8) — Entertainment Director @ IPL Franchise | Stadium-scale shows

### MEDIUM Tier Examples (score 5-7)
- Event Coordinator (6) — Event Coordinator @ Fortune 500 Company
- Wedding Planner (5) — Wedding Planner | 100+ events | Bangalore based
- Hotel Events Manager (5) — Events Manager @ Taj Hotels | Banquet & Conference
- Brand Activation Manager (7) — Brand Activation Manager @ Consumer Brand | Product launches
- Festival Organizer (6) — Founder @ Cultural Festival Trust | Annual celebrations

## Network Character (LMI Context)

LMI's target network should skew toward:
- Event industry professionals in India and internationally
- Government officials involved in tourism and cultural affairs
- Corporate marketing and events teams at large companies
- Luxury hospitality and wedding industry contacts
- Sports and entertainment industry decision makers

The MEDIUM pool likely contains additional outreach-worthy contacts whose headlines mention events without using the exact keyword patterns. Manual review of MEDIUM leads is essential.

## ICP Scoring Coverage Notes

The scorer should be calibrated so that:
- Government tourism board officials always score HIGH (these are the highest-value leads for LMI)
- Corporate event heads at Fortune 500 companies always score HIGH
- Luxury wedding planners with "celebrity" or "destination" signal score HIGH
- General event managers score MEDIUM (need qualification conversation to determine scale)
- Consider lowering HIGH threshold from 8 to 7 if the HIGH pool is too small, or manually reviewing all score-7 leads

## Client Segment Priorities (for outreach sequencing)

1. Government/Tourism boards — highest-value, longest sales cycle, but largest deal sizes (₹60L+)
2. Corporate event managers — recurring annual events, brand budgets, multiple touchpoints per year
3. Luxury wedding planners — high emotional investment, premium budgets, strong word-of-mouth potential
4. Event agencies — partnership model, they bring clients to LMI, volume play
5. Sports/entertainment — seasonal but spectacular, great for portfolio building
