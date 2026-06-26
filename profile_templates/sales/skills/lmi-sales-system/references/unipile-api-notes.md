# Unipile API Notes — Laser Magic India Sales System

## get_connections pagination
- MCP tool `modify_mcp09` now supports `cursor` param (fixed in server.py June 2026)
- Returns max 993-1000 per page — always paginate
- Cursor is base64 encoded, returned as `data["cursor"]`
- Direct API: GET /api/v1/users/relations?account_id=X&limit=50&cursor=Y

## Profile enrichment
- GET /api/v1/users/{member_id}?account_id=X
- Returns: location, contact_info.emails[], contact_info.phones[], websites[], follower_count, connections_count, is_premium, is_creator
- Emails often present for 1st degree connections
- Rate: 0.5s/request for bulk enrichment causes automated behavior warnings. Use 8-25s random delays.

## LinkedIn Search (Classic API only — Sales Nav not available on current plan)
- POST /api/v1/linkedin/search with body: {"api":"classic","category":"people",...}
- MUST use numeric location IDs, not text strings:
  India=102713980, US=103644278, UK=101165590, UAE=104305776
  Singapore=102454443, Canada=101174742, Australia=101452733
- network_distance must be numeric [2, 3] not ["S","O"]
- Text location filter ("locations": ["United States"]) does NOT work reliably — returns India results
- Results paginate via cursor field in response

## Message sending with attachment
- POST /api/v1/chats/{chat_id}/messages (multipart form)
- Fields: text (text/plain), attachments (file)
- Returns 201 on success: {"object":"MessageSent","message_id":"..."}
- LinkedIn may reject PDF attachments depending on account type — handle 4xx gracefully

## Automated behavior warning
- Got first warning after bulk enrichment at 0.5s/request
- Account reconnected manually
- Safe rate: 8-25s random delays between profile fetches
- Safe connection requests: 45-120s random delays, max 50/day

## MCP server fix (June 2026)
- File: /tmp/mcp-unipile-extended/src/mcp_server_unipile_extended/server.py
- Fixed: get_connections wrapper now passes cursor param through
- Fixed: inputSchema now exposes cursor field
- After editing server.py, Hermes auto-restarts MCP on next tool call
