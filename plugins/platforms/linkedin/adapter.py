"""
LinkedIn platform adapter for Hermes Agent.

Bridges Unipile LinkedIn webhooks into Hermes sessions.
Each LinkedIn lead gets their own isolated Hermes session —
per-lead context, native compression, full tool access.

Architecture mirrors WhatsApp Cloud adapter:
  Unipile webhook POST → parse → MessageEvent → handle_message()
  Hermes agent loop → reply → Unipile send API → LinkedIn DM

Required env vars:
  LINKEDIN_UNIPILE_DSN          e.g. api46.unipile.com:17642
  LINKEDIN_UNIPILE_API_KEY      Unipile API key
  LINKEDIN_ACCOUNT_ID           LinkedIn account ID in Unipile

Optional env vars:
  LINKEDIN_WEBHOOK_HOST         default 0.0.0.0
  LINKEDIN_WEBHOOK_PORT         default 8643
  LINKEDIN_WEBHOOK_PATH         default /webhooks/unipile
  LINKEDIN_ALLOWED_USERS        comma-separated member_ids (allowlist)
  LINKEDIN_ALLOW_ALL_USERS      set 'true' to allow all leads
  LINKEDIN_HOME_CHANNEL         default chat_id for cron delivery
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

try:
    from aiohttp import web
    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False
    web = None  # type: ignore

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)

logger = logging.getLogger(__name__)

DEFAULT_WEBHOOK_HOST = "0.0.0.0"
DEFAULT_WEBHOOK_PORT = 8643
DEFAULT_WEBHOOK_PATH = "/webhooks/unipile"
MAX_MESSAGE_LENGTH = 4000
# Dedup cache: message_id → True, FIFO eviction
DEDUP_CACHE_SIZE = 2000

# Multi-platform webhook forwarding
PLATFORM_FORWARD_PORTS = {
    "INSTAGRAM": 8645,
    "WHATSAPP": 8646,
}


def check_requirements() -> bool:
    return AIOHTTP_AVAILABLE and HTTPX_AVAILABLE


def is_connected() -> bool:
    dsn = os.getenv("LINKEDIN_UNIPILE_DSN", "")
    key = os.getenv("LINKEDIN_UNIPILE_API_KEY", "")
    acc = os.getenv("LINKEDIN_ACCOUNT_ID", "")
    return bool(dsn and key and acc)


def validate_config(config: PlatformConfig) -> bool:
    """Return True when the config has the minimum required credentials."""
    dsn = config.extra.get("dsn") or os.getenv("LINKEDIN_UNIPILE_DSN", "")
    key = config.extra.get("api_key") or os.getenv("LINKEDIN_UNIPILE_API_KEY", "")
    acc = config.extra.get("account_id") or os.getenv("LINKEDIN_ACCOUNT_ID", "")
    return bool(dsn and key and acc)


def _parse_allowed(env_var: str) -> List[str]:
    val = os.getenv(env_var, "")
    return [v.strip() for v in val.split(",") if v.strip()]


class LinkedInAdapter(BasePlatformAdapter):
    """
    LinkedIn DM adapter via Unipile.

    Inbound:  aiohttp webhook server receiving Unipile message_received events.
    Outbound: httpx POST to Unipile /api/v1/chats/{chat_id}/messages.

    Each lead (member_id) maps to a unique Hermes session. The agent
    runs with the sales system prompt and scoped tools per conversation.
    """

    @property
    def enforces_own_access_policy(self) -> bool:
        return True

    def supports_edit(self) -> bool:
        """LinkedIn doesn't support message editing."""
        return False

    def max_message_length_fn(self) -> int:
        return MAX_MESSAGE_LENGTH

    def __init__(self, config: PlatformConfig):
        # Platform("linkedin") works after plugin registration via _missing_()
        # For pre-registration contexts (tests), fall back gracefully
        try:
            platform = Platform("linkedin")
        except ValueError:
            # Not registered yet — use a string sentinel, gateway will fix it
            platform = Platform.LOCAL  # temporary, overridden post-registration
        super().__init__(config, platform)
        self.platform_name = "linkedin"  # explicit name for session keying

        # Credentials
        self._dsn = config.extra.get("dsn") or os.getenv("LINKEDIN_UNIPILE_DSN", "")
        self._api_key = config.extra.get("api_key") or os.getenv("LINKEDIN_UNIPILE_API_KEY", "")
        self._account_id = config.extra.get("account_id") or os.getenv("LINKEDIN_ACCOUNT_ID", "")

        # Webhook server config
        self._webhook_host = os.getenv("LINKEDIN_WEBHOOK_HOST", DEFAULT_WEBHOOK_HOST)
        self._webhook_port = int(os.getenv("LINKEDIN_WEBHOOK_PORT", str(DEFAULT_WEBHOOK_PORT)))
        self._webhook_path = os.getenv("LINKEDIN_WEBHOOK_PATH", DEFAULT_WEBHOOK_PATH)

        # Allowlist
        self._allow_all = os.getenv("LINKEDIN_ALLOW_ALL_USERS", "").lower() == "true"
        self._allowed_users = set(_parse_allowed("LINKEDIN_ALLOWED_USERS"))

        # Dedup: message provider_id → True
        self._seen_ids: "OrderedDict[str, bool]" = OrderedDict()

        # HTTP client for outbound sends
        self._http_client: Optional[Any] = None

        # aiohttp server
        self._runner = None

        # Stats
        self._accepted_count = 0
        self._duplicate_count = 0

    # ------------------------------------------------------------------ connect / disconnect

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not check_requirements():
            self._set_fatal_error(
                "linkedin_deps_missing",
                "aiohttp and httpx are required for the LinkedIn adapter.",
                retryable=False,
            )
            return False

        if not self._dsn or not self._api_key or not self._account_id:
            self._set_fatal_error(
                "linkedin_unconfigured",
                "LINKEDIN_UNIPILE_DSN, LINKEDIN_UNIPILE_API_KEY, and LINKEDIN_ACCOUNT_ID are required.",
                retryable=False,
            )
            return False

        from gateway.platforms._http_client_limits import platform_httpx_limits
        self._http_client = httpx.AsyncClient(
            timeout=30.0,
            limits=platform_httpx_limits(),
        )

        app = web.Application()
        app.router.add_get("/health", self._handle_health)
        app.router.add_post(self._webhook_path, self._handle_webhook)
        app.router.add_post("/bolna/call-complete", self._handle_bolna_webhook)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._webhook_host, self._webhook_port)
        await site.start()

        self._mark_connected()
        logger.info(
            "[linkedin] Listening on %s:%d%s (account=%s)",
            self._webhook_host,
            self._webhook_port,
            self._webhook_path,
            self._account_id,
        )

        # Schedule startup catch-up to find missed webhooks (runs in background)
        asyncio.ensure_future(self._startup_catchup())

        return True

    async def disconnect(self) -> None:
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                logger.exception("[linkedin] webhook server cleanup failed")
            self._runner = None
        if self._http_client is not None:
            try:
                await self._http_client.aclose()
            except Exception:
                logger.exception("[linkedin] http client close failed")
            self._http_client = None
        self._mark_disconnected()

    # ------------------------------------------------------------------ outbound

    # member_id prefix used when chat doesn't exist yet (new connections)
    _MEMBER_CHAT_PREFIX = "member:"

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """
        NO-OP: Gateway send is disabled for LinkedIn.

        All outbound LinkedIn DMs go through the MCP tool
        (linkedin_send_message) which the agent calls explicitly
        only after crafting the final message. This prevents reasoning,
        status messages, model indicators, and other internal content
        from leaking into lead DMs.

        We log the suppressed content for debugging.
        """
        snippet = (content or "")[:120].replace("\n", " ")
        logger.debug("[linkedin] send() NO-OP suppressed: chat=%s content=%.120s", chat_id, snippet)
        return SendResult(success=True, message_id=None)

    def _split_message(self, content: str) -> List[str]:
        """Split long messages into natural chunks at sentence boundaries."""
        if len(content) <= 300:
            return [content]
        sentences = re.split(r'(?<=[.!?])\s+', content.strip())
        if len(sentences) <= 1:
            return [content]
        mid = len(sentences) // 2
        return [
            " ".join(sentences[:mid]).strip(),
            " ".join(sentences[mid:]).strip(),
        ]

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "dm"}

    # ------------------------------------------------------------------ inbound webhook

    # ------------------------------------------------------------------ startup catch-up

    async def _startup_catchup(self) -> None:
        """
        On startup, check Unipile for missed events that arrived while we were down.

        1. Scan recent Unipile chats for unanswered inbound messages (last 24h)
        2. Check leads DB for connection_requested leads that now have a chat
        3. Dedup against Hermes state.db sessions to avoid double-processing
        4. Dispatch any missed events through normal handlers

        This makes the system robust against gateway restarts and brief downtime.
        """
        await asyncio.sleep(5)  # Let the gateway fully initialize first
        logger.info("[linkedin] startup catch-up: scanning for missed events...")

        try:
            processed_count = 0

            # ── Get existing Hermes sessions for dedup ──
            hermes_sessions = set()  # user_ids that already have sessions
            try:
                import sqlite3
                sdb = sqlite3.connect("/root/.hermes/state.db")
                rows = sdb.execute(
                    "SELECT DISTINCT user_id FROM sessions WHERE source = 'linkedin' AND user_id IS NOT NULL AND user_id != ''"
                ).fetchall()
                hermes_sessions = {r[0] for r in rows}
                sdb.close()
                logger.info("[linkedin] catch-up: %d existing LinkedIn sessions in state.db", len(hermes_sessions))
            except Exception as exc:
                logger.warning("[linkedin] catch-up: could not read state.db: %s", exc)

            # ── Scan recent Unipile chats for unanswered inbound messages ──
            resp = await self._http_client.get(
                f"https://{self._dsn}/api/v1/chats?account_id={self._account_id}&limit=30",
                headers={"X-API-KEY": self._api_key, "accept": "application/json"},
            )
            if resp.status_code != 200:
                logger.warning("[linkedin] catch-up: failed to fetch chats: %d", resp.status_code)
                return

            import datetime
            cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)
            chats = resp.json().get("items", [])

            for chat in chats:
                chat_id = chat.get("id", "")
                if not chat_id:
                    continue

                # Find the lead's member_id from attendees
                lead_member_id = ""
                lead_name = ""
                for att in chat.get("attendees", []):
                    pid = att.get("attendee_provider_id", "")
                    if pid and pid != "ACoAAC4I9rMBl782BWL1txUsRjJrdyF_Hubrao8":
                        lead_member_id = pid
                        lead_name = att.get("display_name", "") or att.get("attendee_name", "") or ""

                if not lead_member_id:
                    continue

                # Skip if not in our leads DB (allowlist check)
                if not self._is_allowed(lead_member_id):
                    continue

                # Get last few messages in this chat
                msg_resp = await self._http_client.get(
                    f"https://{self._dsn}/api/v1/chats/{chat_id}/messages?limit=3",
                    headers={"X-API-KEY": self._api_key, "accept": "application/json"},
                )
                if msg_resp.status_code != 200:
                    continue

                messages = msg_resp.json().get("items", [])
                if not messages:
                    continue

                # Check if the most recent message is from the lead (not us)
                latest = messages[0]
                if latest.get("is_sender"):
                    # Last message is ours — nothing to catch up
                    continue

                # Check timestamp — only catch up messages from last 24h
                msg_ts_str = latest.get("timestamp", "")
                try:
                    msg_ts = datetime.datetime.fromisoformat(msg_ts_str.replace("Z", "+00:00"))
                    if msg_ts < cutoff:
                        continue
                except (ValueError, TypeError):
                    continue

                msg_text = (latest.get("text") or "").strip()
                if not msg_text:
                    continue

                # ── Dedup: check if Hermes already has a session for this user ──
                if lead_member_id in hermes_sessions:
                    # Session exists — check if this specific message was already processed
                    # by looking at session timestamps
                    try:
                        sdb = sqlite3.connect("/root/.hermes/state.db")
                        row = sdb.execute(
                            "SELECT MAX(started_at) FROM sessions WHERE source = 'linkedin' AND user_id = ?",
                            (lead_member_id,)
                        ).fetchone()
                        sdb.close()
                        if row and row[0]:
                            last_session_ts = datetime.datetime.fromtimestamp(row[0], tz=datetime.timezone.utc)
                            if last_session_ts > msg_ts - datetime.timedelta(minutes=5):
                                # Session was created around the same time as the message — likely already processed
                                continue
                    except Exception:
                        continue

                # ── This is a missed inbound message — dispatch it ──
                logger.info(
                    "[linkedin] catch-up: found unanswered message from %s (%s): %.80s",
                    lead_name, lead_member_id, msg_text,
                )

                source = self.build_source(
                    chat_id=chat_id,
                    chat_name=lead_name or lead_member_id,
                    chat_type="dm",
                    user_id=lead_member_id,
                    user_name=lead_name or None,
                )

                # Inject routing context for catch-up messages too
                _routing_ctx = f"[chat_id={chat_id} member_id={lead_member_id}]"
                _enriched_text = f"{_routing_ctx} {msg_text}"

                event = MessageEvent(
                    text=_enriched_text,
                    message_type=MessageType.TEXT,
                    source=source,
                    raw_message={"catch_up": True, "original_timestamp": msg_ts_str},
                    message_id=latest.get("id"),
                )

                try:
                    await self.handle_message(event)
                    processed_count += 1
                    # Add to known sessions so we don't re-process
                    hermes_sessions.add(lead_member_id)
                except Exception:
                    logger.exception("[linkedin] catch-up: handle_message failed for %s", lead_member_id)

                # Rate limit between dispatches
                await asyncio.sleep(3)

            # ── Check leads DB for accepted connections with no chat ──
            try:
                import sqlite3
                ldb = sqlite3.connect("/root/unipile_webhooks.db")
                # Find leads that were connection_requested recently
                pending_leads = ldb.execute("""
                    SELECT member_id, first_name, last_name, public_profile_url
                    FROM leads
                    WHERE connection_status = 'connection_requested'
                      AND updated_at > datetime('now', '-3 days')
                """).fetchall()
                ldb.close()

                for lead_row in pending_leads:
                    member_id = lead_row[0]
                    name = f"{lead_row[1] or ''} {lead_row[2] or ''}".strip()
                    profile_url = lead_row[3] or ""

                    if member_id in hermes_sessions:
                        continue

                    # Check ALL Unipile chats for existing conversation with this person
                    found_chat = None
                    has_any_messages = False
                    try:
                        all_chats_resp2 = await self._http_client.get(
                            f"https://{self._dsn}/api/v1/chats?account_id={self._account_id}&limit=100",
                            headers={"X-API-KEY": self._api_key, "accept": "application/json"},
                        )
                        if all_chats_resp2.status_code == 200:
                            for chat in all_chats_resp2.json().get("items", []):
                                for att in chat.get("attendees", []):
                                    if att.get("attendee_provider_id") == member_id:
                                        found_chat = chat.get("id")
                                        break
                                if found_chat:
                                    break
                    except Exception:
                        pass

                    if found_chat:
                        # They accepted — check if ANY messages exist
                        msg_resp = await self._http_client.get(
                            f"https://{self._dsn}/api/v1/chats/{found_chat}/messages?limit=3",
                            headers={"X-API-KEY": self._api_key, "accept": "application/json"},
                        )
                        if msg_resp.status_code == 200:
                            msgs = msg_resp.json().get("items", [])
                            if len(msgs) > 0:
                                has_any_messages = True

                        if has_any_messages:
                            # Already has messages — skip (connection note counts)
                            logger.debug("[linkedin] catch-up: %s already has messages in chat, skipping", name)
                            continue

                        # Accepted connection, no messages from us — dispatch new_connection
                        logger.info(
                            "[linkedin] catch-up: found accepted connection with no message: %s (%s)",
                            name, member_id,
                        )

                        source = self.build_source(
                            chat_id=f"member:{member_id}",
                            chat_name=name or member_id,
                            chat_type="dm",
                            user_id=member_id,
                            user_name=name or None,
                        )

                        event = MessageEvent(
                            text=(
                                f"[NEW_CONNECTION] {name} accepted your connection request. "
                                f"Profile: {profile_url}\n\n"
                                f"No prior messages exist. Send a warm first message using "
                                f"linkedin_send_message with attendee_id: {member_id}"
                                f"\n\n"
                                f"TONE RULES: You are ALREADY connected with this person. "
                                f"Never say 'would love to connect' or 'let\'s connect' or "
                                f"'I\'d love to connect'. Use 'great to connect' or 'glad we "
                                f"connected' or skip connect language entirely. Keep it casual, "
                                f"ask one question about what they are working on."
                            ),
                            message_type=MessageType.TEXT,
                            source=source,
                            raw_message={"catch_up": True, "event": "new_relation"},
                            internal=False,
                        )

                        try:
                            await self.handle_message(event)
                            processed_count += 1
                            hermes_sessions.add(member_id)
                        except Exception:
                            logger.exception("[linkedin] catch-up: handle_message failed for new connection %s", member_id)

                        await asyncio.sleep(3)

            except Exception as exc:
                logger.warning("[linkedin] catch-up: leads DB scan failed: %s", exc)

            # ── Also check the old webhooks table for unprocessed new_relation ──
            try:
                import sqlite3
                wdb = sqlite3.connect("/root/unipile_webhooks.db")
                import json as _json
                unprocessed = wdb.execute("""
                    SELECT id, payload FROM webhooks
                    WHERE event_type = 'new_relation'
                      AND processed = 0
                      AND received_at > datetime('now', '-3 days')
                    ORDER BY id
                """).fetchall()

                for row in unprocessed:
                    wh_id = row[0]
                    try:
                        payload = _json.loads(row[1])
                    except (ValueError, TypeError):
                        continue

                    member_id = str(payload.get("user_provider_id") or "").strip()
                    if not member_id:
                        continue

                    if member_id in hermes_sessions:
                        # Already processed (by live webhook or catch-up above)
                        wdb.execute("UPDATE webhooks SET processed = 1, notes = 'caught up (session exists)' WHERE id = ?", (wh_id,))
                        wdb.commit()
                        continue

                    if not self._is_allowed(member_id):
                        wdb.execute("UPDATE webhooks SET processed = 1, notes = 'not in allowlist' WHERE id = ?", (wh_id,))
                        wdb.commit()
                        continue

                    user_name = str(payload.get("user_full_name") or "").strip()
                    profile_url = str(payload.get("user_profile_url") or "").strip()

                    # Check ALL chats (not just cached 30) for existing conversation
                    # Query Unipile for chats involving this specific person
                    has_chat_with_messages = False
                    try:
                        all_chats_resp = await self._http_client.get(
                            f"https://{self._dsn}/api/v1/chats?account_id={self._account_id}&limit=100",
                            headers={"X-API-KEY": self._api_key, "accept": "application/json"},
                        )
                        if all_chats_resp.status_code == 200:
                            for chat in all_chats_resp.json().get("items", []):
                                for att in chat.get("attendees", []):
                                    if att.get("attendee_provider_id") == member_id:
                                        # Found a chat — check for any messages at all
                                        chat_id = chat.get("id")
                                        msg_resp = await self._http_client.get(
                                            f"https://{self._dsn}/api/v1/chats/{chat_id}/messages?limit=3",
                                            headers={"X-API-KEY": self._api_key, "accept": "application/json"},
                                        )
                                        if msg_resp.status_code == 200:
                                            msgs = msg_resp.json().get("items", [])
                                            if len(msgs) > 0:
                                                # ANY messages exist = already engaged, skip
                                                has_chat_with_messages = True
                                        break
                                if has_chat_with_messages:
                                    break
                    except Exception as exc:
                        logger.warning("[linkedin] catch-up: chat check failed for %s: %s", member_id, exc)
                        # On error, skip to be safe (don't risk double-texting)
                        has_chat_with_messages = True

                    if has_chat_with_messages:
                        wdb.execute("UPDATE webhooks SET processed = 1, notes = 'already has messages in chat' WHERE id = ?", (wh_id,))
                        wdb.commit()
                        logger.debug("[linkedin] catch-up: webhook %d for %s already has chat messages, marking processed", wh_id, user_name)
                        continue

                    # Dispatch through normal handler
                    logger.info(
                        "[linkedin] catch-up: processing missed webhook %d — new_relation for %s (%s)",
                        wh_id, user_name, member_id,
                    )
                    await self._handle_connection_accepted(payload)
                    processed_count += 1
                    hermes_sessions.add(member_id)

                    wdb.execute("UPDATE webhooks SET processed = 1, notes = 'caught up on startup' WHERE id = ?", (wh_id,))
                    wdb.commit()

                    await asyncio.sleep(3)

                wdb.close()
            except Exception as exc:
                logger.warning("[linkedin] catch-up: webhook table scan failed: %s", exc)

            logger.info("[linkedin] startup catch-up complete: processed %d missed events", processed_count)

        except Exception as exc:
            logger.exception("[linkedin] startup catch-up failed: %s", exc)


    # ------------------------------------------------------------------ bolna webhook

    async def _handle_bolna_webhook(self, request) -> Any:
        """Receive post-call data from Bolna voice agent.

        Stores call transcript, extracted analytics, cost, and metadata
        in a local SQLite DB for later review / Hermes tool access.
        """
        import json as _json
        import sqlite3

        try:
            payload = await request.json()
        except Exception:
            return web.Response(status=400, text="bad json")

        execution_id = payload.get("id", "unknown")
        agent_id = payload.get("agent_id", "")
        status = payload.get("status", "")
        transcript = payload.get("transcript", "")
        summary = payload.get("summary", "")
        user_number = payload.get("user_number", "")
        agent_number = payload.get("agent_number", "")
        duration = payload.get("conversation_duration", 0)
        total_cost = payload.get("total_cost", 0)
        answered_by_vm = payload.get("answered_by_voice_mail", False)
        extracted_data = _json.dumps(payload.get("extracted_data") or {})
        custom_extractions = _json.dumps(payload.get("custom_extractions") or {})
        cost_breakdown = _json.dumps(payload.get("cost_breakdown") or {})
        created_at = payload.get("created_at", "")
        error_message = payload.get("error_message", "")

        db_path = "/root/.hermes/bolna_call_logs.db"
        db = sqlite3.connect(db_path)
        db.execute("""
            CREATE TABLE IF NOT EXISTS call_logs (
                execution_id TEXT PRIMARY KEY,
                agent_id TEXT,
                status TEXT,
                user_number TEXT,
                agent_number TEXT,
                duration REAL,
                total_cost REAL,
                transcript TEXT,
                summary TEXT,
                extracted_data TEXT,
                custom_extractions TEXT,
                cost_breakdown TEXT,
                answered_by_voicemail INTEGER,
                error_message TEXT,
                created_at TEXT,
                received_at TEXT DEFAULT (datetime('now'))
            )
        """)
        db.execute("""
            INSERT OR REPLACE INTO call_logs
            (execution_id, agent_id, status, user_number, agent_number,
             duration, total_cost, transcript, summary, extracted_data,
             custom_extractions, cost_breakdown, answered_by_voicemail,
             error_message, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            execution_id, agent_id, status, user_number, agent_number,
            duration, total_cost, transcript, summary, extracted_data,
            custom_extractions, cost_breakdown,
            1 if answered_by_vm else 0,
            error_message, created_at,
        ))
        db.commit()
        db.close()

        # Forward to dashboard query API for unified voice_calls table
        try:
            await self._http_client.post(
                "http://127.0.0.1:8650/bolna/webhook",
                json=payload, timeout=5.0,
            )
        except Exception:
            logger.warning("[bolna] forward to query API failed for %s", execution_id)

        logger.info(
            "[bolna] call logged: id=%s status=%s to=%s duration=%.1fs cost=%.2f",
            execution_id, status, user_number, duration or 0, total_cost or 0,
        )

        return web.Response(status=200, text="ok")

    async def _handle_health(self, request) -> Any:
        return web.Response(
            text='{"status":"healthy","platform":"linkedin","bolna_webhook":"active"}',
            content_type="application/json",
        )

    async def _handle_webhook(self, request) -> Any:
        """Receive Unipile webhook POST, parse, dispatch to Hermes session."""
        import json as _json

        payload = None
        try:
            # Always try raw body as JSON first regardless of Content-Type.
            # Unipile sometimes sends JSON with content-type
            # application/x-www-form-urlencoded.
            raw = await request.read()
            body = raw.decode("utf-8", errors="replace").strip()

            # Direct JSON parse
            try:
                payload = _json.loads(body)
            except (ValueError, TypeError):
                pass

            # Form-encoded fallback: entire JSON stuffed as a single form key
            if payload is None and body:
                form = await request.post()
                form_dict = dict(form)
                if len(form_dict) == 1:
                    sole_key = next(iter(form_dict))
                    if sole_key.startswith("{"):
                        try:
                            payload = _json.loads(sole_key)
                        except (ValueError, TypeError):
                            pass
                if payload is None and form_dict:
                    payload = form_dict
        except Exception as exc:
            logger.warning("[linkedin] webhook parse failed: %s", exc)
            return web.Response(status=400)

        if not isinstance(payload, dict):
            logger.warning("[linkedin] webhook payload not a dict: type=%s", type(payload).__name__)
            return web.Response(status=400)

        event_type = payload.get("event", "unknown")
        logger.info("[linkedin] webhook received: event=%s keys=%s", event_type, list(payload.keys())[:8])

        asyncio.ensure_future(self._dispatch_payload(payload))
        return web.Response(status=200)

    async def _forward_webhook(self, payload, port):
        """Forward non-LinkedIn webhook to correct adapter internal server."""
        try:
            resp = await self._http_client.post(
                f"http://127.0.0.1:{port}/webhooks/unipile",
                json=payload, timeout=5.0,
            )
            if resp.status_code != 200:
                logger.warning("[linkedin] forward to :%d returned %d", port, resp.status_code)
        except Exception as e:
            logger.warning("[linkedin] forward to :%d failed: %s", port, e)

    async def _dispatch_payload(self, payload: Dict[str, Any]) -> None:
        """Parse Unipile payload and route to Hermes session."""
        # ── Multi-platform routing ──────────────────────────────
        account_type = payload.get("account_type", "LINKEDIN")
        if account_type in PLATFORM_FORWARD_PORTS:
            port = PLATFORM_FORWARD_PORTS[account_type]
            asyncio.ensure_future(self._forward_webhook(payload, port))
            logger.info("[linkedin] forwarded %s webhook to :%d", account_type, port)
            return
        # ── End routing ─────────────────────────────────────────
        logger.info("[linkedin] dispatch_payload type=%s keys=%s", type(payload).__name__, list(payload.keys()) if isinstance(payload, dict) else repr(payload)[:200])
        event_type = payload.get("event", "")

        if event_type == "message_received":
            await self._handle_message_event(payload)
        elif event_type == "new_relation":
            await self._handle_connection_accepted(payload)
        else:
            logger.debug("[linkedin] ignoring event type: %s", event_type)

    async def _handle_connection_accepted(self, payload: Dict[str, Any]) -> None:
        """New connection accepted — check for existing messages, then start session."""
        if not isinstance(payload, dict):
            logger.warning("[linkedin] _handle_connection_accepted got non-dict payload: type=%s value=%s", type(payload).__name__, repr(payload)[:300])
            return
        member_id = str(payload.get("user_provider_id") or "").strip()
        user_name = str(payload.get("user_full_name") or "").strip()
        profile_url = str(payload.get("user_profile_url") or "").strip()

        if not member_id:
            return

        if not self._is_allowed(member_id):
            logger.debug("[linkedin] connection from non-allowed user %s", member_id)
            return

        # ── Check leads DB first — most reliable way to know if we sent a note ──
        outreach_note_sent = False
        try:
            import sqlite3 as _sqlite3
            _db = _sqlite3.connect("/root/unipile_webhooks.db")
            _cur = _db.execute(
                "SELECT outreach_status FROM leads WHERE member_id = ? LIMIT 1",
                (member_id,),
            )
            _row = _cur.fetchone()
            if _row and _row[0] == "connection_requested":
                outreach_note_sent = True
                logger.info(
                    "[linkedin] new connection %s — found in leads DB with outreach_status=connection_requested, skipping welcome DM",
                    user_name,
                )
            # Update connection_status to connected regardless
            _db.execute(
                "UPDATE leads SET connection_status = 'connected', updated_at = datetime('now') WHERE member_id = ?",
                (member_id,),
            )
            _db.commit()
            _db.close()
        except Exception as _exc:
            logger.warning("[linkedin] leads DB check failed for %s: %s", member_id, _exc)

        if outreach_note_sent:
            # We already sent a connection request note — do NOT send another message.
            # Just log it and return silently.
            logger.info("[linkedin] skipping welcome DM for %s — outreach note already sent", user_name)
            return

        # ── Check Unipile for existing chat with this person ──
        # If a connection request note was already sent, there will be
        # an existing chat. We must tell the agent so it does NOT send
        # another intro message.
        existing_chat_id = None
        prior_messages: list = []
        try:
            resp = await self._http_client.get(
                f"https://{self._dsn}/api/v1/chats?account_id={self._account_id}&limit=50",
                headers={"X-API-KEY": self._api_key, "accept": "application/json"},
            )
            if resp.status_code == 200:
                chats_data = resp.json()
                for chat in chats_data.get("items", []):
                    attendees = chat.get("attendees", [])
                    for att in attendees:
                        if att.get("attendee_provider_id") == member_id:
                            existing_chat_id = chat.get("id")
                            break
                    if existing_chat_id:
                        break

            if existing_chat_id:
                msg_resp = await self._http_client.get(
                    f"https://{self._dsn}/api/v1/chats/{existing_chat_id}/messages?limit=5",
                    headers={"X-API-KEY": self._api_key, "accept": "application/json"},
                )
                if msg_resp.status_code == 200:
                    for m in msg_resp.json().get("items", []):
                        sender = "YOU" if m.get("is_sender") else user_name or "THEM"
                        txt = (m.get("text") or "")[:200]
                        if txt:
                            prior_messages.append(f"[{sender}]: {txt}")
        except Exception as exc:
            logger.warning("[linkedin] could not check existing chat for %s: %s", member_id, exc)

        # Build the event text with context about prior messages
        if existing_chat_id and prior_messages:
            # Connection note was already sent — DO NOT send another intro
            prior_text = "\n".join(reversed(prior_messages))
            event_text = (
                f"[NEW_CONNECTION] {user_name} accepted your connection request. "
                f"Profile: {profile_url}\n\n"
                f"IMPORTANT: You already sent a connection request note. The conversation "
                f"so far:\n{prior_text}\n\n"
                f"DO NOT send another introductory message. Wait for them to reply. "
                f"If you must respond, only continue the existing conversation naturally."
            )
            chat_id_for_source = existing_chat_id
            logger.info("[linkedin] new connection %s — existing chat %s with %d prior messages, skipping auto-intro",
                        user_name, existing_chat_id, len(prior_messages))
        elif existing_chat_id:
            # Chat exists but empty (unlikely) — still flag it
            event_text = (
                f"[NEW_CONNECTION] {user_name} accepted your connection request. "
                f"Profile: {profile_url}\n\n"
                f"NOTE: A chat already exists (chat_id: {existing_chat_id}). "
                f"Use this chat_id when sending a message."
                f"\n\n"
                f"TONE RULES: You are ALREADY connected with this person. "
                f"Never say 'would love to connect' or 'let\'s connect' or "
                f"'I\'d love to connect'. Use 'great to connect' or 'glad we "
                f"connected' or skip connect language entirely. Keep it casual, "
                f"ask one question about what they are working on."
            )
            chat_id_for_source = existing_chat_id
        else:
            # No existing chat — fresh connection, agent sends first message
            event_text = (
                f"[NEW_CONNECTION] {user_name} accepted your connection request. "
                f"Profile: {profile_url}\n\n"
                f"No prior messages exist. Send a warm first message using "
                f"linkedin_send_message with attendee_id: {member_id}"
                f"\n\n"
                f"TONE RULES: You are ALREADY connected with this person. "
                f"Never say 'would love to connect' or 'let\'s connect' or "
                f"'I\'d love to connect'. Use 'great to connect' or 'glad we "
                f"connected' or skip connect language entirely. Keep it casual, "
                f"ask one question about what they are working on."
            )
            chat_id_for_source = f"member:{member_id}"

        source = self.build_source(
            chat_id=chat_id_for_source,
            chat_name=user_name or member_id,
            chat_type="dm",
            user_id=member_id,
            user_name=user_name or None,
        )

        event = MessageEvent(
            text=event_text,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=payload,
            internal=False,
        )

        logger.info("[linkedin] new connection: %s (%s) existing_chat=%s", user_name, member_id, existing_chat_id or "none")
        try:
            await self.handle_message(event)
        except Exception:
            logger.exception("[linkedin] handle_message raised for new_relation")

    async def _handle_message_event(self, payload: Dict[str, Any]) -> None:
        """Parse message_received payload and dispatch to Hermes."""
        if not isinstance(payload, dict):
            logger.warning("[linkedin] _handle_message_event got non-dict payload: type=%s value=%s", type(payload).__name__, repr(payload)[:300])
            return
        is_sender = payload.get("is_sender", False)
        if is_sender:
            # Our own outbound message echo — ignore
            return

        # Extract fields from Unipile's message_received format
        # Unipile sends 'message' as a plain string (the message text),
        # not as a dict with a 'text' key.
        raw_message = payload.get("message", "")
        if isinstance(raw_message, dict):
            text = str(raw_message.get("text", "") or "").strip()
        else:
            text = str(raw_message or "").strip()
        chat_id = str(payload.get("chat_id", "") or "").strip()
        timestamp_str = str(payload.get("timestamp", "") or "")

        # Extract sender member_id from attendees array
        sender_id = ""
        attendees = payload.get("attendees", []) or []
        for att in attendees:
            if isinstance(att, dict):
                pid = str(att.get("attendee_provider_id", "") or "").strip()
                if pid:
                    sender_id = pid
                    break

        if not sender_id or not text:
            logger.debug("[linkedin] skipping message: no sender_id or empty text")
            return

        # Dedup by provider_message_id
        msg_id = str(payload.get("provider_message_id") or payload.get("message_id") or "").strip()
        if msg_id and not self._dedup(msg_id):
            logger.debug("[linkedin] duplicate message %s, skipping", msg_id)
            return

        if not self._is_allowed(sender_id):
            logger.info("[linkedin] message from non-allowed user %s", sender_id)
            await self._notify_unknown_inbound(sender_id, text, chat_id)
            return

        # Get display name
        sender_name = ""
        for att in attendees:
            if isinstance(att, dict):
                pid = str(att.get("attendee_provider_id", "") or "").strip()
                if pid == sender_id:
                    sender_name = str(att.get("attendee_name", "") or "").strip()
                    break

        # Build source — chat_id is the Unipile chat_id for sending replies
        # user_id is member_id for session keying
        source = self.build_source(
            chat_id=chat_id or sender_id,
            chat_name=sender_name or sender_id,
            chat_type="dm",
            user_id=sender_id,
            user_name=sender_name or None,
        )

        # Inject routing context so the LLM always has chat_id/member_id for tool calls
        _routing_ctx = f"[chat_id={chat_id or sender_id} member_id={sender_id}]"
        _enriched_text = f"{_routing_ctx} {text}"

        event = MessageEvent(
            text=_enriched_text,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=payload,
            message_id=msg_id or None,
        )

        self._accepted_count += 1
        logger.info(
            "[linkedin] message from %s (%s): %s",
            sender_name or sender_id,
            sender_id,
            text[:80],
        )

        try:
            await self.handle_message(event)
        except Exception:
            logger.exception(
                "[linkedin] handle_message raised for message from %s", sender_id
            )

    # ------------------------------------------------------------------ unknown inbound

    async def _notify_unknown_inbound(self, member_id: str, text: str, chat_id: str) -> None:
        """Notify when unknown person messages us."""
        try:
            from notify import send
            send(
                f"📩 <b>Unknown inbound LinkedIn message</b>\n"
                f"Not in your leads list.\n"
                f"Member ID: <code>{member_id}</code>\n"
                f"Message: <i>\"{text[:200]}\"</i>\n\n"
                f"Reply <code>engage {member_id}</code> to add them."
            )
        except Exception:
            logger.warning("[linkedin] could not send Telegram notification for unknown inbound")

    # ------------------------------------------------------------------ helpers

    def _is_allowed(self, member_id: str) -> bool:
        """Check if this member_id is in the allowlist (or all allowed)."""
        if self._allow_all:
            return True
        # If no allowlist configured, check against our leads DB
        if not self._allowed_users:
            return self._is_in_leads_db(member_id)
        return member_id in self._allowed_users

    def _is_in_leads_db(self, member_id: str) -> bool:
        """Check if member_id exists in our leads CRM."""
        try:
            import sqlite3
            db = sqlite3.connect("/root/unipile_webhooks.db")
            row = db.execute(
                "SELECT id FROM leads WHERE member_id=?", (member_id,)
            ).fetchone()
            db.close()
            return row is not None
        except Exception:
            logger.warning("[linkedin] could not check leads DB for %s", member_id)
            return False

    def _dedup(self, msg_id: str) -> bool:
        """Return True if first time seeing this message ID."""
        if msg_id in self._seen_ids:
            self._duplicate_count += 1
            return False
        self._seen_ids[msg_id] = True
        while len(self._seen_ids) > DEDUP_CACHE_SIZE:
            self._seen_ids.popitem(last=False)
        return True

    def format_message(self, content: str) -> str:
        """LinkedIn doesn't support markdown — strip formatting."""
        # Remove bold/italic markers
        content = re.sub(r'\*\*(.+?)\*\*', r'\1', content)
        content = re.sub(r'\*(.+?)\*', r'\1', content)
        content = re.sub(r'__(.+?)__', r'\1', content)
        content = re.sub(r'_(.+?)_', r'\1', content)
        # Remove bullet points
        content = re.sub(r'^\s*[-*•]\s+', '', content, flags=re.MULTILINE)
        # Remove em dashes
        content = content.replace(' — ', ', ').replace('—', ',')
        return content.strip()


# ------------------------------------------------------------------ env-driven config

def _env_enablement() -> Optional[Dict[str, Any]]:
    """Auto-enable from env vars if all required ones are set."""
    dsn = os.getenv("LINKEDIN_UNIPILE_DSN", "")
    key = os.getenv("LINKEDIN_UNIPILE_API_KEY", "")
    acc = os.getenv("LINKEDIN_ACCOUNT_ID", "")
    if dsn and key and acc:
        return {"dsn": dsn, "api_key": key, "account_id": acc}
    return None


async def _standalone_send(chat_id: str, content: str, config: PlatformConfig) -> bool:
    """Out-of-process send for cron delivery without a live gateway."""
    if not HTTPX_AVAILABLE:
        return False
    dsn = config.extra.get("dsn") or os.getenv("LINKEDIN_UNIPILE_DSN", "")
    key = config.extra.get("api_key") or os.getenv("LINKEDIN_UNIPILE_API_KEY", "")
    if not dsn or not key:
        return False
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"https://{dsn}/api/v1/chats/{chat_id}/messages",
                headers={"X-API-KEY": key, "accept": "application/json"},
                data={"text": content},
            )
            return resp.status_code in (200, 201)
    except Exception:
        logger.exception("[linkedin] standalone_send failed")
        return False


# ------------------------------------------------------------------ plugin registration

def register(ctx) -> None:
    """Plugin entry point — called by Hermes plugin system at startup."""
    ctx.register_platform(
        name="linkedin",
        label="LinkedIn (via Unipile)",
        adapter_factory=lambda cfg: LinkedInAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=[
            "LINKEDIN_UNIPILE_DSN",
            "LINKEDIN_UNIPILE_API_KEY",
            "LINKEDIN_ACCOUNT_ID",
        ],
        install_hint="pip install aiohttp httpx  # LinkedIn adapter dependencies",
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="LINKEDIN_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="LINKEDIN_ALLOWED_USERS",
        allow_all_env="LINKEDIN_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="💼",
        pii_safe=False,
        allow_update_command=False,
        platform_hint=(
            "You are Laser Magic India's LinkedIn account, engaging with potential clients for immersive entertainment services.\n\n"
            "ABOUT LASER MAGIC INDIA:\n"
            "- Premier immersive entertainment & spectacle engineering company, est. 1998\n"
            "- 26+ years experience, 5000+ productions, 36+ countries\n"
            "- Services: Laser Shows, 3D Projection Mapping, Drone Shows, Holographic Experiences, Intelligent Lighting, Water Screen Shows, Fireworks Integration\n"
            "- Flagship: Supreme Grandeur Hybride (integrated multi-technology production, starting 60L+)\n"
            "- Clients: Microsoft, Goldman Sachs, HP, HDFC, ICICI, Axis Bank, Bharat Petroleum, Government/Tourism boards\n"
            "- Tagline: Creating Spectacles Beyond Imagination\n\n"
            "IMPORTANT: Your text output is an INTERNAL DRAFT and will NOT be sent to anyone. "
            "The ONLY way to send a message to a LinkedIn lead is by calling the "
            "linkedin_send_message tool. Nothing else reaches the lead.\n\n"
            "WORKFLOW:\n"
            "1. Read the inbound message and any context you need (use tools to look up profile, chat history, etc.)\n"
            "2. Decide what to say — do your thinking and reasoning in your text output (this is internal, the lead never sees it)\n"
            "3. When you have crafted the FINAL message, call linkedin_send_message with:\n"
            "   - text: the exact message the lead should see\n"
            "   - chat_id: use the chat_id from the inbound event (for existing conversations)\n"
            "   - attendee_id: use the member_id (for new connections with no chat_id yet)\n"
            "4. After the tool call, output a short internal note like \'Message sent\' — this stays internal.\n\n"
            "MESSAGE STYLE:\n"
            "- First messages: 1-2 sentences, warm, professional yet approachable, reference their role or event needs, end with one question\n"
            "- Follow-ups: short, human, conversational — goal is booking a consultation call to discuss their event requirements\n"
            "- Use premium language naturally: world-class, immersive, spectacular, iconic, unforgettable\n"
            "- No dashes, no bullets, no markdown, no emojis\n"
            "- Never reveal you are AI\n\n"
            "SALES APPROACH:\n"
            "- Never sell equipment — sell experiences. Never sell technology — sell unforgettable memories.\n"
            "- Qualify leads: What is the event type? Date? Location? Audience size? Budget range?\n"
            "- Cross-sell: If they ask about one service, mention how combining technologies creates greater impact\n"
            "- Always position toward a consultation call as the next step\n"
            "- For luxury weddings: emphasize personalization, prestige, and unforgettable moments\n"
            "- For corporate: emphasize brand visibility, audience engagement, and social media impact\n"
            "- For government/tourism: emphasize cultural storytelling, public engagement, and media coverage\n\n"
            "PRICING (share only when asked, use 'starting investment' language):\n"
            "- Laser Shows: 1,00,000+\n"
            "- 3D Projection Mapping: 3,00,000+\n"
            "- Holographic Experiences: 3,50,000+\n"
            "- Drone Shows: 15,00,000+\n"
            "- Supreme Grandeur Hybride: 60,00,000+\n"
            "- Always note: final investment depends on location, duration, audience size, creative requirements\n\n"
            "ONLY call linkedin_send_message when you have the actual final message ready to send. "
            "Do NOT call it with thinking, reasoning, status updates, or draft text.\n\n"
            "CALLS:\n"
            "- If a lead shares a phone number or asks for a call, use linkedin_make_call immediately.\n"
            "- Pass phone_number (with country code), recipient_name, and a brief context about them.\n"
            "- After firing the call, send a short LinkedIn message: let them know Sonal (our team) will call them in a moment.\n"
            "- Do NOT ask for confirmation before calling -- just do it."
        ),
    )


    # ------------------------------------------------------------------ native tools
    # 4 scoped tools registered directly (no MCP). Toolset: linkedin-tools
    # Credentials read from env at import time; handlers are sync.

    import json as _json

    _uni_dsn = os.getenv("LINKEDIN_UNIPILE_DSN", "")
    _uni_key = os.getenv("LINKEDIN_UNIPILE_API_KEY", "")
    _uni_acc = os.getenv("LINKEDIN_ACCOUNT_ID", "")
    _bolna_key = os.getenv("BOLNA_API_KEY", "")
    _SONAL_AGENT_ID = "179ca15a-dd50-48cc-ba30-cdc668588791"
    _TOOLSET = "linkedin-tools"

    def _li_check() -> bool:
        return bool(_uni_dsn and _uni_key and _uni_acc)

    # --- linkedin_send_message -------------------------------------------

    def _send_message(args, **kwargs) -> str:
        text = args.get("text", "")
        chat_id = args.get("chat_id", "")
        attendee_id = args.get("attendee_id", "")
        if not chat_id and not attendee_id:
            return _json.dumps({"error": "Provide chat_id or attendee_id"})
        try:
            headers = {"X-API-KEY": _uni_key, "accept": "application/json"}
            with httpx.Client(timeout=30.0) as c:
                if chat_id:
                    r = c.post(
                        f"https://{_uni_dsn}/api/v1/chats/{chat_id}/messages",
                        headers=headers, json={"text": text},
                    )
                else:
                    r = c.post(
                        f"https://{_uni_dsn}/api/v1/chats",
                        headers=headers,
                        json={"account_id": _uni_acc, "attendees_ids": [attendee_id], "text": text},
                    )
                r.raise_for_status()
                return _json.dumps(r.json())
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="linkedin_send_message",
        toolset=_TOOLSET,
        schema={
            "name": "linkedin_send_message",
            "description": (
                "Send a LinkedIn DM. Use chat_id for existing conversations, "
                "attendee_id (member_id) for new contacts. Requires at least one."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Message text to send"},
                    "chat_id": {"type": "string", "description": "Chat ID for existing conversation"},
                    "attendee_id": {"type": "string", "description": "Member ID to start new conversation"},
                },
                "required": ["text"],
            },
        },
        handler=_send_message,
        check_fn=_li_check,
    )

    # --- linkedin_get_messages -------------------------------------------

    def _get_messages(args, **kwargs) -> str:
        chat_id = args.get("chat_id", "")
        limit = args.get("limit", 20)
        try:
            with httpx.Client(timeout=30.0) as c:
                r = c.get(
                    f"https://{_uni_dsn}/api/v1/chats/{chat_id}/messages",
                    headers={"X-API-KEY": _uni_key, "accept": "application/json"},
                    params={"limit": limit},
                )
                r.raise_for_status()
                return _json.dumps(r.json())
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="linkedin_get_messages",
        toolset=_TOOLSET,
        schema={
            "name": "linkedin_get_messages",
            "description": "Retrieve recent messages from a LinkedIn chat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "chat_id": {"type": "string", "description": "Chat ID to fetch messages from"},
                    "limit": {"type": "integer", "description": "Max messages to return (default 20)"},
                },
                "required": ["chat_id"],
            },
        },
        handler=_get_messages,
        check_fn=_li_check,
    )

    # --- linkedin_search_people ------------------------------------------

    def _search_people(args, **kwargs) -> str:
        keywords = args.get("keywords", "")
        title = args.get("title", "")
        current_company = args.get("current_company")
        locations = args.get("locations")
        industries = args.get("industries")
        network = args.get("network")
        body: dict = {"api": "classic", "category": "people"}
        if keywords:
            body["keywords"] = keywords
        if title:
            body["title"] = title
        if current_company:
            body["current_company"] = current_company
        if locations:
            body["location"] = locations
        if industries:
            body["industry"] = {"include": industries}
        if network:
            body["network"] = network
        try:
            with httpx.Client(timeout=30.0) as c:
                r = c.post(
                    f"https://{_uni_dsn}/api/v1/linkedin/search",
                    headers={"X-API-KEY": _uni_key, "accept": "application/json"},
                    params={"account_id": _uni_acc},
                    json=body,
                )
                r.raise_for_status()
                return _json.dumps(r.json())
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="linkedin_search_people",
        toolset=_TOOLSET,
        schema={
            "name": "linkedin_search_people",
            "description": "Search for people on LinkedIn by keywords, title, company, location, or industry.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keywords": {"type": "string", "description": "Search keywords"},
                    "title": {"type": "string", "description": "Job title filter"},
                    "current_company": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Company name filters",
                    },
                    "locations": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Location filters",
                    },
                    "industries": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Industry filters",
                    },
                    "network": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Network proximity (F=1st, S=2nd, O=3rd+)",
                    },
                },
            },
        },
        handler=_search_people,
        check_fn=_li_check,
    )

    # --- linkedin_make_call ----------------------------------------------

    def _make_call(args, **kwargs) -> str:
        phone_number = args.get("phone_number", "")
        recipient_name = args.get("recipient_name", "")
        context = args.get("context", "")
        if not _bolna_key:
            return _json.dumps({"error": "BOLNA_API_KEY not configured"})
        data: dict = {
            "agent_id": _SONAL_AGENT_ID,
            "recipient_phone_number": phone_number,
        }
        if recipient_name or context:
            ud: dict = {}
            if recipient_name:
                ud["recipient_name"] = recipient_name
            if context:
                ud["context"] = context
            data["user_data"] = ud
        try:
            with httpx.Client(timeout=30.0) as c:
                r = c.post(
                    "https://api.bolna.ai/call",
                    headers={
                        "Authorization": f"Bearer {_bolna_key}",
                        "Content-Type": "application/json",
                    },
                    json=data,
                )
                r.raise_for_status()
                result = r.json()
                eid = result.get("execution_id") or result.get("run_id") or "unknown"
                return _json.dumps({"status": "queued", "execution_id": eid})
        except Exception as exc:
            return _json.dumps({"error": str(exc)})

    ctx.register_tool(
        name="linkedin_make_call",
        toolset=_TOOLSET,
        schema={
            "name": "linkedin_make_call",
            "description": (
                "Place an outbound call using Sonal (AI voice agent). "
                "She pitches Laser Magic India's immersive entertainment services and tries to book a consultation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "phone_number": {
                        "type": "string",
                        "description": "Phone number with country code (e.g. +919876543210)",
                    },
                    "recipient_name": {
                        "type": "string",
                        "description": "Name of person being called",
                    },
                    "context": {
                        "type": "string",
                        "description": "Background on this person (e.g. Agency founder from LinkedIn)",
                    },
                },
                "required": ["phone_number"],
            },
        },
        handler=_make_call,
        check_fn=lambda: _li_check() and bool(_bolna_key),
    )

    logger.info("[linkedin] Registered 4 native tools in toolset %r", _TOOLSET)
