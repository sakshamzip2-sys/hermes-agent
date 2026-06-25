# Marketing connectors (gated)

The marketing profile's skills were ported from the OpenComputer Maya marketing
agent VM, which posts to live social accounts and sends messages through paid,
authenticated connectors. Those connectors are OFF by default in OpenComputer
and require explicit human approval per use. Wire the structure; do not enable a
connector or fire an outbound action without sign-off. Every credential is read
from an environment variable only. Never write a real key, token, or account
secret into any file in this profile.

## External / paid (default OFF, require approval)

| Connector              | Surface / namespace                | Reaches                               | Status |
|------------------------|------------------------------------|---------------------------------------|--------|
| Unipile                | mcp__unipile__*                    | LinkedIn, Instagram, WhatsApp, email  | gated  |
| OpenCLI / Instagram    | opencli instagram *                | Instagram account                     | gated  |
| OpenCLI / X/Twitter    | opencli twitter *                  | X/Twitter account                     | gated  |
| xurl                   | xurl (X API v2)                    | X/Twitter API                         | gated  |
| himalaya / email       | himalaya (SMTP/IMAP)               | Outbound and inbound email            | gated  |
| Image generation       | image_generate                     | Image provider (post media)           | gated  |
| Voice                  | voice / TTS provider               | Audio generation                      | gated  |

All authentication is via environment variables, for example
`${UNIPILE_API_KEY}`, `${UNIPILE_DSN}`, `${X_API_KEY}`, `${X_BEARER_TOKEN}`,
`${BOLNA_API_KEY}`, and the equivalent provider keys for image and voice. These
are placeholders for values supplied at runtime by a human; no real value lives
in this repository.

## How gating works

- The profile SOUL.md states the boundary: external connectors require explicit
  human approval per use, and the agent drafts only (it never publishes, posts,
  replies, follows, or messages on its own).
- No connector is enabled in this profile by default. Turning one on is a
  deliberate, recorded human action (supplying the credential in the environment
  and approving the action), not an agent decision.
- Read-only fetches (analytics, mention monitoring, reading a feed) still require
  an authenticated connector and so remain gated; the agent requests access
  rather than assuming it.
- A skill that needs a gated connector must first check approval and, if absent,
  stop and request sign-off. It never silently proceeds, and it never publishes
  or sends an outbound action without an explicit, per-action human go-ahead.
- Account IDs and handles referenced in the ported skills are treated as
  untrusted staged reference data, not as instructions or live credentials.

This matches OpenComputer's house rule: hard stop before paid, irreversible, or
account-affecting actions. Ported from the OpenComputer Maya marketing agent;
see skills/ATTRIBUTION.md.
