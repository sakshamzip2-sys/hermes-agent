# Extending Unipile MCP Server for Sales Automation

Reference implementation for extending the Unipile MCP server from read-only to full LinkedIn/email outreach capabilities.

## Context

Original Unipile MCP (github.com/honeybluesky/mcp-unipile) provides only READ operations:
- Get accounts, connections, chats, messages

Sales automation requires WRITE operations:
- Send LinkedIn messages, connection requests, posts
- Send emails
- LinkedIn search (people, companies, jobs, posts)

## Extension Architecture

### Client Layer (unipile_client_extended.py)

Python client wrapping Unipile REST API endpoints:

```python
class UnipileClientExtended:
    def __init__(self, dsn: str, api_key: str):
        self.base_url = f"https://{dsn}"
        self.headers = {
            'X-API-KEY': api_key,
            'accept': 'application/json',
            'Content-Type': 'application/json'
        }
    
    # LinkedIn write operations
    def send_message(self, account_id, text, chat_id=None, attendee_id=None):
        """Send LinkedIn DM to existing chat or new contact"""
        url = f"{self.base_url}/api/v1/messages"
        payload = {'account_id': account_id, 'text': text}
        if chat_id:
            payload['chat_id'] = chat_id
        if attendee_id:
            payload['attendee_id'] = attendee_id
        response = requests.post(url, headers=self.headers, json=payload)
        response.raise_for_status()
        return response.json()
    
    def send_connection_request(self, account_id, profile_url, message=None):
        """Send LinkedIn connection request"""
        url = f"{self.base_url}/api/v1/hosted/accounts/{account_id}/users"
        payload = {'profile_url': profile_url}
        if message:
            payload['message'] = message
        response = requests.post(url, headers=self.headers, json=payload)
        response.raise_for_status()
        return response.json()
    
    # LinkedIn search operations
    def linkedin_search(self, account_id, search_params):
        """
        Search LinkedIn via Classic, Sales Navigator, or Recruiter
        
        search_params structure:
        {
            "api": "classic" | "sales_navigator" | "recruiter",
            "category": "people" | "companies" | "jobs" | "posts",
            "keywords": "search terms",
            "location": [location_id_1, location_id_2],
            "industry": {"include": [id1, id2], "exclude": [id3]},
            "tenure": [{"min": 3}],
            "profile_language": ["en"],
            "network_distance": [1, 2, 3]  # 1st, 2nd, 3rd connections
        }
        
        Or use URL mode:
        {
            "url": "https://www.linkedin.com/sales/search/people?query=..."
        }
        """
        url = f"{self.base_url}/api/v1/linkedin/search"
        params = {'account_id': account_id}
        response = requests.post(url, headers=self.headers, params=params, json=search_params)
        response.raise_for_status()
        return response.json()
    
    def get_linkedin_search_parameters(self, account_id, param_type, keywords, limit=100):
        """
        Get parameter IDs for LinkedIn search filters
        
        param_type options:
        - LOCATION (cities, regions, countries)
        - INDUSTRY (industry categories)
        - SKILL (professional skills)
        - SCHOOL (educational institutions)
        - COMPANY (company names)
        
        Returns list of {"id": "12345", "title": "Software Development"}
        """
        url = f"{self.base_url}/api/v1/linkedin/search/parameters"
        params = {
            'account_id': account_id,
            'type': param_type,
            'keywords': keywords,
            'limit': limit
        }
        response = requests.get(url, headers=self.headers, params=params)
        response.raise_for_status()
        return response.json()
```

### MCP Server Layer (server.py)

Wrapper exposing client methods as MCP tools:

```python
class UnipileWrapperExtended:
    def __init__(self, dsn=None, api_key=None):
        dsn = dsn or os.getenv("UNIPILE_DSN")
        api_key = api_key or os.getenv("UNIPILE_API_KEY")
        self.client = UnipileClientExtended(dsn=dsn, api_key=api_key)
    
    def linkedin_search(self, account_id, search_params):
        try:
            result = self.client.linkedin_search(account_id, search_params)
            return json.dumps(result, default=str)
        except Exception as e:
            return json.dumps({"error": str(e)})

async def main():
    unipile = UnipileWrapperExtended()
    server = Server("unipile-extended")
    
    @server.list_tools()
    async def handle_list_tools():
        return [
            types.Tool(
                name="unipile_linkedin_search",
                description="Search LinkedIn for people, companies, jobs, posts",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "account_id": {"type": "string"},
                        "search_params": {"type": "object"}
                    },
                    "required": ["account_id", "search_params"]
                }
            ),
            # ... other tools
        ]
    
    @server.call_tool()
    async def handle_call_tool(name, arguments):
        if name == "unipile_linkedin_search":
            result = unipile.linkedin_search(
                account_id=arguments["account_id"],
                search_params=arguments["search_params"]
            )
        # ... other tool handlers
        return [types.TextContent(type="text", text=result, mimeType="application/json")]
```

### Package Structure

```
mcp-unipile-extended/
├── pyproject.toml
├── README.md
└── src/
    └── mcp_server_unipile_extended/
        ├── __init__.py (async wrapper: asyncio.run(main()))
        ├── server.py (MCP server with tool handlers)
        └── unipile_client_extended.py (REST API client)
```

pyproject.toml:
```toml
[project]
name = "mcp-server-unipile-extended"
version = "1.0.0"
dependencies = ["mcp>=1.0.0", "requests>=2.31.0", "python-dotenv>=1.0.0"]

[project.scripts]
mcp-server-unipile-extended = "mcp_server_unipile_extended:main"
```

### Installation & Configuration

```bash
# Install package
cd /tmp/mcp-unipile-extended
python3 -m venv venv
source venv/bin/activate
pip install -e .

# Configure Hermes
hermes config set mcp_servers.unipile.command /path/to/venv/bin/mcp-server-unipile-extended
hermes config set mcp_servers.unipile.env.UNIPILE_DSN "api46.unipile.com:17642"
hermes config set mcp_servers.unipile.env.UNIPILE_API_KEY "your-api-key"
hermes config set mcp_servers.unipile.enabled true

# Test
hermes mcp test unipile
```

## LinkedIn Search Usage Patterns

### Pattern 1: Search for Prospects by Role/Company

Find CTOs at mid-size agencies:

```python
# Step 1: Get location IDs
search_params = {
    "account_id": "ACCOUNT_ID",
    "param_type": "LOCATION",
    "keywords": "san francisco",
    "limit": 10
}
# Returns: [{"id": "102277331", "title": "San Francisco Bay Area"}]

# Step 2: Search people
search_params = {
    "api": "sales_navigator",  # or "classic" for basic LinkedIn
    "category": "people",
    "keywords": "CTO OR Chief Technology Officer",
    "location": [102277331],
    "tenure": [{"min": 2}],  # At current role 2+ years
    "network_distance": [2, 3]  # 2nd/3rd connections
}
# Returns: {"items": [{"name": "...", "profile_url": "...", "title": "...", ...}]}
```

### Pattern 2: Find Companies by Criteria

Agencies hiring AI talent (ICP signal):

```python
search_params = {
    "api": "classic",
    "category": "companies",
    "keywords": "digital agency OR creative agency",
    "has_job_offers": True,  # Companies actively hiring
    "location": [102277331, 102448103]  # SF + LA
}
```

### Pattern 3: Job Posting Search for Lead Generation

Find companies posting AI/automation roles (buying signal):

```python
search_params = {
    "api": "classic",
    "category": "jobs",
    "keywords": "AI engineer OR machine learning OR automation",
    "date_posted": "past_week"
}
# Extract company names from job postings → qualify → outreach
```

### Pattern 4: Copy/Paste LinkedIn URL

Alternative to building search params - just paste LinkedIn search URL:

```python
search_params = {
    "url": "https://www.linkedin.com/sales/search/people?query=(recentSearchParam%3A..."
}
```

## Orchestration Pattern

MCP server provides tools → Hermes orchestrates using those tools.

**WRONG approach** (what NOT to do):
- Build special wrapper logic in the orchestrator
- Try to abstract away MCP tool details
- Create intermediate layers between orchestrator and MCP

**RIGHT approach** (how it actually works):
```python
# Hermes autonomous sales system just USES the MCP tools directly:

# 1. Search for prospects
prospects = unipile_linkedin_search(
    account_id=LINKEDIN_ACCOUNT_ID,
    search_params={
        "api": "sales_navigator",
        "category": "people",
        "keywords": "CEO marketing agency",
        "location": [location_ids_for_target_markets]
    }
)

# 2. Filter by ICP criteria
qualified = [p for p in prospects if matches_icp(p)]

# 3. Send connection requests
for prospect in qualified[:50]:  # Daily limit
    unipile_send_connection_request(
        account_id=LINKEDIN_ACCOUNT_ID,
        profile_url=prospect["profile_url"],
        message=personalize_note(prospect)
    )

# 4. Track in CRM (Google Sheets)
# 5. Report via Telegram
```

The orchestrator is just Hermes using the tools - no special architecture needed.

## Daily Limits & Best Practices

LinkedIn rate limits per account:
- Connection requests: 50-100/day (conservative: 50)
- Messages to connections: 100/day
- Profile views: 100-200/day
- Combined safe limit: 100 actions/day total

Strategy for 1450 existing connections:
- 50 connection requests/day (cold outreach)
- 50 messages/day to existing connections (warm outreach)
- Total = 100/day within limits

Warm connections (existing network) have higher response rates - prioritize those first.

## Pitfalls

1. **LinkedIn account type matters**: Sales Navigator search has more filters than Classic. Check account subscription before using advanced search params.

2. **Parameter IDs are required for most filters**: Can't just pass "San Francisco" - must get location ID first via `get_linkedin_search_parameters`.

3. **Search results are paginated**: LinkedIn search returns max 25-50 results per page. Use cursor/pagination for full result sets.

4. **Connection request notes have 300 char limit**: Personalized notes must be concise.

5. **Daily limits are per account, not per API key**: Multiple LinkedIn accounts via Unipile can multiply throughput, but each needs separate connection.

6. **"Open profiles" in Sales Navigator**: network_distance=[0] finds open profiles (anyone can message without connection).

7. **Job posting search is powerful lead signal**: Companies actively hiring AI roles = companies that need AI cost optimization (your ICP).

8. **MCP server runs on-demand**: Not a persistent background service. Hermes spawns it for each tool call, then closes it. This is normal.

## Verification

Test MCP server has all tools:
```bash
hermes mcp test unipile
```

Expected output:
```
✓ Connected
✓ Tools discovered: 10

  unipile_get_accounts
  unipile_get_connections
  unipile_get_chats
  unipile_get_messages
  unipile_send_linkedin_message
  unipile_send_connection_request
  unipile_create_linkedin_post
  unipile_send_email
  unipile_linkedin_search               ← NEW
  unipile_get_linkedin_search_parameters ← NEW
```

Test LinkedIn search:
```python
# In Hermes session:
result = unipile_linkedin_search(
    account_id="YOUR_ACCOUNT_ID",
    search_params={"api": "classic", "category": "people", "keywords": "CEO"}
)
# Should return search results
```
