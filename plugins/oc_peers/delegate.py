"""delegate_remote — hand a subtask to a named remote OpenComputer.

This reuses the peer's EXISTING api_server surface (``POST /v1/chat/completions``,
OpenAI Chat Completions format, ``Authorization: Bearer <token>``). It invents no
new protocol and adds no new core tool: the model only sees ``delegate_remote``
when at least one peer is configured (see ``store.peers_configured``).

The bearer token is read at call time from the env var NAMED by the peer's
``token_env`` field, so secrets never live in config.yaml.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, Optional, Union

logger = logging.getLogger("hermes.plugins.oc_peers")

_DEFAULT_TIMEOUT = 120
_CHAT_PATH = "/v1/chat/completions"


def _resolve_endpoint(base_url: str) -> str:
    """Join the peer's api_server base URL with the chat-completions path.

    Accepts a bare root (``http://host:8642``), a ``/v1`` root, or the full
    endpoint, and always returns the full ``.../v1/chat/completions`` URL.
    """
    url = (base_url or "").strip().rstrip("/")
    if url.endswith(_CHAT_PATH):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + _CHAT_PATH


def _post_json(
    url: str, payload: Dict[str, Any], token: Optional[str], timeout: int
) -> Dict[str, Any]:
    """POST *payload* as JSON and return the decoded JSON response.

    This is the single network seam — tests monkeypatch ``urllib.request.urlopen``
    (or this function) to stub the remote peer. Stdlib only, no new dependency.
    """
    import urllib.request

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
    return json.loads(body)


def _extract_result(response: Dict[str, Any]) -> str:
    """Pull the assistant text out of an OpenAI-shaped chat completion.

    Falls back to the raw JSON string if the shape is unexpected, so the caller
    always gets *something* useful back from the remote.
    """
    try:
        choices = response.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content
    except Exception:  # noqa: BLE001 — defensive, never mask the remote payload
        pass
    return json.dumps(response)


def delegate_remote(
    peer: Union[str, Dict[str, Any]],
    task: str,
    model: Optional[str] = None,
    timeout: int = _DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """Delegate *task* to *peer* and return the remote result.

    Args:
        peer: a configured peer name, or a peer dict
            ``{name, base_url, token_env, capabilities}``.
        task: the subtask prompt to run on the remote OpenComputer.
        model: optional model id to request on the peer (the peer may ignore it
            and use its own default).
        timeout: request timeout in seconds.

    Returns a JSON-serializable dict::

        {"peer": <name>, "ok": True,  "result": "<remote answer>"}
        {"peer": <name>, "ok": False, "error": "<reason>"}
    """
    from . import store

    if isinstance(peer, dict):
        peer_dict: Optional[Dict[str, Any]] = peer
    else:
        peer_dict = store.get_peer(str(peer))

    name = (peer_dict or {}).get("name") if peer_dict else str(peer)

    if not peer_dict:
        return {"peer": name, "ok": False, "error": f"unknown peer: {peer}"}

    task = (task or "").strip()
    if not task:
        return {"peer": name, "ok": False, "error": "task is required"}

    base_url = (peer_dict.get("base_url") or "").strip()
    token_env = (peer_dict.get("token_env") or "").strip()
    if not base_url:
        return {"peer": name, "ok": False, "error": "peer has no base_url"}
    if not token_env:
        return {"peer": name, "ok": False, "error": "peer has no token_env"}

    token = os.environ.get(token_env)
    if not token:
        return {
            "peer": name,
            "ok": False,
            "error": f"env var {token_env} is unset (holds the peer bearer token)",
        }

    payload: Dict[str, Any] = {
        "model": model or peer_dict.get("model") or "default",
        "messages": [{"role": "user", "content": task}],
        "stream": False,
    }
    url = _resolve_endpoint(base_url)

    try:
        response = _post_json(url, payload, token, timeout)
    except Exception as exc:  # noqa: BLE001 — surface network/HTTP errors to the model
        logger.debug("delegate_remote to %s failed: %s", name, exc)
        return {"peer": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return {"peer": name, "ok": True, "result": _extract_result(response)}
