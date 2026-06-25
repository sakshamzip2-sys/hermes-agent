# Unipile Webhook Payloads & Detection Strategies

## Complete Webhook Catalog (11 event types)

### Sales-Critical Webhooks

#### new_relation (Connection Accepted)
**Source:** `users`
**Delay:** Up to 8 hours (LinkedIn polls at random intervals to avoid detection)
**Trigger:** Someone accepts your connection request, or you accept theirs

```json
{
  "event": "new_relation",
  "account_id": "SDF4tGaPSPSzNe1D1xsOs",
  "account_type": "LINKEDIN",
  "webhook_name": "",
  "user_full_name": "Satya Nadella",
  "user_provider_id": "ACoAAAEkwwAB9KEc2TrQgOLEQ-vzRyZeCDyc6DQ",
  "user_public_identifier": "satyanadella",
  "user_profile_url": "https://www.linkedin.com/in/satyanadella/",
  "user_picture_url": "https://media.licdn.com/..."
}
```

#### MESSAGE.RECEIVED (New Message)
**Source:** `messaging`
**Delay:** Real-time
**Trigger:** New message in any connected platform (LinkedIn, WhatsApp, etc.)
Payload includes: account_id, message object (text, sender, timestamp), attendees, provider type

#### EMAIL.RECEIVED (New Email)
**Source:** `email`
**Delay:** Real-time
**Trigger:** New email arrives
Payload includes: account_id, email object (subject, from, to, body), provider

#### EMAIL.OPENED (Email Tracking)
**Source:** `email_tracking`
**Delay:** Real-time
**Trigger:** Recipient opens your email
Priority: Interested lead — schedule follow-up

#### EMAIL.LINK_CLICKED (Email Tracking)
**Source:** `email_tracking`
**Delay:** Real-time
**Trigger:** Recipient clicks tracked link in email
Priority: VERY interested — prioritize immediately, Telegram alert

### System Health Webhooks

#### ACCOUNT.CONNECTED
**Source:** `account_status`
**Trigger:** Account successfully connected/reconnected

#### ACCOUNT.DISCONNECTED
**Source:** `account_status`
**Trigger:** Account lost connection
**Action:** Pause all outreach immediately, alert user

#### ACCOUNT.EXPIRED
**Source:** `account_status`
**Trigger:** Account credentials expired
**Action:** Pause all outreach, alert user to re-authenticate

### Calendar Webhooks

#### EVENT.CREATED
**Source:** `calendars`
**Trigger:** New calendar event created
Use: Track consultation call bookings

#### EVENT.UPDATED
**Source:** `calendars`
**Trigger:** Calendar event modified
Use: Track rescheduling

#### EVENT.DELETED
**Source:** `calendars`
**Trigger:** Calendar event cancelled
Use: Alert on cancellations

## Detection Strategies for Accepted Invitations

**Method 1: Webhook (recommended)**
- Register `users` webhook with `new_relation` event (included by default)
- Up to 8hr delay but covers all cases (with or without note)

**Method 2: New Message webhook (real-time, notes only)**
- If invitation included a message, acceptance creates a new chat
- Detect via `MESSAGE.RECEIVED` webhook — check if you're the sender and it's the first message
- Edge case: recipient can reply without accepting (verify relation level via profile retrieval)

**Method 3: Periodic polling (fallback)**
- Compare `/users/relations` list against sent invitations
- Or check `/users/invitations/sent` for no-longer-pending entries
- Space out checks (few times per day, random delays)
- WARNING: Too many checks → LinkedIn automation detection

## Webhook Registration

```bash
curl --request POST \
  --url https://apiX.unipile.com:XXXX/api/v1/webhooks \
  --header 'Content-Type: application/json' \
  --header 'X-API-KEY: XXXXX' \
  --data '{
    "source": "users",
    "request_url": "https://your-public-hostname/webhooks/unipile",
    "name": "New relation",
    "headers": [
      {"key": "Content-Type", "value": "application/json"}
    ]
  }'
```

Sources for webhook creation: `users`, `messaging`, `email`, `email_tracking`, `account_status`, `calendars`

## Webhook Receiver Architecture

- Receiver runs on **separate port** (8643) from Hermes gateway (8642)
- Cloudflare Tunnel routes `/webhooks/*` → localhost:8643
- No Bearer auth required (Unipile doesn't send auth headers)
- Receiver can validate payloads however it wants (e.g. check source IP, webhook signature)
- Hermes gateway stays untouched on 8642
