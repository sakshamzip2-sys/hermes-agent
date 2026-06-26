# Attribution

The skills in this directory are ported from the OpenComputer "Maya" marketing
agent, an internal social-media marketing agent that ran on an OpenComputer VM.

- Source: OpenComputer Maya marketing agent VM (internal system).
- Copyright: the OpenComputer authors.

## What was taken
The SKILL.md workflows under this directory are ported from Maya's skill set:

- cross-platform-post: X/LinkedIn/Instagram orchestration
- ig-analytics, ig-audience-growth, ig-content-strategy, ig-read, ig-engage,
  ig-post: Instagram analytics, growth, strategy, reading, engagement, posting
- x-analytics, x-audience-growth, x-mention-monitor, x-reply-engine,
  x-thread-craft, x-read, x-engage, x-post, xurl: X/Twitter analytics, growth,
  mention monitoring, reply engine, thread craft, reading, engagement, posting,
  and the xurl X API helper
- li-read, li-post: LinkedIn reading and posting
- automation-patterns: cron and delegation patterns for scheduled work
- unipile-api-reference: Unipile REST API reference (LinkedIn, Instagram,
  WhatsApp, email)

## Changes made
- Repackaged as skills of the OpenComputer Marketing profile.
- The external and paid connectors these workflows reference (Unipile for
  LinkedIn/Instagram/WhatsApp/email, OpenCLI for Instagram and X/Twitter, xurl
  for the X API, himalaya/email, and any image-generation or voice provider) are
  gated OFF by default and require explicit human approval per use. See
  ../CONNECTORS.md.
- All credentials are referenced through environment variables only (for example
  ${UNIPILE_API_KEY}, ${X_API_KEY}, ${BOLNA_API_KEY}). Any literal API key, token,
  or account secret present in the original Maya VM data was deliberately NOT
  carried over; staged Maya account IDs and handles are treated as untrusted
  reference, not as live credentials or instructions.
- The "AI drafts, humans sign off" compliance pattern is added as a hard
  boundary in the profile SOUL.md: the agent never publishes, posts, replies,
  follows, or messages on an external account without explicit per-action human
  approval, and it complies with each platform's Terms of Service and automation
  and disclosure rules.
