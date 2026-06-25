# LinkedIn Adapter — Confirmed Field Notes (June 2026)

## File Locations
- Plugin: `~/.hermes/plugins/platforms/linkedin/`
- `plugin.yaml`, `adapter.py`, `__init__.py`
- Webhook port: 8643 (same port Unipile already webhooks to)
- Env vars in `~/.hermes/.env`: LINKEDIN_UNIPILE_DSN, LINKEDIN_UNIPILE_API_KEY, LINKEDIN_ACCOUNT_ID

## Confirmed Webhook Payload Shapes

### new_relation (connection accepted)
```json
{
  "event": "new_relation",
  "account_id": "RGAN3OJoQ5q4J9mXSxppbA",
  "account_type": "LINKEDIN",
  "webhook_name": "Sales System - User Events",
  "timestamp": "2026-06-16T21:35:00Z",
  "user_full_name": "Sonal Mehta",
  "user_provider_id": "ACoAAGn0Vs8BxAAk7_n9O4OuKm4kUiHDHmtHl9Y",
  "user_public_identifier": "sonal-mehta-8133a3417",
  "user_profile_url": "https://www.linkedin.com/in/sonal-mehta-8133a3417/",
  "user_picture_url": ""
}
```
Extract: `member_id = payload["user_provider_id"]`

### message_received (inbound DM)
```json
{
  "event": "message_received",
  "account_id": "RGAN3OJoQ5q4J9mXSxppbA",
  "account_type": "LINKEDIN",
  "chat_id": "bIMLfoffWXSdKVGt-ER_oQ",
  "is_sender": false,
  "timestamp": "...",
  "sender": {"attendee_id": "8wSM6pr...", "attendee_provider_id": "ACoAADPBtg..."},
  "message": {"text": "Tell me more"},
  "attendees": [{"attendee_provider_id": "ACoAADPBtg...", "attendee_name": "Saksham Singh", ...}]
}
```
Extraction pattern:
```python
text = payload["message"]["text"]
chat_id = payload["chat_id"]
is_sender = payload.get("is_sender", False)
sender = payload.get("sender", {})
sender_id = sender.get("attendee_provider_id", "")
if not sender_id:
    attendees = payload.get("attendees", [])
    if attendees and not is_sender:
        sender_id = attendees[0].get("attendee_provider_id", "")
```

## Sending Messages

### To existing chat
```python
resp = await http_client.post(
    f"https://{DSN}/api/v1/chats/{chat_id}/messages",
    headers={"X-API-KEY": api_key},
    data={"text": message_text}  # multipart form data
)
# Returns 201 {"object":"MessageSent","message_id":"..."}
```

### To new connection (no existing chat)
```python
resp = await http_client.post(
    f"https://{DSN}/api/v1/chats",
    headers={"X-API-KEY": api_key},
    json={
        "account_id": ACCOUNT_ID,
        "attendees_ids": [member_id],
        "text": message_text
    }
)
# Returns {"chat_id": "...", "message_id": "..."}
```

## Profile Lookup by URL Slug
```python
r = requests.get(f"https://{DSN}/api/v1/users/{slug}",
    headers=headers, params={"account_id": ACCOUNT_ID})
# Returns provider_id, first_name, last_name, headline, location, etc.
```

## Critical Issues Fixed

### enforces_own_access_policy
Without `@property enforces_own_access_policy(self) -> bool: return True`, gateway blocks ALL users.
Symptom: `WARNING gateway.run: Unauthorized user: <id> on linkedin` immediately after adapter logs connection.

### System message filtering
Without filtering in `send()`, Hermes system messages land on LinkedIn leads.
Symptom: 5 messages sent instead of 1 — includes "📬 No home channel is set...", "⚠️ Dangerous command...", agent reasoning, tool errors.

### Unipile webhook delay
`new_relation` webhook can take hours after actual LinkedIn accept. For testing, simulate by POSTing directly to `http://localhost:8643/webhooks/unipile`.

## Debug Commands

Check gateway platforms:
```bash
tail -20 ~/.hermes/logs/gateway.log | grep -E "platform|connected|linkedin"
# Should show: ✓ linkedin connected, Gateway running with 3 platform(s)
```

Check webhook hits:
```bash
grep "aiohttp.access.*POST.*webhook" ~/.hermes/logs/agent.log | tail -10
```

Check adapter activity:
```bash
grep "linkedin\|new_relation\|Sonal" ~/.hermes/logs/agent.log | tail -20
```

Simulate connection accepted:
```bash
curl -X POST http://localhost:8643/webhooks/unipile \
  -H "Content-Type: application/json" \
  -d '{"event":"new_relation","account_id":"RGAN3OJoQ5q4J9mXSxppbA","user_full_name":"Test User","user_provider_id":"TEST123","user_profile_url":"https://linkedin.com/in/test/","user_picture_url":""}'
```

Verify chat sent:
```python
import requests, re
DSN = "api46.unipile.com:17642"
API_KEY = open('/root/.hermes/config.yaml').read()
API_KEY = re.search(r'UNIPILE_API_KEY:\s*(.+)', API_KEY).group(1).strip()
headers = {"X-API-KEY": API_KEY, "accept": "application/json"}
r = requests.get(f"https://{DSN}/api/v1/chats", headers=headers,
    params={"account_id": "RGAN3OJoQ5q4J9mXSxppbA", "limit": 5})
for c in r.json().get("items", []):
    print(c.get("attendee_provider_id"), c.get("timestamp"))
```
