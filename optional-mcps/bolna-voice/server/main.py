"""Bolna Voice AI MCP Server for Hermes Gateway.

Tools for managing voice agents and making calls via Bolna.
Primary agent: Maya (Open Computer sales rep).

Design: All tool outputs are compressed to minimize LLM context tokens.
Full config lives on disk at CONFIG_PATH, never returned to LLM unless explicitly requested.
"""
from mcp.server.fastmcp import FastMCP
import os
import json
import pathlib
import httpx
import sqlite3

mcp = FastMCP("BolnaVoiceAI")

API_KEY = os.environ.get("BOLNA_API_KEY", "")
BOLNA_API_URL = "https://api.bolna.ai/v2"
HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
}

MAYA_AGENT_ID = "1261ad96-d5d0-4017-8739-bf95ee028a3b"
CONFIG_PATH = pathlib.Path("/root/.hermes/skills/voice/bolna-maya-agent/config.json")
CALL_LOGS_DB = "/root/.hermes/bolna_call_logs.db"

# Fields stripped before PUT (read-only / volatile)
STRIP_KEYS = {"id", "created_at", "updated_at", "agent_status", "restricted",
              "dispositions", "ingest_source_config"}


# -- Helpers ---------------------------------------------------------------

async def _api(url: str, method: str = "GET", data: dict = None) -> dict | list | None:
    async with httpx.AsyncClient() as c:
        try:
            kw = {"headers": HEADERS, "timeout": 30.0}
            if method == "POST":
                r = await c.post(url, json=data, **kw)
            elif method == "PUT":
                r = await c.put(url, json=data, **kw)
            elif method == "DELETE":
                r = await c.delete(url, **kw)
            else:
                r = await c.get(url, **kw)
            r.raise_for_status()
            return r.json()
        except httpx.HTTPStatusError as e:
            return {"error": f"HTTP {e.response.status_code}", "detail": e.response.text[:300]}
        except Exception as e:
            return {"error": str(e)}


def _save_config(config: dict):
    """Save config to disk, stripping volatile fields."""
    clean = {k: v for k, v in config.items() if k not in STRIP_KEYS}
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(clean, indent=2), encoding="utf-8")


def _load_config() -> dict | None:
    """Load config from disk. Returns None if missing."""
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return None


def _deep_merge(base: dict, patch: dict) -> dict:
    """Recursively merge patch into base. Patch values win."""
    result = base.copy()
    for k, v in patch.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def _extract_fields(config: dict, fields: list[str]) -> dict:
    """Extract specific field values from config using dot-path notation.

    Supported path roots:
      - "agent_name", "agent_welcome_message" -> top-level
      - "task_config.X" -> tasks[0].task_config.X
      - "llm_config.X" -> tasks[0].tools_config.llm_agent.llm_config.X
      - "synthesizer.X" -> tasks[0].tools_config.synthesizer.X
      - "transcriber.X" -> tasks[0].tools_config.transcriber.X
      - "multilingual_config.X" -> tasks[0].tools_config.multilingual_config.X
      - "input.X" / "output.X" -> tasks[0].tools_config.input/output.X
      - "agent_prompts.X" -> agent_prompts.X
    """
    result = {}
    tc = config.get("tasks", [{}])[0].get("task_config", {})
    tools = config.get("tasks", [{}])[0].get("tools_config", {})

    for field in fields:
        parts = field.split(".")
        root = parts[0]

        if root in ("agent_name", "agent_welcome_message", "agent_type"):
            result[field] = config.get(root)
        elif root == "task_config":
            obj = tc
            for p in parts[1:]:
                obj = obj.get(p, {}) if isinstance(obj, dict) else None
            result[field] = obj
        elif root == "llm_config":
            obj = tools.get("llm_agent", {}).get("llm_config", {})
            for p in parts[1:]:
                obj = obj.get(p, {}) if isinstance(obj, dict) else None
            result[field] = obj
        elif root == "synthesizer":
            obj = tools.get("synthesizer", {})
            for p in parts[1:]:
                obj = obj.get(p, {}) if isinstance(obj, dict) else None
            result[field] = obj
        elif root == "transcriber":
            obj = tools.get("transcriber", {})
            for p in parts[1:]:
                obj = obj.get(p, {}) if isinstance(obj, dict) else None
            result[field] = obj
        elif root == "multilingual_config":
            obj = tools.get("multilingual_config", {})
            for p in parts[1:]:
                obj = obj.get(p, {}) if isinstance(obj, dict) else None
            result[field] = obj
        elif root in ("input", "output"):
            obj = tools.get(root, {})
            for p in parts[1:]:
                obj = obj.get(p, {}) if isinstance(obj, dict) else None
            result[field] = obj
        elif root == "agent_prompts":
            obj = config.get("agent_prompts", {})
            for p in parts[1:]:
                obj = obj.get(p, {}) if isinstance(obj, dict) else None
            result[field] = obj
        else:
            result[field] = None
    return result


def _apply_patch(config: dict, patch: dict) -> tuple[dict, list[str]]:
    """Apply a structured patch to config. Returns (updated_config, changed_fields).

    Patch keys map to config sections:
      - "agent_name", "agent_welcome_message" -> top-level
      - "task_config": {field: val} -> tasks[0].task_config (merged)
      - "llm_config": {field: val} -> tasks[0].tools_config.llm_agent.llm_config (merged)
      - "synthesizer": {field: val} -> tasks[0].tools_config.synthesizer (deep merged)
      - "transcriber": {field: val} -> tasks[0].tools_config.transcriber (merged)
      - "multilingual_config": {field: val} -> deep merged
      - "input"/"output": {field: val} -> telephony
      - "agent_prompts": {task_1: {system_prompt: "..."}} -> deep merged
      - "switch_handoff_messages": {lang: msg} -> deep merged
      - "switch_tool_description": string -> replaced
    """
    changed = []
    task = config.setdefault("tasks", [{}])[0]
    tc = task.setdefault("task_config", {})
    tools = task.setdefault("tools_config", {})

    for key, val in patch.items():
        if key in ("agent_name", "agent_welcome_message", "agent_type"):
            config[key] = val
            changed.append(key)
        elif key == "task_config" and isinstance(val, dict):
            for k, v in val.items():
                tc[k] = v
                changed.append(f"task_config.{k}")
        elif key == "llm_config" and isinstance(val, dict):
            llm = tools.setdefault("llm_agent", {}).setdefault("llm_config", {})
            for k, v in val.items():
                llm[k] = v
                changed.append(f"llm_config.{k}")
        elif key == "synthesizer" and isinstance(val, dict):
            syn = tools.setdefault("synthesizer", {})
            if "provider_config" in val and isinstance(val["provider_config"], dict):
                pc = syn.setdefault("provider_config", {})
                for k, v in val["provider_config"].items():
                    pc[k] = v
                    changed.append(f"synthesizer.provider_config.{k}")
                rest = {k: v for k, v in val.items() if k != "provider_config"}
            else:
                rest = val
            for k, v in rest.items():
                syn[k] = v
                changed.append(f"synthesizer.{k}")
        elif key == "transcriber" and isinstance(val, dict):
            tr = tools.setdefault("transcriber", {})
            for k, v in val.items():
                tr[k] = v
                changed.append(f"transcriber.{k}")
        elif key == "multilingual_config" and isinstance(val, dict):
            ml = tools.setdefault("multilingual_config", {})
            tools["multilingual_config"] = _deep_merge(ml, val)
            changed.append("multilingual_config")
        elif key in ("input", "output") and isinstance(val, dict):
            tools[key] = _deep_merge(tools.get(key, {}), val)
            changed.append(key)
        elif key == "agent_prompts" and isinstance(val, dict):
            config["agent_prompts"] = _deep_merge(config.get("agent_prompts", {}), val)
            changed.append("agent_prompts")
        elif key == "switch_handoff_messages" and isinstance(val, dict):
            tools["switch_handoff_messages"] = _deep_merge(tools.get("switch_handoff_messages", {}), val)
            changed.append("switch_handoff_messages")
        elif key == "switch_tool_description":
            tools["switch_tool_description"] = val
            changed.append("switch_tool_description")

    return config, changed


# -- Tools -----------------------------------------------------------------

@mcp.tool()
async def make_call(phone_number: str, recipient_name: str = "", context: str = "") -> dict:
    """Place an outbound call using Maya. She will pitch Open Computer and try to book a meeting.

    Args:
        phone_number: Number with country code (e.g. +919876543210).
        recipient_name: Name of person (optional, used in greeting context).
        context: Background on this person (e.g. 'Agency founder from LinkedIn, 50 employees').
    """
    data = {
        "agent_id": MAYA_AGENT_ID,
        "recipient_phone_number": phone_number,
    }
    if recipient_name or context:
        data["user_data"] = {}
        if recipient_name:
            data["user_data"]["recipient_name"] = recipient_name
        if context:
            data["user_data"]["context"] = context

    # Bolna call endpoint is at /call (not /v2/executions)
    result = await _api("https://api.bolna.ai/call", "POST", data)
    if result and "error" not in result:
        eid = result.get("execution_id") or result.get("run_id") or "unknown"
        return {"status": "queued", "execution_id": eid}
    return {"status": "failed", "error": (result or {}).get("error", "no response")}


@mcp.tool()
async def get_call_result(execution_id: str) -> dict:
    """Get result of a completed call -- transcript, duration, outcome.

    Args:
        execution_id: Execution ID from make_call.
    """
    # Bolna execution endpoint is at /executions/{id} (not /v2/)
    result = await _api(f"https://api.bolna.ai/executions/{execution_id}")
    if not result or "error" in result:
        return result or {"error": "no response"}
    # Compress: return only useful fields
    td = result.get("telephony_data", {})
    return {
        "status": result.get("status", "unknown"),
        "transcript": result.get("transcript"),
        "conversation_time": result.get("conversation_time"),
        "total_cost": result.get("total_cost"),
        "recording_url": td.get("recording_url"),
        "answered_by_voicemail": result.get("answered_by_voice_mail"),
    }


@mcp.tool()
async def get_voice_agent(agent_id: str = "", fields: str = "", raw: bool = False) -> dict:
    """Get voice agent info. Default returns slim summary. Use fields for specific values, raw for full config.

    Args:
        agent_id: Agent ID. Empty = Maya.
        fields: Comma-separated field paths to return.
                Examples: "llm_config.temperature,llm_config.max_tokens"
                          "task_config.backchanneling,task_config.hangup_after_silence"
                          "synthesizer.provider_config.speed,transcriber.endpointing"
        raw: If true, returns the full unfiltered config. WARNING: ~3200 tokens. Only use when you need the complete source of truth.
    """
    aid = agent_id or MAYA_AGENT_ID

    # Try disk first for Maya
    if aid == MAYA_AGENT_ID:
        config = _load_config()
        if not config:
            config = await _api(f"{BOLNA_API_URL}/agent/{aid}")
            if config and "error" not in config:
                _save_config(config)
    else:
        config = await _api(f"{BOLNA_API_URL}/agent/{aid}")

    if not config or (isinstance(config, dict) and "error" in config):
        return config or {"error": "no response"}

    # Raw: full config as-is
    if raw:
        return config

    # Specific fields requested -> return only those
    if fields:
        field_list = [f.strip() for f in fields.split(",") if f.strip()]
        return _extract_fields(config, field_list)

    # Default: slim summary
    tc = config.get("tasks", [{}])[0].get("task_config", {})
    tools = config.get("tasks", [{}])[0].get("tools_config", {})
    llm = tools.get("llm_agent", {}).get("llm_config", {})
    syn = tools.get("synthesizer", {})
    tr = tools.get("transcriber", {})
    ml = tools.get("multilingual_config", {})
    return {
        "agent_id": config.get("id", aid),
        "name": config.get("agent_name"),
        "welcome": config.get("agent_welcome_message"),
        "llm": f"{llm.get('model')} temp={llm.get('temperature')} max={llm.get('max_tokens')}",
        "tts": f"{syn.get('provider')} {syn.get('provider_config',{}).get('model','')} voice={syn.get('provider_config',{}).get('voice','')}",
        "stt": f"{tr.get('provider')} {tr.get('model')} lang={tr.get('language')} ep={tr.get('endpointing')}ms",
        "telephony": tools.get("input", {}).get("provider"),
        "multilingual": f"{'on' if ml.get('enabled') else 'off'} default={ml.get('active_language')}",
        "latency": f"buf={syn.get('buffer_size')} delay={tr.get('delay')} incr={tc.get('incremental_delay')}ms",
    }


@mcp.tool()
async def update_voice_agent(agent_id: str = "", patch: str = "") -> dict:
    """Update voice agent config surgically. Send only the fields to change.
    Internally loads full config from disk, merges patch, pushes to Bolna, saves back.

    Args:
        agent_id: Agent ID. Empty = Maya.
        patch: JSON string of fields to change. Keys map to config sections:
               - "agent_name", "agent_welcome_message": top-level strings
               - "task_config": {"field": value} -- call behavior
               - "llm_config": {"field": value} -- LLM settings
               - "synthesizer": {"provider_config": {"field": value}} -- TTS
               - "transcriber": {"field": value} -- STT
               - "multilingual_config": {"field": value} -- language settings
               - "input"/"output": {"provider": "plivo"} -- telephony
               - "agent_prompts": {"task_1": {"system_prompt": "..."}} -- base prompt
               Example: {"task_config": {"backchanneling_message_gap": 3}, "llm_config": {"temperature": 0.3}}
    """
    aid = agent_id or MAYA_AGENT_ID

    if not patch:
        return {"error": "patch required -- JSON string of fields to change"}

    try:
        patch_dict = json.loads(patch) if isinstance(patch, str) else patch
    except json.JSONDecodeError as e:
        return {"error": f"invalid JSON: {e}"}

    # Load config: disk first, then API
    config = None
    if aid == MAYA_AGENT_ID:
        config = _load_config()
    if not config:
        config = await _api(f"{BOLNA_API_URL}/agent/{aid}")
        if not config or "error" in config:
            return {"error": f"could not fetch agent: {config}"}

    # Strip read-only fields
    for k in STRIP_KEYS:
        config.pop(k, None)

    # Apply patch
    config, changed = _apply_patch(config, patch_dict)

    if not changed:
        return {"error": "no valid fields in patch"}

    # Push to Bolna
    result = await _api(f"{BOLNA_API_URL}/agent/{aid}", "PUT", {"agent_config": config})

    if result and "error" not in result:
        # Re-fetch validated version and save to disk
        fresh = await _api(f"{BOLNA_API_URL}/agent/{aid}")
        if fresh and "error" not in fresh:
            _save_config(fresh)
        return {"status": "updated", "changed": changed}

    return {"status": "failed", "error": (result or {}).get("message", str(result))}


@mcp.tool()
async def create_voice_agent(agent_name: str, system_prompt: str, welcome_message: str = "Hey! Got a quick minute?") -> dict:
    """Create a new voice agent with OC defaults (Plivo, ElevenLabs Flash, Deepgram Nova-2, GPT-4.1-mini).

    Args:
        agent_name: Name for the agent.
        system_prompt: System prompt defining personality and behavior.
        welcome_message: Opening line when call connects.
    """
    payload = {
        "agent_config": {
            "agent_name": agent_name,
            "agent_welcome_message": welcome_message,
            "agent_type": "other",
            "tasks": [{
                "task_type": "conversation",
                "tools_config": {
                    "llm_agent": {
                        "agent_type": "simple_llm_agent",
                        "agent_flow_type": "streaming",
                        "llm_config": {
                            "provider": "openai", "model": "gpt-4.1-mini",
                            "temperature": 0.35, "max_tokens": 150, "top_p": 0.85,
                            "presence_penalty": 0.2, "frequency_penalty": 0.15,
                        }
                    },
                    "synthesizer": {
                        "provider": "elevenlabs", "stream": True, "caching": True,
                        "buffer_size": 100, "audio_format": "pcm",
                        "provider_config": {
                            "model": "eleven_flash_v2_5", "voice": "Aishwarya",
                            "voice_id": "JBFqnCBsd6RMkjVDRZzb",
                            "temperature": 0.4, "similarity_boost": 0.8,
                            "speed": 1.05, "style": 0.15,
                        }
                    },
                    "transcriber": {
                        "provider": "deepgram", "model": "nova-2", "language": "hi",
                        "endpointing": 300, "vad_threshold": 0.4,
                        "vad_prefix_padding_ms": 200, "noise_reduction": True, "delay": "low",
                    },
                    "input": {"provider": "plivo", "format": "wav"},
                    "output": {"provider": "plivo", "format": "wav"},
                },
                "toolchain": {"execution": "parallel", "pipelines": [["llm_agent"]]},
                "task_config": {
                    "optimize_latency": True, "welcome_message_delay": 0,
                    "call_terminate": 300, "hangup_after_silence": 15,
                    "incremental_delay": 200, "backchanneling": True,
                    "backchanneling_message_gap": 4, "backchanneling_start_delay": 3,
                    "number_of_words_for_interruption": 1, "interruption_backoff_period": 50,
                    "check_if_user_online": True, "trigger_user_online_message_after": 8,
                    "check_user_online_message": "Hello? Aap sun rahe hain?",
                    "voicemail": True, "noise_cancellation_level": 3,
                }
            }],
        },
        "agent_prompts": {"task_1": {"system_prompt": system_prompt}},
    }
    result = await _api(f"{BOLNA_API_URL}/agent", "POST", payload)
    if result and "error" not in result:
        aid = result.get("agent_id") or result.get("id")
        return {"status": "created", "agent_id": aid}
    return {"status": "failed", "error": (result or {}).get("message", str(result))}


@mcp.tool()
async def list_voice_agents() -> list:
    """List all voice agents. Returns slim list: id + name + status."""
    result = await _api(f"{BOLNA_API_URL}/agent/all")
    if isinstance(result, list):
        return [{"id": a.get("id"), "name": a.get("agent_name"), "status": a.get("agent_status")} for a in result]
    return [{"error": str(result)}]



@mcp.tool()
async def get_call_logs(execution_id: str = "", limit: int = 10, phone: str = "", status: str = "") -> list | dict:
    """Query Bolna call history from local DB.

    Two modes:
      1. List mode (default): returns recent calls with truncated transcripts (~500 chars).
         Use limit/phone/status to filter.
      2. Detail mode: pass execution_id to get ONE call with full untruncated transcript
         and complete analytics. Use this after spotting a call in list mode.

    Args:
        execution_id: If set, returns full detail for this single call (untruncated transcript + all analytics).
        limit: Max rows in list mode (default 10, max 50).
        phone: Filter by phone number (partial match, e.g. "+9196" or "616796").
        status: Filter by call status (e.g. "completed", "failed").
    """
    db = sqlite3.connect(CALL_LOGS_DB)
    db.row_factory = sqlite3.Row

    # Detail mode: single call, full transcript
    if execution_id:
        try:
            row = db.execute("SELECT * FROM call_logs WHERE execution_id = ?", (execution_id,)).fetchone()
        except Exception:
            db.close()
            return {"error": "call_logs table not found"}
        db.close()
        if not row:
            return {"error": f"no call found with execution_id={execution_id}"}
        r = dict(row)
        for jf in ("extracted_data", "custom_extractions", "cost_breakdown"):
            try:
                r[jf] = json.loads(r.get(jf) or "{}")
            except Exception:
                pass
        return r

    # List mode: multiple calls, truncated transcripts
    limit = min(max(limit, 1), 50)
    query = "SELECT * FROM call_logs WHERE 1=1"
    params = []
    if phone:
        query += " AND user_number LIKE ?"
        params.append(f"%{phone}%")
    if status:
        query += " AND status = ?"
        params.append(status)
    query += " ORDER BY received_at DESC LIMIT ?"
    params.append(limit)

    try:
        rows = db.execute(query, params).fetchall()
    except Exception:
        db.close()
        return [{"error": "call_logs table not found — no calls received yet"}]

    results = []
    for row in rows:
        r = dict(row)
        for jf in ("extracted_data", "custom_extractions", "cost_breakdown"):
            try:
                r[jf] = json.loads(r.get(jf) or "{}")
            except Exception:
                pass
        # Truncate transcript in list mode
        transcript = r.get("transcript", "") or ""
        if len(transcript) > 500:
            r["transcript"] = transcript[:500] + f"... ({len(transcript)} chars total)"
        results.append(r)

    db.close()
    return results if results else [{"info": "no calls found matching filters"}]


@mcp.tool()
async def get_call_analytics_summary(days: int = 7) -> dict:
    """Get aggregated call analytics: total calls, outcomes, costs, avg duration.

    Args:
        days: Look back period in days (default 7).
    """
    db = sqlite3.connect(CALL_LOGS_DB)

    try:
        # Basic stats
        stats = db.execute("""
            SELECT
                COUNT(*) as total_calls,
                SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) as completed,
                SUM(CASE WHEN answered_by_voicemail=1 THEN 1 ELSE 0 END) as voicemails,
                ROUND(AVG(duration), 1) as avg_duration_sec,
                ROUND(SUM(total_cost), 2) as total_cost,
                ROUND(AVG(total_cost), 2) as avg_cost_per_call
            FROM call_logs
            WHERE received_at >= datetime('now', ?)
        """, (f"-{days} days",)).fetchone()

        result = {
            "period": f"last {days} days",
            "total_calls": stats[0],
            "completed": stats[1],
            "voicemails": stats[2],
            "avg_duration_sec": stats[3],
            "total_cost": stats[4],
            "avg_cost_per_call": stats[5],
        }

        # Extract analytics from custom_extractions JSON
        rows = db.execute("""
            SELECT custom_extractions, extracted_data
            FROM call_logs
            WHERE received_at >= datetime('now', ?) AND status='completed'
        """, (f"-{days} days",)).fetchall()

        outcomes = {}
        interest_levels = {}
        for row in rows:
            for jf_idx in (0, 1):
                try:
                    data = json.loads(row[jf_idx] or "{}")
                    # Walk nested dicts looking for analytics keys
                    if isinstance(data, dict):
                        for cat_key, cat_val in data.items():
                            if isinstance(cat_val, dict):
                                for k, v in cat_val.items():
                                    if "outcome" in k.lower():
                                        obj = v.get("objective") or v.get("subjective", "unknown") if isinstance(v, dict) else str(v)
                                        outcomes[obj] = outcomes.get(obj, 0) + 1
                                    elif "interest" in k.lower():
                                        obj = v.get("objective") or v.get("subjective", "unknown") if isinstance(v, dict) else str(v)
                                        interest_levels[obj] = interest_levels.get(obj, 0) + 1
                except Exception:
                    pass

        if outcomes:
            result["outcomes"] = outcomes
        if interest_levels:
            result["interest_levels"] = interest_levels

    except Exception as e:
        db.close()
        return {"error": f"query failed: {e}"}

    db.close()
    return result


@mcp.tool()
async def delete_voice_agent(agent_id: str) -> dict:
    """Delete a voice agent. Cannot delete Maya.

    Args:
        agent_id: Agent ID to delete.
    """
    if agent_id == MAYA_AGENT_ID:
        return {"error": "cannot delete Maya (primary sales agent)"}
    result = await _api(f"{BOLNA_API_URL}/agent/{agent_id}", "DELETE")
    return {"status": "deleted"} if result is None else (result or {"status": "deleted"})
