---
name: li-engage
description: LinkedIn engagement via Unipile MCP — messaging, connection requests, chat history, connections list.
tags: [linkedin, engage, message, connect, connections, chat, unipile, mcp]
version: 2.0.0
---

# LinkedIn — Messaging & Connections

Send messages, connection requests, and manage conversations on LinkedIn using **Unipile MCP tools**.

## When to Use This Skill

- Sending a LinkedIn DM to someone
- Sending a connection request (with optional note)
- Viewing your LinkedIn connections
- Reading chat/conversation history
- Reading messages in a conversation

## Prerequisites

- Unipile MCP server running and connected
- LinkedIn account connected in Unipile

> **Tool naming:** All Unipile tools are prefixed `mcp_unipile_` by Hermes.
> Use the full name exactly as shown below. Do NOT use short forms — they will fail.

## Tools

### Send a LinkedIn Message

**Tool:** `mcp_unipile_unipile_send_linkedin_message`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  chat_id: string (required) — Conversation/chat ID (get from mcp_unipile_unipile_get_chats)
  text: string (required) — Message text
```

**Important:** This sends the FINAL message. Draft and review before calling.

**Usage pattern:**
1. Find the chat: `mcp_unipile_unipile_get_chats` → find the conversation with the person
2. Send: `mcp_unipile_unipile_send_linkedin_message(account_id="RGAN3OJoQ5q4J9mXSxppbA", chat_id, text)`

### Send a Connection Request

**Tool:** `mcp_unipile_unipile_send_connection_request`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  provider_id: string (required) — LinkedIn profile/provider ID of the person
  message: string (optional) — Personalized connection note (max 300 chars)
```

**Usage pattern:**
1. Find the person: `mcp_unipile_unipile_search_linkedin_people` (see **li-read**) → get their `provider_id`
2. Send request: `mcp_unipile_unipile_send_connection_request(account_id="RGAN3OJoQ5q4J9mXSxppbA", provider_id, message="Hi, loved your post about...")`

### Get Connections List

**Tool:** `mcp_unipile_unipile_get_connections`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  limit: number (optional) — Max connections to return
  cursor: string (optional) — Pagination cursor
```

Returns: list of connections with names, profile IDs, connection date.

### Get Chats/Conversations

**Tool:** `mcp_unipile_unipile_get_chats`

```
Parameters:
  account_id: string (required) — LinkedIn account ID (Archit's: RGAN3OJoQ5q4J9mXSxppbA)
  limit: number (optional) — Max conversations to return
```

Returns: conversation list with chat IDs, participant names, last message preview, timestamps.

### Get Messages in a Chat

**Tool:** `mcp_unipile_unipile_get_messages`

```
Parameters:
  chat_id: string (required) — Conversation/chat ID
  limit: number (optional) — Max messages to return
```

Returns: message history with sender, text, timestamps.

## Common Patterns

### Message a connection
```
1. mcp_unipile_unipile_get_chats(account_id="RGAN3OJoQ5q4J9mXSxppbA") → find chat_id for the person
2. mcp_unipile_unipile_send_linkedin_message(account_id="RGAN3OJoQ5q4J9mXSxppbA", chat_id, text="Hey, wanted to follow up...")
```

### Connect with someone from search
```
1. mcp_unipile_unipile_search_linkedin_people(account_id="RGAN3OJoQ5q4J9mXSxppbA", keywords="AI founder SF") → get provider_id (see li-read)
2. mcp_unipile_unipile_send_connection_request(account_id="RGAN3OJoQ5q4J9mXSxppbA", provider_id, message="Hi! I saw your work on...")
```

### Check unread messages
```
1. mcp_unipile_unipile_get_chats(account_id="RGAN3OJoQ5q4J9mXSxppbA", limit=10) → see latest conversations
2. mcp_unipile_unipile_get_messages(chat_id) → read the thread
```

## Message Best Practices

### Connection Request Notes (max 300 chars)
- **Personalize:** Reference something specific about them
- **Be concise:** 1-2 sentences max
- **No pitch:** Don't sell in the connection request
- **Example:** "Hi [Name], I saw your post about AI agents — really resonated with my work. Would love to connect!"

### Direct Messages
- **Be human:** LinkedIn is professional but not formal
- **Lead with value:** Share something useful before asking
- **Keep it short:** 2-3 sentences per message
- **Don't batch-blast:** Personalize each message

## Important: Unipile, NOT OpenCLI

LinkedIn operations use **Unipile MCP tools**, not `opencli linkedin`. Always use:
- `mcp_unipile_unipile_send_linkedin_message` (not `opencli linkedin safe-send`)
- `mcp_unipile_unipile_send_connection_request` (not `opencli linkedin connect`)
- `mcp_unipile_unipile_get_connections` (not `opencli linkedin` anything)

## Pitfalls

1. **Tool name prefix** — all Unipile tools must be called with the `mcp_unipile_` prefix. `unipile_send_linkedin_message` will NOT work — use `mcp_unipile_unipile_send_linkedin_message`.
2. **Archit's account_id is known** — `RGAN3OJoQ5q4J9mXSxppbA`. Skip the `mcp_unipile_unipile_get_accounts` call.
3. **chat_id required for messaging** — you can't message by username. Get chat_id from `mcp_unipile_unipile_get_chats` first.
4. **Connection note max 300 chars** — LinkedIn silently truncates longer notes.
5. **send_linkedin_message is final** — no undo. Draft and review before calling.
6. **provider_id for connection requests** — not username, not profile URL. Get it from people search results.
7. **NOT OpenCLI** — all LinkedIn engagement goes through Unipile MCP, not `opencli linkedin`.
8. **Rate limits** — LinkedIn restricts connection requests (~100/week) and messages. Space them out.
