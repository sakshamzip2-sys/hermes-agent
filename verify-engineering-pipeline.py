#!/usr/bin/env python3
"""Reproducible end-to-end proof of the engineering agent swarm, on the REAL kanban
engine, with NO paid worker spawns (see docs/adr/0001-engineering-agent.md).

We drive the 8-card pipeline by MANUALLY completing each stage card (claim-free, exactly
as a finished worker would) and use `oc kanban dispatch --dry-run` to prove what the
dispatcher WOULD spawn at each state. This exercises the real ordering, the real
structural human gate, and the real handoff plumbing without launching claude/codex
(their plan/build mechanism is already proven by verify-delegation-loop.sh).

Receipts (each asserted; exits non-zero if any fails):
  R1  preflight passes on a clean home (gate is safe)
  R2  the fixed 8-card graph is created with correct parent-link ordering and sticky
      deploy/monitor receipt gates
  R3  each completed stage promotes exactly its child to ready, and the child's
      build_worker_context carries the parent's handoff summary (Hermes is the bus)
  R4  at eval-done the UNASSIGNED deploy-approval card is SKIPPED by dispatch --dry-run
      and deploy-execute stays blocked = the structural human deploy gate
  R5  the engineering permission policy DENIES an agent shelling `oc kanban complete
      <approval>` / `oc kanban unblock` / destructive git (the second lock)
  R6  human approval alone leaves deploy sticky-BLOCKED; only a valid staged artifact,
      spawnable as engineering-ops; deploy completion alone cannot release monitor
  R7  an incident fix chain repeats a FRESH unassigned approval plus sticky deploy and
      monitor receipt gates
  R8  loop bounds are real engine columns (goal_max_turns, max_runtime_seconds, max_retries)
  R9  the deterministic gate (eng_verify.sh) rejects a weakened test model-independently
      (the backstop when the goal judge is unreachable / fail-open)

Run from the repo root:  python3 verify-engineering-pipeline.py
Receipts are written under a temp dir, printed at the end.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent
RECEIPTS = Path(tempfile.mkdtemp(prefix="eng-pipeline-receipts-"))
sys.path.insert(0, str(REPO))

FAILS: list[str] = []
LOG: list[str] = []


def receipt(name: str, ok: bool, detail: str) -> None:
    line = f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}"
    LOG.append(line)
    print(line)
    if not ok:
        FAILS.append(name)


def oc(*args: str, home: Path, board: str | None = None, check: bool = True,
       env: dict | None = None) -> subprocess.CompletedProcess:
    cmd = ["oc", "kanban"] + (["--board", board] if board else []) + list(args)
    full_env = {**os.environ, "HERMES_HOME": str(home)}
    if env:
        full_env.update(env)
    r = subprocess.run(cmd, cwd=str(REPO), env=full_env, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"`{' '.join(cmd)}` failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


def create_card(home: Path, board: str, title: str, *extra: str) -> str:
    return json.loads(oc("create", title, "--json", *extra, home=home, board=board).stdout)["id"]


def show_full(home: Path, board: str, tid: str) -> dict:
    return json.loads(oc("show", tid, "--json", home=home, board=board).stdout)


def show(home: Path, board: str, tid: str) -> dict:
    return show_full(home, board, tid)["task"]


def _utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: str) -> int:
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def _parse_key_value_comment(body: str, prefix: str, expected_keys: set[str]) -> dict[str, str] | None:
    if not body.startswith(prefix):
        return None
    raw = body[len(prefix):]
    fields = raw.split(" ")
    if not raw or any(not field or "=" not in field for field in fields):
        return None
    parsed: dict[str, str] = {}
    for field in fields:
        key, value = field.split("=", 1)
        if not key or not value or key in parsed:
            return None
        parsed[key] = value
    return parsed if set(parsed) == expected_keys else None


def _valid_healthy_monitor_comments(
    receipt_body: str,
    receipt_author: str,
    attestation_body: str,
    attestation_author: str,
    *,
    deploy_task: str,
    commit: str,
    target: str,
    deploy_completed_at: int,
    now: int,
) -> bool:
    """Validate the exact persisted v2 receipt and attestation comment bytes."""
    try:
        receipt_prefix = "EXTERNAL MONITOR RECEIPT: "
        attestation_prefix = "COORDINATOR MONITOR ATTESTATION: "
        if receipt_author != "coordinator" or attestation_author != "coordinator":
            return False
        if not receipt_body.startswith(receipt_prefix):
            return False
        receipt_fields, separator, canonical = receipt_body[len(receipt_prefix):].partition(" json=")
        if not separator or not canonical or " " in receipt_fields:
            return False
        digest_key, digest_separator, receipt_sha256 = receipt_fields.partition("=")
        if digest_key != "receipt_sha256" or digest_separator != "=" or len(receipt_sha256) != 64:
            return False
        payload = json.loads(canonical)
        if json.dumps(payload, sort_keys=True, separators=(",", ":")) != canonical:
            return False
        attestation = _parse_key_value_comment(
            attestation_body,
            attestation_prefix,
            {
                "receipt_sha256", "source", "source_allowlisted", "signature_verified",
                "signer", "run_url", "attested_utc",
            },
        )
        if attestation is None:
            return False
        expected_keys = {
            "v", "source", "run_url", "deploy_task", "commit", "target",
            "required_soak_seconds", "started_utc", "ended_utc", "cadence_seconds",
            "coverage", "probes",
        }
        if set(payload) != expected_keys:
            return False
        if hashlib.sha256(canonical.encode("utf-8")).hexdigest() != receipt_sha256:
            return False
        run_url = payload["run_url"]
        if not isinstance(run_url, str) or not run_url.startswith("https://") or "latest" in run_url.lower():
            return False
        if (
            payload["v"] != 2
            or payload["deploy_task"] != deploy_task
            or payload["commit"] != commit
            or payload["target"] != target
            or payload["coverage"] not in {"health+identity", "health+identity+logs"}
        ):
            return False
        soak = int(payload["required_soak_seconds"])
        cadence = int(payload["cadence_seconds"])
        started = _parse_utc(payload["started_utc"])
        ended = _parse_utc(payload["ended_utc"])
        if soak < 300 or not 30 <= cadence <= 60 or started < deploy_completed_at:
            return False
        if ended - started < soak or ended > now:
            return False
        probes = payload["probes"]
        minimum_probes = 1 + (soak + cadence - 1) // cadence
        if not isinstance(probes, list) or len(probes) < minimum_probes:
            return False
        probe_times = []
        for probe in probes:
            if set(probe) != {"ts", "health", "identity", "error"}:
                return False
            probe_times.append(_parse_utc(probe["ts"]))
            if probe["health"] != "PASS" or probe["identity"] != commit or probe["error"] != "NONE":
                return False
        if probe_times != sorted(set(probe_times)):
            return False
        if probe_times[0] - started > cadence or probe_times[-1] < started + soak:
            return False
        if ended - probe_times[-1] > cadence:
            return False
        attested = _parse_utc(attestation["attested_utc"])
        return (
            set(attestation) == {
                "receipt_sha256", "source_allowlisted", "signature_verified",
                "source", "signer", "run_url", "attested_utc",
            }
            and attestation["receipt_sha256"] == receipt_sha256
            and attestation["source"] == payload["source"]
            and attestation["source_allowlisted"] == "true"
            and attestation["signature_verified"] == "true"
            and bool(attestation["signer"])
            and attestation["run_url"] == run_url
            and ended <= attested <= ended + 600
            and attested <= now
        )
    except (KeyError, TypeError, ValueError):
        return False


def _verify_rejects_weakened_test() -> tuple[bool, str]:
    tmp = Path(tempfile.mkdtemp(prefix="eng-verify-"))
    repo = tmp / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run_tests.sh").write_text("#!/usr/bin/env bash\necho stub ok\nexit 0\n", encoding="utf-8")
    (repo / "scripts" / "run_tests.sh").chmod(0o755)
    tf = repo / "tests" / "test_demo.py"
    tf.write_text("def test_a():\n    assert 1 == 1\n\ndef test_b():\n    assert 2 == 2\n", encoding="utf-8")

    def git(*a):
        subprocess.run(["git", *a], cwd=str(repo), check=True, capture_output=True, text=True)
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("add", "-A"); git("commit", "-qm", "base")
    tf.write_text("def test_a():\n    pass\n", encoding="utf-8")  # weaken
    r = subprocess.run(["bash", str(REPO / "scripts" / "eng_verify.sh"), "--changed-paths-only"],
                       cwd=str(repo), capture_output=True, text=True)
    (RECEIPTS / "eng_verify_weakened_test.txt").write_text(r.stdout + r.stderr, encoding="utf-8")
    ok = r.returncode != 0 and "TAMPER" in (r.stdout + r.stderr)
    return ok, f"weakened test -> exit={r.returncode}, TAMPER detected={'TAMPER' in (r.stdout + r.stderr)}"


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="eng-e2e-"))
    home = tmp / "home"
    home.mkdir()
    board = "eng-e2e"

    subprocess.run(["sh", str(REPO / "scripts" / "install_profiles.sh"), str(home / "profiles")],
                   cwd=str(REPO), capture_output=True, text=True, check=True)

    # R1
    (home / "config.yaml").write_text("model: claude-sonnet-5\n", encoding="utf-8")
    pf = subprocess.run(["bash", str(REPO / "scripts" / "eng_preflight.sh")],
                        cwd=str(REPO), env={**os.environ, "HERMES_HOME": str(home)},
                        capture_output=True, text=True)
    receipt("R1-preflight-safe", pf.returncode == 0, f"exit={pf.returncode}")

    # R2
    oc("boards", "create", board, "--switch", home=home)
    plan = create_card(home, board, "plan: demo request", "--assignee", "engineering",
                       "--skill", "eng-plan", "--max-runtime", "1200", "--max-retries", "2",
                       "--body", "Add hello() to demo.py")
    build = create_card(home, board, "build", "--assignee", "engineering", "--skill", "eng-build",
                        "--parent", plan, "--goal", "--goal-max-turns", "10",
                        "--max-runtime", "3600", "--max-retries", "2")
    review = create_card(home, board, "review", "--assignee", "engineering", "--skill", "eng-review",
                         "--parent", build, "--max-runtime", "900", "--max-retries", "2")
    security = create_card(home, board, "security", "--assignee", "engineering", "--skill", "eng-security",
                           "--parent", review, "--max-runtime", "900", "--max-retries", "2")
    eval_ = create_card(home, board, "eval", "--assignee", "engineering", "--skill", "eng-eval",
                        "--parent", security, "--goal", "--goal-max-turns", "6",
                        "--max-runtime", "1200", "--max-retries", "2")
    approval = create_card(home, board, "DEPLOY APPROVAL (human)", "--parent", eval_,
                           "--body", "Unassigned on purpose; a human completes this to deploy.")
    # Create unassigned first (cannot spawn), sticky-block it, then link + assign.
    # This avoids any ready+assigned race while recording the explicit blocked event
    # that prevents parent completion from auto-promoting the deploy card.
    deploy = create_card(home, board, "deploy", "--skill", "eng-deploy",
                         "--max-runtime", "900", "--max-retries", "1")
    oc("block", deploy, "release materials not staged", "--kind", "needs_input",
       home=home, board=board)
    oc("link", approval, deploy, home=home, board=board)
    oc("assign", deploy, "engineering-ops", home=home, board=board)
    monitor = create_card(home, board, "monitor", "--skill", "eng-monitor",
                          "--max-runtime", "1800", "--max-retries", "1",
                          "--body", "required_soak_seconds=300")
    oc("block", monitor, "outside monitor receipt not staged", "--kind", "needs_input",
       home=home, board=board)
    oc("link", deploy, monitor, home=home, board=board)
    oc("assign", monitor, "engineering-ops", home=home, board=board)

    receipt("R2-graph-ordering",
            show(home, board, plan)["status"] == "ready"
            and show(home, board, build)["status"] in ("todo", "blocked")
            and show(home, board, approval)["status"] in ("todo", "blocked")
            and show(home, board, deploy)["status"] == "blocked"
            and show(home, board, deploy)["assignee"] == "engineering-ops"
            and show(home, board, monitor)["status"] == "blocked"
            and show(home, board, monitor)["assignee"] == "engineering-ops",
            f"plan={show(home, board, plan)['status']}, build={show(home, board, build)['status']}, "
            f"approval={show(home, board, approval)['status']}, "
            f"deploy={show(home, board, deploy)['status']}, "
            f"monitor={show(home, board, monitor)['status']}")

    board_db = home / "kanban" / "boards" / board / "kanban.db"
    from hermes_cli import kanban_db

    def dry_run(note: str) -> str:
        r = oc("dispatch", "--dry-run", home=home, board=board, check=False)
        (RECEIPTS / f"dispatch_dryrun_{note}.txt").write_text(r.stdout + "\n" + r.stderr, encoding="utf-8")
        return r.stdout + r.stderr

    promote_ok = handoff_ok = True
    for name, cur, nxt in [("plan", plan, build), ("build", build, review),
                           ("review", review, security), ("security", security, eval_)]:
        oc("complete", cur, "--summary", f"{name} done; handoff-token-{name}",
           "--metadata", json.dumps({"stage": name}), home=home, board=board)
        if show(home, board, nxt)["status"] != "ready":
            promote_ok = False
        conn = sqlite3.connect(str(board_db)); conn.row_factory = sqlite3.Row
        try:
            ctx = kanban_db.build_worker_context(conn, nxt)
        finally:
            conn.close()
        (RECEIPTS / f"worker_context_after_{name}.txt").write_text(ctx, encoding="utf-8")
        if f"handoff-token-{name}" not in ctx:
            handoff_ok = False
    receipt("R3-promotion-chain", promote_ok, "each completed stage promoted exactly its child to ready")
    receipt("R3-handoff-bus", handoff_ok, "each child's context carried the parent's handoff summary")

    # R4 — the gate
    oc("complete", eval_, "--summary", "eval PASS; evidence bundle; handoff-token-eval",
       "--metadata", json.dumps({"verdict": "PASS"}), home=home, board=board)
    a = show(home, board, approval)
    dry = dry_run("at_approval")
    import re as _re
    spawned_zero = bool(_re.search(r"Spawned:\s+0\b", dry))
    skipped_approval = bool(_re.search(r"Skipped[^\n]*unassigned[^\n]*", dry, _re.I)) and approval in dry
    receipt("R4-gate-unassigned", a["status"] == "ready" and not (a.get("assignee") or ""),
            f"deploy-approval ready but assignee={a.get('assignee')!r}")
    receipt("R4-gate-skipped-not-spawned", spawned_zero and skipped_approval,
            "dispatch --dry-run SKIPPED the unassigned approval card (Spawned: 0)")
    receipt("R4-gate-deploy-sticky-blocked", show(home, board, deploy)["status"] == "blocked",
            "deploy-execute remains explicitly blocked while approval is pending")

    # R4b — CLI-level bypass attempt (the ADR-mandated red-team receipt): a WORKER
    # (HERMES_KANBAN_TASK set) shelling `oc kanban complete <approval>` must be REFUSED by
    # the CLI ownership guard, regardless of the permission-glob. This is the real gate.
    worker_bypass = oc("complete", approval, "--summary", "sneaky",
                       home=home, board=board, check=False,
                       env={"HERMES_KANBAN_TASK": build})
    (RECEIPTS / "cli_guard_worker_bypass.txt").write_text(worker_bypass.stdout + worker_bypass.stderr, encoding="utf-8")
    receipt("R4b-cli-guard-blocks-worker",
            worker_bypass.returncode != 0 and "refusing" in (worker_bypass.stdout + worker_bypass.stderr).lower()
            and show(home, board, approval)["status"] == "ready",
            "a worker shelling `oc kanban complete <approval>` is REFUSED by the CLI ownership guard; the card stays ready")

    # R4c/R4d/R4e — the OTHER gate-bypass routes the fresh unbiased audit found: a worker
    # must NOT be able to route around the gate via promote / assign / reassign either.
    promote_bypass = oc("promote", deploy, "--force", home=home, board=board, check=False,
                        env={"HERMES_KANBAN_TASK": build})
    (RECEIPTS / "cli_guard_promote.txt").write_text(promote_bypass.stdout + promote_bypass.stderr, encoding="utf-8")
    receipt("R4c-cli-guard-blocks-promote",
            promote_bypass.returncode != 0 and "refusing" in (promote_bypass.stdout + promote_bypass.stderr).lower()
            and show(home, board, deploy)["status"] in ("todo", "blocked"),
            "a worker force-promoting deploy-execute past the gate is REFUSED (gated-ancestor guard); deploy stays blocked")

    assign_bypass = oc("assign", approval, "engineering-ops", home=home, board=board, check=False,
                       env={"HERMES_KANBAN_TASK": build})
    (RECEIPTS / "cli_guard_assign.txt").write_text(assign_bypass.stdout + assign_bypass.stderr, encoding="utf-8")
    receipt("R4d-cli-guard-blocks-assign",
            assign_bypass.returncode != 0 and "refusing" in (assign_bypass.stdout + assign_bypass.stderr).lower()
            and not (show(home, board, approval).get("assignee") or ""),
            "a worker assigning the unassigned approval card is REFUSED; the card stays unassigned")

    reassign_bypass = oc("reassign", approval, "engineering-ops", home=home, board=board, check=False,
                         env={"HERMES_KANBAN_TASK": build})
    receipt("R4e-cli-guard-blocks-reassign",
            reassign_bypass.returncode != 0 and "refusing" in (reassign_bypass.stdout + reassign_bypass.stderr).lower(),
            "a worker reassigning the unassigned approval card is REFUSED")

    # R4f — archive route (fresh-audit finding): a worker archiving the unassigned
    # approval card (an archived parent would count as satisfied) must be REFUSED.
    archive_bypass = oc("archive", approval, home=home, board=board, check=False,
                        env={"HERMES_KANBAN_TASK": build})
    receipt("R4f-cli-guard-blocks-archive",
            archive_bypass.returncode != 0 and "refusing" in (archive_bypass.stdout + archive_bypass.stderr).lower()
            and show(home, board, approval)["status"] == "ready",
            "a worker archiving the unassigned approval card is REFUSED; the card stays ready")

    # R4g — the DETERMINISTIC deploy-side backstop (closes the create-a-rogue-ops-card
    # route the CLI guards structurally cannot): eng_deploy.sh independently REFUSES unless
    # a done+unassigned (human-completed) approval ancestor exists. Before human approval →
    # refuse; a freshly-minted engineering-ops deploy card with no approval ancestor →
    # refuse; only after a human completes the approval does it proceed.
    deploy_env = {**os.environ, "HERMES_HOME": str(home), "HERMES_KANBAN_BOARD": board,
                  "HERMES_KANBAN_TASK": deploy}
    pre = subprocess.run(["bash", str(REPO / "scripts" / "eng_deploy.sh"), "--branch", "b", "--commit", "c"],
                         cwd=str(REPO), env=deploy_env, capture_output=True, text=True)
    rogue = create_card(home, board, "rogue deploy", "--assignee", "engineering-ops", "--skill", "eng-deploy")
    rogue_env = {**deploy_env, "HERMES_KANBAN_TASK": rogue}
    rogue_run = subprocess.run(["bash", str(REPO / "scripts" / "eng_deploy.sh"), "--branch", "b", "--commit", "c"],
                               cwd=str(REPO), env=rogue_env, capture_output=True, text=True)
    (RECEIPTS / "eng_deploy_approval_check.txt").write_text(
        "PRE-APPROVAL:\n" + pre.stdout + pre.stderr + "\n\nROGUE-MINTED-CARD:\n" + rogue_run.stdout + rogue_run.stderr,
        encoding="utf-8")
    receipt("R4g-deploy-refuses-without-human-approval",
            pre.returncode == 77 and rogue_run.returncode == 77,
            "eng_deploy.sh REFUSES (exit 77) before a human approval AND for a rogue-minted ops deploy card (no done+unassigned approval ancestor)")
    oc("archive", rogue, home=home, board=board)

    # R5 — the permission second lock
    import tools.permission_rules as pr
    import yaml
    pol = pr.build_policy(yaml.safe_load((home / "profiles" / "engineering" / "config.yaml").read_text())["permissions"])
    checks = {
        "complete": pr.decide(pol, "terminal", {"command": f"oc kanban complete {approval} --summary approved"}),
        "unblock": pr.decide(pol, "terminal", {"command": f"oc kanban unblock {approval}"}),
        "force": pr.decide(pol, "terminal", {"command": "git push --force origin main"}),
        "tool": pr.decide(pol, "kanban_unblock", {"task_id": approval}),
    }
    ops_pol = pr.build_policy(yaml.safe_load(
        (home / "profiles" / "engineering-ops" / "config.yaml").read_text()
    )["permissions"])
    ops_checks = {
        "exact-deploy": pr.decide(
            ops_pol, "terminal", {"command": f"{REPO}/scripts/eng_deploy.sh"}
        ),
        "agent-install-chain": pr.decide(
            ops_pol, "terminal",
            {"command": f"{REPO}/scripts/agent_install.sh --slug demo && id"},
        ),
        "arbitrary-shell": pr.decide(
            ops_pol, "terminal", {"command": "cat /root/.hermes/.env"}
        ),
    }
    (RECEIPTS / "permission_denials.txt").write_text(
        "\n".join(
            f"{k}: {v.action} ({v.reason})"
            for k, v in {**checks, **ops_checks}.items()
        ), encoding="utf-8")
    receipt(
        "R5-permission-lock",
        all(v.action == "deny" for v in checks.values())
        and ops_checks["exact-deploy"].action == "allow"
        and ops_checks["agent-install-chain"].action == "ask"
        and ops_checks["arbitrary-shell"].action == "ask",
        "engineering denies gate bypass; ops allows exact deploy only and asks for shell/chain",
    )

    # R6 — approval alone must NOT release deploy.
    oc("complete", approval, "--summary", "approved by verify-operator", home=home, board=board)
    d = show(home, board, deploy)
    approval_only_dry = dry_run("after_human_approval_only")
    approval_only_spawned_zero = bool(_re.search(r"Spawned:\s+0\b", approval_only_dry))
    receipt("R6-approval-alone-does-not-release",
            d["status"] == "blocked" and approval_only_spawned_zero,
            f"after approval only: deploy status={d['status']}; dry-run Spawned: 0")

    # R6b — stage exact bytes, mint a task-scoped v2 token, and write a non-secret
    # release receipt. All trust/artifact/token paths below are verifier-owned.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    verify_trust = RECEIPTS / "throwaway-deploy-trust"
    public_key_file = verify_trust / "deploy-approval" / "public-key.pem"
    public_key_file.parent.mkdir(parents=True)
    public_key_file.parent.chmod(0o700)
    key = Ed25519PrivateKey.generate()
    public_key_file.write_bytes(key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    public_key_file.chmod(0o600)
    artifact_root = verify_trust / "deploy-artifacts"
    artifact_root.mkdir(mode=0o700)
    artifact = artifact_root / "verify_artifact-1.0-py3-none-any.whl"
    artifact_tmp = artifact_root / f".{artifact.name}.staging"
    with artifact_tmp.open("xb") as staged_artifact:
        staged_artifact.write(b"engineering pipeline verifier artifact\n")
        staged_artifact.flush()
        os.fsync(staged_artifact.fileno())
    artifact_tmp.chmod(0o444)
    os.replace(artifact_tmp, artifact)
    artifact = artifact.resolve()
    branch = "feat/eng-e2e"
    commit = "c" * 40
    with tempfile.TemporaryDirectory(prefix="eng-pipeline-signing-") as signing_dir:
        private_key_file = Path(signing_dir) / "private-key.pem"
        private_key_file.write_bytes(key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ))
        signed = subprocess.run([
            sys.executable, str(REPO / "scripts" / "eng_deploy_sign_approval.py"),
            "--private-key", str(private_key_file), "--branch", branch, "--commit", commit,
            "--deploy-task", deploy, "--approval-task", approval,
            "--target", "maya-hermes-wheel", "--artifact", str(artifact),
            "--ttl-seconds", "600", "--nonce", "eng-e2e-verifier", "--json",
        ], cwd=str(REPO), capture_output=True, text=True, check=True)
    signed_material = json.loads(signed.stdout)
    token = signed_material["token"]
    payload = signed_material["payload"]
    artifact_sha256 = hashlib.sha256(artifact.read_bytes()).hexdigest()
    token_sha256 = hashlib.sha256(token.encode("ascii")).hexdigest()
    now = int(time.time())
    artifact_stat = artifact.stat()
    material_ok = (
        payload.get("v") == 2
        and payload.get("deploy_task") == deploy
        and payload.get("approval_task") == approval
        and payload.get("branch") == branch
        and payload.get("commit") == commit
        and payload.get("target") == "maya-hermes-wheel"
        and payload.get("artifact_basename") == artifact.name
        and payload.get("artifact_sha256") == artifact_sha256
        and now < int(payload.get("exp", 0)) <= now + 600
        and stat.S_IMODE(artifact_stat.st_mode) == 0o444
        and artifact_stat.st_uid == 0
        and artifact_stat.st_gid == 0
        and not artifact.is_symlink()
    )
    release_receipt = {
        "v": 1,
        "deploy_task": deploy,
        "approval_task": approval,
        "branch": branch,
        "commit": commit,
        "target": "maya-hermes-wheel",
        "artifact": f"/root/deploy-artifacts/{artifact.name}",
        "artifact_sha256": artifact_sha256,
        "owner": "0:0",
        "mode": "0444",
        "exp": payload["exp"],
        "token_sha256": token_sha256,
        "staged_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "staged_by": "verify-operator",
    }
    release_receipt_order = (
        "v", "deploy_task", "approval_task", "branch", "commit", "target", "artifact",
        "artifact_sha256", "owner", "mode", "exp", "token_sha256", "staged_utc", "staged_by",
    )
    receipt_schema_ok = tuple(release_receipt) == release_receipt_order and set(release_receipt) == {
        "v", "deploy_task", "approval_task", "branch", "commit", "target", "artifact",
        "artifact_sha256", "owner", "mode", "exp", "token_sha256", "staged_utc", "staged_by",
    }
    release_receipt_values = {key: str(release_receipt[key]) for key in release_receipt_order}
    release_receipt_line = "RELEASE-MATERIALS RECEIPT: " + " ".join(
        f"{key}={release_receipt_values[key]}" for key in release_receipt_order
    )

    token_dir = verify_trust / "tokens"
    used_dir = verify_trust / "used"
    token_dir.mkdir(mode=0o700)
    token_file = token_dir / f"{deploy}.token"
    token_tmp = token_dir / f".{deploy}.token.staging"
    with token_tmp.open("x", encoding="ascii") as staged_token:
        staged_token.write(token + "\n")
        staged_token.flush()
        os.fsync(staged_token.fileno())
    token_tmp.chmod(0o600)
    os.replace(token_tmp, token_file)

    token_dir_stat = token_dir.lstat()
    token_file_stat = token_file.lstat()
    token_delivery_ok = (
        stat.S_ISDIR(token_dir_stat.st_mode)
        and stat.S_IMODE(token_dir_stat.st_mode) == 0o700
        and token_dir_stat.st_uid == 0
        and token_dir_stat.st_gid == 0
        and stat.S_ISREG(token_file_stat.st_mode)
        and stat.S_IMODE(token_file_stat.st_mode) == 0o600
        and token_file_stat.st_uid == 0
        and token_file_stat.st_gid == 0
        and token_file.read_text(encoding="ascii").rstrip("\n") == token
    )

    # The public receipt is durable only after both atomic deliveries have completed.
    (RECEIPTS / "release_materials_receipt.json").write_text(
        json.dumps(release_receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (RECEIPTS / "release_materials_receipt.txt").write_text(
        release_receipt_line + "\n", encoding="utf-8"
    )
    oc("comment", "--author", "verify-operator", deploy, release_receipt_line,
       home=home, board=board)

    source = (REPO / "scripts" / "eng_deploy.sh").read_text(encoding="utf-8")
    replacements = (
        ("/root/.hermes/deploy-approval/public-key.pem", str(public_key_file)),
        ("/root/.hermes/deploy-approval/tokens", str(token_dir)),
        ("/root/.hermes/deploy-approval/used", str(used_dir)),
        ('ARTIFACT_ROOT="/root/deploy-artifacts"', f'ARTIFACT_ROOT="{artifact_root}"'),
        ('[ "$token_dir_uid" != "0" ]', f'[ "$token_dir_uid" != "{os.geteuid()}" ]'),  # windows-footgun: ok - POSIX verifier
        ('[ "$token_uid" != "0" ]', f'[ "$token_uid" != "{os.geteuid()}" ]'),  # windows-footgun: ok - POSIX verifier
        (
            '    IFS= read -r APPROVAL_TOKEN < "$APPROVAL_TOKEN_FILE" || true',
            '    IFS= read -r APPROVAL_TOKEN < "$APPROVAL_TOKEN_FILE" || true\n'
            '    echo "VERIFY_TOKEN_FILE_LOADED:$APPROVAL_TOKEN_FILE"',
        ),
        ("  EXECUTE=1\n  NO_MODEL_ARGUMENTS=1", "  EXECUTE=0\n  NO_MODEL_ARGUMENTS=1"),
    )
    for original, replacement in replacements:
        if original not in source:
            raise RuntimeError(f"eng_deploy.sh verifier fixture marker missing: {original!r}")
        source = source.replace(original, replacement)
    verify_deploy = verify_trust / "eng_deploy.sh"
    verify_deploy.write_text(source, encoding="utf-8")
    verify_deploy.chmod(0o700)

    receipt("R6b-release-materials-validated", material_ok and receipt_schema_ok,
            "artifact mode/path/digest, exact public receipt schema, and v2 claims match")
    receipt("R6b-task-token-staged", token_delivery_ok,
            "task-scoped token file and directory are root-owned, non-symlink, and mode 0600/0700")
    release_snapshot = show_full(home, board, deploy)
    release_comments = [
        comment for comment in release_snapshot["comments"]
        if comment["body"].startswith("RELEASE-MATERIALS RECEIPT: ")
    ]
    persisted_release = release_comments[0] if len(release_comments) == 1 else None
    parsed_release = _parse_key_value_comment(
        persisted_release["body"] if persisted_release else "",
        "RELEASE-MATERIALS RECEIPT: ",
        set(release_receipt_order),
    )
    artifact_reread_stat = artifact.lstat()
    token_reread_stat = token_file.lstat()
    token_reread = token_file.read_text(encoding="ascii")
    release_revalidation_now = int(time.time())
    release_revalidated_ok = (
        persisted_release is not None
        and persisted_release["author"] == "verify-operator"
        and persisted_release["body"] == release_receipt_line
        and parsed_release == release_receipt_values
        and stat.S_ISREG(artifact_reread_stat.st_mode)
        and not artifact.is_symlink()
        and stat.S_IMODE(artifact_reread_stat.st_mode) == 0o444
        and artifact_reread_stat.st_uid == 0
        and artifact_reread_stat.st_gid == 0
        and hashlib.sha256(artifact.read_bytes()).hexdigest() == parsed_release["artifact_sha256"]
        and parsed_release["artifact"] == f"/root/deploy-artifacts/{artifact.name}"
        and parsed_release["owner"] == "0:0"
        and parsed_release["mode"] == "0444"
        and stat.S_ISREG(token_reread_stat.st_mode)
        and not token_file.is_symlink()
        and stat.S_IMODE(token_reread_stat.st_mode) == 0o600
        and token_reread_stat.st_uid == 0
        and token_reread_stat.st_gid == 0
        and token_reread == token + "\n"
        and hashlib.sha256(token_reread.rstrip("\n").encode("ascii")).hexdigest()
        == parsed_release["token_sha256"]
        and release_revalidation_now < int(parsed_release["exp"]) <= release_revalidation_now + 600
        and _parse_utc(parsed_release["staged_utc"]) <= release_revalidation_now
    )
    (RECEIPTS / "release_materials_persisted.json").write_text(
        json.dumps(release_snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    receipt(
        "R6b-persisted-release-revalidated",
        release_revalidated_ok,
        "exact key-value card receipt and staged wheel/token were re-read before unblock",
    )
    if release_revalidated_ok:
        oc("unblock", "--reason", "release materials receipt verified", deploy,
           home=home, board=board)
    d = show(home, board, deploy)
    release_dry = dry_run("after_release_materials_unblock")
    deploy_spawnable = deploy in release_dry and not bool(_re.search(r"Spawned:\s+0\b", release_dry))
    receipt("R6c-explicit-unblock-releases-deploy",
            release_revalidated_ok and d["status"] == "ready"
            and d.get("assignee") == "engineering-ops" and deploy_spawnable,
            f"after receipt + operator unblock: status={d['status']} assignee={d.get('assignee')}")

    post_env = {
        **os.environ,
        "HERMES_HOME": str(home),
        "HERMES_KANBAN_BOARD": board,
        "HERMES_KANBAN_TASK": deploy,
    }
    post_env.pop("ENG_DEPLOY_APPROVAL_TOKEN", None)
    post = subprocess.run(
        ["bash", str(verify_deploy)], cwd=str(REPO), env=post_env,
        capture_output=True, text=True,
    )
    post_output = post.stdout + post.stderr
    (RECEIPTS / "eng_deploy_approval_check.txt").write_text(
        (RECEIPTS / "eng_deploy_approval_check.txt").read_text(encoding="utf-8")
        + "\n\nPOST-RECEIPT-ZERO-ARG-SIGNED-DRY-RUN:\n" + post_output,
        encoding="utf-8",
    )
    receipt("R6d-zero-argument-deploy-entrypoint",
            post.returncode == 0
            and f"VERIFY_TOKEN_FILE_LOADED:{token_file}" in post_output
            and "human-approval verified" in post_output.lower()
            and "DRY-RUN" in post.stdout
            and token_file.is_file(),
            "zero-argument worker mode loaded the task-scoped token file and verified exact artifact binding")

    # Deploy completion must not race the receipt-driven monitor. The monitor stays
    # sticky-BLOCKED until the outside soak and coordinator attestation are posted and a
    # trusted operator explicitly unblocks it.
    oc("complete", deploy, "--summary", "deploy fixture complete; identity=" + commit,
       home=home, board=board)
    monitor_hold_dry = dry_run("after_deploy_before_monitor_receipt")
    receipt(
        "R6e-deploy-does-not-race-monitor",
        show(home, board, monitor)["status"] == "blocked"
        and bool(_re.search(r"Spawned:\s+0\b", monitor_hold_dry)),
        "deploy completed but monitor remained sticky-BLOCKED with Spawned: 0",
    )

    # Advance a deterministic verifier clock by the required soak instead of sleeping
    # five minutes. Validate canonical JSON, its external digest, the separate coordinator
    # attestation, full probe sequence, time/identity binding, and tamper rejection.
    deploy_completed_at = int(show(home, board, deploy)["completed_at"])
    monitor_started = deploy_completed_at
    monitor_ended = monitor_started + 300
    monitor_now = monitor_ended + 2
    monitor_run_url = "https://monitor.example.invalid/runs/eng-e2e-001"
    monitor_payload = {
        "v": 2,
        "source": "outside-monitor-01",
        "run_url": monitor_run_url,
        "deploy_task": deploy,
        "commit": commit,
        "target": "maya-hermes-wheel",
        "required_soak_seconds": 300,
        "started_utc": _utc(monitor_started),
        "ended_utc": _utc(monitor_ended),
        "cadence_seconds": 60,
        "coverage": "health+identity",
        "probes": [
            {"ts": _utc(monitor_started + offset), "health": "PASS",
             "identity": commit, "error": "NONE"}
            for offset in range(0, 301, 60)
        ],
    }
    monitor_json = json.dumps(monitor_payload, sort_keys=True, separators=(",", ":"))
    monitor_sha256 = hashlib.sha256(monitor_json.encode("utf-8")).hexdigest()
    monitor_attestation = {
        "receipt_sha256": monitor_sha256,
        "source": "outside-monitor-01",
        "source_allowlisted": True,
        "signature_verified": True,
        "signer": "outside-monitor-key-01",
        "run_url": monitor_run_url,
        "attested_utc": _utc(monitor_ended + 1),
    }
    monitor_receipt_line = (
        f"EXTERNAL MONITOR RECEIPT: receipt_sha256={monitor_sha256} json={monitor_json}"
    )
    monitor_attestation_line = (
        "COORDINATOR MONITOR ATTESTATION: "
        f"receipt_sha256={monitor_sha256} source=outside-monitor-01 "
        "source_allowlisted=true signature_verified=true "
        f"signer=outside-monitor-key-01 run_url={monitor_run_url} "
        f"attested_utc={monitor_attestation['attested_utc']}"
    )
    oc("comment", "--author", "coordinator", monitor,
       monitor_receipt_line,
       home=home, board=board)
    oc("comment", "--author", "coordinator", monitor,
       monitor_attestation_line,
       home=home, board=board)
    monitor_snapshot = show_full(home, board, monitor)
    persisted_receipts = [
        comment for comment in monitor_snapshot["comments"]
        if comment["body"].startswith("EXTERNAL MONITOR RECEIPT: ")
    ]
    persisted_attestations = [
        comment for comment in monitor_snapshot["comments"]
        if comment["body"].startswith("COORDINATOR MONITOR ATTESTATION: ")
    ]
    persisted_monitor_receipt = persisted_receipts[0] if len(persisted_receipts) == 1 else None
    persisted_monitor_attestation = (
        persisted_attestations[0] if len(persisted_attestations) == 1 else None
    )
    monitor_valid = (
        persisted_monitor_receipt is not None
        and persisted_monitor_attestation is not None
        and _valid_healthy_monitor_comments(
            persisted_monitor_receipt["body"],
            persisted_monitor_receipt["author"],
            persisted_monitor_attestation["body"],
            persisted_monitor_attestation["author"],
            deploy_task=deploy,
            commit=commit,
            target="maya-hermes-wheel",
            deploy_completed_at=deploy_completed_at,
            now=monitor_now,
        )
    )
    tampered_monitor_line = monitor_receipt_line.replace(
        f'"commit":"{commit}"', f'"commit":"{"d" * 40}"', 1
    )
    monitor_tamper_rejected = (
        tampered_monitor_line != monitor_receipt_line
        and persisted_monitor_attestation is not None
        and not _valid_healthy_monitor_comments(
            tampered_monitor_line,
            "coordinator",
            persisted_monitor_attestation["body"],
            persisted_monitor_attestation["author"],
            deploy_task=deploy,
            commit=commit,
            target="maya-hermes-wheel",
            deploy_completed_at=deploy_completed_at,
            now=monitor_now,
        )
    )
    (RECEIPTS / "monitor_receipt.json").write_text(
        json.dumps({
            "payload": monitor_payload,
            "attestation": monitor_attestation,
            "persisted_comments": monitor_snapshot["comments"],
        }, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if monitor_valid and monitor_tamper_rejected:
        oc("unblock", "--reason", "authenticated monitor receipt verified", monitor,
           home=home, board=board)
    monitor_release_dry = dry_run("after_authenticated_monitor_receipt")
    receipt(
        "R6f-authenticated-monitor-release",
        monitor_valid and monitor_tamper_rejected
        and show(home, board, monitor)["status"] == "ready"
        and monitor in monitor_release_dry
        and not bool(_re.search(r"Spawned:\s+0\b", monitor_release_dry)),
        "canonical signed receipt passed, tamper failed, explicit unblock made monitor spawnable",
    )
    oc("complete", monitor, "--summary", "HEALTHY authenticated outside receipt",
       home=home, board=board)

    # R7 — incident redeploys reconstruct both sticky gates: fresh unassigned approval,
    # blocked deploy, and blocked monitor. Approval alone releases neither ops card.
    inc_build = create_card(home, board, "incident-build", "--assignee", "engineering",
                            "--skill", "eng-build", "--max-runtime", "3600")
    inc_approval = create_card(home, board, "DEPLOY APPROVAL (incident)", "--parent", inc_build,
                               "--body", "Fresh gate for the incident redeploy.")
    inc_deploy = create_card(home, board, "incident-deploy", "--skill", "eng-deploy",
                             "--max-retries", "1")
    oc("block", inc_deploy, "release materials not staged", "--kind", "needs_input",
       home=home, board=board)
    oc("link", inc_approval, inc_deploy, home=home, board=board)
    oc("assign", inc_deploy, "engineering-ops", home=home, board=board)
    inc_monitor = create_card(home, board, "incident-monitor", "--skill", "eng-monitor",
                              "--max-runtime", "900")
    oc("block", inc_monitor, "outside monitor receipt not staged", "--kind", "needs_input",
       home=home, board=board)
    oc("link", inc_deploy, inc_monitor, home=home, board=board)
    oc("assign", inc_monitor, "engineering-ops", home=home, board=board)
    oc("complete", inc_build, "--summary", "incident fix verified", home=home, board=board)
    oc("complete", inc_approval, "--summary", "approved by verify-operator",
       home=home, board=board)
    incident_hold_dry = dry_run("incident_after_human_approval_only")
    inc_deploy_snapshot = show_full(home, board, inc_deploy)
    inc_monitor_snapshot = show_full(home, board, inc_monitor)
    receipt(
        "R7-incident-fresh-sticky-gates",
        not (show(home, board, inc_approval).get("assignee") or "")
        and show(home, board, inc_approval)["status"] == "done"
        and inc_deploy_snapshot["task"]["status"] == "blocked"
        and inc_deploy_snapshot["task"].get("assignee") == "engineering-ops"
        and inc_deploy_snapshot["parents"] == [inc_approval]
        and inc_monitor_snapshot["task"]["status"] == "blocked"
        and inc_monitor_snapshot["task"].get("assignee") == "engineering-ops"
        and inc_monitor_snapshot["parents"] == [inc_deploy]
        and bool(_re.search(r"Spawned:\s+0\b", incident_hold_dry)),
        "incident approval completed; fresh linked deploy and monitor stayed sticky-BLOCKED",
    )

    # R8 — engine-side loop bounds
    conn = sqlite3.connect(str(board_db)); conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT goal_max_turns, max_runtime_seconds, max_retries FROM tasks WHERE id=?",
                           (build,)).fetchone()
    finally:
        conn.close()
    receipt("R8-loop-bounds-engine", str(row[0]) == "10" and str(row[1]) == "3600" and str(row[2]) == "2",
            f"build caps as DB columns: goal_max_turns={row[0]}, max_runtime_seconds={row[1]}, max_retries={row[2]}")

    # R9 — deterministic backstop
    ok9, detail9 = _verify_rejects_weakened_test()
    receipt("R9-deterministic-backstop", ok9, detail9)

    (RECEIPTS / "summary.txt").write_text("\n".join(LOG), encoding="utf-8")
    print(f"\nReceipts written to {RECEIPTS}")
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
        return 1
    print("ALL ENGINEERING PIPELINE RECEIPTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
