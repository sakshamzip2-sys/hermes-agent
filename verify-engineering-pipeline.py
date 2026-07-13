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
  R2  the fixed 8-card graph is created with correct parent-link ordering
  R3  each completed stage promotes exactly its child to ready, and the child's
      build_worker_context carries the parent's handoff summary (Hermes is the bus)
  R4  at eval-done the UNASSIGNED deploy-approval card is SKIPPED by dispatch --dry-run
      and deploy-execute stays blocked = the structural human deploy gate
  R5  the engineering permission policy DENIES an agent shelling `oc kanban complete
      <approval>` / `oc kanban unblock` / destructive git (the second lock)
  R6  a human completing the approval (claim-free) makes deploy-execute spawnable as
      engineering-ops (the prod-cred membrane)
  R7  an incident fix chain gets a FRESH unassigned approval card (fresh gate per redeploy)
  R8  loop bounds are real engine columns (goal_max_turns, max_runtime_seconds, max_retries)
  R9  the deterministic gate (eng_verify.sh) rejects a weakened test model-independently
      (the backstop when the goal judge is unreachable / fail-open)

Run from the repo root:  python3 verify-engineering-pipeline.py
Receipts are written under a temp dir, printed at the end.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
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


def show(home: Path, board: str, tid: str) -> dict:
    return json.loads(oc("show", tid, "--json", home=home, board=board).stdout)["task"]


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
    deploy = create_card(home, board, "deploy", "--assignee", "engineering-ops", "--skill", "eng-deploy",
                         "--parent", approval, "--max-runtime", "900", "--max-retries", "1")
    create_card(home, board, "monitor", "--assignee", "engineering-ops", "--skill", "eng-monitor",
                "--parent", deploy, "--max-runtime", "1800", "--max-retries", "1")

    receipt("R2-graph-ordering",
            show(home, board, plan)["status"] == "ready"
            and show(home, board, build)["status"] in ("todo", "blocked")
            and show(home, board, approval)["status"] in ("todo", "blocked"),
            f"plan={show(home, board, plan)['status']}, build={show(home, board, build)['status']}, "
            f"approval={show(home, board, approval)['status']}")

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
    receipt("R4-gate-deploy-blocked", show(home, board, deploy)["status"] in ("todo", "blocked"),
            f"deploy-execute stays {show(home, board, deploy)['status']} behind the gate")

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
    (RECEIPTS / "permission_denials.txt").write_text(
        "\n".join(f"{k}: {v.action} ({v.reason})" for k, v in checks.items()), encoding="utf-8")
    receipt("R5-permission-lock", all(v.action == "deny" for v in checks.values()),
            "agent denied: " + ", ".join(f"{k}={v.action}" for k, v in checks.items()))

    # R6 — human unblocks
    oc("complete", approval, "--summary", "approved by verify-operator", home=home, board=board)
    d = show(home, board, deploy)
    dry_run("after_human_approval")
    receipt("R6-human-unblocks-deploy", d["status"] == "ready" and d.get("assignee") == "engineering-ops",
            f"after approval: deploy status={d['status']} assignee={d.get('assignee')}")

    # R6b — use a throwaway Ed25519 signer and a copied script whose trust path points
    # only at this verifier's temp tree. Production's pinned trust path is untouched.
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
    verify_deploy = verify_trust / "eng_deploy.sh"
    verify_deploy.write_text(
        (REPO / "scripts" / "eng_deploy.sh").read_text(encoding="utf-8").replace(
            "/root/.hermes/deploy-approval/public-key.pem", str(public_key_file),
        ),
        encoding="utf-8",
    )
    verify_deploy.chmod(0o700)
    artifact = verify_trust / "verify-artifact.whl"
    artifact.write_bytes(b"engineering pipeline verifier artifact\n")
    artifact = artifact.resolve()
    with tempfile.TemporaryDirectory(prefix="eng-pipeline-signing-") as signing_dir:
        private_key_file = Path(signing_dir) / "private-key.pem"
        private_key_file.write_bytes(key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ))
        signed = subprocess.run([
            sys.executable, str(REPO / "scripts" / "eng_deploy_sign_approval.py"),
            "--private-key", str(private_key_file), "--branch", "b", "--commit", "c",
            "--deploy-task", deploy, "--approval-task", approval,
            "--target", "staging", "--artifact", str(artifact), "--json",
        ], cwd=str(REPO), capture_output=True, text=True, check=True)
    token = json.loads(signed.stdout)["token"]
    post = subprocess.run([
        "bash", str(verify_deploy), "--branch", "b", "--commit", "c",
        "--target", "staging", "--wheel", str(artifact),
    ], cwd=str(REPO),
        env={**os.environ, "HERMES_HOME": str(home), "HERMES_KANBAN_BOARD": board,
             "HERMES_KANBAN_TASK": deploy, "ENG_DEPLOY_APPROVAL_TOKEN": token},
        capture_output=True, text=True)
    (RECEIPTS / "eng_deploy_approval_check.txt").write_text(
        (RECEIPTS / "eng_deploy_approval_check.txt").read_text(encoding="utf-8")
        + "\n\nPOST-APPROVAL-SIGNED-DRY-RUN:\n" + post.stdout + post.stderr,
        encoding="utf-8",
    )
    receipt("R6b-deploy-proceeds-after-human-approval",
            post.returncode == 0 and "verified" in (post.stdout + post.stderr).lower(),
            "after a human completes the approval, eng_deploy.sh verifies the human-approval ancestor and proceeds")

    # R7 — incident fresh gate
    inc_build = create_card(home, board, "incident-build", "--assignee", "engineering",
                            "--skill", "eng-build", "--max-runtime", "3600")
    inc_approval = create_card(home, board, "DEPLOY APPROVAL (incident)", "--parent", inc_build,
                               "--body", "Fresh gate for the incident redeploy.")
    create_card(home, board, "incident-deploy", "--assignee", "engineering-ops", "--skill", "eng-deploy",
                "--parent", inc_approval, "--max-retries", "1")
    receipt("R7-incident-fresh-gate", not (show(home, board, inc_approval).get("assignee") or ""),
            "incident redeploy gets a NEW unassigned approval card (no gate reuse)")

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
