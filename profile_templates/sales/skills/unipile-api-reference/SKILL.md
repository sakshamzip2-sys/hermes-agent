---
name: unipile-api-reference
description: "Comprehensive Unipile REST API reference for all platforms (LinkedIn, Instagram, WhatsApp, Email). Covers 55+ endpoints, ID formats, rate limits, webhook payloads, and platform-specific gotchas."
version: 1.0.0
tags: [unipile, api, reference, linkedin, instagram, whatsapp, email, webhooks]
triggers:
  - unipile api
  - unipile endpoint
  - send message api
  - webhook payload
  - chat api
  - attendees api
  - platform id format
  - rate limit
---

# Unipile REST API Reference

Complete reference for Unipile's unified messaging API. All endpoints use:
- **Base URL:** `https://{DSN}/api/v1/`
- **Auth:** Header `X-API-KEY: {key}`
- **Content-Type:** `application/json` for reads, `multipart/form-data` for sends with attachments

## LMI Connected Accounts

| Platform | account_id | Identifier |
|----------|-----------|------------|
| LinkedIn | `uj_Eamc_STWRykk_L5jW4Q` | Laser Magic India company page |
| Instagram | `M7jhbgV1RfOEMeTH8V2D0Q` | @lasermagicindia |
| WhatsApp | `VqVoLHrcRVyWcoNqenwF4A` | +918792471727 |
| Google OAuth | `qJYw0YlqS5mcsX__eGHHqA` | lasermagicindia17@gmail.com |

---

## Chats Controller (9 endpoints)

### GET /chats
List all chats. Filter by account.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| account_id | string | No | Filter by account |
| account_type | string | No | LINKEDIN, INSTAGRAM, WHATSAPP |
| is_unread | boolean | No | Filter unread only |
| limit | integer | No | Results per page (default 100) |
| cursor | string | No | Pagination cursor |

**Response:** `{ "object": "ChatList", "items": [...], "cursor": "..." }`

### POST /chats
Start a new chat (and optionally send first message).

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| account_id | string | Yes | Which account to send from |
| attendees_ids | array | Yes | Target user ID(s) — format varies by platform |
| text | string | No | Initial message text |
| attachments | binary[] | No | File attachments |
| voice_message | binary | No | Audio file |
| video_message | binary | No | Video (LinkedIn/WhatsApp only) |
| subject | string | No | Group chat name |
| inmail | boolean | No | LinkedIn: send as InMail |

**Platform-specific attendees_ids format:**
- **LinkedIn:** `ACoAAC4I9rMBl...` (provider_id URN)
- **Instagram:** `109671843753753` (provider_messaging_id, NOT provider_id)
- **WhatsApp:** `919008105666@s.whatsapp.net` (phone@s.whatsapp.net)

**Response 201:** `{ "object": "ChatStarted", "chat_id": "...", "message_id": "..." }`

### GET /chats/{id}
Get chat details by Unipile chat ID.

### DELETE /chats/{id}
Delete a chat. Platform support varies.

### PATCH /chats/{id}
Perform action on chat.

| Param | Type | Description |
|-------|------|-------------|
| action | string | `setReadStatus`, `mute`, `archive` |
| value | boolean | Action value |

### GET /chats/{id}/sync
Sync chat history. **This is GET, not POST.**

**Critical for WhatsApp:** WA chats return empty messages until sync is triggered. Call this endpoint, then poll until status is `SYNC_DONE`.

**Response:** `{ "status": "SYNC_STARTED" }` then `SYNC_RUNNING` then `SYNC_DONE`

### GET /chats/{id}/attendees
List attendees of a chat.

**Response:** Array of attendees with `provider_id`, `name`, `public_identifier`, `specifics`

### GET /chats/{id}/messages
List messages in a chat.

| Param | Type | Description |
|-------|------|-------------|
| limit | integer | Results per page |
| cursor | string | Pagination cursor |
| after | string | ISO timestamp lower bound |
| before | string | ISO timestamp upper bound |
| sender_id | string | Filter by sender |

### POST /chats/{id}/messages
Send a message in an existing chat.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| text | string | Yes | Message content |
| account_id | string | No | Scope to account |
| quote_id | string | No | Message ID to quote/reply to |
| attachments | binary[] | No | File attachments |
| typing_duration | string | No | WhatsApp only: ms to simulate typing |

**Response 201:** `{ "object": "MessageSent", "message_id": "..." }`

---

## Messages Controller (7 endpoints)

### GET /messages
List all messages across chats.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Filter by account |
| account_type | string | Filter by platform |
| limit | integer | Results per page |
| cursor | string | Pagination cursor |

### GET /messages/{id}
Get single message by ID.

### DELETE /messages/{id}
Delete a message. Platform support varies.

### PATCH /messages/{id}
Edit message text. **WhatsApp only, within 15-minute window.**

### POST /messages/{id}/reaction
Add emoji reaction to a message. Supported: WhatsApp, LinkedIn.

### POST /messages/{id}/forward
Forward message to another chat. **WhatsApp only.**

### GET /messages/{id}/attachments/{att_id}
Download attachment binary from a message.

---

## Users Controller (14 endpoints)

### GET /users/me
Get own profile for connected account.

| Param | Type | Required |
|-------|------|----------|
| account_id | string | Yes |

Supported: LinkedIn, Instagram, X, Telegram.

### PATCH /users/me/edit
Edit own profile. Primarily LinkedIn.

### GET /users/{identifier}
Get user profile by identifier.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Required |
| linkedin_sections | string | Use `*` for full LinkedIn profile |

**Platform identifier formats:**
- LinkedIn: provider_id (`ACoAAC4I9rMBl...`) or public_identifier slug
- Instagram: username (e.g., `vybhavak47`) — NOT numeric provider_id (returns 422)
- WhatsApp: `phone@s.whatsapp.net` (e.g., `919008105666@s.whatsapp.net`)

### POST /users/invite
Send connection invitation. LinkedIn only.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Required |
| provider_id | string | Target user's provider_id |
| message | string | Optional note (300 chars max) |

### GET /users/relations
List all 1st-degree connections. LinkedIn only.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Required |
| limit | integer | Results per page |
| cursor | string | Pagination cursor |

**Note:** Returns 501 "not implemented" for Instagram. Use followers/following instead.

### GET /users/followers
List followers. LinkedIn, Instagram, X.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Required |
| identifier | string | User's provider_id |
| limit | integer | Results per page |
| cursor | string | Pagination cursor |

### GET /users/following
List following. LinkedIn, Instagram, X.

### GET /users/invite/sent
List pending sent invitations. LinkedIn only.

### GET /users/invite/received
List received invitations. LinkedIn only.

### DELETE /users/invite/sent/{id}
Cancel a sent invitation. LinkedIn only.

### PUT /users/invite/received/{id}
Accept or decline a received invitation. LinkedIn only.

### GET /users/{id}/posts
List a user's posts. LinkedIn, Instagram, X.

### GET /users/{id}/comments
List a user's comments. LinkedIn, Instagram, X.

### GET /users/{id}/reactions
List a user's reactions. LinkedIn, Instagram, X.

---

## Chat Attendees Controller (5 endpoints)

### GET /chat_attendees
List all known chat attendees.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Filter by account |
| limit | integer | Results per page |
| cursor | string | Pagination cursor |

### GET /chat_attendees/{id}
Get attendee by Unipile attendee ID.

### GET /chat_attendees/{id}/picture
Download attendee profile picture (binary).

### GET /chat_attendees/{id}/chats
List 1-to-1 chats for this attendee.

### GET /chat_attendees/{id}/messages
List all messages from/to this attendee.

---

## Webhooks Controller (3 endpoints)

### POST /webhooks
Create a new webhook.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| source | string | Yes | See sources below |
| request_url | string | Yes | URL to receive events |
| name | string | No | Human-readable name |
| account_id | string | No | Scope to specific account |
| events | array | No | Filter specific events |
| headers | array | No | Custom headers [{key, value}] |

**Webhook sources:**
- `messaging` — message_received, message_reaction, message_read, message_edited, message_deleted, message_delivered
- `users` — new_relation
- `account_status` — account_connected, account_disconnected, creation_success, creation_fail, sync_success, stopped, error, credentials, permissions
- `email` — mail_received, mail_sent, mail_moved
- `email_tracking` — mail_opened, mail_link_clicked
- `calendar_event` — calendar_event_created, calendar_event_updated, calendar_event_deleted

### GET /webhooks
List all registered webhooks.

### DELETE /webhooks/{id}
Delete a webhook by ID.

---

## Accounts Controller

### GET /accounts
List all connected accounts.

### GET /accounts/{id}
Get account details.

### DELETE /accounts/{id}
Delete/disconnect an account.

### POST /accounts/{id}/resync
Force account resync.

---

## Email Controller

### POST /emails
Send an email.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| account_id | string | Yes | Google OAuth account ID |
| to | array | Yes | `[{display_name, identifier}]` |
| subject | string | Yes | Email subject |
| body | string | Yes | HTML body |
| cc | array | No | CC recipients |
| bcc | array | No | BCC recipients |
| from | object | No | Alias override `{display_name, identifier}` |
| reply_to | string | No | provider_id of email to reply to (threading) |
| attachments | binary[] | No | File attachments |
| tracking_options | object | No | `{opens: bool, links: bool, label: string}` |

**Response 201:** `{ "object": "EmailSent", "tracking_id": "...", "provider_id": "..." }`

### GET /emails
List emails.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Required |
| folder | string | INBOX, SENT, etc. |
| from | string | Filter by sender |
| to | string | Filter by recipient |
| any_email | string | Search any participant |
| before | string | ISO date upper bound |
| after | string | ISO date lower bound |
| limit | integer | Results per page |

### GET /emails/{id}
Get single email with full body.

### GET /emails/folders
List email folders (INBOX, SENT, STARRED, etc.).

---

## LinkedIn Search

### POST /linkedin/search
Search LinkedIn for people, companies, or jobs.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Required (query param) |
| api | string | `classic`, `sales_navigator`, `recruiter` |
| category | string | `people`, `companies`, `jobs`, `posts` |
| keywords | string | Search terms |
| location | array | Numeric location IDs (NOT text!) |
| industry | object | `{include: [numeric_ids]}` |
| network_distance | array | `[2, 3]` (numeric, NOT strings) |
| cursor | string | Pagination |

### GET /linkedin/search/parameters
Get parameter IDs for search filters.

| Param | Type | Description |
|-------|------|-------------|
| account_id | string | Required |
| type | string | LOCATION, INDUSTRY, SKILL, SCHOOL, COMPANY |
| keywords | string | Search term |
| limit | integer | Results |

---

## Platform-Specific ID Formats

| Platform | provider_id format | New chat identifier | Gotcha |
|----------|--------------------|--------------------|---------|
| LinkedIn | `ACoAAC4I9rMBl...` (URN) | provider_id in attendees_ids | -- |
| Instagram | numeric `4300238304` | **Must use provider_messaging_id** (`109671843753753`) | provider_id != provider_messaging_id |
| WhatsApp | `215156470612142@lid` | `phone@s.whatsapp.net` in attendees_ids | Messages empty until GET /chats/{id}/sync |
| Email | email address | Use /emails endpoint, not /chats | Thread via reply_to header |

---

## Webhook Payload Structures

### message_received (all platforms)
```json
{
  "event": "message_received",
  "account_id": "...",
  "account_type": "LINKEDIN|INSTAGRAM|WHATSAPP",
  "chat_id": "unipile_chat_id",
  "message": "text content or null",
  "message_id": "...",
  "timestamp": "2026-06-19T15:47:36.008Z",
  "is_sender": false,
  "provider_message_id": "...",
  "provider_chat_id": "...",
  "is_event": false,
  "is_group": false,
  "sender": {
    "attendee_id": "...",
    "name": "Display Name",
    "provider_id": "...",
    "profile_url": "..."
  },
  "attendees": [
    {
      "attendee_id": "...",
      "attendee_name": "Display Name",
      "attendee_provider_id": "..."
    }
  ],
  "attachments": []
}
```

### new_relation (LinkedIn only)
```json
{
  "event": "new_relation",
  "account_id": "...",
  "account_type": "LINKEDIN",
  "user_full_name": "Name",
  "user_provider_id": "ACoAAGn0Vs8B...",
  "user_public_identifier": "slug",
  "user_profile_url": "https://www.linkedin.com/in/slug/",
  "user_picture_url": ""
}
```

### WhatsApp attendee structure
```json
{
  "provider_id": "215156470612142@lid",
  "name": "Display Name",
  "public_identifier": "919008105666@s.whatsapp.net",
  "specifics": {
    "provider": "WHATSAPP",
    "phone_number": "+919008105666",
    "lid": "215156470612142@lid"
  }
}
```

---

## Rate Limits

### LinkedIn
- Connection requests: 80-100/day, 50/day recommended
- Messages: ~100/day total
- Profile retrieval: ~100/day, use 8-25s random delays
- Search: ~100 requests/hour
- Error 422/cannot_resend_yet when limit hit

### Instagram
- Maximum 100 actions/day
- No more than 10 actions/hour
- New accounts: start lower, increase gradually

### WhatsApp
- Minimum 10-20s delay between messages
- Monitor new chat creation rates (suspension risk)
- Use accounts with historical activity

### Gmail
- Standard: 50-100 emails/day (official: 500)
- Google Workspace: 100-150/day (official: 2,000)
- New accounts: start with 20-50

---

## LMI Active Webhooks (5 total)

| Name | Source | Events | Webhook ID |
|------|--------|--------|------------|
| LMI Sales - Account Health | account_status | (all) | 3r6UttkUQ56EdC0B3MoWnQ |
| LMI Sales - Messaging Events | messaging | message_received | CGouDT3aTwK6FMPek9-ZVg |
| LMI Sales - User Events | users | new_relation | SBs1tqOYRtyRAH9yzTcaVw |
| LMI - Email Tracking | email_tracking | mail_opened, mail_link_clicked | 0lodAAWBSd2hGNSWF6I1pg |
| LMI - Inbound Email | email | mail_received | 5xJr6kRmSQukJMTzJnBLBA |

All webhooks fire to the same URL: `/webhooks/unipile` via Cloudflare Tunnel.

---

## Known Issues & Gotchas

1. **WhatsApp messages need sync first** — Call `GET /chats/{id}/sync` before reading messages. Sync is GET, not POST.
2. **Instagram new chat uses provider_messaging_id** — `provider_id` and `provider_messaging_id` are DIFFERENT numbers. attendees_ids needs the messaging ID.
3. **Instagram user lookup by username only** — `GET /users/{identifier}` works with usernames, NOT numeric provider_ids. Returns 422 with provider_id.
4. **Instagram relations endpoint is 501** — Use followers/following endpoints instead.
5. **LinkedIn new_relation webhook delay** — Can be up to 8 hours after actual accept.
6. **LinkedIn search needs numeric location IDs** — Text strings like "United States" fail silently. Use: India=102713980, US=103644278, UK=101165590.
7. **Email send requires explicit account_id** — Unlike messaging where chat_id implies account.
8. **WhatsApp typing simulation** — `typing_duration` param (ms) only works for WhatsApp.
9. **Instagram pending folder** — Chat `folder` field can be `["PENDING"]` (message request) vs `["INBOX"]` (accepted).
10. **Calendar scopes not enabled** — Google OAuth missing calendar scope. Returns 401.
