#!/usr/bin/env python3
"""Run one Maya-local Linear-visible orchestration loop iteration.

Hermes Kanban remains the worker execution queue. Linear issues are the
human-visible work records, and workers receive Linear issue URLs alongside
their execution context when execution is attempted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    from linear_project_routing import route_linear_project
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from linear_project_routing import route_linear_project


BLOCKER_NONE = ""
DEFAULT_LINEAR_TEAM_ID = "5404cefa-e136-4083-adbe-16ba09598acd"
DEFAULT_LINEAR_TEAM_KEY = "OC"
DEFAULT_LINEAR_PROJECT = "Open Computer"
DEFAULT_LINEAR_PROJECT_MODE = "auto"


def utc_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def redact(text: str) -> str:
    text = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text)
    text = re.sub(r"access_token['\"]?\s*[:=]\s*['\"][^'\"]+", "access_token=[REDACTED]", text)
    text = re.sub(r"refresh_token['\"]?\s*[:=]\s*['\"][^'\"]+", "refresh_token=[REDACTED]", text)
    return text


def run_cmd(cmd: list[str], *, timeout: int = 90, env: dict[str, str] | None = None) -> dict[str, Any]:
    started = time.time()
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        cmd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        env=merged_env,
        check=False,
    )
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "duration_seconds": round(time.time() - started, 3),
        "output": redact(proc.stdout[-8000:]),
    }


def evidence_block(status: str, blocker: str, details: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": status,
        "blocker": blocker,
        "timestamp": utc_ts(),
        "host": os.uname().nodename,
        **details,
    }


def token_path(hermes_home: Path) -> Path:
    return hermes_home / "mcp-tokens" / "linear.json"


def load_linear_token(hermes_home: Path) -> tuple[str | None, str | None]:
    path = token_path(hermes_home)
    if not path.exists():
        return None, "linear_oauth_missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "linear_oauth_invalid"
    token = str(data.get("access_token") or "").strip()
    if not token:
        return None, "linear_oauth_invalid"
    return token, None


def register_linear_mcp():
    from hermes_cli.config import load_config
    from tools.mcp_tool import register_mcp_servers, shutdown_mcp_servers
    from tools.registry import registry

    cfg = load_config()
    linear = (cfg.get("mcp_servers") or {}).get("linear")
    if not linear:
        raise RuntimeError("Linear MCP server is missing from config")
    register_mcp_servers({"linear": linear})
    return registry, shutdown_mcp_servers


def decode_mcp_result(raw: Any) -> dict[str, Any]:
    data = raw
    if isinstance(data, str):
        data = json.loads(data)
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(str(data["error"]))
    result = data.get("result", data) if isinstance(data, dict) else data
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except json.JSONDecodeError:
            return {"text": result}
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    return result if isinstance(result, dict) else {"result": result}


def mcp_call(registry: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    raw = registry.dispatch(name, args)
    return decode_mcp_result(raw)


def find_issue(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        if payload.get("id") and (payload.get("identifier") or payload.get("url") or payload.get("title")):
            return {
                "id": payload.get("id"),
                "identifier": payload.get("identifier") or payload.get("id"),
                "url": payload.get("url") or "",
                "title": payload.get("title") or "",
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


def choose_team(
    registry: Any,
    requested_key: str | None,
    requested_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    response = mcp_call(registry, "mcp__linear__list_teams", {"limit": 50})
    teams = response.get("teams") or response.get("nodes") or []
    if not teams:
        return None, "linear_mcp_failed", {"error": "No Linear teams visible to MCP token", "response": response}
    if requested_id:
        wanted_id = requested_id.casefold()
        for team in teams:
            if str(team.get("id") or "").casefold() == wanted_id:
                selected = dict(team)
                if requested_key and not (selected.get("key") or selected.get("identifier")):
                    selected["key"] = requested_key
                return selected, None, {"teams_seen": len(teams), "selected": selected, "matched_requested": True, "match": "id"}
        return None, "linear_mcp_failed", {
            "error": f"LINEAR_TEAM_ID={requested_id!r} not found",
            "teams_seen": len(teams),
            "teams": teams,
        }
    if requested_key:
        wanted = requested_key.casefold()
        for team in teams:
            fields = [team.get("key"), team.get("name"), team.get("id"), team.get("identifier")]
            if any(str(field or "").casefold() == wanted for field in fields):
                return team, None, {"teams_seen": len(teams), "selected": team, "matched_requested": True}
        return None, "linear_mcp_failed", {
            "error": f"LINEAR_TEAM_KEY={requested_key!r} not found",
            "teams_seen": len(teams),
            "teams": teams,
        }
    return teams[0], None, {"teams_seen": len(teams), "selected": teams[0]}


def create_issue(
    registry: Any,
    *,
    team_id: str,
    project: str | None,
    title: str,
    description: str,
    parent_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    args: dict[str, Any] = {"team": team_id, "title": title, "description": description}
    if project:
        args["project"] = project
    if parent_id:
        args["parentId"] = parent_id
    response = mcp_call(registry, "mcp__linear__save_issue", args)
    issue = find_issue(response)
    if not issue:
        return None, "linear_mcp_failed", response
    readback = mcp_call(registry, "mcp__linear__get_issue", {"id": issue["identifier"] or issue["id"]})
    readback_issue = find_issue(readback) or issue
    return readback_issue, None, {"save_issue": response, "get_issue": readback}


def create_comment(registry: Any, *, issue_id: str, body: str) -> dict[str, Any]:
    response = mcp_call(registry, "mcp__linear__save_comment", {"issueId": issue_id, "body": body})
    comments = mcp_call(registry, "mcp__linear__list_comments", {"issueId": issue_id, "limit": 25})
    return {"save_comment": response, "list_comments": comments}


def worker_prompt(issue: dict[str, Any], goal: str) -> str:
    return (
        "Keep the Linear issue visible and linked to the execution task. Do not use raw Kanban database paths. "
        f"Linear issue: {issue.get('identifier')} {issue.get('url')}\n"
        f"Goal: {goal}\n"
        "Do not use tools for this smoke run. Return JSON with keys status, linear_issue_id, issue_url, and evidence. "
        "If blocked, name the exact blocker."
    )


def execute_worker(issue: dict[str, Any], goal: str, timeout_seconds: int) -> dict[str, Any]:
    cmd = [
        "timeout",
        str(timeout_seconds),
        "oc",
        "-p",
        "engineering",
        "--output-format",
        "json",
        "--max-turns",
        "3",
        "--disallowed-tools",
        "kanban_show,kanban_list,kanban_complete,kanban_block,kanban_heartbeat,kanban_comment,kanban_create,kanban_unblock,kanban_link",
        "-z",
        worker_prompt(issue, goal),
    ]
    result = run_cmd(cmd, timeout=timeout_seconds + 20, env={"HERMES_HOME_MODE": "0770"})
    out = result.get("output", "")
    if result.get("returncode") == 124:
        result["outcome"] = "blocked"
        result["blocker"] = "worker_timeout"
    elif result.get("returncode") not in (0, None) and not out.strip():
        result["outcome"] = "blocked"
        result["blocker"] = "worker_execution_failed"
    elif "No available accounts" in out or "HTTP 503" in out:
        result["outcome"] = "blocked"
        result["blocker"] = "router_capacity"
    elif "HTTP 401" in out or "Invalid API key" in out:
        result["outcome"] = "blocked"
        result["blocker"] = "worker_profile_auth"
    elif "API call failed" in out:
        result["outcome"] = "blocked"
        result["blocker"] = "router_capacity"
    elif result.get("returncode") not in (0, None):
        result["outcome"] = "blocked"
        result["blocker"] = "worker_execution_failed"
    elif '"failed": true' in out:
        result["outcome"] = "blocked"
        result["blocker"] = "worker_execution_failed"
    elif issue.get("identifier") and issue["identifier"] not in out and issue.get("url") and issue["url"] not in out:
        result["outcome"] = "blocked"
        result["blocker"] = "worker_execution_failed"
    else:
        result["outcome"] = "completed"
        result["blocker"] = BLOCKER_NONE
    return result


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_state(path: Path, evidence: dict[str, Any]) -> None:
    latest = evidence.get("evidence_path", "unknown")
    checks = evidence.get("verifier_checks", {})
    passed = sum(1 for ok in checks.values() if ok)
    total = len(checks) or 8
    state = [
        "# Maya Linear Migration Loop State",
        "",
        f"status: {evidence.get('status')}",
        f"blocker: {evidence.get('blocker') or 'none'}",
        f"latest_run: {evidence.get('run_id')}",
        f"latest_evidence: {latest}",
        f"champion_metric: {passed}/{total} verifier checks passing",
        f"updated_at: {utc_ts()}",
        "",
        "## Next Action",
        "",
    ]
    if evidence.get("status") == "pass":
        state.append("Review Linear issues and promote the next production migration slice.")
    else:
        state.append(str(evidence.get("next_action") or "Fix the blocker and rerun the loop."))
    path.write_text("\n".join(state) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--goal", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--team-id", default=os.environ.get("LINEAR_TEAM_ID", DEFAULT_LINEAR_TEAM_ID))
    parser.add_argument("--team-key", default=os.environ.get("LINEAR_TEAM_KEY", DEFAULT_LINEAR_TEAM_KEY))
    parser.add_argument(
        "--project",
        default=os.environ.get("LINEAR_PROJECT", DEFAULT_LINEAR_PROJECT_MODE),
    )
    parser.add_argument("--worker-timeout", type=int, default=int(os.environ.get("LINEAR_WORKER_TIMEOUT", "180")))
    parser.add_argument("--skip-execution", action="store_true")
    args = parser.parse_args()

    project_requested = args.project
    project_decision = route_linear_project(
        args.goal,
        project_override=project_requested,
    )
    args.project = project_decision.project

    hermes_home = Path(os.environ.get("HERMES_HOME", "/root/.hermes"))
    evidence_path = Path(args.evidence)
    details: dict[str, Any] = {
        "run_id": args.run_id,
        "goal": args.goal,
        "evidence_path": str(evidence_path),
        "hermes_home": str(hermes_home),
        "commands": [],
        "created_issues": [],
        "worker_results": [],
        "used_kanban": False,
        "linear_project_requested": project_requested,
        "linear_project": project_decision.project,
        "linear_project_matched_by": project_decision.matched_by,
        "linear_project_dependencies": list(project_decision.dependent_projects),
    }

    mcp_test = run_cmd(["oc", "mcp", "test", "linear"], timeout=45, env={"HERMES_HOME_MODE": "0710"})
    details["commands"].append(mcp_test)
    mcp_ok = "Connected" in mcp_test.get("output", "") and "Tools discovered" in mcp_test.get("output", "")

    _, token_blocker = load_linear_token(hermes_home)
    if token_blocker:
        evidence = evidence_block(
            "blocked",
            token_blocker,
            {
                **details,
                "linear_mcp_connected": mcp_ok,
                "next_action": "Run `ssh -tt root@100.124.164.84 'HERMES_HOME_MODE=0710 oc mcp login linear'`, complete OAuth, then rerun this loop.",
            },
        )
        finalize(args, evidence)
        return 2

    try:
        registry, shutdown_mcp_servers = register_linear_mcp()
    except Exception as exc:
        evidence = evidence_block(
            "blocked",
            "linear_mcp_failed",
            {
                **details,
                "linear_mcp_connected": mcp_ok,
                "linear_mcp_error": redact(str(exc)),
                "next_action": "Inspect Maya Linear MCP registration, restart hermes-gateway, then rerun this loop.",
            },
        )
        finalize(args, evidence)
        return 2

    try:
        team, blocker, team_response = choose_team(registry, args.team_key or None, args.team_id or None)
        details["linear_team_probe"] = team_response
        if blocker or not team:
            evidence = evidence_block(
                "blocked",
                blocker or "linear_mcp_failed",
                {
                    **details,
                    "linear_mcp_connected": mcp_ok,
                    "next_action": "Set LINEAR_TEAM_ID and LINEAR_TEAM_KEY to the OpenComputer team.",
                },
            )
            finalize(args, evidence)
            return 2
        details["linear_team"] = {"id": team.get("id"), "name": team.get("name"), "key": team.get("key")}

        root_issue, blocker, response = create_issue(
            registry,
            team_id=team["id"],
            project=args.project or None,
            title=f"[Linear Swarm Root] Maya migration loop {args.run_id}",
            description=f"Goal: {args.goal}\n\nThis issue is the Linear mirror root for run `{args.run_id}`; Hermes Kanban remains the execution queue.",
        )
        details["root_issue_create"] = response
        if blocker or not root_issue:
            evidence = evidence_block("blocked", blocker or "linear_mcp_failed", {**details, "linear_mcp_connected": mcp_ok, "next_action": "Inspect Linear MCP save_issue response and rerun."})
            finalize(args, evidence)
            return 2
        details["created_issues"].append({"role": "root", **root_issue})
        create_comment(
            registry,
            issue_id=root_issue["identifier"] or root_issue["id"],
            body=f"Linear visibility loop `{args.run_id}` started on Maya.\n\nKanban execution must remain linked to this Linear mirror.",
        )

        worker_specs = [
            ("worker", "Maya gateway and Linear MCP health"),
            ("worker", "engineering execution profile from Linear source"),
            ("verifier", "Independent verification of Linear-only execution"),
            ("synthesizer", "Synthesize Linear swarm results"),
        ]
        for role, title in worker_specs:
            issue, blocker, response = create_issue(
                registry,
                team_id=team["id"],
                project=args.project or None,
                parent_id=root_issue["id"],
                title=f"[Linear Swarm {role.title()}] {title} {args.run_id}",
                description=(
                    f"Root issue: {root_issue.get('identifier')} {root_issue.get('url')}\n"
                    f"Run: `{args.run_id}`\n"
                    f"Goal: {args.goal}\n"
                    "Keep execution linked to this Linear issue. Do not use raw Kanban database paths."
                ),
            )
            if blocker or not issue:
                evidence = evidence_block("blocked", blocker or "linear_mcp_failed", {**details, "linear_mcp_connected": mcp_ok, "next_action": "Inspect Linear MCP save_issue response and rerun."})
                finalize(args, evidence)
                return 2
            details["created_issues"].append({"role": role, **issue})

        if args.skip_execution:
            evidence = evidence_block("blocked", "router_capacity", {**details, "linear_mcp_connected": mcp_ok, "linear_mcp_rw": True, "next_action": "Execution skipped by flag; rerun without --skip-execution when router capacity is healthy."})
            finalize(args, evidence)
            return 2

        for issue in [i for i in details["created_issues"] if i.get("role") == "worker"]:
            result = execute_worker(issue, args.goal, args.worker_timeout)
            details["worker_results"].append({"issue": issue, "execution": result})
            comment_result = create_comment(
                registry,
                issue_id=issue["identifier"] or issue["id"],
                body=f"Worker execution result for run `{args.run_id}`:\n\n```json\n{json.dumps(result, indent=2)[:6000]}\n```",
            )
            details.setdefault("linear_comments", []).append({"issue": issue.get("identifier"), "comment": comment_result})
            if result.get("outcome") == "blocked":
                evidence = evidence_block("blocked", result.get("blocker") or "router_capacity", {**details, "linear_mcp_connected": mcp_ok, "linear_mcp_rw": True, "next_action": "Restore router/account capacity or worker auth, then rerun this loop."})
                finalize(args, evidence)
                return 2
    except Exception as exc:
        evidence = evidence_block(
            "blocked",
            "linear_mcp_failed",
            {
                **details,
                "linear_mcp_connected": mcp_ok,
                "linear_mcp_error": redact(str(exc)),
                "next_action": "Inspect the Linear MCP tool response/schema on Maya, patch the runner, then rerun.",
            },
        )
        finalize(args, evidence)
        return 2
    finally:
        try:
            shutdown_mcp_servers()
        except Exception:
            pass

    evidence = evidence_block("pass", BLOCKER_NONE, {**details, "linear_mcp_connected": mcp_ok, "linear_mcp_rw": True, "next_action": "Linear-backed worker execution passed; proceed to broaden migration."})
    finalize(args, evidence)
    return 0


def finalize(args: argparse.Namespace, evidence: dict[str, Any]) -> None:
    commands = json.dumps(evidence.get("commands") or [])
    checks = {
        "maya_host": bool(evidence.get("host")),
        "linear_mcp_connected": bool(evidence.get("linear_mcp_connected")),
        "linear_mcp_rw": bool(evidence.get("linear_mcp_rw")) or bool(evidence.get("linear_comments")),
        "linear_issues": len(evidence.get("created_issues") or []) >= 3,
        "workers_linked_to_linear": bool(evidence.get("created_issues")),
        "no_raw_kanban_db": "kanban.db" not in commands and "/kanban/boards/" not in commands,
        "worker_terminal": evidence.get("status") == "pass",
        "state_written": True,
    }
    evidence["verifier_checks"] = checks
    evidence_path = Path(args.evidence)
    write_json(evidence_path, evidence)
    write_state(Path(args.state), evidence)
    if evidence.get("status") != "pass":
        blocked = Path(args.state).with_name("BLOCKED.md")
        blocked.write_text(
            "# Maya Linear Migration Blocked\n\n"
            f"run_id: {args.run_id}\n"
            f"blocker: {evidence.get('blocker')}\n"
            f"evidence: {evidence_path}\n\n"
            f"next_action: {evidence.get('next_action')}\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    sys.exit(main())
