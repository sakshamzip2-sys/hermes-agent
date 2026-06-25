# Unipile API Endpoints Reference

Base URL pattern: `https://<DSN>/api/v1/`
Auth: Header `X-API-KEY: <key>`

## Accounts
- `GET /accounts` → AccountList with items[]

## Connections / Relations
- `GET /users/relations?account_id=X&limit=N&cursor=C` → paginated list of 1st-degree connections
  - Returns: first_name, last_name, member_id, member_urn, public_identifier, public_profile_url, connection_urn, created_at, headline
  - Supports cursor-based pagination
  - WRONG endpoint: `/users` returns 404

## Chats
- `GET /chats?account_id=X&limit=N` → ChatList
  - Returns: id, folder, timestamp, account_type, attendee_provider_id, unread_count, type
  - Note: `name` field is often null; use `attendee_provider_id` to look up profile
  - folder array shows inbox type e.g. ["INBOX", "INBOX_LINKEDIN_CLASSIC"]

## Messages
- `GET /chats/{chat_id}/messages?limit=N` → MessageList
  - Returns: sender.display_name, text, timestamp
- `POST /messages` → Send message
  - Body: `{account_id, text, chat_id?, attendee_id?}`

## Connection Requests
- `POST /hosted/accounts/{account_id}/users`
  - Body: `{profile_url, message?}`

## LinkedIn Posts
- `POST /hosted/accounts/{account_id}/posts`
  - Body: `{text, visibility: "PUBLIC"|"CONNECTIONS"}`

## Email
- `POST /emails`
  - Body: `{account_id, to: [], subject, body, cc?: [], bcc?: []}`

## LinkedIn Search
- `POST /linkedin/search?account_id=X`
  - Body: `{api: "classic"|"sales_navigator"|"recruiter", category: "people"|"companies"|"jobs"|"posts", keywords, location?: [id], industry?: {include: [id]}}`
  - Alternative: `{url: "https://linkedin.com/search/results/people?keywords=..."}`

### People Search Response
Returns items[] with:
- `name` (full name, NOT split first/last), `headline`, `location`
- `member_urn`, `public_identifier`, `profile_url`, `public_profile_url`
- `network_distance` (1/2/3), `shared_connections_count`
- `profile_picture_url`, `profile_picture_url_large`
- `premium` (boolean), `industry`, `id`

### Company Search Response
Returns items[] with: `name`, `industry`, `company_size`

### Job Search Response
Returns items[] with: `title`, `company`, `location`

## Search Parameter IDs
- `GET /linkedin/search/parameters?account_id=X&type=TYPE&keywords=K&limit=N`
  - Types: LOCATION, INDUSTRY, SKILL, SCHOOL, COMPANY
  - Returns: [{object, title, id}]

### Verified Location IDs
- India: 102713980
- Maharashtra: 106300413
- Bengaluru metro: 103336534
- United States: 103644278
- United Kingdom: 101165590

### Verified Industry IDs
- Marketing: 1862

## Profile Retrieval
- `GET /users/{provider_id}?account_id=X` → Get profile details
  - Use to verify relation level after invitation

## Webhooks
- `POST /webhooks` → Create webhook
  - Body: `{source, request_url, name, headers?: [{key, value}]}`
  - Sources: "users", "messaging", "email", "email_tracking", "account_status", "calendars"
- `GET /webhooks` → List all webhooks
- `DELETE /webhooks/{id}` → Delete webhook

## Documentation Access
- Full markdown index: `https://developer.unipile.com/llms.txt`
- Individual pages: append `.md` to doc URLs from the index
- Main site is client-side rendered — curl gets HTML shell, not content
