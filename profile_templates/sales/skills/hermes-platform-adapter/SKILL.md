---
name: hermes-platform-adapter
description: "Build custom Hermes gateway platform adapters as plugins. Enables any messaging channel (LinkedIn, IRC, custom APIs) to become a first-class Hermes channel with per-user sessions, native context management, and full tool access."
version: 1.0.0
tags: [hermes, gateway, platform, adapter, plugin, linkedin, custom-channel]
triggers:
  - custom platform adapter
  - hermes gateway plugin
  - new messaging channel
  - platform adapter
  - BasePlatformAdapter
  - gateway plugin
---

# Hermes Platform Adapter Plugin

Build a custom messaging channel that integrates with the Hermes gateway as a first-class platform — same as Telegram, Slack, WhatsApp. Each user gets an isolated Hermes session with full tool access and native context management.

## When to Use

- Adding a messaging platform Hermes doesn't natively support (LinkedIn, IRC, custom webhook)
- Each sender needs their own isolated agent session
- You want native context compression, tool access, and session persistence for free
- The platform delivers messages via webhook POST

## Key Insight

The ONLY call that matters is `await self.handle_message(event)` inherited from `BasePlatformAdapter`. This routes a `MessageEvent` into a Hermes session keyed by `source.chat_id`. Hermes handles everything: session creation, context management, compression, tool access, calling your `send()` for replies. Your adapter just:
1. Receives inbound messages
2. Parses them into `MessageEvent`
3. Calls `handle_message(event)`
4. Implements `send()` to deliver replies back

## Required File Structure

```
~/.hermes/plugins/platforms/<name>/
├── plugin.yaml        # Manifest — REQUIRED, must have kind: platform
├── adapter.py         # Adapter implementation
└── __init__.py        # Empty, required for Python package
```

**CRITICAL: `kind: platform` in plugin.yaml is mandatory.** Without it the plugin manager silently ignores the directory entirely. No error, no warning.

## plugin.yaml Template

```yaml
name: myplatform-platform
label: My Platform
kind: platform              # REQUIRED — must be exactly "platform"
version: 1.0.0
description: >
  Description of what this adapter does.
author: Your Name
requires_env:
  - name: MYPLATFORM_TOKEN
    description: "API token for MyPlatform"
    prompt: "MyPlatform API token"
    password: true
optional_env:
  - name: MYPLATFORM_ALLOWED_USERS
    description: "Comma-separated user IDs (allowlist)"
    prompt: "Allowed user IDs"
    password: false
  - name: MYPLATFORM_HOME_CHANNEL
    description: "Default channel ID for cron delivery"
    prompt: "Home channel ID"
    password: false
```

## adapter.py Skeleton

```python
from __future__ import annotations
import asyncio, logging, os
from typing import Any, Dict, List, Optional

try:
    from aiohttp import web
    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter, MessageEvent, MessageType, SendResult,
)

logger = logging.getLogger(__name__)
MAX_MESSAGE_LENGTH = 4000


def check_requirements() -> bool:
    return AIOHTTP_AVAILABLE and HTTPX_AVAILABLE


def is_connected() -> bool:
    return bool(os.getenv("MYPLATFORM_TOKEN"))


def validate_config(config: PlatformConfig) -> Optional[str]:
    if not (config.extra.get("token") or os.getenv("MYPLATFORM_TOKEN")):
        return "MYPLATFORM_TOKEN is required"
    return None


class MyPlatformAdapter(BasePlatformAdapter):

    def __init__(self, config: PlatformConfig):
        # Platform("myplatform") only works AFTER register() is called.
        # For pre-registration contexts (tests), fall back gracefully.
        try:
            platform = Platform("myplatform")
        except ValueError:
            platform = Platform.LOCAL  # temporary
        super().__init__(config, platform)

        self._token = config.extra.get("token") or os.getenv("MYPLATFORM_TOKEN", "")
        self._webhook_port = int(os.getenv("MYPLATFORM_WEBHOOK_PORT", "8090"))
        self._http_client = None
        self._runner = None

    # ── Connect / Disconnect ──────────────────────────────────────────────────

    async def connect(self) -> bool:
        if not check_requirements():
            self._set_fatal_error("deps_missing", "aiohttp and httpx required", retryable=False)
            return False
        if not self._token:
            self._set_fatal_error("unconfigured", "MYPLATFORM_TOKEN required", retryable=False)
            return False

        from gateway.platforms._http_client_limits import platform_httpx_limits
        self._http_client = httpx.AsyncClient(timeout=30.0, limits=platform_httpx_limits())

        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_post("/webhook", self._handle_webhook)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", self._webhook_port).start()

        self._mark_connected()
        logger.info("[myplatform] Listening on 0.0.0.0:%d/webhook", self._webhook_port)
        return True

    async def disconnect(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        self._mark_disconnected()

    # ── Outbound ──────────────────────────────────────────────────────────────

    async def send(self, chat_id: str, content: str,
                   reply_to=None, metadata=None) -> SendResult:
        """Send a message to the platform. chat_id = recipient identifier."""
        if not self._http_client:
            return SendResult(success=False, error="Not connected")
        if not content or not content.strip():
            return SendResult(success=True)

        try:
            resp = await self._http_client.post(
                f"https://api.myplatform.com/messages",
                headers={"Authorization": f"Bearer {self._token}"},
                json={"to": chat_id, "text": content},
            )
            return SendResult(success=resp.status_code == 200,
                              message_id=resp.json().get("id"))
        except Exception as e:
            return SendResult(success=False, error=str(e))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "dm"}

    # ── Inbound Webhook ───────────────────────────────────────────────────────

    async def _handle_health(self, request) -> Any:
        return web.Response(text='{"status":"ok"}', content_type="application/json")

    async def _handle_webhook(self, request) -> Any:
        try:
            payload = await request.json()
        except Exception:
            return web.Response(status=400)
        # Always return 200 immediately — most platforms retry on non-200
        asyncio.ensure_future(self._dispatch(payload))
        return web.Response(status=200)

    async def _dispatch(self, payload: Dict[str, Any]) -> None:
        # Parse the platform-specific payload into our fields
        sender_id = payload.get("sender_id", "")
        text = payload.get("text", "")
        if not sender_id or not text:
            return

        # Build MessageEvent — chat_id is the session key per user
        source = self.build_source(
            chat_id=sender_id,           # one session per sender
            chat_name=payload.get("sender_name", sender_id),
            chat_type="dm",
            user_id=sender_id,
            user_name=payload.get("sender_name"),
        )
        event = MessageEvent(
            text=text,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=payload,
            message_id=payload.get("message_id"),
        )
        logger.info("[myplatform] message from %s: %s", sender_id, text[:60])
        try:
            await self.handle_message(event)  # THIS IS THE KEY CALL
        except Exception:
            logger.exception("[myplatform] handle_message raised")


# ── Standalone send (for cron delivery without live gateway) ──────────────────

async def _standalone_send(chat_id: str, content: str, config: PlatformConfig) -> bool:
    token = config.extra.get("token") or os.getenv("MYPLATFORM_TOKEN", "")
    if not HTTPX_AVAILABLE or not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                "https://api.myplatform.com/messages",
                headers={"Authorization": f"Bearer {token}"},
                json={"to": chat_id, "text": content},
            )
            return resp.status_code == 200
    except Exception:
        return False


# ── Plugin registration ───────────────────────────────────────────────────────

def register(ctx) -> None:
    ctx.register_platform(
        name="myplatform",
        label="My Platform",
        adapter_factory=lambda cfg: MyPlatformAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["MYPLATFORM_TOKEN"],
        install_hint="pip install aiohttp httpx",
        env_enablement_fn=lambda: {"token": os.getenv("MYPLATFORM_TOKEN")} if os.getenv("MYPLATFORM_TOKEN") else None,
        cron_deliver_env_var="MYPLATFORM_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="MYPLATFORM_ALLOWED_USERS",
        allow_all_env="MYPLATFORM_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="🔌",
        platform_hint="You are chatting via MyPlatform. Be concise and helpful.",
    )
```

## Session Keying

`source.chat_id` is the session key. Every unique `chat_id` = one isolated Hermes session. Choose wisely:
- For DM platforms: use `sender_id` (one session per person)
- For channel platforms: use `channel_id` (one session per channel)
- For group platforms: use `group_id` or `group_id:thread_id`

## Platform Enum Issue

`Platform("myplatform")` raises `ValueError` if called before `register()` (i.e. in tests or imports). Always wrap:
```python
try:
    platform = Platform("myplatform")
except ValueError:
    platform = Platform.LOCAL  # temporary — gateway overwrites after registration
```

## Verifying Plugin Loads

```python
from hermes_cli.plugins import PluginManager
from pathlib import Path
mgr = PluginManager()
manifests = mgr._scan_directory(Path.home() / '.hermes' / 'plugins', source='user')
for m in manifests:
    print(f"{m.name} ({m.kind})")  # Should show: myplatform-platform (platform)
```

After gateway restart, check `gateway.log` for:
```
✓ myplatform connected
Gateway running with N platform(s)
```

## Pitfalls

1. **`kind: platform` missing from plugin.yaml** — plugin silently ignored, no error. Always check manifest first when platform doesn't show in gateway.
2. **Platform enum before registration** — `Platform("myplatform")` fails pre-registration. Use try/except fallback.
3. **aiohttp + httpx not installed** — check_requirements() returns False, gateway skips adapter. Install: `pip install aiohttp httpx --break-system-packages`
4. **Returning non-200 from webhook** — many platforms retry. Always return 200 immediately and use `asyncio.ensure_future()` for async dispatch.
5. **Payload logging before dispatch** — add `logger.info("[name] webhook received: event=%s", payload.get("event"))` inside `_handle_webhook` so gateway.log shows activity.
6. **Plugin discovery scan path** — user plugins in `~/.hermes/plugins/`, system plugins in `/usr/local/lib/python3.12/dist-packages/plugins/`. User plugins take precedence.
7. **`hermes update` blocked on managed Python** — PEP 668 protection. Use `pip install --upgrade hermes-agent --break-system-packages`.
8. **`enforces_own_access_policy` — MUST SET TRUE for custom allowlist** — By default this property returns `False`, meaning the Hermes gateway applies its OWN allowlist check and blocks any user not explicitly in `MYPLATFORM_ALLOWED_USERS`. If your adapter gates access via a database or custom logic (e.g. leads DB), the gateway's check fires first and you never reach your code. Fix: override the property to return `True`. Gateway log symptom: `WARNING gateway.run: Unauthorized user: <id> on myplatform` even though your `_is_allowed()` would have passed them.
```python
@property
def enforces_own_access_policy(self) -> bool:
    return True  # We gate access via leads DB — trust our own check
```
9. **System messages leak to users via `send()`** — Hermes sends internal system messages (home channel setup notifications, tool approval prompts, agent reasoning fragments) through the adapter's `send()` method. Without filtering, these land on real users. ALWAYS add a system message filter at the top of `send()`:
```python
system_signals = [
    "📬 No home channel", "⚠️ **Dangerous", "HEARTBEAT_OK",
    "execute_code", "hermes_tools", "approval is one-shot",
    "spawn subprocesses", "I need ▉",
]
for sig in system_signals:
    if sig in content[:200]:
        return SendResult(success=True, message_id=None)  # silent drop
```
Symptom: First test message to a real user shows 5 messages — Hermes system notifications, tool errors, and agent reasoning — instead of 1 clean sales message.

10. **New conversation vs existing chat (no chat_id yet)** — For first contact with a user, no `chat_id` exists. Use a prefixed identifier and branch in `send()`:
```python
_NEW_CHAT_PREFIX = "member:"  # or "new:" or whatever sentinel makes sense

async def send(self, chat_id: str, content: str, ...) -> SendResult:
    if chat_id.startswith(self._NEW_CHAT_PREFIX):
        user_id = chat_id[len(self._NEW_CHAT_PREFIX):]
        # Create chat + send in one API call
        resp = await self._http_client.post(
            f"https://api.platform.com/conversations",
            json={"recipient": user_id, "text": content}
        )
        # Store returned conversation_id for future messages
        real_id = resp.json().get("conversation_id")
        if real_id:
            self._store_chat_id(user_id, real_id)
        return SendResult(success=resp.status_code == 201)
    else:
        # Existing conversation
        resp = await self._http_client.post(
            f"https://api.platform.com/conversations/{chat_id}/messages",
            json={"text": content}
        )
        return SendResult(success=resp.status_code == 200)
```

11. **Unipile `new_relation` webhook delay** — can be up to several hours after the actual LinkedIn connection accept. Do not assume real-time delivery. For testing, simulate the event by POSTing directly to the webhook endpoint with the confirmed payload shape.

## Real Example: LinkedIn Adapter

Built June 2026. Full source at `~/.hermes/plugins/platforms/linkedin/adapter.py`.
See `references/linkedin-adapter-notes.md` for confirmed payload shapes, send patterns, allowlist logic, and debug commands.

Key specifics for LinkedIn via Unipile:
- Inbound endpoint: port 8643 (same URL Unipile already points to)
- Allowlist check: queries leads SQLite DB instead of static list
- Unknown senders: fires Telegram notification asking permission
- new_relation event: synthesizes MessageEvent with text `[NEW_CONNECTION] Name accepted...`
- message_received: extracts `chat_id` from payload, `sender_id` from `sender.attendee_provider_id` → fallback to `attendees[0].attendee_provider_id`
- send(): POST to `https://{DSN}/api/v1/chats/{chat_id}/messages` multipart form
- Message splitting: replies >120 chars with 2+ sentences split into 2 messages, 2-4s apart
- format_message(): strips markdown, em dashes, bullet points (LinkedIn is plain text)

## BasePlatformAdapter Reference

Key inherited methods/attributes:
- `handle_message(event: MessageEvent)` — route to session (**THE key call**)
- `build_source(chat_id, chat_name, chat_type, user_id, user_name, ...)` — build SessionSource
- `_mark_connected()` / `_mark_disconnected()` — signal gateway connection state
- `_set_fatal_error(code, message, retryable)` — signal unrecoverable error
- `format_message(content)` — override to strip platform-unsupported formatting
- `enforces_own_access_policy` — property, return True if adapter handles allowlist internally

Location: `/usr/local/lib/python3.12/dist-packages/gateway/platforms/base.py`
Reference implementations: `telegram.py`, `slack.py`, `whatsapp.py`, `whatsapp_cloud.py` (GitHub only)
WhatsApp Cloud source: https://github.com/NousResearch/hermes-agent/blob/main/gateway/platforms/whatsapp_cloud.py
