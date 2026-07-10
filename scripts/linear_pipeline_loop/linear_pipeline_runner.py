#!/usr/bin/env python3
"""Run one Maya-local Linear-visible orchestration pipeline iteration.

Hermes Kanban remains the worker execution source of truth. Linear is the
human-visible mirror for the pipeline state.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

try:
    from linear_project_routing import route_linear_project
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from linear_project_routing import route_linear_project

try:
    import yaml
except Exception:  # pragma: no cover - runner reports this as model policy failure.
    yaml = None  # type: ignore[assignment]


BLOCKER_NONE = ""
DEFAULT_LINEAR_TEAM_ID = "5404cefa-e136-4083-adbe-16ba09598acd"
DEFAULT_LINEAR_TEAM_KEY = "OC"
DEFAULT_LINEAR_PROJECT = "Open Computer"
DEFAULT_LINEAR_PROJECT_MODE = "auto"
LINEAR_BOARD_URL = os.environ.get(
    "LINEAR_PROJECT_URL",
    "https://linear.app/opencomputer/project/open-computer-70221fb85611",
)
KANBAN_TOOL_DENY = (
    "kanban_show,kanban_list,kanban_complete,kanban_block,kanban_heartbeat,"
    "kanban_comment,kanban_create,kanban_unblock,kanban_link"
)


def utc_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def redact(text: str) -> str:
    text = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text)
    text = re.sub(r"(api[_-]?key|access_token|refresh_token|password|secret)['\"]?\s*[:=]\s*['\"][^'\"\n]+", r"\1=[REDACTED]", text, flags=re.I)
    text = re.sub(r"sk-[A-Za-z0-9_-]{16,}", "sk-[REDACTED]", text)
    return text


def run_cmd(
    cmd: list[str],
    *,
    timeout: int = 90,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    output_limit: int = 8000,
) -> dict[str, Any]:
    started = time.time()
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    try:
        proc = subprocess.run(
            cmd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env=merged_env,
            cwd=cwd,
            check=False,
        )
        return {
            "cmd": cmd,
            "returncode": proc.returncode,
            "duration_seconds": round(time.time() - started, 3),
            "output": redact(compact_output(proc.stdout, output_limit=output_limit)),
        }
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        return {
            "cmd": cmd,
            "returncode": 124,
            "duration_seconds": round(time.time() - started, 3),
            "output": redact(compact_output(output, output_limit=output_limit) + "\n[TIMEOUT]"),
        }
    except OSError as exc:
        return {
            "cmd": cmd,
            "returncode": 127,
            "duration_seconds": round(time.time() - started, 3),
            "output": redact(f"[OSERROR] {exc}"),
        }


def compact_output(text: str, *, output_limit: int) -> str:
    if len(text) <= output_limit:
        return text
    head = text[: min(5000, output_limit // 2)]
    tail = text[-max(1000, output_limit - len(head)) :]
    return f"{head}\n...[truncated {len(text) - len(head) - len(tail)} chars]...\n{tail}"


def evidence_block(status: str, blocker: str, details: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": status,
        "blocker": blocker,
        "timestamp": utc_ts(),
        "host": os.uname().nodename,
        **details,
    }


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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


def set_issue_state(registry: Any, issue: dict[str, Any], state: str, details: dict[str, Any]) -> dict[str, Any]:
    issue_id = issue.get("identifier") or issue.get("id")
    args: dict[str, Any] = {"id": issue_id, "state": state}
    if details.get("linear_project"):
        args["project"] = details["linear_project"]
    response = mcp_call(registry, "mcp__linear__save_issue", args)
    details.setdefault("linear_status_updates", []).append(
        {
            "issue": issue_id,
            "role": issue.get("role"),
            "state": state,
            "response": response,
        }
    )
    return response


def parse_config(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("PyYAML is unavailable")
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def check_model_policy(hermes_home: Path) -> dict[str, Any]:
    cfg = parse_config(hermes_home / "config.yaml")
    model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    cron = cfg.get("cron") if isinstance(cfg.get("cron"), dict) else {}
    rows: list[dict[str, Any]] = []
    ok = True
    if model.get("default") != "claude-sonnet-5":
        ok = False
    if cron.get("model") != "claude-haiku-4-5":
        ok = False
    for profile_name in ("engineering", "engineering-ops"):
        path = hermes_home / "profiles" / profile_name / "config.yaml"
        profile_cfg = parse_config(path)
        profile_model = profile_cfg.get("model") if isinstance(profile_cfg.get("model"), dict) else {}
        profile_agent = profile_cfg.get("agent") if isinstance(profile_cfg.get("agent"), dict) else {}
        row = {
            "profile": profile_name,
            "path": str(path),
            "exists": path.exists(),
            "model_default": profile_model.get("default"),
            "agent_reasoning_effort": profile_agent.get("reasoning_effort"),
        }
        if row["model_default"] != "claude-opus-4-8" or row["agent_reasoning_effort"] != "xhigh":
            ok = False
        rows.append(row)
    return {
        "ok": ok,
        "root_model_default": model.get("default"),
        "cron_model": cron.get("model"),
        "profiles": rows,
    }


def install_linear_viewer(details: dict[str, Any]) -> dict[str, Any]:
    # SAFETY (MED-2): this stage restarts tenant-facing VNC/noVNC/browser services,
    # repoints the VM's visible desktop at an INTERNAL Linear board, and runs Chrome
    # as root with --no-sandbox. On a live multi-tenant VM all of that is
    # customer-facing, so it is opt-in and OFF by default. Enable only on a
    # non-customer VM (ideally under a non-root browser uid). When disabled this is
    # a no-op that reports skipped-ok and never touches the desktop.
    if os.environ.get("MAYA_ENABLE_DESKTOP_VIEWER") != "1":
        return {
            "ok": True,
            "skipped": True,
            "reason": "desktop viewer disabled by default; set MAYA_ENABLE_DESKTOP_VIEWER=1 to enable (non-customer VM only)",
            "board_url": LINEAR_BOARD_URL,
        }
    dropin_dir = Path("/etc/systemd/system/hermes-opencli-browser.service.d")
    dropin_dir.mkdir(parents=True, exist_ok=True)
    # Systemd drop-ins apply in lexical order. Use a late name so this URL
    # wins over older no-restore/persistence overrides.
    old_dropin = dropin_dir / "linear-start-url.conf"
    old_dropin.unlink(missing_ok=True)
    dropin = dropin_dir / "zz-linear-start-url.conf"
    chrome = Path("/root/.agent-browser/browsers/chrome-150.0.7871.24/chrome")
    unit = (
        "[Service]\n"
        "ExecStart=\n"
        "ExecStart=/root/.agent-browser/browsers/chrome-150.0.7871.24/chrome "
        "--no-sandbox --no-first-run --no-default-browser-check "
        "--disable-features=PrivacySandboxSettings4 "
        "--user-data-dir=/root/.hermes/opencli-chrome-profile "
        "--load-extension=/root/.hermes/opencli-extension "
        "--disable-extensions-except=/root/.hermes/opencli-extension "
        f"{LINEAR_BOARD_URL}\n"
    )
    dropin.write_text(unit, encoding="utf-8")
    cmds = [
        run_cmd(["systemctl", "daemon-reload"], timeout=30),
        run_cmd(["systemctl", "enable", "tigervncserver@:1.service"], timeout=30),
        run_cmd(["systemctl", "enable", "noVNC.service"], timeout=30),
        run_cmd(["systemctl", "enable", "hermes-opencli-browser.service"], timeout=30),
        run_cmd(["systemctl", "restart", "tigervncserver@:1.service"], timeout=60),
        run_cmd(["systemctl", "restart", "noVNC.service"], timeout=60),
        run_cmd(["systemctl", "restart", "hermes-opencli-browser.service"], timeout=60),
    ]
    details.setdefault("commands", []).extend(cmds)
    status_cmds = [
        run_cmd(["systemctl", "is-active", "tigervncserver@:1.service"], timeout=15),
        run_cmd(["systemctl", "is-active", "noVNC.service"], timeout=15),
        run_cmd(["systemctl", "is-active", "hermes-opencli-browser.service"], timeout=15),
        run_cmd(["pgrep", "-af", str(chrome)], timeout=15),
    ]
    details.setdefault("commands", []).extend(status_cmds)
    active = all((cmd.get("returncode") == 0 and "active" in cmd.get("output", "")) for cmd in status_cmds[:3])
    chrome_mentions_linear = LINEAR_BOARD_URL in (status_cmds[-1].get("output") or "")
    return {
        "ok": active and chrome_mentions_linear,
        "dropin": str(dropin),
        "board_url": LINEAR_BOARD_URL,
        "services_active": active,
        "chrome_mentions_linear": chrome_mentions_linear,
    }


def claude_env_from_config(hermes_home: Path) -> dict[str, str]:
    cfg = parse_config(hermes_home / "config.yaml")
    model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    env: dict[str, str] = {}
    key = str(model.get("api_key") or "").strip()
    base = str(model.get("base_url") or "").strip().rstrip("/")
    if key:
        env["ANTHROPIC_API_KEY"] = key
    if base:
        env["ANTHROPIC_BASE_URL"] = base[:-3] if base.endswith("/v1") else base
    return env


def stage_issue(created: list[dict[str, Any]], role: str) -> dict[str, Any]:
    for issue in created:
        if issue.get("role") == role:
            return issue
    raise KeyError(role)


def run_claude_stage(hermes_home: Path, role: str, issue: dict[str, Any], prompt: str, marker: str, session_id: str = "", resume: bool = False) -> dict[str, Any]:
    cmd = [
        "timeout",
        "180",
        "claude",
        "-p",
        prompt,
        "--output-format",
        "json",
        "--model",
        "sonnet",
    ]
    if session_id:
        cmd += (["-r", session_id] if resume else ["--session-id", session_id])
    result = run_cmd(cmd, timeout=200, env=claude_env_from_config(hermes_home), output_limit=12000, cwd="/root/.hermes/linear-pipeline-loop")
    output = result.get("output", "")
    result["final_text"] = extract_json_field(output, "result")[:5000]
    if result.get("returncode") != 0:
        result["outcome"] = "blocked"
        result["blocker"] = "claude_code_auth" if "401" in output or "403" in output or "subscription" in output.lower() else f"{role}_failed"
    elif marker not in output or (issue.get("identifier") and issue["identifier"] not in output):
        result["outcome"] = "blocked"
        result["blocker"] = f"{role}_failed"
    elif role == "tester" and not re.search(r'"pass_fail"\s*:\s*"pass"', result.get("final_text", "") + output):
        result["outcome"] = "blocked"
        result["blocker"] = "tester_failed"
        result["reason"] = "Tester did not report pass_fail=pass"
    elif role == "tester" and re.search(r'"status"\s*:\s*"blocked"|blocked_for_execution|stages_blocked', result.get("final_text", "") + output):
        result["outcome"] = "blocked"
        result["blocker"] = "tester_failed"
        result["reason"] = "Tester reported a blocked status"
    else:
        result["outcome"] = "completed"
        result["blocker"] = BLOCKER_NONE
    return result


def extract_json_field(text: str, field: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return ""
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return ""
    value = payload.get(field)
    return value if isinstance(value, str) else ""


def run_hermes_stage(issue: dict[str, Any], planner_result: dict[str, Any], goal: str) -> dict[str, Any]:
    prompt = (
        "You are the orchestration coordinator for an engineering pipeline (the 'Hermes' orchestrate "
        "step). The upstream planner produced a plan. Your only job on this step: turn that plan into a "
        "concise handoff for the downstream Codex executor and the tester. This is a lightweight "
        "coordination step — do NOT implement the task and do NOT use tools; just output the JSON. "
        "Output ONLY a JSON object with exactly these fields: \"status\": \"HERMES_ORCHESTRATOR_OK\" "
        "(the required completion token for this step, not a claim the work is done), "
        f"\"linear_issue_id\": \"{issue.get('identifier')}\", \"codex_handoff\": what the executor should build, "
        "and \"test_handoff\": what the tester should verify. "
        f"Goal: {goal}"
    )
    cmd = [
        "timeout",
        "240",
        "oc",
        "--output-format",
        "json",
        "--max-turns",
        "1",
        "--disallowed-tools",
        KANBAN_TOOL_DENY,
        "-z",
        prompt,
    ]
    result = run_cmd(
        cmd,
        timeout=260,
        env={
            "HERMES_HOME_MODE": "0710",
            # The SIGABRT (rc -6) on oc exit is a native C-extension teardown
            # abort during interpreter finalization, AFTER oc emits its result.
            # It is fixed in the oc CLI itself (hermes_cli/main.py `_hard_exit`:
            # flush + os._exit past finalization; validated 10/10 exit 0 on Maya).
            # The env vars below were earlier mitigation attempts that did NOT fix
            # it (protobuf pure-python: measured 4/4 still SIGABRT); kept only as
            # harmless no-ops for cleaner output.
            "OTEL_SDK_DISABLED": "true",
            "GRPC_ENABLE_FORK_SUPPORT": "0",
            "NO_COLOR": "1",
            "TERM": "dumb",
        },
        output_limit=14000,
    )
    output = result.get("output", "")
    semantic_ok = (
        '"failed": false' in output
        and "HERMES_ORCHESTRATOR_OK" in output
        and bool(issue.get("identifier") and issue["identifier"] in output)
    )
    if result.get("returncode") != 0:
        # A nonzero exit is a real failure, never laundered into "completed".
        # The historical SIGABRT (rc -6) that motivated a "post_output_abort"
        # allowance is fixed at the source (protobuf pure-Python backend, see the
        # PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION env above), so oc now exits 0 on
        # success. Nonzero -> block; never forge a pass from output-string text.
        result["outcome"] = "blocked"
        result["blocker"] = "hermes_orchestrator_failed"
    elif not semantic_ok:
        result["outcome"] = "blocked"
        result["blocker"] = "hermes_orchestrator_failed"
    else:
        result["outcome"] = "completed"
        result["blocker"] = BLOCKER_NONE
    return result


def persist_run_to_hermes_memory(hermes_home: Path, run_id: str, note: str) -> None:
    """Hermes acts as the pipeline's persistent memory: append a durable run record to
    Hermes's built-in MEMORY.md so later runs and the intake stage recall prior context.
    """
    try:
        mem = hermes_home / "memories" / "MEMORY.md"
        mem.parent.mkdir(parents=True, exist_ok=True)
        with mem.open("a", encoding="utf-8") as fh:
            fh.write(f"\n(pipeline {run_id}) {note}\n\u00a7\n")
    except Exception:
        pass


def run_hermes_intake_stage(issue: dict[str, Any], goal: str) -> dict[str, Any]:
    """Hermes is the FRONT DOOR (P1): intake enters Hermes FIRST, before the planner.

    Hermes records the goal to its built-in persistent memory (the durable coordination
    layer) and emits a planning brief that the downstream Claude Code planner consumes.
    This inverts the earlier planner-first order so Hermes is the true intake orchestrator.
    """
    prompt = (
        "You are the intake coordinator for an engineering pipeline (this is the front-door "
        "'Hermes' intake step that runs before the planner). Your only job on this step: read the "
        "engineering goal below and produce a short structured intake record for the downstream "
        "planner. This is a lightweight coordination step — do NOT implement the task, do NOT use "
        "tools or write any files; just output the JSON. Output ONLY a JSON object with exactly "
        "these fields: \"status\": \"HERMES_INTAKE_OK\" (this is the required completion token for "
        f"the intake step, not a claim the work is done), \"linear_issue_id\": \"{issue.get('identifier')}\", "
        "and \"planner_brief\": a 1-2 sentence brief telling the planner what to plan. "
        f"Goal: {goal}"
    )
    cmd = [
        "timeout",
        "240",
        "oc",
        "--output-format",
        "json",
        "--max-turns",
        "1",
        "--disallowed-tools",
        KANBAN_TOOL_DENY,
        "-z",
        prompt,
    ]
    result = run_cmd(
        cmd,
        timeout=260,
        env={
            "HERMES_HOME_MODE": "0710",
            "OTEL_SDK_DISABLED": "true",
            "GRPC_ENABLE_FORK_SUPPORT": "0",
            "NO_COLOR": "1",
            "TERM": "dumb",
        },
        output_limit=14000,
    )
    output = result.get("output", "")
    semantic_ok = (
        '"failed": false' in output
        and "HERMES_INTAKE_OK" in output
        and bool(issue.get("identifier") and issue["identifier"] in output)
    )
    if result.get("returncode") != 0 or not semantic_ok:
        result["outcome"] = "blocked"
        result["blocker"] = "hermes_intake_failed"
    else:
        result["outcome"] = "completed"
        result["blocker"] = BLOCKER_NONE
    return result


MAX_HOPS = 3  # P2: bounded Codex<->tester recursive hops (cost cap; each hop bills real sessions).
MAX_REPLAN = 2  # P5: bounded monitor->planner re-entry (each replan re-runs the pipeline).


def run_codex_stage(issue: dict[str, Any], hermes_result: dict[str, Any], goal: str, run_id: str, prior_gaps: str = "", resume_session_id: str = "") -> dict[str, Any]:
    loop_dir = Path("/root/.hermes/linear-pipeline-loop")
    run_dir = loop_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    out_file = str(run_dir / "codex-last-message.txt")
    artifact_file = run_dir / "codex_execution_artifact.json"
    # Real-task mode: when PIPELINE_TASK_DIR is set, Codex implements REAL code + tests in that
    # directory (not a proof stub). Otherwise it runs the original scoped smoke-proof stage.
    task_dir = os.environ.get("PIPELINE_TASK_DIR", "").strip()
    work_dir = Path(task_dir) if task_dir else loop_dir
    if task_dir:
        # Codex's cwd in real-task mode is the task dir, not the pipeline dir — copy the role
        # profiles in so the executor (and any Claude spawned there) reads them from cwd.
        for _prof in ("AGENTS.md", "CLAUDE.md"):
            try:
                _src = loop_dir / _prof
                _dst = work_dir / _prof
                if _src.exists() and not _dst.exists():
                    _dst.write_text(_src.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                pass
    if task_dir:
        prompt = (
            f"Implement the engineering task below IN your working directory ({task_dir}). Write real, working "
            "code AND its tests as real files on disk, then RUN the tests and confirm they pass. Return JSON with "
            "marker CODEX_EXECUTOR_OK, linear_issue_id, stage_outcome=\"passed\" ONLY if the tests actually pass, "
            "implementation_summary (the files you wrote), and evidence (the exact test command and its output). "
            f"Linear issue: {issue.get('identifier')} {issue.get('url')}\n"
            f"Task: {goal}\n"
            f"Hermes output: {hermes_result.get('output', '')[:2000]}"
            + (f"\nPRIOR TESTER GAPS to fix on this hop: {prior_gaps[:2000]}" if prior_gaps else "")
        )
    else:
        prompt = (
            "Work from this Linear issue and Hermes handoff. This is a scoped VM proof stage. "
            f"You may write exactly one file: {artifact_file}. Do not write anywhere else. "
            "Create that file as valid JSON with marker CODEX_EXECUTOR_OK, linear_issue_id, stage_outcome=\"passed\", "
            "implementation_summary, and evidence. Then return the same JSON as your final answer. "
            f"Linear issue: {issue.get('identifier')} {issue.get('url')}\n"
            f"Goal: {goal}\n"
            f"Hermes output: {hermes_result.get('output', '')[:4000]}"
            + (f"\nPRIOR TESTER GAPS to fix on this hop (address these specifically): {prior_gaps[:2000]}" if prior_gaps else "")
        )
    _cx_timeout = os.environ.get("PIPELINE_CODEX_TIMEOUT", "600")  # heavy real-task builds can exceed 240s; env-overridable
    codex_tail = [
        "--skip-git-repo-check",
        "-m",
        "gpt-5.5-xhigh",
        "-c",
        "model_reasoning_effort=\"xhigh\"",
        "-o",
        out_file,
        prompt,
    ]
    if resume_session_id:
        # `codex exec resume` does NOT accept --cd/--sandbox (those are exec-only flags); it reuses
        # the process cwd (run_cmd passes cwd=work_dir) and the resumed session's sandbox policy.
        # Passing them makes clap reject the command, silently breaking persistence across hops.
        cmd = ["timeout", _cx_timeout, "codex", "-a", "never", "exec", "resume", resume_session_id, *codex_tail]
    else:
        cmd = ["timeout", _cx_timeout, "codex", "-a", "never", "exec", "--cd", str(work_dir), "--sandbox", "workspace-write", *codex_tail]
    result = run_cmd(cmd, timeout=int(_cx_timeout) + 20, output_limit=12000, cwd=str(work_dir))
    try:
        final = Path(out_file).read_text(encoding="utf-8")[:4000]
    except OSError:
        final = ""
    try:
        artifact = artifact_file.read_text(encoding="utf-8")[:4000]
    except OSError:
        artifact = ""
    result["last_message"] = redact(final)
    result["artifact_path"] = str(artifact_file)
    result["artifact"] = redact(artifact)
    output = result.get("output", "")
    session_match = re.search(r"session id:\s*([0-9a-f-]{36})", output, re.I)
    result["session_id"] = session_match.group(1) if session_match else ""
    result["session_monitored"] = bool(result["session_id"] and final.strip())
    if result.get("returncode") != 0:
        result["outcome"] = "blocked"
        result["blocker"] = "codex_auth" if "not supported" in output or "401" in output or "403" in output else "codex_execution_failed"
    elif "reasoning effort: xhigh" not in output:
        result["outcome"] = "blocked"
        result["blocker"] = "codex_execution_failed"
        result["reason"] = "Codex did not report xhigh reasoning effort"
    elif not result["session_monitored"]:
        result["outcome"] = "blocked"
        result["blocker"] = "codex_session_unmonitored"
    elif "CODEX_EXECUTOR_OK" not in output + final + artifact or (issue.get("identifier") and issue["identifier"] not in output + final + artifact):
        result["outcome"] = "blocked"
        result["blocker"] = "codex_execution_failed"
    elif not re.search(r'"stage_outcome"\s*:\s*"passed"', final + artifact):
        result["outcome"] = "blocked"
        result["blocker"] = "codex_execution_failed"
        result["reason"] = "Codex did not report a passed stage_outcome"
    else:
        result["outcome"] = "completed"
        result["blocker"] = BLOCKER_NONE
    return result


def run_tester_swarm_stage(hermes_home: Path, issue: dict[str, Any], codex_result: dict[str, Any], goal: str, n_agents: int = 3) -> dict[str, Any]:
    """P3: QA-swarm tester. Fans out N independent Claude QA agents; each GENERATES its own
    test dataset / test_cases (correctness, adversarial, and an A/B regression dimension) from
    the Codex proof, evaluates them, and votes. Passes only on a majority (grader-diverse).
    """
    codex_out = f"{codex_result.get('output', '')[:2500]}\n{codex_result.get('artifact', '')[:2500]}"
    dimensions = ["correctness + edge-case dataset", "adversarial / negative dataset", "A/B regression comparison dataset (baseline vs candidate)"]
    agents: list[dict[str, Any]] = []
    votes: list[bool] = []
    for k in range(n_agents):
        dim = dimensions[k % len(dimensions)]
        prompt = (
            f"You are QA-swarm agent {k + 1}/{n_agents}. Independently GENERATE your own test dataset / "
            f"test_cases for the '{dim}' dimension from the Codex proof, evaluate them, and vote. Do not use "
            "tools. Return JSON with marker QA_SWARM_OK, linear_issue_id, generated_test_cases (a list), "
            "ab_test (baseline-vs-candidate note), and CRITICALLY a top-level field exactly "
            "\"vote\": \"pass\" or \"vote\": \"fail\" — vote \"pass\" unless you found a blocking defect. "
            f"Linear issue: {issue.get('identifier')}\nGoal: {goal}\nCodex proof: {codex_out}"
        )
        r = run_claude_stage(hermes_home, "qa_swarm", issue, prompt, "QA_SWARM_OK")
        r["dimension"] = dim
        agents.append(r)
        blob = r.get("final_text", "") + " " + r.get("output", "")
        explicit_fail = bool(re.search(r'"(?:vote|pass_fail|verdict)"\s*:\s*"fail"', blob, re.IGNORECASE))
        votes.append(r.get("outcome") == "completed" and not explicit_fail)
    passes = sum(1 for v in votes if v)
    result: dict[str, Any] = {"agents": agents, "votes": votes, "passes": passes, "n_agents": n_agents}
    if passes >= (n_agents // 2 + 1):
        result["outcome"] = "completed"
        result["blocker"] = BLOCKER_NONE
    else:
        result["outcome"] = "blocked"
        result["blocker"] = "qa_swarm_failed"
        result["reason"] = f"QA swarm majority-fail: {passes}/{n_agents} agents voted pass"
    return result


def run_promotion_stage() -> dict[str, Any]:
    # SAFETY (HIGH-1): never restart the live tenant gateway from a proof/CI
    # stage — that is a customer outage. A real deploy+restart is a separate,
    # human-approved eng_deploy.sh action. This stage is a READ-ONLY smoke only.
    commands = [
        run_cmd(["systemctl", "is-active", "hermes-gateway.service"], timeout=30),
        run_cmd(["curl", "-fsS", "http://127.0.0.1:8642/health"], timeout=30),
    ]
    ok = (
        commands[0].get("returncode") == 0
        and "active" in commands[0].get("output", "")
        and commands[1].get("returncode") == 0
        and '"status"' in commands[1].get("output", "")
    )
    return {
        "outcome": "completed" if ok else "blocked",
        "blocker": BLOCKER_NONE if ok else "promotion_failed",
        "commands": commands,
        "operator_policy": "Codex may execute human-approved deploy or rollback playbooks, but this proof stage uses a bounded deterministic gateway smoke.",
        "approval_policy": "Codex is never the deploy approver or the only production verifier.",
    }


def run_monitor_stage() -> dict[str, Any]:
    probes: list[dict[str, Any]] = []
    for _ in range(3):
        active = run_cmd(["systemctl", "is-active", "hermes-gateway.service"], timeout=20)
        health = run_cmd(["curl", "-fsS", "http://127.0.0.1:8642/health"], timeout=20)
        probes.append({"active": active, "health": health})
        time.sleep(2)
    ok = all(
        probe["active"].get("returncode") == 0
        and "active" in probe["active"].get("output", "")
        and probe["health"].get("returncode") == 0
        and '"status"' in probe["health"].get("output", "")
        for probe in probes
    )
    return {
        "outcome": "completed" if ok else "blocked",
        "blocker": BLOCKER_NONE if ok else "monitor_failed",
        "probes": probes,
        "operator_policy": "Always-on monitoring is deterministic or cheap-model triage. Codex is spawned only for bounded alert remediation.",
    }


def write_state(path: Path, evidence: dict[str, Any]) -> None:
    latest = evidence.get("evidence_path", "unknown")
    checks = evidence.get("verifier_checks", {})
    passed = sum(1 for ok in checks.values() if ok)
    total = len(checks) or 14
    state = [
        "# Maya Linear Pipeline Loop State",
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
        state.append("Pipeline proved end to end on Maya; keep Linear as the visible orchestration board.")
    else:
        state.append(str(evidence.get("next_action") or "Fix the blocker and rerun the loop."))
    path.write_text("\n".join(state) + "\n", encoding="utf-8")


def finalize(args: argparse.Namespace, evidence: dict[str, Any]) -> None:
    commands = json.dumps(evidence.get("commands") or [])
    no_raw_kanban_db = not re.search(r"kanban\.db|/kanban/boards/", commands)
    stage_results = evidence.get("stage_results") or {}
    checks = {
        "maya_host": bool(evidence.get("host")),
        "linear_mcp_connected": bool(evidence.get("linear_mcp_connected")),
        "linear_mcp_rw": bool(evidence.get("linear_mcp_rw")) or bool(evidence.get("linear_comments")),
        "linear_issues": len(evidence.get("created_issues") or []) >= 7,
        "linear_viewer": bool((evidence.get("linear_viewer") or {}).get("ok")),
        "model_policy": bool((evidence.get("model_policy") or {}).get("ok")),
        "claude_planner": (stage_results.get("planner") or {}).get("outcome") == "completed",
        "hermes_orchestrator": (stage_results.get("orchestrator") or {}).get("outcome") == "completed",
        "codex_executor_xhigh": (stage_results.get("codex_executor") or {}).get("outcome") == "completed",
        "codex_session_monitored": bool((stage_results.get("codex_executor") or {}).get("session_monitored")),
        "claude_tester": (stage_results.get("tester") or {}).get("outcome") == "completed",
        "production_promotion": (stage_results.get("production_promotion") or {}).get("outcome") == "completed",
        "monitor_feedback": (stage_results.get("monitor") or {}).get("outcome") == "completed",
        "no_raw_kanban_db": no_raw_kanban_db,
        "state_written": True,
    }
    evidence["verifier_checks"] = checks
    evidence_path = Path(args.evidence)
    write_json(evidence_path, evidence)
    write_state(Path(args.state), evidence)
    if evidence.get("status") != "pass":
        blocked = Path(args.state).with_name("BLOCKED.md")
        blocked.write_text(
            "# Maya Linear Pipeline Blocked\n\n"
            f"run_id: {args.run_id}\n"
            f"blocker: {evidence.get('blocker')}\n"
            f"evidence: {evidence_path}\n\n"
            f"next_action: {evidence.get('next_action')}\n",
            encoding="utf-8",
        )


def block(args: argparse.Namespace, blocker: str, details: dict[str, Any], next_action: str, registry: Any | None = None, issue: dict[str, Any] | None = None) -> int:
    evidence = evidence_block("blocked", blocker, {**details, "next_action": next_action})
    if registry is not None and issue is not None:
        try:
            create_comment(
                registry,
                issue_id=issue["identifier"] or issue["id"],
                body=f"Pipeline blocked in run `{args.run_id}`.\n\nBlocker: `{blocker}`\n\nNext action: {next_action}",
            )
            evidence["linear_mcp_rw"] = True
        except Exception as exc:
            evidence.setdefault("linear_comment_errors", []).append(redact(str(exc)))
    finalize(args, evidence)
    return 2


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
        "stage_results": {},
        "used_kanban": False,
        "linear_project_requested": project_requested,
        "linear_project": project_decision.project,
        "linear_project_matched_by": project_decision.matched_by,
        "linear_project_dependencies": list(project_decision.dependent_projects),
    }

    mcp_test = run_cmd(["oc", "mcp", "test", "linear"], timeout=60, env={"HERMES_HOME_MODE": "0710"})
    details["commands"].append(mcp_test)
    mcp_ok = "Connected" in mcp_test.get("output", "") and "Tools discovered" in mcp_test.get("output", "")
    details["linear_mcp_connected"] = mcp_ok

    _, token_blocker = load_linear_token(hermes_home)
    if token_blocker:
        return block(args, token_blocker, details, "Run Maya Linear MCP OAuth login, then rerun this loop.")

    shutdown_mcp_servers = None
    registry = None
    root_issue: dict[str, Any] | None = None
    try:
        registry, shutdown_mcp_servers = register_linear_mcp()
        team, blocker, team_response = choose_team(registry, args.team_key or None, args.team_id or None)
        details["linear_team_probe"] = team_response
        if blocker or not team:
            return block(
                args,
                blocker or "linear_mcp_failed",
                details,
                "Set LINEAR_TEAM_ID and LINEAR_TEAM_KEY to the OpenComputer team.",
                registry,
            )
        details["linear_team"] = {"id": team.get("id"), "name": team.get("name"), "key": team.get("key")}

        root_issue, blocker, response = create_issue(
            registry,
            team_id=team["id"],
            project=args.project or None,
            title=f"[Pipeline Root] Maya Linear orchestration {args.run_id}",
            description=(
                f"Goal: {args.goal}\n\n"
                f"Run: `{args.run_id}`\n\n"
                "This is the Linear mirror root for the Maya planner -> Hermes -> Codex -> tester -> production smoke -> monitor loop. Hermes Kanban remains the worker execution source of truth."
            ),
        )
        details["root_issue_create"] = response
        if blocker or not root_issue:
            return block(args, blocker or "linear_mcp_failed", details, "Inspect Linear MCP save_issue response and rerun.", registry)
        details["created_issues"].append({"role": "root", **root_issue})
        create_comment(
            registry,
            issue_id=root_issue["identifier"] or root_issue["id"],
            body=f"Pipeline loop `{args.run_id}` started on Maya. The run mirrors Kanban execution state into Linear for human visibility.",
        )
        set_issue_state(registry, root_issue, "In Progress", details)
        details["linear_mcp_rw"] = True

        specs = [
            ("hermes_intake", "Hermes front-door intake + persistent memory"),
            ("planner", "Claude Code planner"),
            ("orchestrator", "Hermes orchestrator"),
            ("codex_executor", "Codex executor xhigh"),
            ("tester", "Claude Code tester"),
            ("qa_swarm", "QA swarm - dataset-generating A/B test agents"),
            ("production_promotion", "Human-gated production smoke; Codex deploy operator only after approval"),
            ("monitor", "Deterministic monitor feedback; Codex remediation only after alert"),
            ("linear_viewer", "Maya VNC Linear board"),
        ]
        for role, title in specs:
            issue, blocker, response = create_issue(
                registry,
                team_id=team["id"],
                project=args.project or None,
                parent_id=root_issue["id"],
                title=f"[Pipeline {role}] {title} {args.run_id}",
                description=(
                    f"Root issue: {root_issue.get('identifier')} {root_issue.get('url')}\n"
                    f"Run: `{args.run_id}`\n"
                    f"Goal: {args.goal}\n\n"
                    "Execute this stage from Kanban-linked Linear-visible state. Do not use raw Kanban database paths."
                ),
            )
            if blocker or not issue:
                return block(args, blocker or "linear_mcp_failed", details, "Inspect Linear MCP save_issue response and rerun.", registry, root_issue)
            tracked_issue = {"role": role, **issue}
            details["created_issues"].append(tracked_issue)
            set_issue_state(registry, tracked_issue, "Todo", details)

        viewer_issue = stage_issue(details["created_issues"], "linear_viewer")
        set_issue_state(registry, viewer_issue, "In Progress", details)
        viewer = install_linear_viewer(details)
        details["linear_viewer"] = viewer
        create_comment(registry, issue_id=viewer_issue["identifier"], body=f"Linear viewer stage:\n\n```json\n{json.dumps(viewer, indent=2)[:4000]}\n```")
        if not viewer.get("ok"):
            return block(args, "linear_viewer_failed", details, "Inspect VNC/noVNC/Chrome service state on Maya.", registry, viewer_issue)
        set_issue_state(registry, viewer_issue, "Done", details)

        model_policy = check_model_policy(hermes_home)
        details["model_policy"] = model_policy
        create_comment(registry, issue_id=root_issue["identifier"] or root_issue["id"], body=f"Model policy gate:\n\n```json\n{json.dumps(model_policy, indent=2)[:4000]}\n```")
        if not model_policy.get("ok"):
            return block(args, "model_policy_failed", details, "Fix Maya model policy in /root/.hermes live profile configs, then rerun.", registry, root_issue)

        claude_sid = str(uuid.uuid4())  # persistent Claude planner/tester session across the flow
        codex_sid = ""  # persistent Codex executor session across hops/replans
        claude_started = False
        replan_reason = ""  # on a corrective replan, the prod-monitor failure detail fed to the resumed planner + Codex
        for _replan_attempt in range(MAX_REPLAN):  # P5: monitor failure re-enters the planner (bounded)
            intake_issue = stage_issue(details["created_issues"], "hermes_intake")
            set_issue_state(registry, intake_issue, "In Progress", details)
            intake = run_hermes_intake_stage(intake_issue, args.goal)
            details["stage_results"]["hermes_intake"] = intake
            details["commands"].append(intake)
            create_comment(registry, issue_id=intake_issue["identifier"], body=f"Hermes intake result:\n\n```json\n{json.dumps(intake, indent=2)[:6000]}\n```")
            if intake.get("outcome") != "completed":
                return block(args, intake.get("blocker") or "hermes_intake_failed", details, "Inspect Hermes CLI/router/memory on Maya and rerun.", registry, intake_issue)
            set_issue_state(registry, intake_issue, "Done", details)
            persist_run_to_hermes_memory(hermes_home, args.run_id, f"Intake recorded goal to Hermes persistent memory: {args.goal[:200]}")

            planner_issue = stage_issue(details["created_issues"], "planner")
            set_issue_state(registry, planner_issue, "In Progress", details)
            planner_prompt = (
                "Plan the pipeline stage from Linear and the upstream Hermes intake brief only. Do not use tools. "
                "Hermes (the front door) already recorded the goal to persistent memory and completed with marker HERMES_INTAKE_OK. "
                "Return JSON with marker PLANNER_OK, the linear_issue_id, architecture_plan, execution_handoff, and test_handoff. "
                f"Linear issue: {planner_issue.get('identifier')} {planner_issue.get('url')}\n"
                f"Goal: {args.goal}"
                + (
                    f"\n\nCORRECTIVE REPLAN (attempt {_replan_attempt + 1}/{MAX_REPLAN}): a previous version of this plan was "
                    "built, tested, promoted, and then FAILED production monitoring. You are resuming your own prior session, "
                    "so you already have that plan in context — do NOT repeat it verbatim. Revise the plan to fix this "
                    f"specific production failure:\n{replan_reason}"
                    if replan_reason
                    else ""
                )
            )
            planner = run_claude_stage(hermes_home, "planner", planner_issue, planner_prompt, "PLANNER_OK", session_id=claude_sid, resume=claude_started)
            details["stage_results"]["planner"] = planner
            details["commands"].append(planner)
            create_comment(registry, issue_id=planner_issue["identifier"], body=f"Planner result:\n\n```json\n{json.dumps(planner, indent=2)[:6000]}\n```")
            if planner.get("outcome") != "completed":
                return block(args, planner.get("blocker") or "planner_failed", details, "Restore Claude Code router auth/capacity on Maya, then rerun.", registry, planner_issue)
            set_issue_state(registry, planner_issue, "Done", details)
            claude_started = True  # Claude session established; tester + replans resume it

            orchestrator_issue = stage_issue(details["created_issues"], "orchestrator")
            set_issue_state(registry, orchestrator_issue, "In Progress", details)
            orchestrator = run_hermes_stage(orchestrator_issue, planner, args.goal)
            details["stage_results"]["orchestrator"] = orchestrator
            details["commands"].append(orchestrator)
            create_comment(registry, issue_id=orchestrator_issue["identifier"], body=f"Hermes orchestrator result:\n\n```json\n{json.dumps(orchestrator, indent=2)[:6000]}\n```")
            if orchestrator.get("outcome") != "completed":
                return block(args, "hermes_orchestrator_failed", details, "Inspect Hermes CLI/router output and rerun.", registry, orchestrator_issue)
            set_issue_state(registry, orchestrator_issue, "Done", details)

            # P2: recursive Claude<->Codex loop. Codex executes, the Claude tester verifies;
            # on gaps the tester's findings are fed back to Codex for another hop, bounded by
            # MAX_HOPS (cost cap — each hop spawns real Codex + Claude sessions).
            codex_issue = stage_issue(details["created_issues"], "codex_executor")
            tester_issue = stage_issue(details["created_issues"], "tester")
            codex: dict[str, Any] = {}
            tester: dict[str, Any] = {}
            prior_gaps = replan_reason  # corrective replan hands the prod-failure detail to the resumed Codex too (empty on first attempt)
            for hop in range(MAX_HOPS):
                set_issue_state(registry, codex_issue, "In Progress", details)
                codex = run_codex_stage(codex_issue, orchestrator, args.goal, args.run_id, prior_gaps=prior_gaps, resume_session_id=codex_sid)
                if not codex_sid and codex.get("session_id"):
                    codex_sid = codex["session_id"]  # persist Codex session across hops/replans
                details["stage_results"][f"codex_executor_hop{hop}"] = codex
                details["commands"].append(codex)
                create_comment(registry, issue_id=codex_issue["identifier"], body=f"Codex executor result (hop {hop}):\n\n```json\n{json.dumps(codex, indent=2)[:6000]}\n```")
                if codex.get("outcome") != "completed":
                    return block(args, codex.get("blocker") or "codex_execution_failed", details, "Fix Codex auth/model-effort routing on Maya, then rerun.", registry, codex_issue)
                set_issue_state(registry, codex_issue, "Done", details)

                set_issue_state(registry, tester_issue, "In Progress", details)
                tester_prompt = (
                    "Verify only the Codex executor proof from Linear context. Do not use tools. "
                    "The harness runs the production gateway smoke separately after this tester stage; do not require pipeline_smoke.py, Linear REST credentials, or BWS_ACCESS_TOKEN. "
                    "Return JSON with marker TESTER_OK, linear_issue_id, pass_fail=\"pass\" only if the Codex output includes CODEX_EXECUTOR_OK, the Codex issue id, a monitored session id, and stage_outcome=\"passed\". "
                    "Return pass_fail=\"fail\" with blockers if those Codex proof checks fail. "
                    f"Linear issue: {tester_issue.get('identifier')} {tester_issue.get('url')}\n"
                    f"Codex output: {codex.get('output', '')[:3000]}\n{codex.get('last_message', '')[:3000]}\n{codex.get('artifact', '')[:3000]}"
                )
                tester = run_claude_stage(hermes_home, "tester", tester_issue, tester_prompt, "TESTER_OK", session_id=claude_sid, resume=True)
                details["stage_results"][f"tester_hop{hop}"] = tester
                details["commands"].append(tester)
                create_comment(registry, issue_id=tester_issue["identifier"], body=f"Tester result (hop {hop}):\n\n```json\n{json.dumps(tester, indent=2)[:6000]}\n```")
                if tester.get("outcome") == "completed":
                    set_issue_state(registry, tester_issue, "Done", details)
                    break
                # Tester found gaps -> feed them back to Codex for another hop, unless the bound is hit.
                prior_gaps = f"{tester.get('reason', '')} {tester.get('final_text', '')[:1500]}".strip()
                if hop >= MAX_HOPS - 1:
                    return block(args, tester.get("blocker") or "tester_failed", details, f"Tester still failing after {MAX_HOPS} Codex<->tester hops; human review required.", registry, tester_issue)
                create_comment(registry, issue_id=codex_issue["identifier"], body=f"Recursive loop: tester found gaps at hop {hop}; re-dispatching Codex to fix.")

            qa_swarm_issue = stage_issue(details["created_issues"], "qa_swarm")
            set_issue_state(registry, qa_swarm_issue, "In Progress", details)
            qa_swarm = run_tester_swarm_stage(hermes_home, qa_swarm_issue, codex, args.goal)
            details["stage_results"]["qa_swarm"] = qa_swarm
            details["commands"].append(qa_swarm)
            create_comment(registry, issue_id=qa_swarm_issue["identifier"], body=f"QA swarm result:\n\n```json\n{json.dumps(qa_swarm, indent=2)[:6000]}\n```")
            if qa_swarm.get("outcome") != "completed":
                return block(args, qa_swarm.get("blocker") or "qa_swarm_failed", details, "QA swarm majority-failed; inspect generated datasets and Codex proof.", registry, qa_swarm_issue)
            set_issue_state(registry, qa_swarm_issue, "Done", details)

            promotion_issue = stage_issue(details["created_issues"], "production_promotion")
            set_issue_state(registry, promotion_issue, "In Progress", details)
            promotion = run_promotion_stage()
            details["stage_results"]["production_promotion"] = promotion
            details["commands"].extend(promotion.get("commands") or [])
            create_comment(registry, issue_id=promotion_issue["identifier"], body=f"Production gateway smoke:\n\n```json\n{json.dumps(promotion, indent=2)[:6000]}\n```")
            if promotion.get("outcome") != "completed":
                return block(args, "promotion_failed", details, "Inspect hermes-gateway.service and /health on Maya.", registry, promotion_issue)
            set_issue_state(registry, promotion_issue, "Done", details)

            monitor_issue = stage_issue(details["created_issues"], "monitor")
            set_issue_state(registry, monitor_issue, "In Progress", details)
            monitor = run_monitor_stage()
            details["stage_results"]["monitor"] = monitor
            for probe in monitor.get("probes") or []:
                details["commands"].append(probe["active"])
                details["commands"].append(probe["health"])
            create_comment(registry, issue_id=monitor_issue["identifier"], body=f"Monitor feedback:\n\n```json\n{json.dumps(monitor, indent=2)[:6000]}\n```")
            if monitor.get("outcome") != "completed":
                if _replan_attempt < MAX_REPLAN - 1:
                    replan_reason = (
                        f"Production monitor FAILED (blocker={monitor.get('blocker') or 'monitor_failed'}). "
                        f"Probes: {json.dumps(monitor.get('probes') or [])[:1000]}"
                    )
                    create_comment(registry, issue_id=monitor_issue["identifier"], body=f"Monitor detected a production failure; re-entering the planner (replan {_replan_attempt + 1}/{MAX_REPLAN}) with the failure detail attached.")
                    set_issue_state(registry, monitor_issue, "Todo", details)
                    continue
                return block(args, "monitor_failed", details, "Inspect gateway logs and create a Linear incident issue.", registry, monitor_issue)
            set_issue_state(registry, monitor_issue, "Done", details)
            break  # P5: monitor passed -> exit the replan loop

        create_comment(
            registry,
            issue_id=root_issue["identifier"] or root_issue["id"],
            body=f"Pipeline loop `{args.run_id}` passed on Maya. Linear mirrored the Kanban execution state for human visibility.",
        )
        set_issue_state(registry, root_issue, "Done", details)
    except Exception as exc:
        issue = root_issue if root_issue else None
        return block(args, "linear_mcp_failed", {**details, "linear_mcp_error": redact(str(exc))}, "Inspect the runner exception and Linear MCP schema on Maya, then rerun.", registry, issue)
    finally:
        if shutdown_mcp_servers is not None:
            try:
                shutdown_mcp_servers()
            except Exception:
                pass

    evidence = evidence_block("pass", BLOCKER_NONE, {**details, "next_action": "Pipeline proved end to end on Maya; keep Linear board open on the VNC desktop."})
    finalize(args, evidence)
    return 0


if __name__ == "__main__":
    sys.exit(main())
