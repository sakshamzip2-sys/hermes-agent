"""Read-only aggregator for the memory planes that power the frontend
**Memory** tab (``GET /api/memory``):

1. **Local** — the agent's built-in Markdown memory: ``MEMORY.md`` / ``USER.md``
   under ``$HERMES_HOME/memories`` plus ``SOUL.md`` at ``$HERMES_HOME/SOUL.md``.
2. **Honcho** — the active external memory provider (sessions, learned
   "conclusions"/facts, peers) queried from the local Honcho REST API.

Everything here is strictly read-only and best-effort: any plane that is
unreachable degrades to ``{"enabled": false, "error": "..."}`` so the tab still
renders the planes that are up. Network calls run concurrently with short
timeouts so the endpoint stays snappy.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # httpx is already a hard dependency of the agent
    import httpx
except Exception:  # pragma: no cover - defensive
    httpx = None  # type: ignore

# ---------------------------------------------------------------------------
# Defaults / config resolution
# ---------------------------------------------------------------------------

DEFAULT_HONCHO_BASE = "http://localhost:8000"
# The agent's honcho provider (plugins/memory/honcho/client.py) defaults its
# workspace to the host name "hermes". The dashboard MUST read the same
# workspace the agent writes to, so this default mirrors the provider's — an
# earlier "oc-memory" default mismatched it, making the dashboard read an empty
# workspace and report 0 facts while the agent's memory lived in "hermes".
DEFAULT_HONCHO_WORKSPACE = "hermes"

_TIMEOUT = 8.0
_MAX_FILE_CHARS = 24_000
_MAX_ITEMS = 50


def _honcho_config(hermes_home: Path) -> Dict[str, str]:
    """Resolve the local Honcho base URL + workspace the agent provider uses.

    The dashboard must read the SAME workspace the agent writes to. The agent's
    own ``$HERMES_HOME/honcho.json`` (``hosts.hermes.workspace`` + ``baseUrl``)
    is authoritative — it is the exact file the provider reads. We fall back to
    the legacy honcho CLI config (``~/.honcho/config.json``), then env, then the
    provider default workspace ``hermes``.
    """
    base = os.environ.get("HONCHO_BASE_URL", "").strip() or None
    workspace: Optional[str] = None

    # 1. Agent's own honcho config (authoritative — same file the provider reads).
    agent_cfg = hermes_home / "honcho.json"
    try:
        if agent_cfg.exists():
            raw = json.loads(agent_cfg.read_text(encoding="utf-8"))
            base = base or raw.get("baseUrl") or raw.get("base_url")
            host = (raw.get("hosts") or {}).get("hermes") or {}
            workspace = host.get("workspace") or raw.get("workspace")
    except Exception:
        pass

    # 2. Legacy honcho CLI config as a secondary source.
    if base is None or workspace is None:
        cfg_path = Path.home() / ".honcho" / "config.json"
        try:
            if cfg_path.exists():
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                base = base or raw.get("baseUrl") or raw.get("base_url")
                workspace = workspace or raw.get("workspace")
        except Exception:
            pass

    return {
        "base_url": base or DEFAULT_HONCHO_BASE,
        "workspace": workspace or DEFAULT_HONCHO_WORKSPACE,
    }


# ---------------------------------------------------------------------------
# Local markdown plane
# ---------------------------------------------------------------------------

# Provenance prefix the dreaming/promotion path stamps onto entries, e.g.
# "(dreamed 2026-06-17 · honcho#xRQL7… · conf=high) User's favorite color is teal."
# We strip it so the user sees the clean fact, not internal bookkeeping.
_PROVENANCE_RE = re.compile(
    r"^\((?:dreamed|noted|learned|recorded|observed)\b[^)]*\)\s*", re.IGNORECASE
)

# Lines that are NOT durable user facts but assistant narration, tool plumbing,
# or leaked transcript fragments the extraction path mistakenly persisted.
_NOISE_PREFIXES = (
    "assistant:", "user:", "system:", "i'll ", "i will ", "let me ",
    "now let me", "i couldn't", "i could not", "the conversation is about",
    "let me identify", "let me know", "here's ", "here is what",
    "retrieve ", "verify ", "search the web", "look at ", "looking at",
    "okay,", "alright,", "sure,", "great,", "first,", "next,", "finally,",
)
_NOISE_SUBSTRINGS = (
    "<tool_call>", "</tool_call>", "<tool_response>", "</tool_response>",
    '{"name":', "```", "-->", "<!--", "function_call",
)


def _looks_like_fact(text: str) -> bool:
    """True if *text* reads like a durable user/world fact rather than
    assistant narration, tool plumbing, or a leaked transcript line."""
    t = text.strip()
    if len(t) < 8:
        return False
    low = t.lower()
    if any(s in low for s in _NOISE_SUBSTRINGS):
        return False
    if low.startswith(_NOISE_PREFIXES):
        return False
    if t[0] in "|>":  # markdown table rows / block quotes
        return False
    if t.endswith(":"):  # dangling narration lead-ins ("Let me identify what's durable:")
        return False
    letters = sum(c.isalpha() for c in t)
    if letters < max(6, len(t) // 3):  # mostly punctuation / code-ish
        return False
    return True


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _clean_entries(text: str) -> List[str]:
    """Split a memory file into clean, de-duplicated, user-facing facts.

    Strips list/section syntax + provenance prefixes, drops non-fact noise
    (assistant narration, tool calls, transcript leakage), and collapses
    near-duplicates (the honcho-mirrored copies the dreamer writes several
    phrasings of), keeping the most complete phrasing.
    """
    kept: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in ("§", "---", "***", "___", "-->", "<!--"):
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        line = re.sub(r"^\d+[.)]\s+", "", line)
        line = _PROVENANCE_RE.sub("", line).strip()
        if not _looks_like_fact(line):
            continue
        key = _norm(line)
        if not key:
            continue
        # Collapse near-dupes: drop every kept fact subsumed by this fuller one,
        # then skip this one if it's already subsumed by a kept fact. Handles the
        # dreamer writing 3-4 phrasings of the same fact (incl. honcho mirrors).
        kept = [p for p in kept if _norm(p) not in key]
        if any(key in _norm(p) for p in kept):
            continue
        kept.append(line)
    return kept[:200]


def _read_local_file(path: Path, label: str) -> Optional[Dict[str, Any]]:
    try:
        if not path.exists():
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    entries = _clean_entries(text[:_MAX_FILE_CHARS])
    return {"name": path.name, "label": label, "entries": entries, "count": len(entries)}


# User-facing files only. DREAMS.md is the dreamer's internal holding pen of
# unvetted candidate insights (tool calls, transcript fragments) and SOUL.md is
# persona config — neither is "memory about the user", so both are excluded.
_LOCAL_FILES = (("USER.md", "About you"), ("MEMORY.md", "Remembered facts"))


async def _local_section(hermes_home: Path) -> Dict[str, Any]:
    mem_dir = hermes_home / "memories"
    files: List[Dict[str, Any]] = []
    seen: List[str] = []  # normalized facts already shown in an earlier section
    for name, label in _LOCAL_FILES:
        f = _read_local_file(mem_dir / name, label)
        if not f:
            continue
        # Cross-file dedup: profile facts in USER.md ("About you") frequently
        # re-appear in MEMORY.md — show each fact under one section only.
        fresh: List[str] = []
        for e in f["entries"]:
            ek = _norm(e)
            if any(ek == s or ek in s or s in ek for s in seen):
                continue
            fresh.append(e)
            seen.append(ek)
        if fresh:
            files.append({**f, "entries": fresh, "count": len(fresh)})
    total_entries = sum(len(f["entries"]) for f in files)
    return {
        "enabled": True,
        "source": str(mem_dir),
        "files": files,
        "entry_count": total_entries,
    }


# ---------------------------------------------------------------------------
# Honcho plane (REST against the local instance)
# ---------------------------------------------------------------------------

def _items(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "data", "results"):
            v = payload.get(key)
            if isinstance(v, list):
                return v
    return []


async def _honcho_section(base_url: str, workspace: str) -> Dict[str, Any]:
    if httpx is None:
        return {"enabled": False, "error": "httpx unavailable"}
    ws_url = f"{base_url.rstrip('/')}/v3/workspaces/{workspace}"
    out: Dict[str, Any] = {
        "enabled": False,
        "base_url": base_url,
        "workspace": workspace,
        "facts": [],
        "sessions": [],
        "peers": [],
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as cx:
            # health
            try:
                h = await cx.get(f"{base_url.rstrip('/')}/health")
                out["enabled"] = h.status_code == 200
            except Exception as e:
                out["error"] = f"unreachable: {e}"
                return out

            failures = {"n": 0}

            async def _post(path: str) -> List[Dict[str, Any]]:
                try:
                    r = await cx.post(f"{ws_url}/{path}", json={})
                    if r.status_code == 200:
                        return _items(r.json())
                    failures["n"] += 1
                except Exception:
                    failures["n"] += 1
                return []

            conclusions, sessions, peers = await asyncio.gather(
                _post("conclusions/list"),
                _post("sessions/list"),
                _post("peers/list"),
            )

            # Health is up but every API call failed → reachable-but-unusable
            # (auth/version mismatch). Flag degraded instead of "up but empty".
            if out["enabled"] and failures["n"] >= 3:
                out["degraded"] = True
                out["error"] = "Honcho reachable but API calls failed"

            out["facts"] = [
                {
                    "content": c.get("content") or c.get("conclusion") or "",
                    "created_at": c.get("created_at"),
                    "observer": c.get("observer"),
                    "observed": c.get("observed"),
                }
                for c in conclusions
                if (c.get("content") or c.get("conclusion"))
            ][:_MAX_ITEMS]
            out["sessions"] = [
                {"id": s.get("id"), "created_at": s.get("created_at"),
                 "metadata": s.get("metadata") or {}}
                for s in sessions
            ][:_MAX_ITEMS]
            out["peers"] = [
                (p.get("id") or p.get("name")) for p in peers
                if (p.get("id") or p.get("name"))
            ][:_MAX_ITEMS]
            out["fact_count"] = len(out["facts"])
            out["session_count"] = len(out["sessions"])
    except Exception as e:  # pragma: no cover
        out["error"] = str(e)
    return out




# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------

async def build_memory_payload(hermes_home: Path) -> Dict[str, Any]:
    """Build the full ``/api/memory`` payload, querying the planes
    concurrently. Never raises — failed planes report ``enabled: false``."""
    honcho_cfg = _honcho_config(hermes_home)
    local, honcho = await asyncio.gather(
        _local_section(hermes_home),
        _honcho_section(honcho_cfg["base_url"], honcho_cfg["workspace"]),
        return_exceptions=True,
    )

    def _safe(section: Any, name: str) -> Dict[str, Any]:
        if isinstance(section, dict):
            return section
        return {"enabled": False, "error": f"{name} aggregation failed: {section}"}

    return {
        "local": _safe(local, "local"),
        "honcho": _safe(honcho, "honcho"),
    }
