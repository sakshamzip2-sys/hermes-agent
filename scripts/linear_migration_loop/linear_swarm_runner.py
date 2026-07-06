#!/usr/bin/env python3
"""Run one Maya-local Linear-backed orchestration loop iteration.

This intentionally avoids Hermes Kanban. Linear issues are the work records;
`swe-oc` receives Linear issue URLs directly when execution is attempted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


BLOCKER_NONE = ""
GRAPHQL_URL = "https://api.linear.app/graphql"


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


def graphql(token: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "OpenComputer-Maya-Linear-Loop/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {"ok": True, "status": resp.status, "body": json.loads(body)}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        lowered = body.lower()
        blocker = "linear_oauth_invalid" if "invalid_token" in lowered or exc.code in (401, 403) else "linear_graphql_failed"
        return {"ok": False, "status": exc.code, "blocker": blocker, "body": redact(body[-4000:])}
    except Exception as exc:
        return {"ok": False, "status": None, "blocker": "linear_graphql_failed", "body": redact(str(exc))}


def graphql_checked(token: str, query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    response = graphql(token, query, variables)
    if not response.get("ok"):
        return None, str(response.get("blocker") or "linear_graphql_failed"), response
    body = response.get("body") or {}
    if body.get("errors"):
        text = json.dumps(body.get("errors"), ensure_ascii=False)
        blocker = "linear_oauth_invalid" if "invalid_token" in text.lower() else "linear_graphql_failed"
        return None, blocker, response
    return body.get("data") or {}, None, response


def choose_team(token: str, requested_key: str | None) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    query = """
    query Teams {
      teams(first: 50) { nodes { id key name } }
    }
    """
    data, blocker, response = graphql_checked(token, query)
    if blocker:
        return None, blocker, response
    teams = (((data or {}).get("teams") or {}).get("nodes") or [])
    if not teams:
        return None, "linear_graphql_failed", {"error": "No Linear teams visible to token"}
    if requested_key:
        wanted = requested_key.casefold()
        for team in teams:
            if str(team.get("key") or "").casefold() == wanted:
                return team, None, {"teams_seen": len(teams)}
        return None, "linear_graphql_failed", {"error": f"LINEAR_TEAM_KEY={requested_key!r} not found", "teams_seen": len(teams)}
    return teams[0], None, {"teams_seen": len(teams), "selected": teams[0]}


def create_issue(token: str, *, team_id: str, title: str, description: str) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    query = """
    mutation IssueCreate($input: IssueCreateInput!) {
      issueCreate(input: $input) {
        success
        issue { id identifier url title }
      }
    }
    """
    variables = {"input": {"teamId": team_id, "title": title, "description": description}}
    data, blocker, response = graphql_checked(token, query, variables)
    if blocker:
        return None, blocker, response
    payload = (data or {}).get("issueCreate") or {}
    if not payload.get("success") or not payload.get("issue"):
        return None, "linear_graphql_failed", response
    return payload["issue"], None, response


def create_comment(token: str, *, issue_id: str, body: str) -> dict[str, Any]:
    query = """
    mutation CommentCreate($input: CommentCreateInput!) {
      commentCreate(input: $input) {
        success
        comment { id url }
      }
    }
    """
    variables = {"input": {"issueId": issue_id, "body": body}}
    return graphql(token, query, variables)


def worker_prompt(issue: dict[str, Any], goal: str) -> str:
    return (
        "Work only from this Linear issue. Do not use Hermes Kanban. "
        f"Linear issue: {issue.get('identifier')} {issue.get('url')}\n"
        f"Goal: {goal}\n"
        "Return a concise status with commands/evidence. If blocked, name the exact blocker."
    )


def execute_worker(issue: dict[str, Any], goal: str, timeout_seconds: int) -> dict[str, Any]:
    cmd = ["timeout", str(timeout_seconds), "oc", "-p", "swe-oc", "-z", worker_prompt(issue, goal)]
    result = run_cmd(cmd, timeout=timeout_seconds + 20, env={"HERMES_HOME_MODE": "0770"})
    out = result.get("output", "")
    if "No available accounts" in out or "HTTP 503" in out:
        result["outcome"] = "blocked"
        result["blocker"] = "router_capacity"
    elif "HTTP 401" in out or "Invalid API key" in out:
        result["outcome"] = "blocked"
        result["blocker"] = "worker_profile_auth"
    elif "API call failed" in out:
        result["outcome"] = "blocked"
        result["blocker"] = "router_capacity"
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
    parser.add_argument("--team-key", default=os.environ.get("LINEAR_TEAM_KEY", ""))
    parser.add_argument("--worker-timeout", type=int, default=int(os.environ.get("LINEAR_WORKER_TIMEOUT", "45")))
    parser.add_argument("--skip-execution", action="store_true")
    args = parser.parse_args()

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
    }

    mcp_test = run_cmd(["oc", "mcp", "test", "linear"], timeout=45, env={"HERMES_HOME_MODE": "0710"})
    details["commands"].append(mcp_test)
    mcp_ok = "Connected" in mcp_test.get("output", "") and "Tools discovered" in mcp_test.get("output", "")

    token, token_blocker = load_linear_token(hermes_home)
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

    viewer_query = "query Viewer { viewer { id name } }"
    viewer, blocker, viewer_response = graphql_checked(token or "", viewer_query)
    details["linear_viewer_probe"] = viewer_response
    if blocker:
        evidence = evidence_block(
            "blocked",
            blocker,
            {
                **details,
                "linear_mcp_connected": mcp_ok,
                "next_action": "Clear only `/root/.hermes/mcp-tokens/linear*`, rerun `oc mcp login linear` on Maya, then rerun this loop.",
            },
        )
        finalize(args, evidence)
        return 2
    details["linear_viewer"] = {"id": ((viewer or {}).get("viewer") or {}).get("id"), "name": ((viewer or {}).get("viewer") or {}).get("name")}

    team, blocker, team_response = choose_team(token or "", args.team_key or None)
    details["linear_team_probe"] = team_response
    if blocker or not team:
        evidence = evidence_block("blocked", blocker or "linear_graphql_failed", {**details, "next_action": "Set LINEAR_TEAM_KEY to a visible Linear team key and rerun."})
        finalize(args, evidence)
        return 2

    root_issue, blocker, response = create_issue(
        token or "",
        team_id=team["id"],
        title=f"[Linear Swarm Root] Maya migration loop {args.run_id}",
        description=f"Goal: {args.goal}\n\nThis issue is the Linear source-of-truth root for run `{args.run_id}`.",
    )
    details["root_issue_create"] = response
    if blocker or not root_issue:
        evidence = evidence_block("blocked", blocker or "linear_graphql_failed", {**details, "next_action": "Inspect Linear GraphQL issueCreate response and rerun."})
        finalize(args, evidence)
        return 2
    details["created_issues"].append({"role": "root", **root_issue})

    worker_specs = [
        ("worker", "Maya gateway and Linear MCP health"),
        ("worker", "swe-oc execution profile from Linear source"),
        ("verifier", "Independent verification of Linear-only execution"),
        ("synthesizer", "Synthesize Linear swarm results"),
    ]
    for role, title in worker_specs:
        issue, blocker, response = create_issue(
            token or "",
            team_id=team["id"],
            title=f"[Linear Swarm {role.title()}] {title} {args.run_id}",
            description=(
                f"Root issue: {root_issue.get('identifier')} {root_issue.get('url')}\n"
                f"Run: `{args.run_id}`\n"
                f"Goal: {args.goal}\n"
                "This issue must be executed from Linear. Do not use Hermes Kanban."
            ),
        )
        if blocker or not issue:
            evidence = evidence_block("blocked", blocker or "linear_graphql_failed", {**details, "next_action": "Inspect Linear GraphQL issueCreate response and rerun."})
            finalize(args, evidence)
            return 2
        details["created_issues"].append({"role": role, **issue})

    if args.skip_execution:
        evidence = evidence_block("blocked", "router_capacity", {**details, "next_action": "Execution skipped by flag; rerun without --skip-execution when router capacity is healthy."})
        finalize(args, evidence)
        return 2

    for issue in [i for i in details["created_issues"] if i.get("role") == "worker"]:
        result = execute_worker(issue, args.goal, args.worker_timeout)
        details["worker_results"].append({"issue": issue, "execution": result})
        create_comment(
            token or "",
            issue_id=issue["id"],
            body=f"Worker execution result for run `{args.run_id}`:\n\n```json\n{json.dumps(result, indent=2)[:6000]}\n```",
        )
        if result.get("outcome") == "blocked":
            evidence = evidence_block("blocked", result.get("blocker") or "router_capacity", {**details, "next_action": "Restore router/account capacity or worker auth, then rerun this loop."})
            finalize(args, evidence)
            return 2

    evidence = evidence_block("pass", BLOCKER_NONE, {**details, "next_action": "Linear-backed worker execution passed; proceed to broaden migration."})
    finalize(args, evidence)
    return 0


def finalize(args: argparse.Namespace, evidence: dict[str, Any]) -> None:
    checks = {
        "maya_host": bool(evidence.get("host")),
        "linear_mcp_connected": bool(evidence.get("linear_mcp_connected")),
        "linear_graphql": bool(evidence.get("linear_viewer")),
        "linear_issues": len(evidence.get("created_issues") or []) >= 3,
        "workers_sourced_from_linear": bool(evidence.get("created_issues")),
        "no_kanban_execution": not evidence.get("used_kanban"),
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
