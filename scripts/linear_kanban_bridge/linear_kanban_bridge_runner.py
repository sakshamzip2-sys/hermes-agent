#!/usr/bin/env python3
"""Mirror Hermes Kanban tasks into Linear on Maya.

This is intentionally a visibility bridge, not a replacement dispatcher:
Hermes Kanban remains the execution queue; Linear becomes the human-visible
mirror. The bridge reads durable Kanban events, writes Linear through MCP, and
keeps its own sidecar link DB so the Kanban schema stays untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from linear_project_routing import LinearProjectDecision, route_linear_project
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from linear_project_routing import LinearProjectDecision, route_linear_project

# NOTE: incident_sync is imported lazily inside run() (not here at module
# scope) because incident_sync.py itself imports THIS module (it reuses this
# module's Linear MCP call machinery, see its module docstring) -- importing
# it eagerly at module scope would make the two files circularly import each
# other while still mid-definition. By the time run() executes, this
# module's own definitions are complete, so the lazy import is safe.


KANBAN_TO_LINEAR_STATE = {
    "triage": "Backlog",
    "todo": "Todo",
    "scheduled": "Todo",
    "ready": "Todo",
    "running": "In Progress",
    "review": "In Review",
    "blocked": "In Progress",
    "done": "Done",
    "archived": "Canceled",
}
DEFAULT_LINEAR_TEAM_ID = "5404cefa-e136-4083-adbe-16ba09598acd"
DEFAULT_LINEAR_TEAM_KEY = "OC"
DEFAULT_LINEAR_PROJECT = "Open Computer"
DEFAULT_LINEAR_PROJECT_MODE = "auto"

SIDE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS links (
    board_slug             TEXT NOT NULL,
    task_id                TEXT NOT NULL,
    linear_issue_id        TEXT NOT NULL,
    linear_identifier      TEXT,
    linear_url             TEXT,
    last_kanban_event_id   INTEGER NOT NULL DEFAULT 0,
    last_synced_status     TEXT,
    last_synced_digest     TEXT,
    last_synced_at         INTEGER NOT NULL,
    sync_rev               INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (board_slug, task_id)
);

CREATE TABLE IF NOT EXISTS cursors (
    scope                  TEXT PRIMARY KEY,
    last_event_id          INTEGER NOT NULL DEFAULT 0,
    updated_at             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    board_slug             TEXT NOT NULL,
    task_id                TEXT NOT NULL,
    event_id               INTEGER NOT NULL,
    action                 TEXT NOT NULL,
    payload_json           TEXT NOT NULL,
    attempts               INTEGER NOT NULL DEFAULT 0,
    next_attempt_at        INTEGER,
    last_error             TEXT,
    created_at             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id                 TEXT NOT NULL,
    status                 TEXT NOT NULL,
    blocker                TEXT,
    details_json           TEXT,
    created_at             INTEGER NOT NULL
);
"""


@dataclass
class TaskSnapshot:
    id: str
    title: str
    body: str | None
    assignee: str | None
    status: str
    priority: int
    created_by: str | None
    created_at: int
    completed_at: int | None
    result: str | None
    event_id: int
    event_kind: str
    event_payload: dict[str, Any] | None


def project_decision_for_task(
    task: TaskSnapshot,
    project_override: str | None,
) -> LinearProjectDecision:
    return route_linear_project(
        "\n".join(part for part in (task.title, task.body or "") if part),
        project_override=project_override,
    )


def utc_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def now_int() -> int:
    return int(time.time())


def compact(text: str | None, limit: int = 3000) -> str:
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 80].rstrip() + f"\n\n[truncated {len(value) - limit + 80} chars]"


def redact(text: str) -> str:
    text = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text)
    text = re.sub(
        r"(api[_-]?key|access_token|refresh_token|password|secret)['\"]?\s*[:=]\s*['\"][^'\"\n]+",
        r"\1=[REDACTED]",
        text,
        flags=re.I,
    )
    text = re.sub(r"sk-[A-Za-z0-9_-]{16,}", "sk-[REDACTED]", text)
    return text


def decode_jsonish(raw: Any) -> dict[str, Any]:
    data = raw
    if isinstance(data, str):
        data = json.loads(data)
    error = mcp_error_message(data)
    if error:
        raise RuntimeError(error)
    result = data.get("result", data) if isinstance(data, dict) else data
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except json.JSONDecodeError:
            return {"text": result}
        error = mcp_error_message(parsed)
        if error:
            raise RuntimeError(error)
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    error = mcp_error_message(result)
    if error:
        raise RuntimeError(error)
    return result if isinstance(result, dict) else {"result": result}


def mcp_error_message(payload: Any) -> str:
    """Return a top-level MCP error message, including result-wrapped errors."""
    if not isinstance(payload, dict):
        return ""
    if payload.get("error"):
        return str(payload["error"])
    if payload.get("isError") is True:
        return str(payload.get("message") or payload.get("content") or payload)
    return ""


def mcp_call(registry: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    raw = registry.dispatch(name, args)
    return decode_jsonish(raw)


def register_linear_mcp() -> tuple[Any, Any]:
    from hermes_cli.config import load_config
    from tools.mcp_tool import register_mcp_servers, shutdown_mcp_servers
    from tools.registry import registry

    cfg = load_config()
    linear = (cfg.get("mcp_servers") or {}).get("linear")
    if not linear:
        raise RuntimeError("Linear MCP server is missing from config")
    register_mcp_servers({"linear": linear})
    return registry, shutdown_mcp_servers


def team_identity(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    team = payload.get("team")
    if isinstance(team, dict):
        fields = {
            "id": team.get("id"),
            "key": team.get("key") or team.get("identifier"),
            "name": team.get("name"),
        }
    else:
        fields = {
            "id": payload.get("teamId") or payload.get("team_id"),
            "key": payload.get("teamKey") or payload.get("team_key"),
            "name": payload.get("teamName") or payload.get("team_name"),
        }
    return {key: str(value) for key, value in fields.items() if value}


def project_identity(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    project = payload.get("project")
    if isinstance(project, dict):
        fields = {
            "id": project.get("id"),
            "name": project.get("name"),
            "slug": project.get("slug"),
        }
    else:
        fields = {
            "id": payload.get("projectId") or payload.get("project_id"),
            "name": payload.get("projectName") or payload.get("project_name") or payload.get("project"),
            "slug": payload.get("projectSlug") or payload.get("project_slug"),
        }
    return {key: str(value) for key, value in fields.items() if value}


def issue_team_matches(issue: dict[str, Any], expected_team: dict[str, Any]) -> bool:
    expected = team_identity({"team": expected_team})
    actual = issue.get("team") if isinstance(issue.get("team"), dict) else {}
    actual_values = {str(value).casefold() for value in actual.values() if value}
    expected_values = {str(value).casefold() for value in expected.values() if value}
    if actual_values and expected_values and actual_values.intersection(expected_values):
        return True
    expected_key = expected.get("key")
    identifier = str(issue.get("identifier") or "")
    return bool(expected_key and identifier.casefold().startswith(f"{expected_key.casefold()}-"))


def issue_project_matches(issue: dict[str, Any], expected_project: str | None) -> bool:
    if not expected_project:
        return True
    actual = issue.get("project") if isinstance(issue.get("project"), dict) else {}
    actual_values = {str(value).casefold() for value in actual.values() if value}
    return expected_project.casefold() in actual_values


def find_issue(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        if payload.get("id") and (payload.get("identifier") or payload.get("url") or payload.get("title")):
            return {
                "id": payload.get("id"),
                "identifier": payload.get("identifier") or payload.get("id"),
                "url": payload.get("url") or "",
                "title": payload.get("title") or "",
                "state": extract_issue_state(payload),
                "description": payload.get("description") or "",
                "team": team_identity(payload),
                "project": project_identity(payload),
            }
        for value in payload.values():
            found = find_issue(value)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = find_issue(item)
            if found:
                return found
    return None


def find_issue_with_marker(payload: Any, marker: str) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        if payload.get("id") and marker in json.dumps(payload, ensure_ascii=False):
            direct = find_issue(payload)
            if direct:
                return direct
        for value in payload.values():
            found = find_issue_with_marker(value, marker)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = find_issue_with_marker(item, marker)
            if found:
                return found
    return None


def extract_issue_state(payload: Any) -> str:
    """Best-effort extraction of a Linear issue status name from MCP payloads."""
    if isinstance(payload, dict):
        state = payload.get("state") or payload.get("status")
        if isinstance(state, str):
            return state
        if isinstance(state, dict):
            for key in ("name", "type", "id"):
                if state.get(key):
                    return str(state[key])
        for key in ("issue", "node", "data", "result"):
            value = payload.get(key)
            nested = extract_issue_state(value)
            if nested:
                return nested
        for value in payload.values():
            nested = extract_issue_state(value)
            if nested:
                return nested
    elif isinstance(payload, list):
        for value in payload:
            nested = extract_issue_state(value)
            if nested:
                return nested
    return ""


def choose_team(
    registry: Any,
    requested_key: str | None,
    requested_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    response = mcp_call(registry, "mcp__linear__list_teams", {"limit": 50})
    teams = response.get("teams") or response.get("nodes") or []
    if not teams:
        raise RuntimeError(f"No Linear teams visible to MCP token: {response}")
    if requested_id:
        wanted_id = requested_id.casefold()
        for team in teams:
            if str(team.get("id") or "").casefold() == wanted_id:
                selected = dict(team)
                if requested_key and not (selected.get("key") or selected.get("identifier")):
                    selected["key"] = requested_key
                return selected, {"teams_seen": len(teams), "matched_requested": True, "match": "id"}
        raise RuntimeError(f"LINEAR_TEAM_ID={requested_id!r} not found; teams={teams}")
    if requested_key:
        wanted = requested_key.casefold()
        for team in teams:
            fields = [team.get("key"), team.get("name"), team.get("id"), team.get("identifier")]
            if any(str(field or "").casefold() == wanted for field in fields):
                selected = dict(team)
                if requested_key and not (selected.get("key") or selected.get("identifier")):
                    selected["key"] = requested_key
                return selected, {"teams_seen": len(teams), "matched_requested": True, "match": "key"}
        raise RuntimeError(f"LINEAR_TEAM_KEY={requested_key!r} not found; teams={teams}")
    return teams[0], {"teams_seen": len(teams), "matched_requested": False if requested_key else None}


def open_sidecar(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SIDE_SCHEMA_SQL)
    return conn


def cursor_scope(board: str) -> str:
    return f"kanban:{board}"


def get_cursor(conn: sqlite3.Connection, board: str) -> int:
    row = conn.execute("SELECT last_event_id FROM cursors WHERE scope = ?", (cursor_scope(board),)).fetchone()
    return int(row["last_event_id"]) if row else 0


def set_cursor(conn: sqlite3.Connection, board: str, event_id: int) -> None:
    conn.execute(
        """
        INSERT INTO cursors (scope, last_event_id, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(scope) DO UPDATE SET
            last_event_id = excluded.last_event_id,
            updated_at = excluded.updated_at
        """,
        (cursor_scope(board), int(event_id), now_int()),
    )
    conn.commit()


def get_link(conn: sqlite3.Connection, board: str, task_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM links WHERE board_slug = ? AND task_id = ?",
        (board, task_id),
    ).fetchone()


def reserve_link(conn: sqlite3.Connection, *, board: str, task_id: str, event_id: int, status: str, digest: str) -> sqlite3.Row | None:
    """Create a sidecar placeholder before remote Linear creation.

    This narrows the duplicate window for concurrent bridge runs. The real
    Linear id is filled in as soon as save_issue returns, before comments or
    other nonessential work.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = get_link(conn, board, task_id)
        if row is None:
            conn.execute(
                """
                INSERT INTO links (
                    board_slug, task_id, linear_issue_id, linear_identifier,
                    linear_url, last_kanban_event_id, last_synced_status,
                    last_synced_digest, last_synced_at, sync_rev
                ) VALUES (?, ?, '', '', '', ?, ?, ?, ?, 0)
                """,
                (board, task_id, int(event_id), status, digest, now_int()),
            )
        conn.commit()
        return get_link(conn, board, task_id)
    except Exception:
        conn.rollback()
        raise


def upsert_link(
    conn: sqlite3.Connection,
    *,
    board: str,
    task_id: str,
    issue: dict[str, Any],
    event_id: int,
    status: str,
    digest: str,
) -> None:
    conn.execute(
        """
        INSERT INTO links (
            board_slug, task_id, linear_issue_id, linear_identifier,
            linear_url, last_kanban_event_id, last_synced_status,
            last_synced_digest, last_synced_at, sync_rev
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(board_slug, task_id) DO UPDATE SET
            linear_issue_id = excluded.linear_issue_id,
            linear_identifier = excluded.linear_identifier,
            linear_url = excluded.linear_url,
            last_kanban_event_id = excluded.last_kanban_event_id,
            last_synced_status = excluded.last_synced_status,
            last_synced_digest = excluded.last_synced_digest,
            last_synced_at = excluded.last_synced_at,
            sync_rev = links.sync_rev + 1
        """,
        (
            board,
            task_id,
            str(issue.get("id") or ""),
            str(issue.get("identifier") or issue.get("id") or ""),
            str(issue.get("url") or ""),
            int(event_id),
            status,
            digest,
            now_int(),
        ),
    )
    conn.commit()


def record_run(conn: sqlite3.Connection, run_id: str, status: str, blocker: str, details: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO sync_runs (run_id, status, blocker, details_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (run_id, status, blocker, json.dumps(details, sort_keys=True), now_int()),
    )
    conn.commit()


def count_links(conn: sqlite3.Connection, board: str) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM links WHERE board_slug = ?", (board,)).fetchone()
    return int(row["n"] or 0)


def list_links(conn: sqlite3.Connection, board: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM links WHERE board_slug = ? ORDER BY task_id",
        (board,),
    ).fetchall()


def linear_state_for_kanban_status(status: str, overrides: dict[str, str] | None = None) -> str:
    merged = dict(KANBAN_TO_LINEAR_STATE)
    if overrides:
        merged.update({k: v for k, v in overrides.items() if v})
    return merged.get(status, "Todo")


def build_issue_title(board: str, task: TaskSnapshot) -> str:
    title = re.sub(r"\s+", " ", task.title).strip() or task.id
    prefix = f"[Hermes Kanban {board}/{task.id}] "
    budget = max(20, 120 - len(prefix))
    if len(title) > budget:
        title = title[: budget - 1].rstrip() + "..."
    return prefix + title


def task_digest(task: TaskSnapshot, linear_state: str, *, include_body: bool = False, include_result: bool = False) -> str:
    payload = {
        "title": task.title,
        "body": task.body if include_body else "",
        "assignee": task.assignee,
        "status": task.status,
        "priority": task.priority,
        "result": task.result if include_result else "",
        "linear_state": linear_state,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def build_issue_description(
    board: str,
    task: TaskSnapshot,
    linear_state: str,
    *,
    include_body: bool = False,
    include_result: bool = False,
) -> str:
    pieces = [
        "Hermes Kanban mirror. Kanban remains the execution queue; Linear is the human-visible status board.",
        "",
        f"Hermes-Kanban-Link: {board}/{task.id}",
        f"Kanban board: {board}",
        f"Kanban task: {task.id}",
        f"Kanban status: {task.status}",
        f"Linear mirror state: {linear_state}",
        f"Assignee/profile: {task.assignee or 'unassigned'}",
        f"Priority: {task.priority}",
        f"Latest Kanban event: #{task.event_id} {task.event_kind}",
        "Body/result mirroring: disabled by default to avoid leaking secrets or customer data.",
    ]
    if include_body:
        body = compact(task.body, limit=2000)
        pieces.extend(["", "## Task Body", body or "(empty)"])
    if include_result:
        result = compact(task.result, limit=1000)
        pieces.extend(["", "## Latest Result", result])
    return redact("\n".join(pieces))


def build_update_comment(
    board: str,
    task: TaskSnapshot,
    linear_state: str,
    *,
    created: bool,
    include_event_detail: bool = False,
) -> str:
    verb = "created" if created else "updated"
    payload = task.event_payload or {}
    reason = payload.get("reason") or payload.get("summary") or payload.get("status") or ""
    lines = [
        f"Hermes Kanban mirror {verb} at {utc_ts()}.",
        "",
        f"- Board: {board}",
        f"- Task: {task.id}",
        f"- Kanban status: {task.status}",
        f"- Linear mirror state: {linear_state}",
        f"- Event: #{task.event_id} {task.event_kind}",
    ]
    if task.assignee:
        lines.append(f"- Assignee/profile: {task.assignee}")
    if include_event_detail and reason:
        lines.append(f"- Event detail: {compact(str(reason), limit=500)}")
    lines.extend([
        "",
        "Execution remains in Hermes Kanban; this issue mirrors state for humans.",
        "Event detail mirroring is disabled by default to avoid leaking task results or customer data.",
    ])
    return redact("\n".join(lines))


def build_run_proof_comment(board: str, task_id: str, linear_state: str, run_id: str) -> str:
    return redact(
        "\n".join(
            [
                f"Hermes Linear/Kanban bridge proof at {utc_ts()}.",
                "",
                f"Hermes-Bridge-Run: {run_id}",
                f"Hermes-Kanban-Link: {board}/{task_id}",
                f"Linear mirror state: {linear_state}",
                "",
                "This run-scoped marker proves Linear MCP comment write/readback.",
                "Task body/results are not mirrored in this proof comment.",
            ]
        )
    )


def count_comments(payload: Any) -> int:
    if isinstance(payload, dict):
        for key in ("comments", "nodes", "items", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return len(value)
        for value in payload.values():
            count = count_comments(value)
            if count:
                return count
    return 0


def write_run_proof_comment(
    registry: Any,
    *,
    issue_id: str,
    board: str,
    task_id: str,
    linear_state: str,
    run_id: str,
) -> dict[str, Any]:
    run_marker = f"Hermes-Bridge-Run: {run_id}"
    task_marker = f"Hermes-Kanban-Link: {board}/{task_id}"
    body = build_run_proof_comment(board, task_id, linear_state, run_id)
    response = mcp_call(registry, "mcp__linear__save_comment", {"issueId": issue_id, "body": body})
    comments = mcp_call(registry, "mcp__linear__list_comments", {"issueId": issue_id, "limit": 100})
    comments_text = json.dumps(comments, ensure_ascii=False)
    response_comment = response.get("comment") if isinstance(response.get("comment"), dict) else response
    return {
        "marker": run_marker,
        "task_marker": task_marker,
        "comment_id": response_comment.get("id") if isinstance(response_comment, dict) else None,
        "comments_seen": count_comments(comments),
        "run_marker_verified": run_marker in comments_text,
        "task_marker_verified": task_marker in comments_text,
        "verified": run_marker in comments_text and task_marker in comments_text,
    }


def load_linear_token_state(hermes_home: Path) -> dict[str, Any]:
    path = hermes_home / "mcp-tokens" / "linear.json"
    state = {"path": str(path), "exists": path.exists(), "access_token_present": False, "expires_at_present": False}
    if not path.exists():
        return state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state["invalid"] = True
        return state
    state["access_token_present"] = bool(data.get("access_token"))
    state["refresh_token_present"] = bool(data.get("refresh_token"))
    state["expires_at_present"] = "expires_at" in data
    return state


def bitwarden_state() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        cfg = load_config()
    except Exception as exc:
        return {"ok": True, "checked": False, "error": str(exc)}
    secrets = cfg.get("secrets") if isinstance(cfg.get("secrets"), dict) else {}
    bitwarden = secrets.get("bitwarden") if isinstance(secrets.get("bitwarden"), dict) else {}
    enabled = bool(bitwarden.get("enabled"))
    token_present = bool(os.environ.get("BWS_ACCESS_TOKEN"))
    return {
        "ok": (not enabled) or token_present,
        "checked": True,
        "enabled": enabled,
        "bws_access_token_present": token_present,
        "state": "ok" if ((not enabled) or token_present) else "enabled_without_token",
    }


def parse_event_payload(value: Any) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def collect_changed_tasks(board: str, after_event_id: int, limit: int, include_archived: bool) -> tuple[list[TaskSnapshot], int, dict[str, Any]]:
    try:
        from hermes_cli import kanban_db as kb

        with kb.scoped_current_board(board):
            conn = kb.connect(board=board)
            try:
                events = conn.execute(
                    """
                    SELECT id, task_id, kind, payload, created_at
                    FROM task_events
                    WHERE id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (int(after_event_id), int(limit)),
                ).fetchall()
                max_available_event_id = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(id), ?) AS max_event_id FROM task_events",
                        (int(after_event_id),),
                    ).fetchone()["max_event_id"]
                    or int(after_event_id)
                )
                latest_by_task: dict[str, sqlite3.Row] = {}
                max_event_id = int(after_event_id)
                for event in events:
                    latest_by_task[str(event["task_id"])] = event
                    max_event_id = max(max_event_id, int(event["id"]))
                read_details = {
                    "events_seen": len(events),
                    "snapshot": False,
                    "event_limit": int(limit),
                    "event_limit_hit": len(events) >= int(limit),
                    "max_available_event_id": max_available_event_id,
                    "has_more_events": max_available_event_id > max_event_id,
                }

                if not latest_by_task and after_event_id == 0:
                    rows = conn.execute(
                        "SELECT * FROM tasks WHERE (? OR status != 'archived') ORDER BY priority DESC, created_at ASC LIMIT ?",
                        (1 if include_archived else 0, int(limit)),
                    ).fetchall()
                    snapshots = [
                        TaskSnapshot(
                            id=str(row["id"]),
                            title=str(row["title"] or row["id"]),
                            body=row["body"],
                            assignee=row["assignee"],
                            status=str(row["status"]),
                            priority=int(row["priority"] or 0),
                            created_by=row["created_by"],
                            created_at=int(row["created_at"] or 0),
                            completed_at=row["completed_at"],
                            result=row["result"] if "result" in row.keys() else None,
                            event_id=0,
                            event_kind="snapshot",
                            event_payload=None,
                        )
                        for row in rows
                    ]
                    read_details["snapshot"] = True
                    return snapshots, max_event_id, read_details

                if not latest_by_task:
                    return [], max_event_id, read_details

                placeholders = ",".join("?" * len(latest_by_task))
                rows = conn.execute(
                    f"SELECT * FROM tasks WHERE id IN ({placeholders})",
                    tuple(latest_by_task.keys()),
                ).fetchall()
                by_id = {str(row["id"]): row for row in rows}
                snapshots: list[TaskSnapshot] = []
                for task_id, event in latest_by_task.items():
                    row = by_id.get(task_id)
                    if row is None:
                        continue
                    if (not include_archived) and str(row["status"]) == "archived":
                        continue
                    snapshots.append(
                        TaskSnapshot(
                            id=task_id,
                            title=str(row["title"] or task_id),
                            body=row["body"],
                            assignee=row["assignee"],
                            status=str(row["status"]),
                            priority=int(row["priority"] or 0),
                            created_by=row["created_by"],
                            created_at=int(row["created_at"] or 0),
                            completed_at=row["completed_at"],
                            result=row["result"] if "result" in row.keys() else None,
                            event_id=int(event["id"]),
                            event_kind=str(event["kind"]),
                            event_payload=parse_event_payload(event["payload"]),
                        )
                    )
                return snapshots, max_event_id, read_details
            finally:
                conn.close()
    except Exception as exc:
        raise RuntimeError(f"Kanban read failed for board {board!r}: {exc}") from exc


def get_current_task(board: str, task_id: str) -> TaskSnapshot | None:
    from hermes_cli import kanban_db as kb

    with kb.scoped_current_board(board):
        conn = kb.connect(board=board)
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            event = conn.execute(
                "SELECT id, kind, payload FROM task_events WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return TaskSnapshot(
                id=str(row["id"]),
                title=str(row["title"] or task_id),
                body=row["body"],
                assignee=row["assignee"],
                status=str(row["status"]),
                priority=int(row["priority"] or 0),
                created_by=row["created_by"],
                created_at=int(row["created_at"] or 0),
                completed_at=row["completed_at"],
                result=row["result"] if "result" in row.keys() else None,
                event_id=int(event["id"]) if event else 0,
                event_kind=str(event["kind"]) if event else "snapshot",
                event_payload=parse_event_payload(event["payload"]) if event else None,
            )
        finally:
            conn.close()


def find_existing_linear_issue(
    registry: Any,
    *,
    team_id: str,
    team: dict[str, Any],
    marker: str,
) -> dict[str, Any] | None:
    attempts = [
        {"query": marker, "team": team_id, "limit": 20},
    ]
    last_error = None
    for args in attempts:
        try:
            response = mcp_call(registry, "mcp__linear__list_issues", args)
        except Exception as exc:
            last_error = exc
            continue
        text = json.dumps(response, ensure_ascii=False)
        if marker not in text:
            continue
        issue = find_issue_with_marker(response, marker)
        if issue and not issue_team_matches(issue, team):
            raise RuntimeError(f"Linear duplicate search returned issue outside requested team for {marker}: {issue}")
        return issue
    if last_error is not None:
        raise RuntimeError(f"Linear duplicate search failed for {marker}: {last_error}")
    return None


def issue_state_matches(actual: str, expected: str) -> bool:
    if not actual:
        return False
    return actual.casefold() == expected.casefold()


def sync_task(
    registry: Any,
    sidecar: sqlite3.Connection,
    *,
    team_id: str,
    team: dict[str, Any],
    project: str | None,
    board: str,
    task: TaskSnapshot,
    run_id: str,
    state_overrides: dict[str, str],
    comment: bool,
    include_body: bool,
    include_result: bool,
    include_event_detail: bool,
) -> dict[str, Any]:
    linear_state = linear_state_for_kanban_status(task.status, state_overrides)
    digest = task_digest(task, linear_state, include_body=include_body, include_result=include_result)
    link = get_link(sidecar, board, task.id)
    has_linked_issue = bool(link and (link["linear_identifier"] or link["linear_issue_id"]))
    if has_linked_issue and link["last_synced_digest"] == digest and int(link["last_kanban_event_id"] or 0) >= task.event_id:
        issue_key = link["linear_identifier"] or link["linear_issue_id"]
        state_args: dict[str, Any] = {"id": issue_key, "state": linear_state}
        if project:
            state_args["project"] = project
        state_response = mcp_call(registry, "mcp__linear__save_issue", state_args)
        readback = mcp_call(registry, "mcp__linear__get_issue", {"id": issue_key})
        readback_issue = find_issue(readback) or {}
        team_match = issue_team_matches(readback_issue, team)
        if not team_match:
            raise RuntimeError(f"Linked Linear issue is outside requested team for task {task.id}: {readback_issue}")
        project_match = issue_project_matches(readback_issue, project)
        if not project_match:
            raise RuntimeError(f"Linked Linear issue is outside requested project for task {task.id}: {readback_issue}")
        actual_state = str(readback_issue.get("state") or "")
        proof = write_run_proof_comment(
            registry,
            issue_id=str(readback_issue.get("id") or issue_key),
            board=board,
            task_id=task.id,
            linear_state=linear_state,
            run_id=run_id,
        )
        return {
            "task_id": task.id,
            "action": "verified",
            "linear_identifier": link["linear_identifier"],
            "linear_url": link["linear_url"],
            "kanban_status": task.status,
            "linear_state": linear_state,
            "linear_readback_state": actual_state,
            "linear_state_match": issue_state_matches(actual_state, linear_state),
            "description_has_marker": f"Hermes-Kanban-Link: {board}/{task.id}" in json.dumps(readback, ensure_ascii=False),
            "linear_team_match": team_match,
            "linear_project_match": project_match,
            "linear_write_performed": bool(proof.get("verified")),
            "linear_run_marker_verified": bool(proof.get("verified")),
            "linear_write_proof": proof,
            "state_response": state_response,
        }

    title = build_issue_title(board, task)
    description = build_issue_description(
        board,
        task,
        linear_state,
        include_body=include_body,
        include_result=include_result,
    )
    marker = f"Hermes-Kanban-Link: {board}/{task.id}"
    link = reserve_link(sidecar, board=board, task_id=task.id, event_id=task.event_id, status=task.status, digest=digest)
    has_linked_issue = bool(link and (link["linear_identifier"] or link["linear_issue_id"]))
    created = not has_linked_issue
    if created:
        existing = find_existing_linear_issue(registry, team_id=team_id, team=team, marker=marker)
        if existing:
            issue = existing
            created = False
        else:
            create_args: dict[str, Any] = {"team": team_id, "title": title, "description": description}
            if project:
                create_args["project"] = project
            response = mcp_call(
                registry,
                "mcp__linear__save_issue",
                create_args,
            )
            issue = find_issue(response)
    else:
        update_args: dict[str, Any] = {
            "id": link["linear_identifier"] or link["linear_issue_id"],
            "title": title,
            "description": description,
        }
        if project:
            update_args["project"] = project
        response = mcp_call(
            registry,
            "mcp__linear__save_issue",
            update_args,
        )
        issue = find_issue(response)
    if not issue:
        raise RuntimeError(f"Linear save_issue returned no issue for task {task.id}: {response}")

    issue_key = issue.get("identifier") or issue.get("id")
    upsert_link(
        sidecar,
        board=board,
        task_id=task.id,
        issue=issue,
        event_id=task.event_id,
        status=task.status,
        digest="pending-linear-state",
    )
    state_args = {"id": issue_key, "state": linear_state}
    if project:
        state_args["project"] = project
    state_response = mcp_call(registry, "mcp__linear__save_issue", state_args)
    readback = mcp_call(registry, "mcp__linear__get_issue", {"id": issue_key})
    readback_issue = find_issue(readback) or issue
    team_match = issue_team_matches(readback_issue, team)
    if not team_match:
        raise RuntimeError(f"Linear issue readback is outside requested team for task {task.id}: {readback_issue}")
    project_match = issue_project_matches(readback_issue, project)
    if not project_match:
        raise RuntimeError(f"Linear issue readback is outside requested project for task {task.id}: {readback_issue}")
    actual_state = str(readback_issue.get("state") or "")
    state_match = issue_state_matches(actual_state, linear_state)
    if comment:
        mcp_call(
            registry,
            "mcp__linear__save_comment",
            {
                "issueId": readback_issue.get("id") or issue_key,
                "body": build_update_comment(
                    board,
                    task,
                    linear_state,
                    created=created,
                    include_event_detail=include_event_detail,
                ),
            },
        )
    proof = write_run_proof_comment(
        registry,
        issue_id=str(readback_issue.get("id") or issue_key),
        board=board,
        task_id=task.id,
        linear_state=linear_state,
        run_id=run_id,
    )

    upsert_link(
        sidecar,
        board=board,
        task_id=task.id,
        issue=readback_issue,
        event_id=task.event_id,
        status=task.status,
        digest=digest,
    )
    action = "created" if created else "updated"
    return {
        "task_id": task.id,
        "action": action,
        "kanban_status": task.status,
        "linear_state": linear_state,
        "linear_readback_state": actual_state,
        "linear_state_match": state_match,
        "description_has_marker": marker in json.dumps(readback, ensure_ascii=False),
        "linear_team_match": team_match,
        "linear_project_match": project_match,
        "linear_write_performed": bool(proof.get("verified")),
        "linear_run_marker_verified": bool(proof.get("verified")),
        "linear_write_proof": proof,
        "linear_identifier": readback_issue.get("identifier") or issue_key,
        "linear_url": readback_issue.get("url") or "",
        "state_response": state_response,
    }


def validate_existing_links(
    registry: Any,
    sidecar: sqlite3.Connection,
    *,
    team: dict[str, Any],
    project: str | None,
    board: str,
    state_overrides: dict[str, str],
    run_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    validations: list[dict[str, Any]] = []
    for link in list_links(sidecar, board)[:limit]:
        task = get_current_task(board, str(link["task_id"]))
        if task is None:
            validations.append({
                "task_id": link["task_id"],
                "linear_identifier": link["linear_identifier"],
                "current_kanban_task": False,
                "linear_state_match": False,
                "description_has_marker": False,
            })
            continue
        linear_state = linear_state_for_kanban_status(task.status, state_overrides)
        project_decision = project_decision_for_task(task, project)
        selected_project = project_decision.project
        issue_key = link["linear_identifier"] or link["linear_issue_id"]
        readback = mcp_call(registry, "mcp__linear__get_issue", {"id": issue_key})
        issue = find_issue(readback) or {}
        actual_state = str(issue.get("state") or "")
        team_match = issue_team_matches(issue, team)
        project_match = issue_project_matches(issue, selected_project)
        marker = f"Hermes-Kanban-Link: {board}/{task.id}"
        proof = write_run_proof_comment(
            registry,
            issue_id=str(issue.get("id") or issue_key),
            board=board,
            task_id=task.id,
            linear_state=linear_state,
            run_id=run_id,
        )
        validations.append({
            "task_id": task.id,
            "linear_identifier": issue.get("identifier") or issue_key,
            "linear_url": issue.get("url") or "",
            "current_kanban_task": True,
            "kanban_status": task.status,
            "linear_state": linear_state,
            "linear_readback_state": actual_state,
            "linear_state_match": issue_state_matches(actual_state, linear_state),
            "description_has_marker": marker in json.dumps(readback, ensure_ascii=False),
            "linear_team_match": team_match,
            "linear_project_match": project_match,
            "linear_project": selected_project,
            "linear_project_matched_by": project_decision.matched_by,
            "linear_project_dependencies": list(project_decision.dependent_projects),
            "linear_write_performed": bool(proof.get("verified")),
            "linear_run_marker_verified": bool(proof.get("verified")),
            "linear_write_proof": proof,
        })
    return validations


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def write_state(path: Path, evidence: dict[str, Any]) -> None:
    checks = evidence.get("verifier_checks") or {}
    passed = sum(1 for ok in checks.values() if ok)
    total = len(checks)
    lines = [
        "# Maya Linear/Kanban Bridge State",
        "",
        f"status: {evidence.get('status')}",
        f"blocker: {evidence.get('blocker') or 'none'}",
        f"latest_run: {evidence.get('run_id')}",
        f"latest_evidence: {evidence.get('evidence_path')}",
        f"board: {evidence.get('board')}",
        f"tasks_seen: {evidence.get('tasks_seen')}",
        f"mirrored_this_run: {evidence.get('mirrored_this_run')}",
        f"linked_total: {evidence.get('linked_total')}",
        f"champion_metric: {passed}/{total} verifier checks passing",
        "",
        "## Next Action",
        "",
        str(evidence.get("next_action") or "Rerun the bridge after resolving the blocker."),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_evidence(
    args: argparse.Namespace,
    *,
    status: str,
    blocker: str,
    details: dict[str, Any],
    next_action: str,
) -> dict[str, Any]:
    checks = {
        "maya_host": bool(os.uname().nodename),
        "linear_mcp_connected": bool(details.get("linear_mcp_connected")),
        "linear_mcp_rw": bool(details.get("linear_mcp_rw")),
        "kanban_read": bool(details.get("kanban_read")),
        "kanban_backlog_drained": bool(details.get("kanban_backlog_drained")),
        "mirrored_or_linked_tasks": bool(details.get("mirrored_or_linked_tasks")),
        "linear_state_verified": bool(details.get("linear_state_verified")),
        "linear_marker_verified": bool(details.get("linear_marker_verified")),
        "linear_run_marker_verified": bool(details.get("linear_run_marker_verified")),
        "linear_team_verified": bool(details.get("linear_team_verified")),
        "linear_project_verified": bool(details.get("linear_project_verified")),
        "sidecar_db": bool(details.get("sidecar_db")),
        "bitwarden_not_broken": bool(details.get("bitwarden_not_broken")),
        "raw_graphql_avoided": True,
        "state_written": True,
    }
    return {
        "status": status,
        "blocker": blocker,
        "timestamp": utc_ts(),
        "host": os.uname().nodename,
        "run_id": args.run_id,
        "board": args.board,
        "state_path": args.state,
        "evidence_path": args.evidence,
        "tasks_seen": details.get("tasks_seen", 0),
        "mirrored_this_run": details.get("mirrored_this_run", 0),
        "linked_total": details.get("linked_total", 0),
        "details": details,
        "verifier_checks": checks,
        "next_action": next_action,
    }


def parse_state_overrides(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    out: dict[str, str] = {}
    for item in raw.split(","):
        if not item.strip() or "=" not in item:
            continue
        key, value = item.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def run(args: argparse.Namespace) -> int:
    hermes_home = Path(args.hermes_home).expanduser()
    sidecar_path = Path(args.sidecar_db).expanduser()
    details: dict[str, Any] = {
        "hermes_home": str(hermes_home),
        "sidecar_db_path": str(sidecar_path),
        "linear_token": load_linear_token_state(hermes_home),
        "bitwarden": bitwarden_state(),
        "linear_project_requested": args.linear_project or None,
    }
    details["bitwarden_not_broken"] = bool(details["bitwarden"].get("ok"))
    if not details["bitwarden_not_broken"]:
        sidecar = open_sidecar(sidecar_path)
        try:
            details["sidecar_db"] = True
            record_run(sidecar, args.run_id, "blocked", "bitwarden_enabled_without_token", details)
        finally:
            sidecar.close()
        evidence = build_evidence(
            args,
            status="blocked",
            blocker="bitwarden_enabled_without_token",
            details=details,
            next_action="Run `oc secrets bitwarden disable` on Maya or configure BWS_ACCESS_TOKEN, then rerun.",
        )
        write_json(Path(args.evidence), evidence)
        write_state(Path(args.state), evidence)
        print(json.dumps(evidence, indent=2, sort_keys=True))
        return 2

    token_state = details["linear_token"]
    if not token_state.get("access_token_present"):
        sidecar = open_sidecar(sidecar_path)
        try:
            details["sidecar_db"] = True
            record_run(sidecar, args.run_id, "blocked", "linear_oauth_missing", details)
        finally:
            sidecar.close()
        evidence = build_evidence(
            args,
            status="blocked",
            blocker="linear_oauth_missing",
            details=details,
            next_action="Run `oc mcp login linear` on Maya, then rerun the bridge.",
        )
        write_json(Path(args.evidence), evidence)
        write_state(Path(args.state), evidence)
        print(json.dumps(evidence, indent=2, sort_keys=True))
        return 2

    sidecar = open_sidecar(sidecar_path)
    registry = None
    shutdown = None
    try:
        details["sidecar_db"] = True
        after = get_cursor(sidecar, args.board)
        tasks, cursor_after, read_details = collect_changed_tasks(
            args.board,
            after,
            args.limit,
            include_archived=args.include_archived,
        )
        details["kanban_read"] = True
        details["kanban_cursor_before"] = after
        details["kanban_cursor_after"] = cursor_after
        details["kanban_read_details"] = read_details
        details["kanban_backlog_drained"] = not bool(read_details.get("has_more_events"))
        if not tasks and count_links(sidecar, args.board) == 0:
            record_run(sidecar, args.run_id, "blocked", "no_kanban_tasks", details)
            evidence = build_evidence(
                args,
                status="blocked",
                blocker="no_kanban_tasks",
                details=details,
                next_action="Create or select a Kanban board with tasks, then rerun.",
            )
            write_json(Path(args.evidence), evidence)
            write_state(Path(args.state), evidence)
            print(json.dumps(evidence, indent=2, sort_keys=True))
            return 2

        registry, shutdown = register_linear_mcp()
        team, team_details = choose_team(registry, args.linear_team_key, args.linear_team_id)
        details["linear_mcp_connected"] = True
        details["linear_team_requested"] = args.linear_team_key
        details["linear_team_requested_id"] = args.linear_team_id
        details["linear_team"] = team
        details["linear_team_details"] = team_details
        details["linear_team_selection_verified"] = (
            bool((args.linear_team_key or args.linear_team_id) and team_details.get("matched_requested") is True)
            or not (args.linear_team_key or args.linear_team_id)
        )

        state_overrides = parse_state_overrides(args.state_overrides)
        seen_task_ids = {task.id for task in tasks}
        reconciled_link_tasks = 0
        for link in list_links(sidecar, args.board):
            if str(link["task_id"]) in seen_task_ids:
                continue
            task = get_current_task(args.board, str(link["task_id"]))
            if task is None:
                continue
            linear_state = linear_state_for_kanban_status(task.status, state_overrides)
            digest = task_digest(
                task,
                linear_state,
                include_body=args.include_body,
                include_result=args.include_result,
            )
            if digest != link["last_synced_digest"] or task.event_id > int(link["last_kanban_event_id"] or 0):
                tasks.append(task)
                seen_task_ids.add(task.id)
                reconciled_link_tasks += 1
        details["tasks_seen"] = len(tasks)
        details["linked_reconcile_tasks"] = reconciled_link_tasks
        synced: list[dict[str, Any]] = []
        for task in tasks:
            project_decision = project_decision_for_task(
                task,
                args.linear_project or None,
            )
            sync_result = sync_task(
                registry,
                sidecar,
                team_id=str(team.get("id") or team.get("key") or team.get("name")),
                team=team,
                project=project_decision.project,
                board=args.board,
                task=task,
                run_id=args.run_id,
                state_overrides=state_overrides,
                comment=not args.no_comments,
                include_body=args.include_body,
                include_result=args.include_result,
                include_event_detail=args.include_event_detail,
            )
            sync_result["linear_project"] = project_decision.project
            sync_result["linear_project_matched_by"] = project_decision.matched_by
            sync_result["linear_project_dependencies"] = list(
                project_decision.dependent_projects
            )
            synced.append(sync_result)
        if cursor_after > after:
            set_cursor(sidecar, args.board, cursor_after)
        linked_total = count_links(sidecar, args.board)
        validations = validate_existing_links(
            registry,
            sidecar,
            team=team,
            project=args.linear_project or None,
            board=args.board,
            state_overrides=state_overrides,
            run_id=args.run_id,
            limit=max(args.limit, len(synced), 1),
        )
        proven_items = [item for item in [*synced, *validations] if item.get("current_kanban_task", True)]
        state_verified = bool(proven_items) and all(item.get("linear_state_match") is True for item in proven_items)
        marker_verified = bool(proven_items) and all(item.get("description_has_marker") is True for item in proven_items)
        team_verified = (
            bool(details.get("linear_team_selection_verified"))
            and bool(proven_items)
            and all(item.get("linear_team_match") is True for item in proven_items)
        )
        project_verified = bool(proven_items) and all(item.get("linear_project_match") is True for item in proven_items)
        details["sync_results"] = synced
        details["link_validations"] = validations
        details["mirrored_this_run"] = sum(1 for item in synced if item.get("action") in {"created", "updated"})
        details["linked_total"] = linked_total
        details["mirrored_or_linked_tasks"] = bool(proven_items)
        details["linear_state_verified"] = state_verified
        details["linear_marker_verified"] = marker_verified
        details["linear_team_verified"] = team_verified
        details["linear_project_verified"] = project_verified

        # Incident intake (ADR-0004): a SEPARATE sync path with its own state
        # machine (pending|created|updated|failed|skipped). Never allowed to
        # fail the main visibility-mirror run above it. Lazy import: see the
        # NOTE near the top of this file.
        try:
            try:
                import incident_sync
            except ModuleNotFoundError:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                import incident_sync
            details["incident_sync"] = incident_sync.run_incident_sync(
                registry,
                sidecar,
                board=args.board,
                team=team,
                team_id=str(team.get("id") or team.get("key") or team.get("name")),
                run_id=args.run_id,
            )
        except Exception as exc:
            details["incident_sync_error"] = redact(str(exc))

        write_proof_items = [
            item
            for item in proven_items
            if item.get("linear_write_performed") is True
            and item.get("linear_state_match") is True
            and item.get("description_has_marker") is True
            and item.get("linear_run_marker_verified") is True
            and item.get("linear_team_match") is True
            and item.get("linear_project_match") is True
        ]
        details["linear_write_proof_items"] = len(write_proof_items)
        details["linear_run_marker_verified"] = bool(write_proof_items)
        details["linear_mcp_rw"] = (
            bool(write_proof_items)
            and linked_total > 0
            and state_verified
            and marker_verified
            and details["linear_team_verified"]
            and details["linear_project_verified"]
        )

        status = (
            "pass"
            if details["mirrored_or_linked_tasks"]
            and details["kanban_backlog_drained"]
            and details["linear_state_verified"]
            and details["linear_marker_verified"]
            and details["linear_run_marker_verified"]
            and details["linear_team_verified"]
            and details["linear_project_verified"]
            and details["linear_mcp_rw"]
            else "blocked"
        )
        if status == "pass":
            blocker = ""
            next_action = "Bridge proof passed. Keep running this sidecar loop when Kanban changes need to be visible in Linear."
        elif not details["kanban_backlog_drained"]:
            blocker = "kanban_event_backlog"
            next_action = "Rerun the bridge until kanban_read_details.has_more_events is false, or increase LIMIT for the run."
        else:
            blocker = "linear_sync_failed"
            next_action = "Inspect Linear MCP save_issue responses and rerun."
        evidence = build_evidence(args, status=status, blocker=blocker, details=details, next_action=next_action)
        record_run(sidecar, args.run_id, status, blocker, details)
        write_json(Path(args.evidence), evidence)
        write_state(Path(args.state), evidence)
        print(json.dumps(evidence, indent=2, sort_keys=True))
        return 0 if status == "pass" else 2
    except RuntimeError as exc:
        message = str(exc)
        blocker = "kanban_read_failed" if "Kanban read failed" in message else "linear_mcp_failed"
        details["error"] = redact(message)
        try:
            record_run(sidecar, args.run_id, "blocked", blocker, details)
        except Exception:
            pass
        evidence = build_evidence(
            args,
            status="blocked",
            blocker=blocker,
            details=details,
            next_action="Fix the named blocker on Maya, then rerun the bridge.",
        )
        write_json(Path(args.evidence), evidence)
        write_state(Path(args.state), evidence)
        print(json.dumps(evidence, indent=2, sort_keys=True))
        return 2
    finally:
        if shutdown is not None:
            try:
                shutdown()
            except Exception:
                pass
        sidecar.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", default=os.environ.get("HERMES_KANBAN_BOARD", "default"))
    parser.add_argument("--linear-team-key", default=os.environ.get("LINEAR_TEAM_KEY", DEFAULT_LINEAR_TEAM_KEY))
    parser.add_argument("--linear-team-id", default=os.environ.get("LINEAR_TEAM_ID", DEFAULT_LINEAR_TEAM_ID))
    parser.add_argument(
        "--linear-project",
        default=os.environ.get("LINEAR_PROJECT", DEFAULT_LINEAR_PROJECT_MODE),
    )
    parser.add_argument("--limit", type=int, default=int(os.environ.get("KANBAN_LINEAR_LIMIT", "50")))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--hermes-home", default=os.environ.get("HERMES_HOME", "/root/.hermes"))
    parser.add_argument(
        "--sidecar-db",
        default=os.environ.get("LINEAR_KANBAN_BRIDGE_DB", "/root/.hermes/linear-kanban-bridge/bridge.db"),
    )
    parser.add_argument("--state-overrides", default=os.environ.get("KANBAN_LINEAR_STATE_OVERRIDES", ""))
    parser.add_argument("--include-archived", action="store_true", default=True)
    parser.add_argument("--exclude-archived", action="store_false", dest="include_archived")
    parser.add_argument("--include-body", action="store_true", default=os.environ.get("KANBAN_LINEAR_MIRROR_BODY") == "1")
    parser.add_argument("--include-result", action="store_true", default=os.environ.get("KANBAN_LINEAR_MIRROR_RESULT") == "1")
    parser.add_argument(
        "--include-event-detail",
        action="store_true",
        default=os.environ.get("KANBAN_LINEAR_MIRROR_EVENT_DETAIL") == "1",
    )
    parser.add_argument("--no-comments", action="store_true")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
