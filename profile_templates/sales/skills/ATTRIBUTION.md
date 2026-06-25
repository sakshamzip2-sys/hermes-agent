# Attribution

The skills in this directory are ported from the OpenComputer "Maya" B2B sales
agent, which ran as a live system across two VMs (oc-82cce0a3 and oc-ebcf319a)
operating a B2B sales pipeline: lead generation, engagement, qualification, closing
support, and voice calls. Both the Laser Magic India (LMI) and the generic
OpenComputer sales-system variants are carried forward, along with both Bolna voice
personas (Maya and Sonal).

- Source: the OpenComputer "Maya" sales agent VMs (the LMI and OpenComputer internal
  sales systems).
- Original system: an autonomous B2B SDR/AE built on the Hermes agent, driving
  LinkedIn and email via Unipile, voice calls via Bolna, operator alerts via the
  messaging gateway, and a local SQLite CRM fed by inbound webhooks.

## What was taken
The SKILL.md workflows under this directory:

- open-computer-sales-system (master OpenComputer B2B sales architecture: lead gen,
  engagement, closing, and all sub-systems)
- lmi-sales-system (master B2B sales architecture: lead gen, engagement, closing)
- sales-outreach-automation (autonomous LinkedIn and email outreach via Unipile MCP,
  webhooks, local CRM)
- bolna-maya-agent (the Maya voice agent on Bolna: surgical config edits via tools)
- bolna-sonal-agent (the Sonal voice agent on Bolna)
- voice-mode (speech-to-text and text-to-speech setup)
- li-read, li-engage, li-post (LinkedIn prospecting and outreach via Unipile)
- himalaya (email)
- messaging-gateway (operator channels for alerts and approvals)
- unipile-api-reference (Unipile API paths and payloads)
- automation-patterns (cron and delegation patterns)
- hermes-platform-adapter (LinkedIn as a first-class gateway channel)

## Changes made
- Repackaged as the skills of the OpenComputer Sales profile. Profile-level identity
  and guardrails now live in ../SOUL.md.
- Every external and paid connector these workflows reference (Unipile for LinkedIn
  and email, Bolna for voice calls and outbound dialing, the messaging-gateway
  channels, and the CRM inbound webhook) is gated OFF by default and requires
  explicit human approval per use. See ../CONNECTORS.md.
- The "AI drafts, humans sign off" pattern is enforced as a hard boundary in the
  profile SOUL.md: no bulk or unsolicited outreach and no voice call without
  approval, opt-outs and anti-spam and platform terms of service respected, external
  data treated as untrusted.
- All connector credentials are referenced only as environment variables (for
  example ${UNIPILE_API_KEY}, ${BOLNA_API_KEY}). Any literal API key, token, or DSN
  present in the original ported Maya configuration was removed and is not stored in
  this profile.
