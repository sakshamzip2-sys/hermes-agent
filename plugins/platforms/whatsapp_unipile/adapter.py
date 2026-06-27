"""
WhatsApp platform adapter for Hermes gateway.

Receives WhatsApp messages via Unipile webhooks (forwarded from LinkedIn
adapter on port 8644), creates per-sender Hermes sessions, and provides
native whatsapp-tools for sending messages and syncing chat history.

Webhook flow:
  Unipile -> :8644 (LinkedIn adapter) -> :8646 (this adapter)
  LinkedIn adapter forwards payloads where account_type == "WHATSAPP".

WhatsApp gotcha: Messages are empty until GET /chats/{id}/sync is called.
This adapter auto-syncs on first message from a new chat.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from typing import Any, Dict, List, Optional, Set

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

MAX_MESSAGE_LENGTH = 4000
DEFAULT_WEBHOOK_PORT = 8646
ACCOUNT_ID = "VqVoLHrcRVyWcoNqenwF4A"  # +918792471727
DB_PATH = "/root/unipile_webhooks.db"

WHATSAPP_PLATFORM_HINT = """You are Sonal from Laser Magic India on WhatsApp (+918792471727).

ABOUT LMI:
Laser Magic India creates immersive laser experiences for events: weddings, corporate gatherings, product launches, concerts, festivals. We combine laser technology with creative design to deliver unforgettable visual spectacles. Based in Bangalore, serving all of India and international events.

IMPORTANT: Your text output is INTERNAL ONLY. ONLY whatsapp_send_message reaches the user. Nothing you write outside of that tool call is visible to them.

WHATSAPP TONE:
- Very casual, conversational, Hinglish is natural
- Short bursts (like actual WhatsApp messages)
- "Hey!" "Haan!" "Bilkul!" — natural reactions
- Split longer thoughts into 2-3 short messages using multiple tool calls
- No em dashes, no bullet points, no markdown, no formal language
- Voice notes aren't supported — keep text concise
- Goal: build rapport, share portfolio, book a consultation call

WORKFLOW:
1. Read the inbound message (provided in the message)
2. Draft your response internally (this text is NOT sent)
3. Call whatsapp_send_message with your final text
4. For longer responses, make 2-3 separate whatsapp_send_message calls with short messages

NEVER:
- Send pricing without consultation
- Use formal/corporate language
- Send one giant wall of text
- Mention LinkedIn or Instagram
- Use numbered lists or bullet points
"""


def check_requirements() -> bool:
    return AIOHTTP_AVAILABLE and HTTPX_AVAILABLE


def is_connected() -> bool:
    return bool(os.getenv("WHATSAPP_UNIPILE_API_KEY"))


def validate_config(config: PlatformConfig) -> bool:
    if not (config.extra.get("api_key") or os.getenv("WHATSAPP_UNIPILE_API_KEY")):
        return False
    if not (config.extra.get("dsn") or os.getenv("WHATSAPP_UNIPILE_DSN")):
        return False
    return True


class WhatsAppAdapter(BasePlatformAdapter, UnipileWebhookMixin):

    def __init__(self, config: PlatformConfig):
        try:
            platform = Platform("whatsapp_unipile")
        except ValueError:
            platform = Platform.LOCAL
        super().__init__(config, platform)

        self._dsn = config.extra.get("dsn") or os.getenv("WHATSAPP_UNIPILE_DSN", "")
        self._api_key = config.extra.get("api_key") or os.getenv("WHATSAPP_UNIPILE_API_KEY", "")
        self._account_id = config.extra.get("account_id") or os.getenv("WHATSAPP_ACCOUNT_ID", ACCOUNT_ID)
        self._webhook_port = int(
            config.extra.get("webhook_port")
            or os.getenv("WHATSAPP_WEBHOOK_PORT", str(DEFAULT_WEBHOOK_PORT))
        )
        self._allow_all = (
            os.getenv("WHATSAPP_ALLOW_ALL_USERS", "").lower() == "true"
        )

        self._platform_tag = "whatsapp"
        self._http_client: Optional[httpx.AsyncClient] = None
        self._unipile: Optional[UnipileClient] = None
        self._synced_chats: Set[str] = set()  # Track which chats have been synced
        self._init_webhook_mixin()

    # ── Access Policy ────────────────────────────────────────────────────

    @property
    def enforces_own_access_policy(self) -> bool:
        return True

    def _is_allowed(self, sender_id: str) -> bool:
        """Check if sender is allowed. For WhatsApp, sender_id is phone-based."""
        if self._allow_all:
            return True
        try:
            conn = sqlite3.connect(DB_PATH)
            row = conn.execute(
                "SELECT 1 FROM leads WHERE member_id=? AND platform='whatsapp'",
                (sender_id,),
            ).fetchone()
            conn.close()
            return row is not None
        except Exception as e:
            logger.warning("[whatsapp] allowlist check failed: %s", e)
            return True  # fail open

    # ── Connect / Disconnect ─────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not check_requirements():
            self._set_fatal_error("deps_missing", "aiohttp and httpx required", retryable=False)
            return False
        if not self._api_key or not self._dsn:
            self._set_fatal_error("unconfigured", "WHATSAPP_UNIPILE_DSN and API_KEY required", retryable=False)
            return False

        from gateway.platforms._http_client_limits import platform_httpx_limits
        self._http_client = httpx.AsyncClient(timeout=30.0, limits=platform_httpx_limits())
        self._unipile = UnipileClient(self._dsn, self._api_key, self._http_client)

        await self._setup_webhook_server(self._webhook_port)

        self._mark_connected()
        logger.info("[whatsapp] Connected. Account: %s, port: %d",
                     self._account_id, self._webhook_port)
        return True

    async def disconnect(self) -> None:
        await self._cleanup_webhook_server()
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        self._unipile = None
        self._mark_disconnected()

    # ── Outbound (NO-OP — agent uses whatsapp_send_message tool) ─────────

    async def send(self, chat_id: str, content: str,
                   reply_to=None, metadata=None) -> SendResult:
        """No-op: agent text output is internal reasoning. Messages are sent
        exclusively via the whatsapp_send_message tool."""
        if is_system_message(content):
            return SendResult(success=True, message_id=None)
        return SendResult(success=True, message_id=None)

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "dm", "platform": "whatsapp"}

    # ── Chat Sync (WhatsApp-specific) ────────────────────────────────────

    async def _ensure_chat_synced(self, chat_id: str) -> None:
        """WhatsApp chats return empty messages until synced.
        Auto-trigger sync on first message from a new chat."""
        if chat_id in self._synced_chats:
            return
        if not self._unipile:
            return
        try:
            result = await self._unipile.sync_chat(chat_id, self._account_id)
            status = result.get("status", "unknown")
            logger.info("[whatsapp] sync triggered for chat %s: %s", chat_id, status)
            self._synced_chats.add(chat_id)
        except Exception as e:
            logger.warning("[whatsapp] sync failed for chat %s: %s", chat_id, e)

    # ── Inbound Webhook Dispatch ─────────────────────────────────────────

    async def _dispatch_payload(self, payload: Dict[str, Any]) -> None:
        """Handle inbound webhook event from Unipile (forwarded by LinkedIn adapter)."""
        event = payload.get("event", "")

        if event == "message_received":
            await self._handle_message_event(payload)
        else:
            logger.debug("[whatsapp] ignoring event: %s", event)

    async def _handle_message_event(self, payload: Dict[str, Any]) -> None:
        """Process an inbound WhatsApp message."""
        parsed = self.parse_message_payload(payload)
        if not parsed:
            return

        message_id = parsed["message_id"]
        if self._dedup(message_id):
            logger.debug("[whatsapp] duplicate message %s, skipping", message_id)
            return

        sender_id = parsed["sender_id"]
        sender_name = parsed["sender_name"]
        chat_id = parsed["chat_id"]
        text = parsed["text"] or ""

        # Extract phone from sender info or provider_chat_id
        # WhatsApp sender_id can be LID format (215156470612142@lid)
        # phone is in provider_chat_id (919845543676@s.whatsapp.net) or attendee specifics
        phone = payload.get("provider_chat_id", "") or sender_id

        # Handle attachments
        attachment_text = ""
        for att in parsed.get("attachments", []):
            att_type = att.get("type", "")
            if att_type in ("image", "video", "audio", "document", "sticker"):
                attachment_text += f"\n[{att_type} attachment]"
            elif att_type == "location":
                attachment_text += "\n[location shared]"
            elif att_type == "contact":
                attachment_text += "\n[contact shared]"

        if not text and not attachment_text:
            logger.debug("[whatsapp] empty message from %s, skipping", sender_id)
            return

        # Access check
        if not self._is_allowed(sender_id):
            logger.info("[whatsapp] sender %s (%s) not in allowlist, skipping",
                         sender_id, sender_name)
            return

        # Auto-sync chat history on first message
        await self._ensure_chat_synced(chat_id)

        # Enrich message with routing context
        routing = build_routing_context("WHATSAPP", chat_id, sender_id)
        enriched_text = f"{routing} {text}{attachment_text}"

        # Build MessageEvent for Hermes session
        source = self.build_source(
            chat_id=chat_id,
            chat_name=sender_name or phone,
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

        logger.info("[whatsapp] message from %s (%s): %s",
                     sender_name, phone, text[:80])

        try:
            await self.handle_message(event)
        except Exception:
            logger.exception("[whatsapp] handle_message raised for %s", sender_id)

    # ── Native Tools (whatsapp-tools toolset) ────────────────────────────

    def get_native_tools(self) -> List[Dict[str, Any]]:
        """Register WhatsApp-specific tools available to agent sessions."""
        return [
            {
                "name": "whatsapp_send_message",
                "description": (
                    "Send a WhatsApp message. Use chat_id for existing conversations, "
                    "or phone for new conversations. Phone format: 919008105666@s.whatsapp.net"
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
                        "phone": {
                            "type": "string",
                            "description": "Phone number for new conversation (format: 91XXXXXXXXXX@s.whatsapp.net)"
                        },
                    },
                    "required": ["text"],
                },
                "toolset": "whatsapp-tools",
            },
            {
                "name": "whatsapp_get_messages",
                "description": "Fetch recent messages from a WhatsApp conversation.",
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
                "toolset": "whatsapp-tools",
            },
            {
                "name": "whatsapp_sync_chat",
                "description": (
                    "Trigger chat history sync for a WhatsApp conversation. "
                    "WhatsApp messages are empty until sync is completed. "
                    "Use this if messages appear missing."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "chat_id": {
                            "type": "string",
                            "description": "Chat ID to sync"
                        },
                    },
                    "required": ["chat_id"],
                },
                "toolset": "whatsapp-tools",
            },
        ]

    async def handle_native_tool(self, tool_name: str,
                                  arguments: Dict[str, Any],
                                  session_id: str = "") -> str:
        """Execute a native WhatsApp tool call from the agent."""
        if not self._unipile:
            return json.dumps({"error": "WhatsApp adapter not connected"})

        try:
            if tool_name == "whatsapp_send_message":
                return await self._tool_send_message(arguments)
            elif tool_name == "whatsapp_get_messages":
                return await self._tool_get_messages(arguments)
            elif tool_name == "whatsapp_sync_chat":
                return await self._tool_sync_chat(arguments)
            else:
                return json.dumps({"error": f"Unknown tool: {tool_name}"})
        except Exception as e:
            logger.exception("[whatsapp] tool %s failed", tool_name)
            return json.dumps({"error": str(e)})

    async def _tool_send_message(self, args: Dict[str, Any]) -> str:
        """Send a WhatsApp message via Unipile."""
        text = format_plain_text(args.get("text", ""))
        if not text:
            return json.dumps({"error": "text is required"})

        chat_id = args.get("chat_id", "")
        phone = args.get("phone", "")

        if chat_id:
            # Existing conversation
            result = await self._unipile.send_message(chat_id, text)
            logger.info("[whatsapp] sent message to chat %s", chat_id)
        elif phone:
            # New conversation — phone@s.whatsapp.net format
            if not phone.endswith("@s.whatsapp.net"):
                phone = f"{phone}@s.whatsapp.net"
            result = await self._unipile.start_chat(
                self._account_id, [phone], text
            )
            logger.info("[whatsapp] started new chat with %s", phone)
        else:
            return json.dumps({"error": "Either chat_id or phone is required"})

        return json.dumps({"success": True, "result": result})

    async def _tool_get_messages(self, args: Dict[str, Any]) -> str:
        """Fetch recent messages from a WhatsApp conversation."""
        chat_id = args.get("chat_id", "")
        limit = args.get("limit", 10)
        if not chat_id:
            return json.dumps({"error": "chat_id is required"})

        # Ensure chat is synced before fetching
        await self._ensure_chat_synced(chat_id)

        result = await self._unipile.get_messages(chat_id, limit=limit)
        messages = []
        for msg in result.get("items", []):
            messages.append({
                "sender": msg.get("sender", {}).get("display_name", ""),
                "text": msg.get("text", ""),
                "timestamp": msg.get("timestamp", ""),
                "is_sender": msg.get("is_sender", False),
            })
        return json.dumps({"messages": messages})

    async def _tool_sync_chat(self, args: Dict[str, Any]) -> str:
        """Trigger chat history sync."""
        chat_id = args.get("chat_id", "")
        if not chat_id:
            return json.dumps({"error": "chat_id is required"})

        # Force re-sync even if previously synced
        self._synced_chats.discard(chat_id)
        await self._ensure_chat_synced(chat_id)

        return json.dumps({"success": True, "chat_id": chat_id, "status": "sync_triggered"})


# ── Standalone send (for cron delivery without live gateway) ─────────────────

async def _standalone_send(chat_id: str, content: str, config: PlatformConfig) -> bool:
    dsn = config.extra.get("dsn") or os.getenv("WHATSAPP_UNIPILE_DSN", "")
    api_key = config.extra.get("api_key") or os.getenv("WHATSAPP_UNIPILE_API_KEY", "")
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
        name="whatsapp_unipile",
        label="WhatsApp Unipile",
        adapter_factory=lambda cfg: WhatsAppAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["WHATSAPP_UNIPILE_API_KEY", "WHATSAPP_UNIPILE_DSN", "WHATSAPP_ACCOUNT_ID"],
        install_hint="pip install aiohttp httpx --break-system-packages",
        env_enablement_fn=lambda: {
            "dsn": os.getenv("WHATSAPP_UNIPILE_DSN"),
            "api_key": os.getenv("WHATSAPP_UNIPILE_API_KEY"),
            "account_id": os.getenv("WHATSAPP_ACCOUNT_ID"),
        } if os.getenv("WHATSAPP_UNIPILE_API_KEY") else None,
        standalone_sender_fn=_standalone_send,
        allowed_users_env="WHATSAPP_ALLOWED_USERS",
        allow_all_env="WHATSAPP_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="\U0001f4ac",  # speech bubble emoji
        platform_hint=WHATSAPP_PLATFORM_HINT,
    )

    # ── Native tools (toolset: whatsapp-tools) ───────────────────────────
    import json as _json

    _wa_dsn = os.getenv("WHATSAPP_UNIPILE_DSN", "")
    _wa_key = os.getenv("WHATSAPP_UNIPILE_API_KEY", "")
    _wa_acc = os.getenv("WHATSAPP_ACCOUNT_ID", ACCOUNT_ID)
    _TOOLSET = "whatsapp-tools"

    def _wa_check() -> bool:
        return bool(_wa_dsn and _wa_key and _wa_acc)

    # --- whatsapp_send_message ---
    def _send_message(args, **kwargs) -> str:
        text = args.get("text", "") or args.get("message", "")
        chat_id = args.get("chat_id", "")
        phone = args.get("phone", "")
        if not chat_id and not phone:
            return _json.dumps({"error": "Provide chat_id or phone"})
        try:
            headers = {"X-API-KEY": _wa_key, "accept": "application/json"}
            with httpx.Client(timeout=30.0) as c:
                if chat_id:
                    r = c.post(
                        f"https://{_wa_dsn}/api/v1/chats/{chat_id}/messages",
                        headers=headers, json={"text": text},
                    )
                else:
                    attendee = phone if "@" in phone else f"{phone}@s.whatsapp.net"
                    r = c.post(
                        f"https://{_wa_dsn}/api/v1/chats",
                        headers=headers,
                        json={"account_id": _wa_acc, "attendees_ids": [attendee], "text": text},
                    )
                r.raise_for_status()
                return _json.dumps(r.json())
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="whatsapp_send_message",
        toolset=_TOOLSET,
        schema={
            "name": "whatsapp_send_message",
            "description": (
                "Send a WhatsApp message. Use chat_id for existing conversations, "
                "or phone (e.g. 919008105666) for new ones. "
                "This is the ONLY way to send a message to the user."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Message text to send"},
                    "chat_id": {"type": "string", "description": "Existing chat ID"},
                    "phone": {"type": "string", "description": "Phone number for new conversations"},
                },
                "required": ["text"],
            },
        },
        handler=_send_message,
        check_fn=_wa_check,
    )

    # --- whatsapp_get_messages ---
    def _get_messages(args, **kwargs) -> str:
        chat_id = args.get("chat_id", "")
        limit = args.get("limit", 20)
        if not chat_id:
            return _json.dumps({"error": "chat_id is required"})
        try:
            headers = {"X-API-KEY": _wa_key, "accept": "application/json"}
            with httpx.Client(timeout=30.0) as c:
                r = c.get(
                    f"https://{_wa_dsn}/api/v1/chats/{chat_id}/messages",
                    headers=headers, params={"limit": limit},
                )
                r.raise_for_status()
                return _json.dumps(r.json(), indent=2)
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="whatsapp_get_messages",
        toolset=_TOOLSET,
        schema={
            "name": "whatsapp_get_messages",
            "description": "Fetch recent messages from a WhatsApp conversation.",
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
        check_fn=_wa_check,
    )

    # --- whatsapp_sync_chat ---
    def _sync_chat(args, **kwargs) -> str:
        chat_id = args.get("chat_id", "")
        if not chat_id:
            return _json.dumps({"error": "chat_id is required"})
        try:
            headers = {"X-API-KEY": _wa_key, "accept": "application/json"}
            with httpx.Client(timeout=30.0) as c:
                r = c.get(
                    f"https://{_wa_dsn}/api/v1/chats/{chat_id}/sync",
                    headers=headers, params={"account_id": _wa_acc},
                )
                r.raise_for_status()
                return _json.dumps(r.json(), indent=2)
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="whatsapp_sync_chat",
        toolset=_TOOLSET,
        schema={
            "name": "whatsapp_sync_chat",
            "description": "Trigger chat history sync. Critical for WhatsApp — messages are empty until sync completes.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "chat_id": {"type": "string", "description": "Chat ID to sync"},
                },
                "required": ["chat_id"],
            },
        },
        handler=_sync_chat,
        check_fn=_wa_check,
    )
