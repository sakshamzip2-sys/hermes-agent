"""
Instagram platform adapter for Hermes gateway.

Receives Instagram DMs via Unipile webhooks (forwarded from LinkedIn adapter
on port 8644), creates per-sender Hermes sessions, and provides native
instagram-tools for sending DMs and looking up profiles.

Webhook flow:
  Unipile -> :8644 (LinkedIn adapter) -> :8645 (this adapter)
  LinkedIn adapter forwards payloads where account_type == "INSTAGRAM".
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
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

# Shared Unipile utilities
from gateway.platforms._unipile_common import (
    UnipileClient, UnipileWebhookMixin,
    format_plain_text, build_routing_context, is_system_message,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 1000  # IG DMs should be short
DEFAULT_WEBHOOK_PORT = 8645
ACCOUNT_ID = "M7jhbgV1RfOEMeTH8V2D0Q"  # @lasermagicindia
DB_PATH = "/root/unipile_webhooks.db"

INSTAGRAM_PLATFORM_HINT = """You are Laser Magic India's Instagram account (@lasermagicindia), engaging with potential clients via DM.

ABOUT LMI:
Laser Magic India creates immersive laser experiences for events: weddings, corporate gatherings, product launches, concerts, festivals. We combine laser technology with creative design to deliver unforgettable visual spectacles. Based in Bangalore, serving all of India and international events.

IMPORTANT: Your text output is INTERNAL ONLY. The ONLY way to send an Instagram DM is by calling instagram_send_message. Nothing you write outside of that tool call reaches the user.

INSTAGRAM TONE:
- Casual, warm, visual-first
- Shorter messages than LinkedIn (1-2 sentences max)
- Reference their IG content if visible
- Use "hey" not "Hello", "check this out" not "I'd like to share"
- No em dashes, no bullet points, no markdown
- Portfolio sharing: mention you'll send some work via DM
- Goal: build rapport, share portfolio, book a consultation call

WORKFLOW:
1. Read the inbound DM (provided in the message)
2. Draft your response internally (this text is NOT sent)
3. Call instagram_send_message with your final text
4. Write a short internal note summarizing what happened

NEVER:
- Send pricing without consultation
- Use formal/corporate language
- Send walls of text
- Mention LinkedIn or other platforms
- Use numbered lists or bullet points in DMs
"""


def check_requirements() -> bool:
    return AIOHTTP_AVAILABLE and HTTPX_AVAILABLE


def is_connected() -> bool:
    return bool(os.getenv("INSTAGRAM_UNIPILE_API_KEY"))


def validate_config(config: PlatformConfig) -> bool:
    if not (config.extra.get("api_key") or os.getenv("INSTAGRAM_UNIPILE_API_KEY")):
        return False
    if not (config.extra.get("dsn") or os.getenv("INSTAGRAM_UNIPILE_DSN")):
        return False
    return True


class InstagramAdapter(BasePlatformAdapter, UnipileWebhookMixin):

    def __init__(self, config: PlatformConfig):
        try:
            platform = Platform("instagram")
        except ValueError:
            platform = Platform.LOCAL
        super().__init__(config, platform)

        self._dsn = config.extra.get("dsn") or os.getenv("INSTAGRAM_UNIPILE_DSN", "")
        self._api_key = config.extra.get("api_key") or os.getenv("INSTAGRAM_UNIPILE_API_KEY", "")
        self._account_id = config.extra.get("account_id") or os.getenv("INSTAGRAM_ACCOUNT_ID", ACCOUNT_ID)
        self._webhook_port = int(
            config.extra.get("webhook_port")
            or os.getenv("INSTAGRAM_WEBHOOK_PORT", str(DEFAULT_WEBHOOK_PORT))
        )
        self._allow_all = (
            os.getenv("INSTAGRAM_ALLOW_ALL_USERS", "").lower() == "true"
        )

        self._platform_tag = "instagram"
        self._http_client: Optional[httpx.AsyncClient] = None
        self._unipile: Optional[UnipileClient] = None
        self._init_webhook_mixin()

    # ── Access Policy ────────────────────────────────────────────────────

    @property
    def enforces_own_access_policy(self) -> bool:
        return True  # We gate access via leads DB or allow_all

    def _is_allowed(self, sender_id: str) -> bool:
        """Check if sender is allowed to interact with the agent."""
        if self._allow_all:
            return True
        try:
            conn = sqlite3.connect(DB_PATH)
            row = conn.execute(
                "SELECT 1 FROM leads WHERE member_id=? AND platform='instagram'",
                (sender_id,),
            ).fetchone()
            conn.close()
            return row is not None
        except Exception as e:
            logger.warning("[instagram] allowlist check failed: %s", e)
            return True  # fail open — don't block leads due to DB errors

    # ── Connect / Disconnect ─────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not check_requirements():
            self._set_fatal_error("deps_missing", "aiohttp and httpx required", retryable=False)
            return False
        if not self._api_key or not self._dsn:
            self._set_fatal_error("unconfigured", "INSTAGRAM_UNIPILE_DSN and API_KEY required", retryable=False)
            return False

        from gateway.platforms._http_client_limits import platform_httpx_limits
        self._http_client = httpx.AsyncClient(timeout=30.0, limits=platform_httpx_limits())
        self._unipile = UnipileClient(self._dsn, self._api_key, self._http_client)

        await self._setup_webhook_server(self._webhook_port)

        self._mark_connected()
        logger.info("[instagram] Connected. Account: %s, port: %d",
                     self._account_id, self._webhook_port)
        return True

    async def disconnect(self) -> None:
        await self._cleanup_webhook_server()
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        self._unipile = None
        self._mark_disconnected()

    # ── Outbound (NO-OP — agent uses instagram_send_message tool) ────────

    async def send(self, chat_id: str, content: str,
                   reply_to=None, metadata=None) -> SendResult:
        """No-op: Hermes calls this for agent text output, but Instagram
        messages are sent exclusively via the instagram_send_message tool.
        Filter and drop system messages silently."""
        if is_system_message(content):
            return SendResult(success=True, message_id=None)
        # Agent text output is internal reasoning — don't send to IG
        return SendResult(success=True, message_id=None)

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "dm", "platform": "instagram"}

    # ── Inbound Webhook Dispatch ─────────────────────────────────────────

    async def _dispatch_payload(self, payload: Dict[str, Any]) -> None:
        """Handle inbound webhook event from Unipile (forwarded by LinkedIn adapter)."""
        event = payload.get("event", "")

        if event == "message_received":
            await self._handle_message_event(payload)
        else:
            logger.debug("[instagram] ignoring event: %s", event)

    async def _handle_message_event(self, payload: Dict[str, Any]) -> None:
        """Process an inbound Instagram DM."""
        parsed = self.parse_message_payload(payload)
        if not parsed:
            return

        message_id = parsed["message_id"]
        if self._dedup(message_id):
            logger.debug("[instagram] duplicate message %s, skipping", message_id)
            return

        sender_id = parsed["sender_id"]
        sender_name = parsed["sender_name"]
        chat_id = parsed["chat_id"]
        text = parsed["text"] or ""

        # Handle attachments (media shares, images, etc.)
        attachment_text = ""
        for att in parsed.get("attachments", []):
            att_type = att.get("type", "")
            if att_type == "media_share":
                post = att.get("post", {})
                url = post.get("url", "")
                desc = post.get("description", "")[:100]
                attachment_text += f"\n[Shared post: {url} — {desc}]"
            elif att_type in ("image", "video", "audio"):
                attachment_text += f"\n[{att_type} attachment]"

        if not text and not attachment_text:
            logger.debug("[instagram] empty message from %s, skipping", sender_id)
            return

        # Access check
        if not self._is_allowed(sender_id):
            logger.info("[instagram] sender %s (%s) not in allowlist, skipping",
                         sender_id, sender_name)
            return

        # Enrich message with routing context
        routing = build_routing_context("INSTAGRAM", chat_id, sender_id)
        enriched_text = f"{routing} {text}{attachment_text}"

        # Build MessageEvent for Hermes session
        source = self.build_source(
            chat_id=chat_id,
            chat_name=sender_name or sender_id,
            chat_type="dm",
            user_id=sender_id,
            user_name=sender_name,
        )
        event = MessageEvent(
            text=enriched_text,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=payload,
            message_id=message_id,
        )

        logger.info("[instagram] DM from %s (%s): %s",
                     sender_name, sender_id, text[:80])

        try:
            await self.handle_message(event)
        except Exception:
            logger.exception("[instagram] handle_message raised for %s", sender_id)

    # ── Native Tools (instagram-tools toolset) ───────────────────────────

    def get_native_tools(self) -> List[Dict[str, Any]]:
        """Register Instagram-specific tools available to agent sessions."""
        return [
            {
                "name": "instagram_send_message",
                "description": (
                    "Send an Instagram DM. Use chat_id for existing conversations, "
                    "or recipient_id (provider_messaging_id) for new conversations. "
                    "CRITICAL: For new chats, use the recipient's provider_messaging_id, "
                    "NOT their provider_id — these are different numbers on Instagram."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "Message text to send"
                        },
                        "chat_id": {
                            "type": "string",
                            "description": "Existing chat ID (from routing context)"
                        },
                        "recipient_id": {
                            "type": "string",
                            "description": "Recipient's provider_messaging_id for new conversation"
                        },
                    },
                    "required": ["text"],
                },
                "toolset": "instagram-tools",
            },
            {
                "name": "instagram_get_messages",
                "description": "Fetch recent messages from an Instagram DM conversation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "chat_id": {
                            "type": "string",
                            "description": "Chat ID to fetch messages from"
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Number of messages to fetch (default 10)",
                            "default": 10,
                        },
                    },
                    "required": ["chat_id"],
                },
                "toolset": "instagram-tools",
            },
            {
                "name": "instagram_get_profile",
                "description": (
                    "Look up an Instagram user's profile by username. "
                    "Returns bio, follower count, post count, etc. "
                    "NOTE: Use username (e.g. 'vybhavak47'), NOT numeric provider_id."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "username": {
                            "type": "string",
                            "description": "Instagram username (without @)"
                        },
                    },
                    "required": ["username"],
                },
                "toolset": "instagram-tools",
            },
        ]

    async def handle_native_tool(self, tool_name: str,
                                  arguments: Dict[str, Any],
                                  session_id: str = "") -> str:
        """Execute a native Instagram tool call from the agent."""
        if not self._unipile:
            return json.dumps({"error": "Instagram adapter not connected"})

        try:
            if tool_name == "instagram_send_message":
                return await self._tool_send_message(arguments)
            elif tool_name == "instagram_get_messages":
                return await self._tool_get_messages(arguments)
            elif tool_name == "instagram_get_profile":
                return await self._tool_get_profile(arguments)
            else:
                return json.dumps({"error": f"Unknown tool: {tool_name}"})
        except Exception as e:
            logger.exception("[instagram] tool %s failed", tool_name)
            return json.dumps({"error": str(e)})

    async def _tool_send_message(self, args: Dict[str, Any]) -> str:
        """Send an Instagram DM via Unipile."""
        text = format_plain_text(args.get("text", ""))
        if not text:
            return json.dumps({"error": "text is required"})

        chat_id = args.get("chat_id", "")
        recipient_id = args.get("recipient_id", "")

        if chat_id:
            # Existing conversation
            result = await self._unipile.send_message(chat_id, text)
            logger.info("[instagram] sent message to chat %s", chat_id)
        elif recipient_id:
            # New conversation — use provider_messaging_id in attendees_ids
            result = await self._unipile.start_chat(
                self._account_id, [recipient_id], text
            )
            logger.info("[instagram] started new chat with %s", recipient_id)
        else:
            return json.dumps({"error": "Either chat_id or recipient_id is required"})

        return json.dumps({"success": True, "result": result})

    async def _tool_get_messages(self, args: Dict[str, Any]) -> str:
        """Fetch recent messages from an IG DM conversation."""
        chat_id = args.get("chat_id", "")
        limit = args.get("limit", 10)
        if not chat_id:
            return json.dumps({"error": "chat_id is required"})

        result = await self._unipile.get_messages(chat_id, limit=limit)
        # Slim down response
        messages = []
        for msg in result.get("items", []):
            messages.append({
                "sender": msg.get("sender", {}).get("display_name", ""),
                "text": msg.get("text", ""),
                "timestamp": msg.get("timestamp", ""),
                "is_sender": msg.get("is_sender", False),
            })
        return json.dumps({"messages": messages})

    async def _tool_get_profile(self, args: Dict[str, Any]) -> str:
        """Look up Instagram profile by username."""
        username = args.get("username", "").lstrip("@")
        if not username:
            return json.dumps({"error": "username is required"})

        result = await self._unipile.get_user_profile(
            username, self._account_id
        )
        # Return relevant fields
        profile = {
            "username": result.get("public_identifier", username),
            "name": result.get("display_name", ""),
            "bio": result.get("headline", ""),
            "followers": result.get("follower_count", 0),
            "following": result.get("following_count", 0),
            "posts": result.get("post_count", 0),
            "provider_id": result.get("provider_id", ""),
            "provider_messaging_id": result.get("provider_messaging_id", ""),
            "profile_url": result.get("public_profile_url", ""),
        }
        return json.dumps({"profile": profile})


# ── Standalone send (for cron delivery without live gateway) ─────────────────

async def _standalone_send(chat_id: str, content: str, config: PlatformConfig) -> bool:
    dsn = config.extra.get("dsn") or os.getenv("INSTAGRAM_UNIPILE_DSN", "")
    api_key = config.extra.get("api_key") or os.getenv("INSTAGRAM_UNIPILE_API_KEY", "")
    if not HTTPX_AVAILABLE or not api_key or not dsn:
        return False
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            unipile = UnipileClient(dsn, api_key, client)
            await unipile.send_message(chat_id, format_plain_text(content))
            return True
    except Exception:
        return False


# ── Plugin Registration ──────────────────────────────────────────────────────

def register(ctx) -> None:
    ctx.register_platform(
        name="instagram",
        label="Instagram (via Unipile)",
        adapter_factory=lambda cfg: InstagramAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["INSTAGRAM_UNIPILE_API_KEY", "INSTAGRAM_UNIPILE_DSN", "INSTAGRAM_ACCOUNT_ID"],
        install_hint="pip install aiohttp httpx --break-system-packages",
        env_enablement_fn=lambda: {
            "dsn": os.getenv("INSTAGRAM_UNIPILE_DSN"),
            "api_key": os.getenv("INSTAGRAM_UNIPILE_API_KEY"),
            "account_id": os.getenv("INSTAGRAM_ACCOUNT_ID"),
        } if os.getenv("INSTAGRAM_UNIPILE_API_KEY") else None,
        standalone_sender_fn=_standalone_send,
        allowed_users_env="INSTAGRAM_ALLOWED_USERS",
        allow_all_env="INSTAGRAM_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="\U0001f4f7",  # camera emoji
        platform_hint=INSTAGRAM_PLATFORM_HINT,
    )

    # ── Native tools (toolset: instagram-tools) ──────────────────────────
    import json as _json

    _ig_dsn = os.getenv("INSTAGRAM_UNIPILE_DSN", "")
    _ig_key = os.getenv("INSTAGRAM_UNIPILE_API_KEY", "")
    _ig_acc = os.getenv("INSTAGRAM_ACCOUNT_ID", ACCOUNT_ID)
    _TOOLSET = "instagram-tools"

    def _ig_check() -> bool:
        return bool(_ig_dsn and _ig_key and _ig_acc)

    # --- instagram_send_message ---
    def _send_message(args, **kwargs) -> str:
        text = args.get("text", "") or args.get("message", "")
        chat_id = args.get("chat_id", "")
        recipient_id = args.get("recipient_id", "")
        if not chat_id and not recipient_id:
            return _json.dumps({"error": "Provide chat_id or recipient_id"})
        try:
            headers = {"X-API-KEY": _ig_key, "accept": "application/json"}
            with httpx.Client(timeout=30.0) as c:
                if chat_id:
                    r = c.post(
                        f"https://{_ig_dsn}/api/v1/chats/{chat_id}/messages",
                        headers=headers, json={"text": text},
                    )
                else:
                    r = c.post(
                        f"https://{_ig_dsn}/api/v1/chats",
                        headers=headers,
                        json={"account_id": _ig_acc, "attendees_ids": [recipient_id], "text": text},
                    )
                r.raise_for_status()
                return _json.dumps(r.json())
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="instagram_send_message",
        toolset=_TOOLSET,
        schema={
            "name": "instagram_send_message",
            "description": (
                "Send an Instagram DM. Use chat_id for existing conversations, "
                "or recipient_id (provider_messaging_id) for new ones. "
                "This is the ONLY way to send a message to the user."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Message text to send"},
                    "chat_id": {"type": "string", "description": "Existing chat ID (from inbound event)"},
                    "recipient_id": {"type": "string", "description": "provider_messaging_id for new conversations"},
                },
                "required": ["text"],
            },
        },
        handler=_send_message,
        check_fn=_ig_check,
    )

    # --- instagram_get_messages ---
    def _get_messages(args, **kwargs) -> str:
        chat_id = args.get("chat_id", "")
        limit = args.get("limit", 20)
        if not chat_id:
            return _json.dumps({"error": "chat_id is required"})
        try:
            headers = {"X-API-KEY": _ig_key, "accept": "application/json"}
            with httpx.Client(timeout=30.0) as c:
                r = c.get(
                    f"https://{_ig_dsn}/api/v1/chats/{chat_id}/messages",
                    headers=headers, params={"limit": limit},
                )
                r.raise_for_status()
                return _json.dumps(r.json(), indent=2)
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="instagram_get_messages",
        toolset=_TOOLSET,
        schema={
            "name": "instagram_get_messages",
            "description": "Fetch recent messages from an Instagram DM conversation.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "chat_id": {"type": "string", "description": "Chat ID to fetch messages from"},
                    "limit": {"type": "integer", "description": "Max messages to return (default 20)"},
                },
                "required": ["chat_id"],
            },
        },
        handler=_get_messages,
        check_fn=_ig_check,
    )

    # --- instagram_get_profile ---
    def _get_profile(args, **kwargs) -> str:
        username = args.get("username", "")
        if not username:
            return _json.dumps({"error": "username is required"})
        try:
            headers = {"X-API-KEY": _ig_key, "accept": "application/json"}
            with httpx.Client(timeout=30.0) as c:
                r = c.get(
                    f"https://{_ig_dsn}/api/v1/users/{username}",
                    headers=headers, params={"account_id": _ig_acc},
                )
                r.raise_for_status()
                return _json.dumps(r.json(), indent=2)
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="instagram_get_profile",
        toolset=_TOOLSET,
        schema={
            "name": "instagram_get_profile",
            "description": "Look up an Instagram user profile by username.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "username": {"type": "string", "description": "Instagram username to look up"},
                },
                "required": ["username"],
            },
        },
        handler=_get_profile,
        check_fn=_ig_check,
    )
