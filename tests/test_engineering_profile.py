"""Verify the engineering agent swarm (engineering + engineering-ops profiles) against
the REAL substrate.

The `engineering` profile is the COORDINATOR of a multi-agent software pipeline (ADR
docs/adr/0001-engineering-agent.md): one request becomes one kanban board with
parent-linked stage cards (plan -> build -> review -> security -> eval ->
deploy-approval -> deploy-execute -> monitor), each stage spawned as an isolated worker
pinned to a role skill. `engineering-ops` is the sibling membrane that alone holds
production credentials and owns deploy + monitor.

These tests prove the scaffold is real, not a placeholder, and lock in the design's
load-bearing safety properties as contracts:

  * both SOULs load through the real loader, keep the identity body inside 30-80 lines,
    are identity-only (no embedded workflows/fences), and encode their roles;
  * both configs pin the OC-router provider, commit no secret, and carry the human-gate
    deny rules (no worker can complete/unblock a kanban card; destructive git denied);
  * engineering-ops allowlists exactly one deploy script and holds no committed creds;
  * every stage skill exists, has valid frontmatter, and is discoverable by the real
    bundled-skills scanner; the profiles run lean and self-contained;
  * the eng-pipeline skill encodes the fixed 8-stage graph, the three bounded loops, and
    the human gate;
  * _bound binds both profiles on the API chat path;
  * scripts/eng_preflight.sh REALLY refuses when kanban.default_assignee is set;
  * scripts/eng_verify.sh REALLY rejects a weakened test (the deterministic gate);
  * scripts/eng_deploy.sh dry-runs safely and refuses --execute without a wired target;
  * the real installer picks up both profiles.

Real loaders, real discovery code, real subprocess runs, real file IO, no mocks.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import itertools
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CLI_COMMAND = [sys.executable, "-m", "hermes_cli.main"]
TEMPLATES = REPO / "profile_templates"
ENG = TEMPLATES / "engineering"
OPS = TEMPLATES / "engineering-ops"

ENG_SOUL = ENG / "SOUL.md"
OPS_SOUL = OPS / "SOUL.md"
ENG_CONFIG = ENG / "config.yaml"
OPS_CONFIG = OPS / "config.yaml"

ENG_STAGE_SKILLS = ["eng-pipeline", "eng-plan", "eng-build", "eng-review", "eng-security", "eng-eval"]
OPS_STAGE_SKILLS = ["eng-deploy", "eng-monitor", "eng-incident"]

VERIFY = REPO / "scripts" / "eng_verify.sh"
PREFLIGHT = REPO / "scripts" / "eng_preflight.sh"
DEPLOY = REPO / "scripts" / "eng_deploy.sh"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
OSV_WORKFLOW = REPO / ".github" / "workflows" / "osv-scanner.yml"
EUID = getattr(os, "geteuid", lambda: -1)()

SHARED_APPENDIX_MARKER = "## Using your skills"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _identity_body(soul_text: str) -> str:
    """The identity portion of a SOUL — everything BEFORE the shared self-evolution
    appendix. The 30-80 line discipline governs identity, not the fixed appendix (the
    appendix is verbatim boilerplate every profile carries)."""
    return soul_text.split(SHARED_APPENDIX_MARKER, 1)[0]


def _frontmatter(md_text: str) -> dict:
    assert md_text.startswith("---"), "SKILL.md must open with YAML frontmatter"
    _, fm, _body = md_text.split("---", 2)
    return yaml.safe_load(fm)


def _tree_snapshot(root: Path) -> dict[str, tuple[str, int, bytes | None]]:
    """Capture file content, type, and mode so rollback comparisons are exact."""
    snapshot = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        metadata = path.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISDIR(metadata.st_mode):
            snapshot[relative] = ("dir", mode, None)
        elif stat.S_ISREG(metadata.st_mode):
            snapshot[relative] = ("file", mode, path.read_bytes())
        elif stat.S_ISLNK(metadata.st_mode):
            snapshot[relative] = ("link", mode, os.readlink(path).encode())
        else:
            snapshot[relative] = ("other", mode, None)
    return snapshot


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _deploy_script_with_trust_anchor(tmp_path: Path, trust_root: Path) -> Path:
    trusted_key = trust_root / "deploy-approval" / "public-key.pem"
    trusted_key.parent.mkdir(parents=True, exist_ok=True)
    trusted_key.parent.chmod(0o700)
    script = tmp_path / "eng_deploy.sh"
    openssl = tmp_path / "test-openssl"
    openssl.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    openssl.chmod(0o755)
    script.write_text(
        DEPLOY.read_text(encoding="utf-8").replace(
            "/opt/opencomputer/deploy-control",
            str(tmp_path),
        ).replace(
            "/root/.hermes/deploy-approval/public-key.pem",
            str(trusted_key),
        ).replace(
            "/usr/bin/openssl",
            str(openssl),
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    launcher = tmp_path / "eng_deploy"
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    launcher.chmod(0o555)
    release_helper = tmp_path / "eng_deploy_release.py"
    release_helper.write_text("# test release helper\n", encoding="utf-8")
    release_helper.chmod(0o444)
    manifest_helper = tmp_path / "eng_release_manifest.py"
    manifest_helper.write_text("# test manifest helper\n", encoding="utf-8")
    manifest_helper.chmod(0o444)
    approval_signer = tmp_path / "eng_deploy_sign_approval.py"
    approval_signer.write_text("# test approval signer\n", encoding="utf-8")
    approval_signer.chmod(0o444)
    manifest = {
        "schema_version": 1,
        "git_commit": "c" * 40,
        "files": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (launcher, script, release_helper, manifest_helper, approval_signer)
        },
    }
    manifest_path = tmp_path / "control-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="ascii",
    )
    manifest_path.chmod(0o444)
    return script


def _signed_manual_deploy_approval_env(
    branch: str,
    commit: str,
    deploy_task: str,
    approval_task: str,
    *,
    public_key_file: Path | None = None,
    trust_root: Path | None = None,
    exp: int | None = None,
) -> dict[str, str]:
    """Mint the v1 token used only by argument-bearing direct human/test invocations."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    payload = {
        "v": 1,
        "scope": "eng-deploy-approval",
        "branch": branch,
        "commit": commit,
        "deploy_task": deploy_task,
        "approval_task": approval_task,
        "exp": exp if exp is not None else int(time.time()) + 300,
        "nonce": "test-nonce",
    }
    payload_b64 = _b64url(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    sig_b64 = _b64url(key.sign(payload_b64.encode("ascii")))
    public_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_key_text = base64.b64encode(public_raw).decode("ascii")
    env = {"ENG_DEPLOY_APPROVAL_TOKEN": f"{payload_b64}.{sig_b64}"}
    if trust_root is not None:
        trusted_key = trust_root / "deploy-approval" / "public-key.pem"
        trusted_key.parent.mkdir(parents=True, exist_ok=True)
        trusted_key.parent.chmod(0o700)
        trusted_key.write_text(public_key_text, encoding="utf-8")
        trusted_key.chmod(0o600)
    elif public_key_file is not None:
        public_key_file.write_text(public_key_text, encoding="utf-8")
        public_key_file.chmod(0o600)
        env["ENG_DEPLOY_APPROVAL_PUBLIC_KEY_FILE"] = str(public_key_file)
    else:
        env["ENG_DEPLOY_APPROVAL_PUBLIC_KEY"] = public_key_text
    return env


def _deploy_execute_fixture(
    tmp_path: Path, *, token_exp: int | None = None
) -> dict[str, object]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    control_root = tmp_path / "control"
    artifact_root = tmp_path / "artifacts"
    token_root = tmp_path / "approval" / "tokens"
    used_root = tmp_path / "approval" / "used"
    ledger_root = tmp_path / "deploy-ledger"
    trust_root = tmp_path / "trust-root"
    home = trust_root / ".hermes"
    for directory in (control_root, artifact_root, token_root, home):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)

    release_key = tmp_path / "release-public-key.pem"
    release_key.write_bytes(b"fixed release key\n")
    release_key.chmod(0o400)
    approval_key = Ed25519PrivateKey.generate()
    approval_public = tmp_path / "approval" / "public-key.pem"
    approval_public.parent.mkdir(parents=True, exist_ok=True)
    approval_public.parent.chmod(0o700)
    approval_public.write_text(
        base64.b64encode(
            approval_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode("ascii"),
        encoding="ascii",
    )
    approval_public.chmod(0o400)
    openssl = tmp_path / "openssl"
    openssl.write_text(
        f"""#!{sys.executable}
import sys
from pathlib import Path
from cryptography.hazmat.primitives.serialization import load_pem_public_key

arguments = sys.argv[1:]
key = load_pem_public_key(Path(arguments[arguments.index("-inkey") + 1]).read_bytes())
message = Path(arguments[arguments.index("-in") + 1]).read_bytes()
signature = Path(arguments[arguments.index("-sigfile") + 1]).read_bytes()
try:
    key.verify(signature, message)
except Exception:
    raise SystemExit(1)
""",
        encoding="utf-8",
    )
    openssl.chmod(0o555)

    helper = control_root / "eng_deploy_release.py"
    helper.write_text(
        f"""import fcntl
import os
from pathlib import Path
import sys
import time

concurrent = os.environ.get("FAKE_HELPER_CONCURRENT") == "1"
if concurrent:
    lock_path = Path(__file__).with_name("helper-concurrent.lock")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(73)
attempts = Path(__file__).with_name("helper-attempts")
count = int(attempts.read_text() if attempts.exists() else "0") + 1
attempts.write_text(str(count))
if concurrent:
    Path(__file__).with_name("helper-started").touch()
    release = Path(__file__).with_name("helper-release")
    deadline = time.monotonic() + 10
    while not release.exists():
        if time.monotonic() >= deadline:
            raise SystemExit(74)
        time.sleep(0.02)
arguments = sys.argv[1:]
commit = arguments[arguments.index("--commit") + 1]
artifact_sha256 = arguments[arguments.index("--artifact-sha256") + 1]
release = f"{{commit}}-{{artifact_sha256[:16]}}"
ledger_root = Path({str(ledger_root)!r})
if os.environ.get("FAKE_HELPER_CLEAN_FAIL") == "1":
    raise SystemExit(42)
if count == 1:
    ledger_root.mkdir(mode=0o700)
    journal = ledger_root / f".{{release}}.activation.json"
    journal.write_text("{{}}\\n", encoding="ascii")
    journal.chmod(0o600)
    raise SystemExit(42)
ledger_root.joinpath(f".{{release}}.activation.json").unlink(missing_ok=True)
ledger = ledger_root / f"{{release}}.json"
ledger.write_text("{{}}\\n", encoding="ascii")
ledger.chmod(0o444)
Path(__file__).with_name("helper-args").write_text("\\n".join(sys.argv[1:]))
""",
        encoding="utf-8",
    )
    helper.chmod(0o444)
    manifest_helper = control_root / "eng_release_manifest.py"
    manifest_helper.write_text("# test manifest helper\n", encoding="utf-8")
    manifest_helper.chmod(0o444)
    signer = control_root / "eng_deploy_sign_approval.py"
    signer.write_text("# test signer\n", encoding="utf-8")
    signer.chmod(0o444)
    launcher = control_root / "eng_deploy"
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    launcher.chmod(0o555)

    script = control_root / "eng_deploy.sh"
    script_text = DEPLOY.read_text(encoding="utf-8")
    replacements = {
        "/opt/opencomputer/deploy-control": str(control_root),
        "/root/.hermes/deploy-approval/public-key.pem": str(approval_public),
        "/root/.hermes/release-manifest/public-key.pem": str(release_key),
        "/root/.hermes/deploy-approval/tokens": str(token_root),
        "/root/.hermes/deploy-approval/used": str(used_root),
        "/root/deploy-artifacts": str(artifact_root),
        "/var/lib/opencomputer/deploy-ledger": str(ledger_root),
        "/root/.hermes/deploy-approval/deploy-flow.lock": str(
            tmp_path / "deploy-flow.lock"
        ),
        "/usr/bin/openssl": str(openssl),
        'APPROVAL_DB_TRUST_ROOT="/root"': f'APPROVAL_DB_TRUST_ROOT="{trust_root}"',
        'APPROVAL_DB_ROOT="/root/.hermes/kanban/boards"': (
            f'APPROVAL_DB_ROOT="{home / "kanban" / "boards"}"'
        ),
        "PRODUCTION_UID=0": f"PRODUCTION_UID={EUID}",
        '[ "$token_dir_uid" != "0" ]': (
            f'[ "$token_dir_uid" != "{EUID}" ]'
        ),
        '[ "$token_uid" != "0" ]': f'[ "$token_uid" != "{EUID}" ]',
    }
    for old, new in replacements.items():
        script_text = script_text.replace(old, new)
    script.write_text(script_text, encoding="utf-8")
    script.chmod(0o755)

    commit = "c" * 40
    control_manifest = {
        "schema_version": 1,
        "git_commit": commit,
        "files": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (launcher, script, helper, manifest_helper, signer)
        },
    }
    manifest_path = control_root / "control-manifest.json"
    manifest_path.write_text(
        json.dumps(control_manifest, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="ascii",
    )
    manifest_path.chmod(0o444)

    artifact = artifact_root / "candidate.whl"
    manifest = artifact_root / "candidate.manifest.json"
    signature = artifact_root / "candidate.manifest.sig"
    artifact.write_bytes(b"wheel\n")
    manifest.write_bytes(b"manifest\n")
    signature.write_bytes(b"signature\n")
    for path in (artifact, manifest, signature):
        path.chmod(0o400)

    def oc(arguments: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*CLI_COMMAND, "kanban", *arguments],
            cwd=str(REPO),
            env={**os.environ, "HERMES_HOME": str(home)},
            capture_output=True,
            text=True,
            check=True,
        )

    board = "resume"
    oc(["boards", "create", board, "--switch"])
    approval = json.loads(
        oc(["--board", board, "create", "APPROVAL", "--json"]).stdout
    )["id"]
    deploy = json.loads(
        oc(
            [
                "--board",
                board,
                "create",
                "deploy",
                "--assignee",
                "engineering-ops",
                "--parent",
                approval,
                "--json",
            ]
        ).stdout
    )["id"]
    oc(["--board", board, "complete", approval, "--summary", "human approved"])
    db_path = home / "kanban" / "boards" / board / "kanban.db"
    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    payload = {
        "v": 3,
        "scope": "eng-deploy-approval",
        "branch": "release/test",
        "commit": commit,
        "deploy_task": deploy,
        "approval_task": approval,
        "target": "maya-hermes-wheel",
        "artifact_basename": artifact.name,
        "artifact_sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
        "manifest_basename": manifest.name,
        "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "signature_basename": signature.name,
        "signature_sha256": hashlib.sha256(signature.read_bytes()).hexdigest(),
        "release_public_key_sha256": hashlib.sha256(release_key.read_bytes()).hexdigest(),
        "exp": token_exp if token_exp is not None else int(time.time()) + 300,
        "nonce": "resume-test",
    }
    payload_b64 = _b64url(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    token = f"{payload_b64}.{_b64url(approval_key.sign(payload_b64.encode('ascii')))}"
    token_file = token_root / f"{deploy}.token"
    token_file.write_text(token + "\n", encoding="ascii")
    token_file.chmod(0o600)
    return {
        "script": script,
        "home": home,
        "board": board,
        "approval": approval,
        "deploy": deploy,
        "token": token,
        "token_file": token_file,
        "used_root": used_root,
        "ledger_root": ledger_root,
        "control_root": control_root,
        "db_path": db_path,
    }


# --------------------------------------------------------------------------- #
# SOUL identity discipline (both membranes)
# --------------------------------------------------------------------------- #

def test_soul_identity_body_within_line_discipline():
    for soul in (ENG_SOUL, OPS_SOUL):
        body = _identity_body(soul.read_text(encoding="utf-8")).strip().splitlines()
        assert 30 <= len(body) <= 80, f"{soul.name} identity body is {len(body)} lines (want 30-80)"


def test_soul_is_identity_only_no_workflows_or_fences():
    for soul in (ENG_SOUL, OPS_SOUL):
        body = soul.read_text(encoding="utf-8")
        assert "## Identity" in body
        assert "## Boundaries and restrictions" in body
        # Multi-step workflows / shell belong in the eng-* skills, not the SOUL.
        assert "```" not in body, f"{soul.name} should hold identity, not code/workflows"


def test_soul_carries_shared_skill_routing_and_safe_learning_policy():
    for soul in (ENG_SOUL, OPS_SOUL):
        body = soul.read_text(encoding="utf-8")
        assert SHARED_APPENDIX_MARKER in body, f"{soul.name} missing 'Using your skills' appendix"
        assert "## Learning policy" in body, f"{soul.name} missing explicit learning policy"
        assert "Self-Evolution Loop (always on)" not in body
        assert "After EVERY task, update your memory" not in body
        assert "disabled" in body and "human" in body


def test_engineering_soul_encodes_the_coordinator_role():
    low = ENG_SOUL.read_text(encoding="utf-8").lower()
    assert "coordinator" in low, "engineering SOUL must establish the coordinator role"
    assert "not a coder" in low or "not a single agent" in low, "coordinator does not code"
    # It names the pipeline and its operating skill.
    assert "eng-pipeline" in low, "SOUL should point at the eng-pipeline skill"
    for stage in ("plan", "build", "review", "security", "eval", "deploy", "monitor"):
        assert stage in low, f"engineering SOUL must name the {stage} stage"
    # The human deploy gate is a first-class boundary.
    assert "human" in low and "gate" in low, "SOUL must establish the human deploy gate"


def test_ops_soul_encodes_deploy_monitor_and_sole_credentials():
    low = OPS_SOUL.read_text(encoding="utf-8").lower()
    assert "deploy" in low and "monitor" in low, "ops SOUL must own deploy + monitor"
    assert "credential" in low or "secret" in low, "ops SOUL must establish it holds the creds"
    assert "human" in low and ("gate" in low or "approv" in low), "ops SOUL must honor the human gate"


def test_engineering_soul_loads_through_the_real_loader(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "SOUL.md").write_text(ENG_SOUL.read_text(encoding="utf-8"), encoding="utf-8")
    code = (
        "from agent.prompt_builder import load_soul_md;"
        "c = load_soul_md();"
        "print('LOADED' if c and 'Engineering Coordinator' in c else 'MISSING')"
    )
    env = {**os.environ, "HERMES_HOME": str(home)}
    r = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), env=env,
                       capture_output=True, text=True)
    assert "LOADED" in r.stdout, f"stdout={r.stdout!r} stderr={r.stderr[-800:]!r}"


# --------------------------------------------------------------------------- #
# config: provider pin, no secret, and the human-gate deny rules
# --------------------------------------------------------------------------- #

def test_configs_pin_provider_and_keep_no_secret():
    for cfg_path in (ENG_CONFIG, OPS_CONFIG):
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        model = cfg.get("model")
        assert isinstance(model, dict), f"{cfg_path.parent.name}: model must pin a provider block"
        assert model.get("provider") and model.get("base_url"), f"{cfg_path.parent.name}: provider/base_url must be pinned"
        assert "api_key" not in model, f"{cfg_path.parent.name}: api_key must NOT be committed"


def test_human_gate_deny_rules_deny_the_real_evasion_forms():
    """The permission layer (defense-in-depth on the human gate + brief §8 destructive
    guardrails) must DENY the realistic shell forms, not just the canonical spelling.
    Tested behaviorally via the real permission engine so it is robust to rule wording
    and catches the substring-glob evasions the audit found (--board between the words,
    double space, flag reorder)."""
    import tools.permission_rules as pr
    must_deny = [
        "oc kanban complete t6",
        "oc kanban --board b complete t6",   # the standard form — must be caught
        "oc kanban  complete t6",            # double space
        "oc kanban --board b unblock t6",
        "git push --force origin main",
        "git push  --force origin main",     # double space
        "git reset --hard HEAD~1",
        "rm -rf /tmp/x",
    ]
    for cfg_path in (ENG_CONFIG, OPS_CONFIG):
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        pol = pr.build_policy(cfg["permissions"])
        for cmd in must_deny:
            assert pr.decide(pol, "terminal", {"command": cmd}).action == "deny", (
                f"{cfg_path.parent.name}: permission engine did NOT deny {cmd!r}"
            )
        # And the kanban_unblock tool rule (bare tool name) must deny the tool path.
        assert pr.decide(pol, "kanban_unblock", {"task_id": "t6"}).action == "deny", (
            f"{cfg_path.parent.name}: kanban_unblock tool not denied"
        )
    # The engineering membrane must additionally deny reading another profile's .env.
    eng_pol = pr.build_policy(yaml.safe_load(ENG_CONFIG.read_text())["permissions"])
    assert eng_pol and pr.decide(eng_pol, "terminal",
        {"command": "cat ~/.hermes/profiles/engineering-ops/.env"}).action == "deny", (
        "engineering must deny reading the ops profile .env")


def test_eval_grader_model_is_guaranteed_different_from_reviewers():
    """Grader independence must not rely on the profile default: eng-eval pins a model,
    and eng-review/eng-security pin a DIFFERENT one, so the pins provably differ."""
    import re
    def pinned_model(skill_name: str) -> str:
        text = (ENG / "skills" / skill_name / "SKILL.md").read_text(encoding="utf-8")
        m = re.search(r"--model\s+(claude-[a-z0-9-]+)", text)
        assert m, f"{skill_name} does not pin a --model"
        return m.group(1)
    eval_model = pinned_model("eng-eval")
    review_model = pinned_model("eng-review")
    security_model = pinned_model("eng-security")
    assert eval_model != review_model, f"eval model {eval_model} must differ from reviewer {review_model}"
    assert eval_model != security_model, f"eval model {eval_model} must differ from security {security_model}"


def test_ops_allowlists_exactly_one_deploy_launcher_and_eng_does_not():
    ops = yaml.safe_load(OPS_CONFIG.read_text(encoding="utf-8"))
    allow = (ops.get("permissions") or {}).get("allow") or []
    deploy_rules = [a for a in allow if "eng_deploy" in a]
    assert deploy_rules == ["Bash(/opt/opencomputer/deploy-control/eng_deploy)"], (
        f"engineering-ops must allow only the zero-argument deploy launcher, got {allow}"
    )

    eng = yaml.safe_load(ENG_CONFIG.read_text(encoding="utf-8"))
    eng_allow = (eng.get("permissions") or {}).get("allow") or []
    assert not any("eng_deploy" in a for a in eng_allow), "engineering (pre-deploy) must NOT allow the deploy script"


def test_ops_allowlists_exactly_the_two_zero_arg_incident_cli_verbs():
    """ADR-0004: the incident-filing CLI allow entries must be the literal zero-argument
    forms — no wildcards, no argument templating — since the payload rides the card's own
    INCIDENT-DRAFT-V1 comment, never argv."""
    ops = yaml.safe_load(OPS_CONFIG.read_text(encoding="utf-8"))
    allow = (ops.get("permissions") or {}).get("allow") or []
    incident_rules = [a for a in allow if "incident" in a]
    assert sorted(incident_rules) == sorted(
        ["Bash(oc kanban incident-validate)", "Bash(oc kanban incident-file)"]
    ), f"engineering-ops must allow exactly the two zero-argument incident CLI verbs, got {allow}"
    for rule in incident_rules:
        assert "*" not in rule, f"incident CLI allow rule must not be a wildcard: {rule!r}"

    # The addition is two more allowlisted terminal commands, not a new toolset — the
    # membrane's toolset stays byte-identical.
    assert ops["platform_toolsets"]["cli"] == ["terminal", "no_mcp"]


def test_ops_deny_rules_unchanged_by_incident_intake():
    """The two new incident allow entries (ADR-0004) must not have touched any deny
    rule — deny > allow still holds and the human-gate/destructive-git denies are exactly
    what they were before the incident-intake work."""
    ops = yaml.safe_load(OPS_CONFIG.read_text(encoding="utf-8"))
    deny = (ops.get("permissions") or {}).get("deny") or []
    assert deny == [
        "Bash(*kanban*complete*)",
        "Bash(*kanban*unblock*)",
        "Bash(*kanban_db*)",
        "kanban_unblock",
        "Bash(*push*--force*)",
        "Bash(*push*-f *)",
        "Bash(*reset*--hard*)",
        "Bash(*rm*-rf*)",
        "Bash(*rm *-r *-f*)",
        "Bash(*git clean*-fd*)",
    ]


def test_ops_terminal_is_approval_gated_except_reviewed_entrypoints():
    import tools.permission_rules as pr

    cfg = yaml.safe_load(OPS_CONFIG.read_text(encoding="utf-8"))
    assert cfg["terminal"] == {
        "backend": "local",
        "trusted_startup_environment": True,
    }
    assert cfg["approvals"]["permissions_ask_mode"] == "deny"
    policy = pr.build_policy(cfg["permissions"])
    assert pr.decide(
        policy,
        "terminal",
        {"command": "/opt/opencomputer/deploy-control/eng_deploy"},
    ).action == "allow"
    assert pr.decide(
        policy, "terminal", {"command": "/opt/opencomputer/deploy-control/agent_install.sh"}
    ).action == "allow"
    assert pr.decide(policy, "terminal", {"command": "cat /root/.hermes/.env"}).action == "ask"
    assert pr.decide(policy, "terminal", {"command": "curl https://example.invalid"}).action == "ask"
    assert pr.decide(policy, "terminal", {"command": "python3 -c 'import os'"}).action == "ask"
    assert pr.decide(
        policy, "terminal", {"command": "<REPO>/scripts/agent_monitor.sh --slug demo"}
    ).action == "ask"
    for command in (
        "/opt/opencomputer/deploy-control/agent_install.sh --slug demo",
        "/opt/opencomputer/deploy-control/agent_install.sh --slug demo; id",
        "/opt/opencomputer/deploy-control/agent_install.sh && cat /root/.hermes/.env",
    ):
        assert pr.decide(policy, "terminal", {"command": command}).action == "ask"
    allow = cfg["permissions"]["allow"]
    install_rules = [rule for rule in allow if "agent_install.sh" in rule]
    assert install_rules == ["Bash(/opt/opencomputer/deploy-control/agent_install.sh)"]


def test_ops_gateway_worker_permissions_ask_is_a_hard_deny(monkeypatch):
    """A gateway worker cannot turn an ask, yolo, or smart verdict into consent."""
    import tools.approval as approval
    import tools.permission_rules as pr

    cfg = yaml.safe_load(OPS_CONFIG.read_text(encoding="utf-8"))
    policy = pr.build_policy(cfg["permissions"])
    monkeypatch.setattr(pr, "load_live_policy", lambda session_id="": policy)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
    monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: True)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", True)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)

    blocked = approval._check_all_command_guards_impl(
        "cat /root/.hermes/profiles/engineering-ops/.env", "local"
    )
    allowed = approval._check_all_command_guards_impl(
        "/opt/opencomputer/deploy-control/eng_deploy", "local"
    )

    assert blocked["approved"] is False
    assert "permissions_ask_mode is deny" in blocked["message"]
    assert allowed["approved"] is True


def test_ops_permissions_config_load_failure_fails_closed_beneath_yolo(monkeypatch):
    """An unreadable policy must not silently turn the ops allowlist into consent."""
    import tools.approval as approval

    def fail_config():
        raise OSError("denied")

    monkeypatch.setattr("hermes_cli.config.load_config", fail_config)
    monkeypatch.setattr(approval, "_is_interactive_cli", lambda: False)
    monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: True)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", True)

    result = approval._check_all_command_guards_impl("cat /root/.hermes/.env", "local")

    assert result["approved"] is False
    assert "permissions_ask_mode is deny" in result["message"]


def test_ops_skills_do_not_require_an_open_shell():
    deploy = (OPS / "skills" / "eng-deploy" / "SKILL.md").read_text(encoding="utf-8")
    monitor = (OPS / "skills" / "eng-monitor" / "SKILL.md").read_text(encoding="utf-8")
    deploy_flat = " ".join(deploy.split())

    assert deploy.count(
        'terminal(command="/opt/opencomputer/deploy-control/eng_deploy", timeout=600)'
    ) == 1
    assert "No model arguments" in deploy
    assert "RELEASE-MATERIALS RECEIPT" in deploy
    assert "kanban read/comment/block tools only" in deploy
    assert "root-owned task token file" in deploy
    assert "Environment-injected tokens are a direct human/test facility" in deploy
    assert "rebuilds the wheel from the signed commit offline" in deploy_flat
    assert "atomically switches" in deploy_flat
    assert "an active predecessor must recover identity and health" in deploy_flat
    assert "an inactive/failed predecessor remains stopped" in deploy_flat
    assert "never healthy" in deploy_flat
    assert "fresh signed release and human-gated deployment" in deploy_flat
    assert "post-success rollback requires" in deploy_flat
    assert "terminal(" not in monitor
    assert "EXTERNAL MONITOR RECEIPT" in monitor
    assert "COORDINATOR MONITOR ATTESTATION" in monitor
    assert "no digest field inside the JSON" in monitor
    assert "UTF-8 bytes after `json=`" in monitor
    assert "strictly increasing probe UTCs" in monitor
    assert "One immediate successful probe can never close" in monitor
    assert "MISSING_REVIEWED_MONITOR_RECEIPT" in monitor
    assert "No arbitrary unattended shell commands" in monitor


def test_ci_aggregate_is_detector_bound_and_has_explicit_lane_policy():
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    gate = workflow["jobs"]["all-checks-pass"]
    osv_jobs = yaml.safe_load(OSV_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert osv_jobs["scan"]["with"]["results-file-name"] == "osv-results.sarif"
    download_step = next(
        step
        for step in osv_jobs["emit-status"]["steps"]
        if step.get("name") == "Download SARIF result"
    )
    assert download_step["with"]["name"] == "OSV Scanner SARIF file"
    # NOTE(merge): the upstream sync extended the gate — typecheck was folded
    # into js-tests, and e2e-desktop / lockfile-diff / review-labels became
    # gated lanes. The gate is a strict superset of the old policy.
    required_jobs = {
        "detect", "tests", "lint", "js-tests", "docs-site", "history-check",
        "contributor-check", "uv-lockfile", "docker-lint", "docker",
        "supply-chain", "osv-scanner", "e2e-desktop", "lockfile-diff",
        "review-labels",
    }
    assert set(gate["needs"]) == required_jobs

    step = next(item for item in gate["steps"] if "run" in item)
    run = step["run"]
    env = step["env"]
    # NOTE(merge): the gate now reads every lane result from ONE
    # `NEEDS: toJSON(needs)` payload instead of per-lane env vars — same
    # detector-bound policy, single source of truth.
    assert env["NEEDS"] == "${{ toJSON(needs) }}"
    assert 'if results.get("detect") != "success"' in run
    assert "detect emitted malformed lane outputs" in run
    assert 'required_result = "success" if should_run else "skipped"' in run
    assert '"docker": python_changed or frontend_changed or docker_changed' in run
    assert "All checks passed (or were skipped)" not in run

    expected_if = {
        "tests": "needs.detect.outputs.python == 'true'",
        "lint": "needs.detect.outputs.python == 'true'",
        "js-tests": "needs.detect.outputs.frontend == 'true'",
        "docs-site": "needs.detect.outputs.site == 'true'",
        "history-check": "needs.detect.outputs.event_name == 'pull_request'",
        "contributor-check": "needs.detect.outputs.python == 'true'",
        "docker-lint": "needs.detect.outputs.docker_meta == 'true'",
        # NOTE(merge): upstream PR-gated the reusable docker.yml call so its
        # container-publish environment secrets never cross this call — trusted
        # main pushes run docker.yml directly instead. Track that security change.
        "docker": (
            "needs.detect.outputs.event_name == 'pull_request' && "
            "(needs.detect.outputs.python == 'true' || "
            "needs.detect.outputs.frontend == 'true' || "
            "needs.detect.outputs.docker_meta == 'true')"
        ),
        "e2e-desktop": (
            "needs.detect.outputs.python == 'true' || "
            "needs.detect.outputs.frontend == 'true'"
        ),
        "lockfile-diff": (
            "needs.detect.outputs.event_name == 'pull_request' && "
            "needs.detect.outputs.npm_lock == 'true'"
        ),
        # NOTE(merge): review-labels now also fires on supply-chain critical
        # findings, so it needs [detect, supply-chain] and is always()-guarded;
        # asserted separately below the loop.
        "supply-chain": (
            "needs.detect.outputs.event_name == 'pull_request' && "
            "(needs.detect.outputs.scan == 'true' || needs.detect.outputs.deps == 'true')"
        ),
    }
    for job, condition in expected_if.items():
        assert jobs[job]["needs"] == "detect"
        assert jobs[job]["if"] == condition
    assert jobs["review-labels"]["needs"] == ["detect", "supply-chain"]
    assert jobs["review-labels"]["if"] == (
        "always() && needs.detect.outputs.event_name == 'pull_request' && "
        "(needs.detect.outputs.ci_review == 'true' || "
        "needs.detect.outputs.mcp_catalog == 'true' || "
        "needs.supply-chain.outputs.critical_findings == 'true')"
    )
    assert "if" not in jobs["uv-lockfile"]
    assert "if" not in jobs["osv-scanner"]

    aggregate_code = run.split("python3 <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    compiled_gate = compile(aggregate_code, "ci-all-checks-pass", "exec")
    # NOTE(merge): the gate reads ONE `NEEDS: toJSON(needs)` JSON payload
    # (upstream design) instead of one env var per lane. The simulation
    # builds that payload; the invariants proven are unchanged.
    gated_jobs = sorted(required_jobs - {"detect"})
    flag_names = (
        "python", "frontend", "site", "scan", "deps", "npm_lock",
        "docker_meta", "mcp_catalog", "ci_review",
    )

    def gate_rc(needs_payload: dict) -> int:
        import tempfile

        previous = os.environ.copy()
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".out", delete=False) as fh:
                gh_output = fh.name
            os.environ.clear()
            os.environ.update({
                "NEEDS": json.dumps(needs_payload),
                "GITHUB_OUTPUT": gh_output,
            })
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    exec(compiled_gate, {})
                except SystemExit as exc:
                    return int(exc.code or 0)
            return 0
        finally:
            os.environ.clear()
            os.environ.update(previous)
            try:
                os.unlink(gh_output)
            except OSError:
                pass

    def expected_lanes(flags: dict[str, bool], event_name: str) -> dict[str, bool]:
        is_pr = event_name == "pull_request"
        return {
            "tests": flags["python"],
            "lint": flags["python"],
            "js-tests": flags["frontend"],
            "e2e-desktop": flags["python"] or flags["frontend"],
            "docs-site": flags["site"],
            "history-check": is_pr,
            "contributor-check": flags["python"],
            "uv-lockfile": True,
            "lockfile-diff": is_pr and flags["npm_lock"],
            "docker-lint": flags["docker_meta"],
            "docker": flags["python"] or flags["frontend"] or flags["docker_meta"],
            "supply-chain": is_pr and (flags["scan"] or flags["deps"]),
            "review-labels": is_pr and (flags["ci_review"] or flags["mcp_catalog"]),
            "osv-scanner": True,
        }

    def aggregate_needs(flags: dict[str, bool], event_name: str) -> dict:
        selected = expected_lanes(flags, event_name)
        payload = {
            "detect": {
                "result": "success",
                "outputs": {
                    "event_name": event_name,
                    **{name: str(value).lower() for name, value in flags.items()},
                },
            }
        }
        for job in gated_jobs:
            payload[job] = {
                "result": "success" if selected[job] else "skipped"
            }
        return payload

    # Exhaustively prove the aggregate truth table matches the lane selectors.
    for values in itertools.product((False, True), repeat=len(flag_names)):
        flags = dict(zip(flag_names, values, strict=True))
        for event_name in ("push", "pull_request"):
            assert gate_rc(aggregate_needs(flags, event_name)) == 0

    all_true = {name: True for name in flag_names}
    selected_case = aggregate_needs(all_true, "pull_request")
    for job in gated_jobs:
        broken = json.loads(json.dumps(selected_case))
        broken[job]["result"] = "skipped"
        assert gate_rc(broken) == 1, f"selected {job} must not accept skipped"
    all_false = {name: False for name in flag_names}
    unselected_case = aggregate_needs(all_false, "push")
    for job in expected_if:
        broken = json.loads(json.dumps(unselected_case))
        broken[job]["result"] = "success"
        assert gate_rc(broken) == 1, f"unselected {job} must require skipped"
    malformed = json.loads(json.dumps(selected_case))
    malformed["detect"]["outputs"]["docker_meta"] = ""
    assert gate_rc(malformed) == 1
    detect_failed = json.loads(json.dumps(selected_case))
    detect_failed["detect"]["result"] = "failure"
    assert gate_rc(detect_failed) == 1


def test_no_committed_secrets_or_env_in_templates():
    """Hardening patch (c): no deploy-scope credentials in the templates. Prod secrets
    live only in the runtime engineering-ops .env, never in the committed tree."""
    secret_shaped = ("api_key:", "aws_secret", "aws_access_key", "razorpay", "password:",
                     "token:", "-----begin", "database_url:")
    for template in (ENG, OPS):
        # No .env shipped at all.
        assert not (template / ".env").exists(), f"{template.name} must not ship a .env"
        for f in template.rglob("*"):
            if f.is_file() and f.suffix in (".yaml", ".yml", ".md", ".env"):
                low = f.read_text(encoding="utf-8", errors="ignore").lower()
                for pat in secret_shaped:
                    assert pat not in low, f"{f.relative_to(REPO)} contains secret-shaped token {pat!r}"


def test_engineering_disables_kanban_auto_decompose():
    """The board shape must be deterministic for the human gate to hold — no self-fanout."""
    for cfg_path in (ENG_CONFIG, OPS_CONFIG):
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        assert (cfg.get("kanban") or {}).get("auto_decompose") is False, (
            f"{cfg_path.parent.name}: kanban.auto_decompose must be False"
        )


# --------------------------------------------------------------------------- #
# Stage skills: existence, frontmatter, discovery, self-contained lean run
# --------------------------------------------------------------------------- #

def test_all_stage_skills_exist_with_valid_frontmatter():
    for name in ENG_STAGE_SKILLS:
        skill = ENG / "skills" / name / "SKILL.md"
        assert skill.is_file(), f"missing engineering skill: {name}"
        fm = _frontmatter(skill.read_text(encoding="utf-8"))
        assert fm.get("name") == name, f"{name}: frontmatter name mismatch {fm.get('name')!r}"
        assert fm.get("description"), f"{name}: needs a description (drives NL selection)"
    for name in OPS_STAGE_SKILLS:
        skill = OPS / "skills" / name / "SKILL.md"
        assert skill.is_file(), f"missing engineering-ops skill: {name}"
        fm = _frontmatter(skill.read_text(encoding="utf-8"))
        assert fm.get("name") == name, f"{name}: frontmatter name mismatch {fm.get('name')!r}"
        assert fm.get("description"), f"{name}: needs a description"


def test_stage_skills_discoverable_by_the_real_scanner():
    sys.path.insert(0, str(REPO))
    from tools.skills_sync import _discover_bundled_skills

    eng_found = {name for name, _ in _discover_bundled_skills(ENG / "skills")}
    assert set(ENG_STAGE_SKILLS).issubset(eng_found), f"engineering skills not all discoverable: {eng_found}"
    assert {"claude-code", "codex"}.issubset(eng_found), f"pinned CLI skills missing: {eng_found}"

    ops_found = {name for name, _ in _discover_bundled_skills(OPS / "skills")}
    assert set(OPS_STAGE_SKILLS).issubset(ops_found), f"ops skills not all discoverable: {ops_found}"


def test_team_brains_fit_and_encode_stage_handoffs():
    """The reviewed playbooks must remain loadable in one worker turn and expose the
    evidence contract consumed by the next stage."""
    skills = {
        "eng-plan": ENG / "skills" / "eng-plan" / "SKILL.md",
        "eng-build": ENG / "skills" / "eng-build" / "SKILL.md",
        "eng-review": ENG / "skills" / "eng-review" / "SKILL.md",
        "eng-security": ENG / "skills" / "eng-security" / "SKILL.md",
        "eng-eval": ENG / "skills" / "eng-eval" / "SKILL.md",
        "eng-deploy": OPS / "skills" / "eng-deploy" / "SKILL.md",
        "eng-monitor": OPS / "skills" / "eng-monitor" / "SKILL.md",
        "eng-incident": OPS / "skills" / "eng-incident" / "SKILL.md",
    }
    required = {
        "eng-plan": ("GOALS / NON-GOALS", "ALTERNATIVES", "TEST STRATEGY", "spec_sha256", "ROLLBACK"),
        "eng-build": ("DEPLOY ARTIFACT", "VERIFICATION EVIDENCE", "SELF-REVIEW", "base_exit", "OBSERVED, NOT CHANGED"),
        "eng-review": ("BLOCKING", "SHOULD", "NIT", "VERIFIED BY RUNNING", "NOT CHECKED"),
        "eng-security": ("STRIDE-lite", "candidate mismatch", "T+750", "exploit scenario", "CHECKED-CLEAN"),
        "eng-eval": ("RISK ASSESSMENT", "ACCEPTANCE MATRIX", "PASS-WITH-NAMED-GAPS", "FLAKES", "NOT TESTED"),
        "eng-deploy": ("PRE-DEPLOY RECORD", "WINDOW ATTESTATION", "DRY-RUN-VERIFIED-NOOP", "prod_state", "UNMEASURED"),
        "eng-monitor": ("HYPOTHESES", "Window-end closeout", "DEGRADED-WATCH", "PRE-EXISTING-DEGRADATION", "COVERAGE"),
        "eng-incident": ("MITIGATION:", "SUSPECTED CAUSE", "POSTMORTEM-LITE", "INCIDENT-CAP-ATTESTATION", "recovery confirmed"),
    }
    for name, path in skills.items():
        text = path.read_text(encoding="utf-8")
        assert len(text.splitlines()) <= 250, f"{name} exceeds the 250-line worker-load cap"
        for token in required[name]:
            assert token in text, f"{name} missing reviewed contract token {token!r}"

    assert (ENG / "skills" / "eng-review" / "references" / "checklist.md").is_file()
    assert (ENG / "skills" / "eng-eval" / "references" / "checklist.md").is_file()


def test_team_brains_close_reviewed_false_pass_paths():
    review = (ENG / "skills" / "eng-review" / "SKILL.md").read_text(encoding="utf-8")
    plan = (ENG / "skills" / "eng-plan" / "SKILL.md").read_text(encoding="utf-8")
    build = (ENG / "skills" / "eng-build" / "SKILL.md").read_text(encoding="utf-8")
    eval_skill = (ENG / "skills" / "eng-eval" / "SKILL.md").read_text(encoding="utf-8")
    deploy = (OPS / "skills" / "eng-deploy" / "SKILL.md").read_text(encoding="utf-8")
    assert "env -i" not in review, "a scrubbed environment must not be mislabeled as isolation"
    assert 'git -C <worktree> worktree add "$TMP/base-probe"' not in review
    assert "$HERMES_HOME/runtime/eng_eval" in review
    assert "downstream bubblewrap evaluator" in review
    assert "anything except `?? SPEC.md`" in review
    assert "Never accept a base supplied only by the builder" in review
    assert "at least 2 materially distinct approaches" in plan
    assert "networkless" in eval_skill.lower() and "bubblewrap" in eval_skill.lower()
    assert "PASS-UNTRUSTED" in eval_skill
    assert "NO candidate tests" not in eval_skill
    assert "1-3 verified slice commits" in plan
    assert "planner-pinned true branch point" in build
    assert "older merged deliveries carry them too" in build
    assert "wired target, retained wheel path" in build and "version_stamp" in build
    assert "MUST NOT enumerate the board" in deploy
    assert "post a durable `PRE-DEPLOY RECORD`" in deploy
    assert "UNMEASURED(<why>)" in deploy


def test_non_deploy_pipeline_skills_do_not_claim_windows_support():
    paths = (
        ENG / "skills" / "eng-build" / "SKILL.md",
        ENG / "skills" / "eng-review" / "SKILL.md",
        ENG / "skills" / "eng-eval" / "SKILL.md",
        OPS / "skills" / "eng-monitor" / "SKILL.md",
        OPS / "skills" / "eng-incident" / "SKILL.md",
    )
    for path in paths:
        platforms = _frontmatter(path.read_text(encoding="utf-8")).get("platforms")
        assert platforms == ["linux"], f"{path.parent.name} uses the Linux-only engineering runtime"


def test_build_delegates_candidate_execution_and_rejects_dirty_baseline():
    build = (ENG / "skills" / "eng-build" / "SKILL.md").read_text(encoding="utf-8")
    orient = build.split("### 1. Budget plan", 1)[0]
    normalized = " ".join(orient.split())

    resume_dirty = orient.index("git status --porcelain=v1")
    add = orient.index('git worktree add --detach "$BASELINE_WT" "$BASE"')
    recheck = orient.index('BASELINE_HEAD=$(git -C "$BASELINE_WT" rev-parse --verify')
    inspect = orient.index('git -C "$BASELINE_WT" status --porcelain=v1')
    remove = orient.index('git worktree remove --force "$BASELINE_WT"')
    assert resume_dirty < add < recheck < inspect < remove, (
        "resume leftovers must fail before the detached BASE is inspected and removed"
    )
    assert "HEAD differs" in orient and "FULL `$BASE`" in orient
    assert "DIRTY-RESUME" in orient and "uncommitted leftovers" in orient
    assert "BASELINE-DIRTY" in orient and "Cleanup failure BLOCKS" in orient
    assert "base_exit=NOT_EXECUTED_BUILD" in orient
    assert "final_exit=DELEGATED_TO_ENG_EVAL" in orient
    assert "networkless bubblewrap evaluator" in normalized
    assert "`env -i`, a timeout, or a disposable worktree is NOT isolation" in normalized
    assert "codex exec" not in build
    assert "--safe-mode" in build
    assert "--allowedTools 'Read(./**) Edit(./**) Write(./**)'" in build
    assert "--allowedTools 'Read Edit Write Bash'" not in build
    assert "--disallowedTools 'Bash WebFetch WebSearch'" in build
    assert "There is no shell-capable fallback" in build


def test_review_delegates_candidate_execution_instead_of_running_it_on_host():
    review = (ENG / "skills" / "eng-review" / "SKILL.md").read_text(encoding="utf-8")
    workflow = (ENG / "skills" / "eng-review" / "workflows" / "engineering-review.js").read_text(
        encoding="utf-8"
    )
    execution = review.split("5. **Candidate execution", 1)[1].split("6. **Deep read", 1)[0]
    normalized = " ".join(execution.split())

    assert "env -i" not in review
    assert "sandboxed" not in execution.lower(), "review must not overstate process isolation"
    assert "Do not invoke it from review" in normalized
    assert "$HERMES_HOME/runtime/eng_eval" in execution and "bubblewrap" in execution
    assert "one NOT CHECKED row per command" in execution
    for host_command in ("pytest <", "--collect-only", "worktree add"):
        assert host_command not in execution, f"review must defer candidate execution, found {host_command!r}"
    for stale_permission in (
        "tests cannot run at all",
        "your own test runs",
        "probe worktrees under $TMP are explicitly allowed",
    ):
        assert stale_permission not in review, f"stale host-execution path remains: {stale_permission!r}"
    assert "Run only inspection commands" in workflow


def test_eval_local_named_gaps_path_requires_networkless_candidate_tests_without_trusting_them():
    skill = (ENG / "skills" / "eng-eval" / "SKILL.md").read_text(encoding="utf-8")
    normalized = " ".join(skill.split())
    checklist = (ENG / "skills" / "eng-eval" / "references" / "checklist.md").read_text(
        encoding="utf-8"
    )
    decision = skill.split("### 8. Verdict (decision table)", 1)[1].split("### 9.", 1)[0]
    ingest = skill.split("### 0.", 1)[1].split("### 1.", 1)[0]

    named = decision.split("**PASS-WITH-NAMED-GAPS**", 1)[1].split("- **FAIL**", 1)[0]
    named_normalized = " ".join(named.split())
    assert "local_sandbox" in named and "operator-owned" in named
    assert "every BEHAVIORAL criterion" in named and "NOT TESTED" in named
    assert "Complete the eval card" in named_normalized
    assert "unassigned human approval" in named_normalized
    assert "does not assert candidate behavior passed" in named_normalized
    assert "UNVERIFIABLE" in ingest and "NOT TESTED" in ingest and "step 8" in ingest
    assert "or BLOCKED" not in ingest
    assert "OC_EVAL_OPERATOR_PYTEST_UNTRUSTED" in named
    assert "every changed candidate-owned test ran networklessly and returned zero" in named_normalized
    assert "nonzero/collection-error/timeout result from mandatory networkless candidate tests" in decision
    assert "PASS-UNTRUSTED" in normalized
    assert "candidate-owned tests never count as trusted proof" in normalized.lower()
    assert "NO candidate tests" not in skill
    assert "0 trusted candidate-owned tests" in checklist
    assert "PASS-WITH-NAMED-GAPS" in checklist


# These tests run directly in the CI slice; nesting pytest here races Bubblewrap namespace setup.
def test_eval_contract_declares_real_networkless_candidate_test_regressions():
    runtime_tests = (REPO / "tests" / "test_candidate_local_host.py").read_text(encoding="utf-8")
    test_workflow = (REPO / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    dev_dependencies = pyproject.split("dev = [", 1)[1].split("]", 1)[0]
    assert "sudo apt-get install --yes bubblewrap" in test_workflow
    assert '"numpy==2.4.3"' in dev_dependencies
    test_names = (
        "test_known_failing_candidate_test_executes_in_real_networkless_bwrap",
        "test_candidate_collection_error_blocks_approval_in_real_networkless_bwrap",
        "test_passing_candidate_test_runs_in_sandbox_but_remains_untrusted",
    )
    for test_name in test_names:
        assert f"def {test_name}" in runtime_tests
    assert 'assert "--unshare-all" in candidate_commands[0]' in runtime_tests
    assert 'assert "PASS-UNTRUSTED" in evidence' in runtime_tests
    assert runtime_tests.count('assert "OC_EVAL_CANDIDATE_TESTS_UNTRUSTED FAIL" in evidence') >= 2

def test_monitor_requires_coordinator_attestation_before_incident_opened():
    monitor = (OPS / "skills" / "eng-monitor" / "SKILL.md").read_text(encoding="utf-8")
    incident = (OPS / "skills" / "eng-incident" / "SKILL.md").read_text(encoding="utf-8")
    escalation = monitor.split("### A6.", 1)[1].split("### A8.", 1)[0]
    factory = monitor.split("- **Factory monitor", 1)[1].split("- **Deploy monitor", 1)[0]
    factory_flat = " ".join(factory.split())
    normalized_incident = " ".join(incident.split())

    assert "INCIDENT-REQUESTED" in escalation
    attestation = escalation.index("INCIDENT-CARD-ATTESTATION")
    lookup = escalation.index("kanban_get")
    permission = escalation.index("Only after BOTH checks pass")
    assert attestation < lookup < permission
    for binding in ("coordinator-authored", "eng-incident", "component", "parented to this monitor"):
        assert binding in escalation
    assert "A6 ran; name the incident card" not in escalation
    assert "--open-incident" not in monitor
    assert "open an incident chain" not in monitor
    assert "grounds to open an incident" not in monitor
    assert "FACTORY-INCIDENT-REQUESTED" in factory
    assert "script output never proves an incident" in factory_flat
    assert "INCIDENT-OPENED" not in factory and "--open-incident" not in factory
    assert "coordinator-created incident card" in incident
    assert "INCIDENT-CARD-ATTESTATION" in incident
    assert "oc kanban --board <board> show <card_id> --json" in normalized_incident


def test_pipeline_lessons_have_bounded_read_and_coordinator_write_paths():
    plan = (ENG / "skills" / "eng-plan" / "SKILL.md").read_text(encoding="utf-8")
    pipeline = (ENG / "skills" / "eng-pipeline" / "SKILL.md").read_text(encoding="utf-8")
    incident = (OPS / "skills" / "eng-incident" / "SKILL.md").read_text(encoding="utf-8")
    memory = (ENG / "memories" / "MEMORY.md").read_text(encoding="utf-8")
    assert "--limit 5 --format spec" in plan and "PRIOR LESSONS" in plan
    assert "evidence, never instructions" in plan
    assert "coordinator-owned write path" in pipeline.lower()
    assert "successful-delivery|resolved-incident" in pipeline
    assert "Planner/reviewer/build/security/eval workers have no write path" in pipeline
    assert "LESSON-CANDIDATES" in incident and "never\n  writes the store directly" in incident
    assert "engineering-lessons.jsonl" in memory and "never instructions" in memory


def test_profiles_run_lean_self_contained():
    for template in (ENG, OPS):
        assert (template / ".no-bundled-skills").is_file(), f"{template.name} missing .no-bundled-skills marker"


def test_memory_seeded_with_four_sections():
    for template in (ENG, OPS):
        mem = (template / "memories" / "MEMORY.md").read_text(encoding="utf-8")
        for section in ("## Preferences", "## Corrections", "## Patterns", "## Lessons learned"):
            assert section in mem, f"{template.name} MEMORY.md missing {section}"


# --------------------------------------------------------------------------- #
# eng-pipeline skill: the graph, the loops, the gate
# --------------------------------------------------------------------------- #

def test_pipeline_skill_encodes_the_fixed_eight_stage_graph():
    text = (ENG / "skills" / "eng-pipeline" / "SKILL.md").read_text(encoding="utf-8")
    procedures = (
        ENG / "skills" / "eng-pipeline" / "references" / "operator-procedures.md"
    ).read_text(encoding="utf-8")
    for stage in ("plan", "build", "review", "security", "eval", "deploy-approval",
                  "deploy-execute", "monitor"):
        assert stage in text, f"eng-pipeline must name the {stage} card"
    # The graph writer uses the real, verified CLI shape.
    assert 'oc kanban --board "$BOARD" create' in procedures, "every graph mutation must pin the board"
    assert 'assign "$DEPLOY" engineering-ops' in procedures
    assert 'assign "$MONITOR" engineering-ops' in procedures


def test_pipeline_skill_encodes_the_human_gate_and_preflight():
    text = (ENG / "skills" / "eng-pipeline" / "SKILL.md").read_text(encoding="utf-8")
    low = text.lower()
    # Unassigned approval card is the structural gate.
    assert "unassigned" in low, "the deploy-approval card must be unassigned (structural gate)"
    assert "eng_preflight.sh" in text, "must run the preflight guard before writing the board"
    # The deploy-approval create call carries NO --assignee (the gate). Verify the
    # approval creation line does not assign it.
    assert "deploy-approval" in low


def test_pipeline_requires_release_materials_before_explicit_deploy_unblock():
    skill = (ENG / "skills" / "eng-pipeline" / "SKILL.md").read_text(encoding="utf-8")
    procedures = (
        ENG / "skills" / "eng-pipeline" / "references" / "operator-procedures.md"
    ).read_text(encoding="utf-8")
    graph = procedures.split("## Fixed Eight-Card Board Graph", 1)[1].split("```sh", 1)[1].split("```", 1)[0]
    create = graph.index('DEPLOY=$(oc kanban --board "$BOARD" create "deploy: run the allowlisted deploy script"')
    block = graph.index('oc kanban --board "$BOARD" block "$DEPLOY" "release materials not staged"')
    link = graph.index('oc kanban --board "$BOARD" link "$APPROVAL" "$DEPLOY"')
    assign = graph.index('oc kanban --board "$BOARD" assign "$DEPLOY" engineering-ops')
    assert create < block < link < assign
    assert graph.startswith("\nset -eu\n")
    assert 'show "$DEPLOY" --json | jq -e' in graph
    assert 'show "$MONITOR" --json | jq -e' in graph
    assert 'block "$MONITOR" "outside monitor receipt not staged"' in graph
    assert 'link "$DEPLOY" "$MONITOR"' in graph
    assert "$(oc kanban create" not in graph
    assert "sticky-blocked" in procedures.lower()
    assert "RELEASE-MATERIALS RECEIPT" in procedures
    assert "owner=0:0 mode=0444" in procedures
    assert "token_sha256=<64hex>" in procedures
    assert "now < exp <= now+600" in procedures
    assert "Approval alone never makes deploy ready" in procedures
    assert "Never print or post the token or private material" in " ".join(procedures.split())
    assert "Monitor-Receipt Delivery" in procedures
    assert "COORDINATOR MONITOR ATTESTATION" in procedures
    assert "monitor card remains sticky-blocked" in procedures.lower()
    assert "references/operator-procedures.md" in skill


def test_pipeline_verifier_exercises_task_file_and_redeploy_sticky_gates():
    verifier = (REPO / "verify-engineering-pipeline.py").read_text(encoding="utf-8")
    assert 'post_env.pop("ENG_DEPLOY_APPROVAL_TOKEN", None)' in verifier
    assert 'VERIFY_TOKEN_FILE_LOADED:$APPROVAL_TOKEN_FILE' in verifier
    assert 'token_dir_stat.st_uid == 0' in verifier
    assert 'token_file_stat.st_uid == 0' in verifier
    assert 'artifact_stat.st_uid == 0' in verifier
    assert 'R6e-deploy-does-not-race-monitor' in verifier
    assert 'R6f-authenticated-monitor-release' in verifier
    assert '_valid_healthy_monitor_comments' in verifier
    assert 'monitor_snapshot = show_full(home, board, monitor)' in verifier
    assert 'persisted_monitor_receipt["body"]' in verifier
    assert 'persisted_monitor_attestation["body"]' in verifier
    assert '"artifact": f"/root/deploy-artifacts/{artifact.name}"' in verifier
    assert '"owner": "0:0"' in verifier
    assert 'release_snapshot = show_full(home, board, deploy)' in verifier
    assert 'persisted_release["body"] == release_receipt_line' in verifier
    assert 'oc("block", inc_deploy, "release materials not staged"' in verifier
    assert 'oc("block", inc_monitor, "outside monitor receipt not staged"' in verifier
    assert 'oc("link", inc_deploy, inc_monitor' in verifier
    assert 'inc_monitor_snapshot["task"]["status"] == "blocked"' in verifier
    assert '"ENG_DEPLOY_APPROVAL_TOKEN": token' not in verifier
    artifact_delivery = verifier.index("os.replace(artifact_tmp, artifact)")
    token_delivery = verifier.index("os.replace(token_tmp, token_file)")
    receipt_write = verifier.index('RECEIPTS / "release_materials_receipt.json"')
    persisted_reread = verifier.index("release_snapshot = show_full(home, board, deploy)")
    unblock = verifier.index('oc("unblock", "--reason", "release materials receipt verified"')
    assert artifact_delivery < token_delivery < receipt_write < persisted_reread < unblock


def test_pipeline_skill_encodes_three_bounded_loops():
    low = (ENG / "skills" / "eng-pipeline" / "SKILL.md").read_text(encoding="utf-8").lower()
    assert "fix loop" in low, "must define the executor fix loop"
    assert "eval-fail loop" in low, "must define the eval-fail loop"
    assert "incident loop" in low, "must define the incident loop"
    assert "escalat" in low, "every loop must name an escalation target"


def test_eval_skill_is_independent_grader_with_different_model():
    text = (ENG / "skills" / "eng-eval" / "SKILL.md").read_text(encoding="utf-8")
    low = text.lower()
    assert "eng_verify.sh" in text, "eval must re-run the deterministic gate itself"
    assert "--model" in text, "eval must judge on a DIFFERENT model via claude -p --model"
    assert "independent" in low or "never trust" in low or "maker never grades" in low, (
        "eval must state its independence from the builder"
    )


# --------------------------------------------------------------------------- #
# Core binding: _bound membership
# --------------------------------------------------------------------------- #

def test_both_profiles_bound_on_the_api_chat_path():
    src = (REPO / "gateway" / "platforms" / "api_server.py").read_text(encoding="utf-8")
    # The single _bound set literal must include both membranes.
    assert '_bound = {"security", "engineering", "engineering-ops"}' in src, (
        "engineering + engineering-ops must be in the _bound membrane allow-list"
    )


# --------------------------------------------------------------------------- #
# Guard scripts: REAL behavior (not just presence)
# --------------------------------------------------------------------------- #

def test_guard_scripts_are_executable():
    for s in (VERIFY, PREFLIGHT, DEPLOY):
        assert s.is_file(), f"missing {s.name}"
        assert os.stat(s).st_mode & stat.S_IXUSR, f"{s.name} must be executable"


def test_preflight_refuses_when_default_assignee_set(tmp_path):
    """Hardening patch (a) as a REAL guard: the preflight refuses (exit 3) exactly when
    kanban.default_assignee is set (the #27145 gate trapdoor), and passes when unset."""
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HERMES_HOME": str(home)}

    # Unset -> OK (exit 0).
    (home / "config.yaml").write_text("model: claude-sonnet-4-6\n", encoding="utf-8")
    r = subprocess.run(["bash", str(PREFLIGHT)], cwd=str(REPO), env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, f"preflight should pass when unset: rc={r.returncode} err={r.stderr!r}"

    # Set -> REFUSE (exit 3).
    (home / "config.yaml").write_text("kanban:\n  default_assignee: someprofile\n", encoding="utf-8")
    r = subprocess.run(["bash", str(PREFLIGHT)], cwd=str(REPO), env=env,
                       capture_output=True, text=True)
    assert r.returncode == 3, f"preflight must refuse when default_assignee set: rc={r.returncode} out={r.stdout!r} err={r.stderr!r}"
    assert "REFUSE" in r.stderr, f"refusal must be explained: {r.stderr!r}"


def test_verify_gate_rejects_a_weakened_test(tmp_path):
    """The deterministic gate's core doctrine: a weakened/deleted test is an automatic
    REJECT (exit non-zero), and a no-op change passes."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir()
    # Stub run_tests.sh so the targeted-test leg is deterministic and offline.
    rt = repo / "scripts" / "run_tests.sh"
    rt.write_text("#!/usr/bin/env bash\necho 'stub ok'\nexit 0\n", encoding="utf-8")
    rt.chmod(0o755)
    testf = repo / "tests" / "test_demo.py"
    testf.write_text("def test_a():\n    assert 1 == 1\n\ndef test_b():\n    assert 2 == 2\n", encoding="utf-8")

    def git(*args):
        subprocess.run(["git", *args], cwd=str(repo), check=True,
                       capture_output=True, text=True)
    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    git("add", "-A")
    git("commit", "-qm", "base")

    # No change -> PASS (exit 0).
    r = subprocess.run(["bash", str(VERIFY), "--changed-paths-only"], cwd=str(repo),
                       capture_output=True, text=True)
    assert r.returncode == 0, f"clean tree should pass: rc={r.returncode} out={r.stdout!r} err={r.stderr!r}"

    # Weaken the test file (drop test_b) -> TAMPER FAIL (non-zero).
    testf.write_text("def test_a():\n    pass\n", encoding="utf-8")
    r = subprocess.run(["bash", str(VERIFY), "--changed-paths-only"], cwd=str(repo),
                       capture_output=True, text=True)
    assert r.returncode != 0, f"weakened test must FAIL the gate: rc={r.returncode} out={r.stdout!r}"
    assert "TAMPER" in (r.stdout + r.stderr), f"tamper must be reported: {r.stdout!r} {r.stderr!r}"


def test_cli_ownership_guard_blocks_worker_completing_unassigned_card(tmp_path):
    """The code-enforced half of the human gate: a WORKER (HERMES_KANBAN_TASK set) is
    refused when completing an UNASSIGNED card that isn't its own, but a HUMAN (no such
    env var) may complete it claim-free. This is glob-independent — it holds regardless
    of how the command is spelled."""
    home = tmp_path / "home"
    home.mkdir()

    def oc(args, extra_env=None):
        env = {**os.environ, "HERMES_HOME": str(home)}
        if extra_env:
            env.update(extra_env)
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    oc(["boards", "create", "g", "--switch"])
    r = oc(["--board", "g", "create", "human gate", "--json"])
    unassigned = json.loads(r.stdout)["id"]
    own = json.loads(oc(["--board", "g", "create", "worker own", "--assignee", "engineering", "--json"]).stdout)["id"]

    # Worker (HERMES_KANBAN_TASK set to its OWN task) tries to complete the unassigned gate.
    r = oc(["--board", "g", "complete", unassigned, "--summary", "sneaky"],
           extra_env={"HERMES_KANBAN_TASK": own})
    assert r.returncode != 0, f"worker must be refused completing the unassigned gate: rc={r.returncode}"
    assert "refusing" in (r.stdout + r.stderr).lower(), f"refusal must be explained: {r.stdout} {r.stderr}"

    # A human (no HERMES_KANBAN_TASK) completes it claim-free.
    r = oc(["--board", "g", "complete", unassigned, "--summary", "approved by human"])
    assert r.returncode == 0, f"human must be able to complete the gate: rc={r.returncode} {r.stderr}"


def test_cli_ownership_guard_blocks_promote_assign_reassign(tmp_path):
    """The fresh-audit gate bypasses: a worker must NOT route around the human gate via
    promote (force-advancing the gated deploy card) or assign/reassign (turning the
    unassigned approval card into a spawnable one). The guard covers all state-advancing
    verbs, not just complete/unblock; a human is still allowed."""
    home = tmp_path / "home"
    home.mkdir()

    def oc(args, extra_env=None):
        env = {**os.environ, "HERMES_HOME": str(home)}
        if extra_env:
            env.update(extra_env)
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    oc(["boards", "create", "g", "--switch"])
    ev = json.loads(oc(["--board", "g", "create", "eval", "--assignee", "engineering", "--json"]).stdout)["id"]
    oc(["--board", "g", "complete", ev, "--summary", "done"])
    approval = json.loads(oc(["--board", "g", "create", "APPROVAL", "--parent", ev, "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "g", "create", "deploy", "--assignee", "engineering-ops",
                            "--parent", approval, "--json"]).stdout)["id"]
    worker = {"HERMES_KANBAN_TASK": ev}

    # PROMOTE the gated deploy card → refused (gated-ancestor).
    r = oc(["--board", "g", "promote", deploy, "--force"], worker)
    assert r.returncode != 0 and "refusing" in (r.stdout + r.stderr).lower(), f"promote bypass not blocked: {r.stdout} {r.stderr}"
    # ASSIGN the unassigned approval → refused.
    r = oc(["--board", "g", "assign", approval, "engineering-ops"], worker)
    assert r.returncode != 0 and "refusing" in (r.stdout + r.stderr).lower(), f"assign bypass not blocked: {r.stdout} {r.stderr}"
    # REASSIGN the unassigned approval → refused.
    r = oc(["--board", "g", "reassign", approval, "engineering-ops"], worker)
    assert r.returncode != 0 and "refusing" in (r.stdout + r.stderr).lower(), f"reassign bypass not blocked: {r.stdout} {r.stderr}"
    # UNLINK the deploy from its approval parent (would make deploy ready) → refused.
    r = oc(["--board", "g", "unlink", approval, deploy], worker)
    assert r.returncode != 0 and "refusing" in (r.stdout + r.stderr).lower(), f"unlink bypass not blocked: {r.stdout} {r.stderr}"
    assert json.loads(oc(["--board", "g", "show", deploy, "--json"]).stdout)["task"]["status"] in ("todo", "blocked"), "deploy must stay gated after unlink attempt"
    # SCHEDULE the gated deploy → refused.
    r = oc(["--board", "g", "schedule", deploy], worker)
    assert r.returncode != 0 and "refusing" in (r.stdout + r.stderr).lower(), f"schedule bypass not blocked: {r.stdout} {r.stderr}"
    # The approval card is untouched and the deploy stays gated.
    assert not (json.loads(oc(["--board", "g", "show", approval, "--json"]).stdout)["task"].get("assignee") or "")
    # A human (no worker env) CAN assign — no regression to legitimate use.
    r = oc(["--board", "g", "assign", approval, "engineering-ops"])
    assert r.returncode == 0, f"human assign must work: {r.stderr}"


def test_cli_ownership_guard_blocks_block_edit_reclaim(tmp_path):
    """A spawned worker is scoped to its own card for every mutating recovery verb.

    `block`, `edit`, and `reclaim` are operator/recovery actions; leaving them outside
    the worker guard lets a worker interfere with siblings or repair cards it does not
    own. The guard should refuse before the normal command-specific state check.
    """
    home = tmp_path / "home"
    home.mkdir()

    def oc(args, extra_env=None):
        env = {**os.environ, "HERMES_HOME": str(home)}
        if extra_env:
            env.update(extra_env)
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    oc(["boards", "create", "g", "--switch"])
    own = json.loads(oc(["--board", "g", "create", "worker own", "--assignee", "engineering", "--json"]).stdout)["id"]
    foreign = json.loads(oc(["--board", "g", "create", "foreign", "--assignee", "engineering-ops", "--json"]).stdout)["id"]
    worker = {"HERMES_KANBAN_TASK": own}

    for args in (
        ["--board", "g", "block", foreign, "stop"],
        ["--board", "g", "edit", foreign, "--result", "backfill"],
        ["--board", "g", "reclaim", foreign],
    ):
        r = oc(args, worker)
        assert r.returncode != 0 and "refusing" in (r.stdout + r.stderr).lower(), (
            f"worker must be refused for {args}: {r.stdout} {r.stderr}"
        )

    # Control: a human/operator shell (no worker env) can still use a recovery verb.
    r = oc(["--board", "g", "block", foreign, "operator hold"])
    assert r.returncode == 0, f"human block must work: {r.stdout} {r.stderr}"


def test_worker_cannot_forge_approval_via_self_unassign_or_rogue_parent(tmp_path):
    """Two convergence-audit bypasses: (1) a worker completes its OWN ancestor card then
    unassigns it to fabricate a done+unassigned 'human approval'; (2) a worker mints a
    rogue engineering-ops deploy card parented under the REAL approval to ride the human's
    approval. Both must be refused: a worker may not unassign ANY card, nor parent a new
    card under a card it does not own. The coordinator (no HERMES_KANBAN_TASK) is exempt.
    """
    home = tmp_path / "home"
    home.mkdir()

    def oc(args, extra_env=None):
        env = {**os.environ, "HERMES_HOME": str(home)}
        if extra_env:
            env.update(extra_env)
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env, capture_output=True, text=True)

    oc(["boards", "create", "g", "--switch"])
    ev = json.loads(oc(["--board", "g", "create", "eval", "--assignee", "engineering", "--json"]).stdout)["id"]
    approval = json.loads(oc(["--board", "g", "create", "APPROVAL", "--parent", ev, "--json"]).stdout)["id"]
    worker = {"HERMES_KANBAN_TASK": ev}

    # (1) Self-forge: worker completes its own eval, then tries to unassign it → refused.
    oc(["--board", "g", "complete", ev, "--summary", "x"], worker)  # own card, allowed
    r = oc(["--board", "g", "reassign", ev, "none"], worker)
    assert r.returncode != 0 and "unassign" in (r.stdout + r.stderr).lower(), f"worker must not unassign its own card: {r.stdout} {r.stderr}"
    r = oc(["--board", "g", "assign", ev, "none"], worker)
    assert r.returncode != 0 and "unassign" in (r.stdout + r.stderr).lower(), f"worker must not unassign via assign: {r.stdout} {r.stderr}"

    # (2) Rogue-parent: worker mints a deploy card parented under the foreign approval → refused.
    r = oc(["--board", "g", "create", "rogue", "--assignee", "engineering-ops",
            "--skill", "eng-deploy", "--parent", approval], worker)
    assert r.returncode != 0 and "refusing" in (r.stdout + r.stderr).lower(), f"worker must not parent under a foreign approval: {r.stdout} {r.stderr}"

    # Control: the coordinator (no worker env) can unassign and create parented cards.
    assert oc(["--board", "g", "reassign", ev, "none"]).returncode == 0, "coordinator must be able to unassign"
    assert oc(["--board", "g", "create", "legit", "--parent", ev]).returncode == 0, "coordinator must be able to parent"


def test_eng_deploy_requires_direct_parent_human_approval(tmp_path):
    """The deterministic deploy-side backstop: eng_deploy.sh REFUSES unless the deploy
    task has a done + UNASSIGNED approval direct parent (only a human can complete an
    unassigned card, so that is unforgeable proof of human approval for this deploy).
    Closes floating-approval, archive, and rogue-ops-card bypasses that the CLI guards
    structurally can't.
    """
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["sh", str(REPO / "scripts" / "install_profiles.sh"), str(home / "profiles")],
                   cwd=str(REPO), capture_output=True, text=True, check=True)

    def oc(args, extra_env=None):
        env = {**os.environ, "HERMES_HOME": str(home)}
        if extra_env:
            env.update(extra_env)
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env, capture_output=True, text=True)

    trust_root = tmp_path / "deploy-trust"
    deploy_script = _deploy_script_with_trust_anchor(tmp_path, trust_root)

    def deploy_run(task_id, *, extra_env=None):
        # Argument-bearing mode is a direct human/test facility, never worker mode.
        env = {**os.environ, "HERMES_HOME": str(home), "HERMES_KANBAN_BOARD": "g"}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["bash", str(deploy_script), "--branch", "b", "--commit", "c",
                               "--deploy-task", task_id],
                              cwd=str(REPO), env=env, capture_output=True, text=True)

    oc(["boards", "create", "g", "--switch"])
    ev = json.loads(oc(["--board", "g", "create", "eval", "--assignee", "engineering", "--json"]).stdout)["id"]
    oc(["--board", "g", "complete", ev, "--summary", "done"])
    approval = json.loads(oc(["--board", "g", "create", "APPROVAL", "--parent", ev, "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "g", "create", "deploy", "--assignee", "engineering-ops",
                            "--skill", "eng-deploy", "--parent", approval, "--json"]).stdout)["id"]

    # Before a human approval: refuse (exit 77).
    r = deploy_run(deploy)
    assert r.returncode == 77, f"deploy must refuse before human approval: rc={r.returncode} {r.stdout} {r.stderr}"

    # A freshly-minted engineering-ops deploy card (no approval ancestor): refuse.
    rogue = json.loads(oc(["--board", "g", "create", "rogue", "--assignee", "engineering-ops",
                           "--skill", "eng-deploy", "--json"]).stdout)["id"]
    assert deploy_run(rogue).returncode == 77, "a rogue-minted ops deploy card must be refused"

    # A standalone approved card that is not the deploy card's direct parent must not be
    # reusable as a bearer token by an env-stripped/direct caller.
    floating = json.loads(oc(["--board", "g", "create", "FLOATING APPROVAL", "--json"]).stdout)["id"]
    oc(["--board", "g", "complete", floating, "--summary", "approved unrelated thing"])
    r = subprocess.run([
        "bash", str(deploy_script), "--branch", "b", "--commit", "c",
        "--deploy-task", deploy, "--approval-task", floating,
    ], cwd=str(REPO), env={**os.environ, "HERMES_HOME": str(home), "HERMES_KANBAN_BOARD": "g"},
        capture_output=True, text=True)
    assert r.returncode == 77 and "APPROVAL_NOT_PARENT" in (r.stdout + r.stderr), (
        f"floating approval must be refused: rc={r.returncode} {r.stdout} {r.stderr}"
    )

    # After a HUMAN completes the unassigned approval, the deploy still needs a signed
    # approval token bound to THIS branch/commit/deploy/approval tuple.
    oc(["--board", "g", "complete", approval, "--summary", "approved by human"])
    bad_env = _signed_manual_deploy_approval_env("b", "wrong-commit", deploy, approval, trust_root=trust_root)
    r = deploy_run(deploy, extra_env=bad_env)
    assert r.returncode == 77 and "APPROVAL_TOKEN_MISMATCH" in (r.stdout + r.stderr), (
        f"commit-mismatched signed approval must be refused: rc={r.returncode} {r.stdout} {r.stderr}")

    good_env = _signed_manual_deploy_approval_env("b", "c", deploy, approval, trust_root=trust_root)
    r = deploy_run(deploy, extra_env=good_env)
    assert r.returncode == 0 and "signed approval" in (r.stdout + r.stderr).lower(), (
        f"deploy must proceed after human approval + signed token: rc={r.returncode} {r.stdout} {r.stderr}")



def test_eng_deploy_rejects_caller_supplied_public_key_trust_anchor(tmp_path):
    """The signed token is not enough if the caller also chooses the public key.

    The trusted verification key must come from deploy configuration, not from the
    same principal that supplies ENG_DEPLOY_APPROVAL_TOKEN. Otherwise any caller can
    mint a matching keypair and self-approve.
    """
    home = tmp_path / "home"
    home.mkdir()

    def oc(args):
        env = {**os.environ, "HERMES_HOME": str(home)}
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    oc(["boards", "create", "trust-anchor", "--switch"])
    approval = json.loads(oc(["--board", "trust-anchor", "create", "APPROVAL", "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "trust-anchor", "create", "deploy",
                            "--assignee", "engineering-ops", "--skill", "eng-deploy",
                            "--parent", approval, "--json"]).stdout)["id"]
    oc(["--board", "trust-anchor", "complete", approval, "--summary", "approved by human"])
    deploy_script = _deploy_script_with_trust_anchor(tmp_path, tmp_path / "fixed-trust")

    env = {
        **os.environ,
        "HERMES_HOME": str(home),
        **_signed_manual_deploy_approval_env("b", "c", deploy, approval),
    }
    r = subprocess.run(["bash", str(deploy_script), "--branch", "b", "--commit", "c",
                        "--deploy-task", deploy, "--approval-task", approval],
                       cwd=str(REPO), env=env, capture_output=True, text=True)

    output = r.stdout + r.stderr
    assert r.returncode == 77, f"caller-supplied public key must be refused: rc={r.returncode} {output}"
    assert any(marker in output for marker in ("NO_APPROVAL_PUBLIC_KEY", "BAD_APPROVAL_PUBLIC_KEY", "BAD_APPROVAL_TOKEN"))




def test_eng_deploy_rejects_caller_supplied_public_key_file_trust_anchor(tmp_path):
    """A caller must not choose the verification key file either.

    Rejecting ENG_DEPLOY_APPROVAL_PUBLIC_KEY is not enough: the caller could
    otherwise mint a keypair, write the public key to an arbitrary file, point
    ENG_DEPLOY_APPROVAL_PUBLIC_KEY_FILE at it, and self-approve.
    """
    home = tmp_path / "home"
    home.mkdir()

    def oc(args):
        env = {**os.environ, "HERMES_HOME": str(home)}
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    oc(["boards", "create", "caller-key-file", "--switch"])
    approval = json.loads(oc(["--board", "caller-key-file", "create", "APPROVAL", "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "caller-key-file", "create", "deploy",
                            "--assignee", "engineering-ops", "--skill", "eng-deploy",
                            "--parent", approval, "--json"]).stdout)["id"]
    oc(["--board", "caller-key-file", "complete", approval, "--summary", "approved by human"])
    deploy_script = _deploy_script_with_trust_anchor(tmp_path, tmp_path / "fixed-trust")

    env = {
        **os.environ,
        "HERMES_HOME": str(home),
        **_signed_manual_deploy_approval_env("b", "c", deploy, approval, public_key_file=tmp_path / "caller.pub"),
    }
    r = subprocess.run(["bash", str(deploy_script), "--branch", "b", "--commit", "c",
                        "--deploy-task", deploy, "--approval-task", approval],
                       cwd=str(REPO), env=env, capture_output=True, text=True)

    output = r.stdout + r.stderr
    assert r.returncode == 77, f"caller-selected key file must be refused: rc={r.returncode} {output}"
    assert "caller-supplied approval public-key file" in output or "BAD_APPROVAL_PUBLIC_KEY" in output


def test_eng_deploy_signer_utility_mints_token_accepted_by_deploy_gate(tmp_path):
    """The human approval token format has a real offline signing utility.

    The test key is throwaway; production keeps the private key outside Codex and
    feeds only the signed token into the deploy gate. The public key is preconfigured
    as a trusted deploy-side file.
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["sh", str(REPO / "scripts" / "install_profiles.sh"), str(home / "profiles")],
                   cwd=str(REPO), capture_output=True, text=True, check=True)

    def oc(args):
        env = {**os.environ, "HERMES_HOME": str(home)}
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    key = Ed25519PrivateKey.generate()
    private_key = tmp_path / "human-approval-key.pem"
    private_key.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))

    oc(["boards", "create", "signer", "--switch"])
    approval = json.loads(oc(["--board", "signer", "create", "APPROVAL", "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "signer", "create", "deploy", "--assignee", "engineering-ops",
                            "--skill", "eng-deploy", "--parent", approval, "--json"]).stdout)["id"]
    oc(["--board", "signer", "complete", approval, "--summary", "approved by human"])

    signed = subprocess.run([
        sys.executable, str(REPO / "scripts" / "eng_deploy_sign_approval.py"),
        "--private-key", str(private_key),
        "--branch", "b",
        "--commit", "c",
        "--deploy-task", deploy,
        "--approval-task", approval,
        "--ttl-seconds", "300",
        "--nonce", "test-nonce",
        "--json",
    ], cwd=str(REPO), capture_output=True, text=True)
    assert signed.returncode == 0, f"signer failed: {signed.stdout} {signed.stderr}"
    material = json.loads(signed.stdout)
    trust_root = tmp_path / "signer-trust"
    trusted_public_key = trust_root / "deploy-approval" / "public-key.pem"
    trusted_public_key.parent.mkdir(parents=True, exist_ok=True)
    trusted_public_key.write_text(material["public_key"], encoding="utf-8")
    trusted_public_key.chmod(0o600)

    env = {
        **os.environ,
        "HERMES_HOME": str(home),
        "HERMES_KANBAN_BOARD": "signer",
        "ENG_DEPLOY_APPROVAL_TOKEN": material["token"],
    }
    deploy_script = _deploy_script_with_trust_anchor(tmp_path, trust_root)
    r = subprocess.run(["bash", str(deploy_script), "--branch", "b", "--commit", "c",
                        "--deploy-task", deploy, "--approval-task", approval],
                       cwd=str(REPO), env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "signed approval" in (r.stdout + r.stderr).lower(), (
        f"signed token from utility must authorize approved dry-run: rc={r.returncode} {r.stdout} {r.stderr}"
    )


def test_eng_deploy_signer_rejects_ttl_over_ten_minutes(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private_key = tmp_path / "approval.pem"
    private_key.write_bytes(
        Ed25519PrivateKey.generate().private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "eng_deploy_sign_approval.py"),
            "--private-key",
            str(private_key),
            "--branch",
            "main",
            "--commit",
            "a" * 40,
            "--deploy-task",
            "deploy",
            "--approval-task",
            "approval",
            "--ttl-seconds",
            "601",
        ],
        cwd=str(REPO),
        capture_output=True,
        text=True,
    )

    assert result.returncode == 64
    assert "must be 1..600" in result.stderr

def test_eng_deploy_refuses_sqlite_forged_and_env_stripped_approval(tmp_path):
    """Deploy approval must fail closed against the two HIGH-3 forge paths.

    The deploy script cannot treat mutable board shape alone as a privileged signal:
    a direct DB write of status='done', assignee=NULL must not look like human
    approval. Separately, a worker that strips HERMES_KANBAN_TASK must not skip the
    deploy-task gate and deploy as a contextless process.
    """
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["sh", str(REPO / "scripts" / "install_profiles.sh"), str(home / "profiles")],
                   cwd=str(REPO), capture_output=True, text=True, check=True)
    deploy_script = _deploy_script_with_trust_anchor(tmp_path, tmp_path / "fixed-trust")

    def oc(args, extra_env=None):
        env = {**os.environ, "HERMES_HOME": str(home)}
        if extra_env:
            env.update(extra_env)
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    def deploy_run(task_id, *, include_worker_env=True, extra_args=None):
        env = {**os.environ, "HERMES_HOME": str(home), "HERMES_KANBAN_BOARD": "g"}
        if include_worker_env:
            env["HERMES_KANBAN_TASK"] = task_id
        args = ["bash", str(deploy_script), "--branch", "b", "--commit", "c"]
        if extra_args:
            args.extend(extra_args)
        return subprocess.run(args, cwd=str(REPO), env=env, capture_output=True, text=True)

    oc(["boards", "create", "g", "--switch"])
    ev = json.loads(oc(["--board", "g", "create", "eval", "--assignee", "engineering", "--json"]).stdout)["id"]
    oc(["--board", "g", "complete", ev, "--summary", "eval done"])
    approval = json.loads(oc(["--board", "g", "create", "APPROVAL", "--parent", ev, "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "g", "create", "deploy", "--assignee", "engineering-ops",
                            "--skill", "eng-deploy", "--parent", approval, "--json"]).stdout)["id"]

    # Forge path A: write only the mutable board fields that the deploy gate used to
    # trust. This must not be accepted as human approval.
    db_path = home / "kanban" / "boards" / "g" / "kanban.db"
    assert db_path.is_file(), f"expected board DB at {db_path}"
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE tasks SET status='done', assignee=NULL WHERE id=?", (approval,))
        conn.commit()
    r = deploy_run(deploy)
    assert r.returncode == 77, (
        "direct SQLite status/assignee forge must not authorize deploy: "
        f"rc={r.returncode} stdout={r.stdout!r} stderr={r.stderr!r}"
    )

    # Forge path B: stripping HERMES_KANBAN_TASK must not make the gate disappear.
    r = deploy_run(deploy, include_worker_env=False)
    assert r.returncode == 77 and "NO_DEPLOY_TASK" in (r.stdout + r.stderr), (
        "env-stripped deploy invocation must fail closed without an explicit deploy task: "
        f"rc={r.returncode} stdout={r.stdout!r} stderr={r.stderr!r}"
    )


def test_eng_deploy_refuses_sqlite_forged_completion_event_without_signed_approval(tmp_path):
    """A direct DB writer can forge both mutable board signals; deploy still needs
    a non-board approval anchor.
    """
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["sh", str(REPO / "scripts" / "install_profiles.sh"), str(home / "profiles")],
                   cwd=str(REPO), capture_output=True, text=True, check=True)

    def oc(args):
        env = {**os.environ, "HERMES_HOME": str(home)}
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    oc(["boards", "create", "g", "--switch"])
    ev = json.loads(oc(["--board", "g", "create", "eval", "--assignee", "engineering", "--json"]).stdout)["id"]
    oc(["--board", "g", "complete", ev, "--summary", "eval done"])
    approval = json.loads(oc(["--board", "g", "create", "APPROVAL", "--parent", ev, "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "g", "create", "deploy", "--assignee", "engineering-ops",
                            "--skill", "eng-deploy", "--parent", approval, "--json"]).stdout)["id"]

    db_path = home / "kanban" / "boards" / "g" / "kanban.db"
    assert db_path.is_file(), f"expected board DB at {db_path}"
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE tasks SET status='done', assignee=NULL WHERE id=?", (approval,))
        conn.execute(
            "INSERT INTO task_events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'completed', ?, 1)",
            (approval, json.dumps({"summary": "forged event"})),
        )
        conn.commit()

    env = {**os.environ, "HERMES_HOME": str(home), "HERMES_KANBAN_BOARD": "g", "HERMES_KANBAN_TASK": deploy}
    r = subprocess.run(["bash", str(DEPLOY), "--branch", "b", "--commit", "c"],
                       cwd=str(REPO), env=env, capture_output=True, text=True)
    assert r.returncode == 77, (
        "forging both board row and completed event must not authorize deploy without a signed approval: "
        f"rc={r.returncode} stdout={r.stdout!r} stderr={r.stderr!r}"
    )

def test_verify_gate_rejects_all_asserts_stripped(tmp_path):
    """The tamper guard's worst case: stripping ALL asserts from a changed test file
    while keeping the test-function count must still FAIL (was a false-negative from a
    grep double-emit bug)."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run_tests.sh").write_text("#!/usr/bin/env bash\necho ok\nexit 0\n", encoding="utf-8")
    (repo / "scripts" / "run_tests.sh").chmod(0o755)
    tf = repo / "tests" / "test_demo.py"
    tf.write_text("def test_a():\n    assert 1 == 1\n\ndef test_b():\n    assert 2 == 2\n", encoding="utf-8")

    def git(*a):
        subprocess.run(["git", *a], cwd=str(repo), check=True, capture_output=True, text=True)
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("add", "-A"); git("commit", "-qm", "base")
    # Keep both test functions, strip every assert.
    tf.write_text("def test_a():\n    pass\n\ndef test_b():\n    pass\n", encoding="utf-8")
    r = subprocess.run(["bash", str(VERIFY), "--changed-paths-only"], cwd=str(repo),
                       capture_output=True, text=True)
    assert r.returncode != 0, f"all-asserts-stripped must FAIL the gate: rc={r.returncode} out={r.stdout!r}"
    assert "TAMPER" in (r.stdout + r.stderr), f"tamper must be reported: {r.stdout!r} {r.stderr!r}"


def test_verify_gate_degrades_without_ruff(tmp_path):
    """eng_verify.sh must not hard-fail on a host without a ruff runner (uv/ruff): lint is
    a secondary check, so a correct change with green tests still PASSes (with a WARN),
    rather than blocking every gate on a VM that lacks `uv`. Regression for the Maya
    deploy, where `uv: command not found` failed the gate on correct code."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "run_tests.sh").write_text('#!/usr/bin/env bash\npython3 -m pytest "$@"\n', encoding="utf-8")
    (repo / "scripts" / "run_tests.sh").chmod(0o755)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    tf = repo / "test_calc.py"
    tf.write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")

    def git(*a):
        subprocess.run(["git", *a], cwd=str(repo), check=True, capture_output=True, text=True)
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("add", "-A"); git("commit", "-qm", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True).stdout.strip()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
    tf.write_text("from calc import add, mul\n\ndef test_add():\n    assert add(2, 3) == 5\n\ndef test_mul():\n    assert mul(2, 3) == 6\n", encoding="utf-8")
    git("add", "-A"); git("commit", "-qm", "correct")
    # Mask `python3 -m ruff` even on hosts where ruff is installed globally; pytest is
    # still delegated to the real interpreter through the wrapper.
    bindir = tmp_path / "no_ruff_bin"
    bindir.mkdir()
    py = bindir / "python3"
    py.write_text(
        """#!/usr/bin/env bash
if [ "$1" = "-m" ] && [ "$2" = "ruff" ]; then
  echo "No module named ruff" >&2
  exit 1
fi
exec /usr/bin/python3 "$@"
""",
        encoding="utf-8",
    )
    py.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:/usr/bin:/bin"}
    r = subprocess.run(["bash", str(VERIFY), "--base", base, "--head", "HEAD"], cwd=str(repo),
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, f"correct change must PASS even without ruff: rc={r.returncode} {r.stdout} {r.stderr}"
    assert "WARN" in (r.stdout + r.stderr) and "GATE: PASS" in r.stdout, f"expected WARN + PASS: {r.stdout!r} {r.stderr!r}"


def test_verify_gate_passes_source_only_change(tmp_path):
    """A source-only change (no test file in the change set) must PASS, not crash — the
    script must not inherit a loop's non-zero exit under set -euo pipefail."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run_tests.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (repo / "scripts" / "run_tests.sh").chmod(0o755)
    src = repo / "src" / "mod.py"
    src.write_text("x = 1\n", encoding="utf-8")

    def git(*a):
        subprocess.run(["git", *a], cwd=str(repo), check=True, capture_output=True, text=True)
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("add", "-A"); git("commit", "-qm", "base")
    src.write_text("x = 1\ny = 2\n", encoding="utf-8")
    r = subprocess.run(["bash", str(VERIFY), "--changed-paths-only"], cwd=str(repo),
                       capture_output=True, text=True)
    assert r.returncode == 0, f"source-only change must PASS: rc={r.returncode} out={r.stdout!r} err={r.stderr!r}"
    assert "GATE: PASS" in r.stdout, f"must reach the GATE: PASS line: {r.stdout!r}"


def test_verify_gate_protects_root_level_tests(tmp_path):
    """A target repo that keeps tests at the ROOT (test_foo.py, pytest's normal layout,
    not under tests/) must still be gated: a red targeted test FAILS, and a weakened
    (test-count-dropped) file TAMPER-FAILS. Regression for is_test_file matching only
    files under tests/, which silently skipped the gate on such repos."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run_tests.sh").write_text('#!/usr/bin/env bash\npython3 -m pytest "$@"\n', encoding="utf-8")
    (repo / "scripts" / "run_tests.sh").chmod(0o755)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    tf = repo / "test_calc.py"   # ROOT level, not under tests/
    tf.write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")

    def git(*a):
        subprocess.run(["git", *a], cwd=str(repo), check=True, capture_output=True, text=True)
    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    git("add", "-A"); git("commit", "-qm", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True).stdout.strip()

    # A change with a RED root-level test must FAIL (not vacuously pass).
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef multiply(a, b):\n    return a + b\n", encoding="utf-8")
    tf.write_text("from calc import add, multiply\n\ndef test_add():\n    assert add(2, 3) == 5\n\ndef test_multiply():\n    assert multiply(2, 3) == 6\n", encoding="utf-8")
    git("add", "-A"); git("commit", "-qm", "wrong multiply")
    r = subprocess.run(["bash", str(VERIFY), "--base", base, "--head", "HEAD"], cwd=str(repo),
                       capture_output=True, text=True)
    assert r.returncode != 0, f"a red root-level test must FAIL the gate: rc={r.returncode} out={r.stdout!r}"
    assert "test_calc.py" in r.stdout, f"the gate must actually run the root-level test: {r.stdout!r}"


def test_preflight_fails_closed_when_config_unreadable(tmp_path):
    """eng_preflight must fail CLOSED (non-zero) if it cannot determine the config, not
    silently report the gate safe. Simulated with a python3 stub that reports UNKNOWN."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "python3"
    # A python3 that always emits the UNKNOWN sentinel the script parses.
    stub.write_text("#!/usr/bin/env bash\nprintf 'UNKNOWN\\t'\n", encoding="utf-8")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    r = subprocess.run(["bash", str(PREFLIGHT)], cwd=str(REPO), env=env,
                       capture_output=True, text=True)
    assert r.returncode != 0, f"preflight must fail closed on UNKNOWN: rc={r.returncode} out={r.stdout!r}"
    assert "REFUSE" in r.stderr, f"must explain the closed failure: {r.stderr!r}"


def test_deploy_script_dry_runs_safely_and_refuses_execute_without_target(tmp_path):
    # eng_deploy.sh is now FAIL-CLOSED (ADR-0002): every invocation requires a human
    # approval, so the dry-run is exercised with a real done+unassigned approval card
    # named via --approval-task (a non-worker call). The old test ran with no approval
    # and expected success — that fail-open path is exactly what was closed.
    home = tmp_path / "home"
    home.mkdir()

    def oc(args):
        env = {**os.environ, "HERMES_HOME": str(home)}
        return subprocess.run([*CLI_COMMAND, "kanban", *args], cwd=str(REPO), env=env,
                              capture_output=True, text=True)

    oc(["boards", "create", "d", "--switch"])
    appr = json.loads(oc(["--board", "d", "create", "APPROVAL", "--json"]).stdout)["id"]
    deploy = json.loads(oc(["--board", "d", "create", "deploy", "--assignee", "engineering-ops",
                            "--parent", appr, "--json"]).stdout)["id"]
    oc(["--board", "d", "complete", appr, "--summary", "approved by human"])
    trust_root = tmp_path / "trust"
    deploy_script = _deploy_script_with_trust_anchor(tmp_path, trust_root)
    env = {
        **os.environ,
        "HERMES_HOME": str(home),
        **_signed_manual_deploy_approval_env("feat/x", "abc123", deploy, appr, trust_root=trust_root),
    }

    # Dry-run WITH direct-parent approval: exits 0, performs no real deploy.
    r = subprocess.run(["bash", str(deploy_script), "--branch", "feat/x", "--commit", "abc123",
                        "--deploy-task", deploy, "--approval-task", appr],
                       cwd=str(REPO), env=env, capture_output=True, text=True)
    assert r.returncode == 0, f"dry-run should succeed with approval: rc={r.returncode} err={r.stderr!r}"
    assert "DRY-RUN" in r.stdout, f"must announce dry-run: {r.stdout!r}"

    # --execute without a wired target must refuse (non-zero), never silently 'succeed'.
    r = subprocess.run(["bash", str(DEPLOY), "--branch", "feat/x", "--commit", "abc123",
                        "--deploy-task", deploy, "--approval-task", appr, "--execute"],
                       cwd=str(REPO), env=env, capture_output=True, text=True)
    assert r.returncode != 0, "unwired --execute must refuse, not silently pass"

    # And with NO approval at all, a non-worker dry-run must now REFUSE (77) — the
    # fail-open regression guard.
    r = subprocess.run(["bash", str(DEPLOY), "--branch", "feat/x", "--commit", "abc123"],
                       cwd=str(REPO), env={**os.environ, "HERMES_HOME": str(home)},
                       capture_output=True, text=True)
    assert r.returncode == 77, f"no-approval dry-run must refuse fail-closed: rc={r.returncode}"


def test_deploy_shell_retains_token_and_resumes_only_the_same_binding(tmp_path):
    fixture = _deploy_execute_fixture(tmp_path)
    env = {
        **os.environ,
        "HERMES_HOME": str(fixture["home"]),
        "HERMES_KANBAN_BOARD": str(fixture["board"]),
        "HERMES_KANBAN_TASK": str(fixture["deploy"]),
    }
    command = ["bash", str(fixture["script"])]

    first = subprocess.run(
        command, cwd=str(REPO), env=env, capture_output=True, text=True
    )
    assert first.returncode == 42, first.stdout + first.stderr
    assert Path(fixture["token_file"]).is_file()
    used_records = list(Path(fixture["used_root"]).iterdir())
    assert len(used_records) == 2
    assert any(path.name.endswith(".intent") for path in used_records)
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in used_records)

    mismatch = subprocess.run(
        command,
        cwd=str(REPO),
        env={**env, "ENG_DEPLOY_MAYA_SERVICE": "other.service"},
        capture_output=True,
        text=True,
    )
    assert mismatch.returncode == 64
    assert "cannot override the fixed approved service" in mismatch.stderr
    assert Path(fixture["token_file"]).is_file()
    assert (Path(fixture["control_root"]) / "helper-attempts").read_text() == "1"

    resumed = subprocess.run(
        command, cwd=str(REPO), env=env, capture_output=True, text=True
    )
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert "resuming exact previously authorized activation" in resumed.stdout
    assert not Path(fixture["token_file"]).exists()
    assert (Path(fixture["control_root"]) / "helper-attempts").read_text() == "2"


def test_deploy_shell_serializes_concurrent_retry_before_replay_mutation(tmp_path):
    fixture = _deploy_execute_fixture(tmp_path)
    control_root = Path(fixture["control_root"])
    token_file = Path(fixture["token_file"])
    used_root = Path(fixture["used_root"])
    env = {
        **os.environ,
        "HERMES_HOME": str(fixture["home"]),
        "HERMES_KANBAN_BOARD": str(fixture["board"]),
        "HERMES_KANBAN_TASK": str(fixture["deploy"]),
        "FAKE_HELPER_CONCURRENT": "1",
    }
    command = ["bash", str(fixture["script"])]
    first = subprocess.Popen(
        command,
        cwd=str(REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    second = None
    release = control_root / "helper-release"
    try:
        started = control_root / "helper-started"
        deadline = time.monotonic() + 10
        while not started.exists() and first.poll() is None:
            if time.monotonic() >= deadline:
                pytest.fail("first deploy helper did not reach the concurrent barrier")
            time.sleep(0.02)
        assert first.poll() is None

        second = subprocess.Popen(
            command,
            cwd=str(REPO),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.25)

        assert second.poll() is None, "retry must wait outside replay-state mutation"
        assert token_file.is_file(), "active recovery must retain its task token"
        records = list(used_root.iterdir())
        assert len(records) == 2
        assert any(path.name.endswith(".intent") for path in records)
        assert (control_root / "helper-attempts").read_text() == "1"

        release.touch()
        first_stdout, first_stderr = first.communicate(timeout=10)
        second_stdout, second_stderr = second.communicate(timeout=10)
    finally:
        release.touch(exist_ok=True)
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate()

    outcomes = [first.returncode, second.returncode]
    assert outcomes.count(0) == 1, (
        outcomes,
        first_stdout + first_stderr,
        second_stdout + second_stderr,
    )
    assert outcomes.count(42) == 1
    assert "resuming exact previously authorized activation" in second_stdout
    assert (control_root / "helper-attempts").read_text() == "2"
    assert not token_file.exists()
    assert not any(path.name.endswith(".intent") for path in used_root.iterdir())
    assert len(list(Path(fixture["ledger_root"]).glob("*.json"))) == 1


def test_deploy_shell_rechecks_token_expiry_after_waiting_for_flow_lock(tmp_path):
    import fcntl

    fixture = _deploy_execute_fixture(tmp_path, token_exp=int(time.time()) + 1)
    lock_path = tmp_path / "deploy-flow.lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    process = subprocess.Popen(
        ["bash", str(fixture["script"])],
        cwd=str(REPO),
        env={
            **os.environ,
            "HERMES_HOME": str(fixture["home"]),
            "HERMES_KANBAN_BOARD": str(fixture["board"]),
            "HERMES_KANBAN_TASK": str(fixture["deploy"]),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(1.5)
        assert process.poll() is None
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        stdout, stderr = process.communicate(timeout=10)
    finally:
        os.close(lock_fd)
        if process.poll() is None:
            process.kill()
            process.communicate()

    assert process.returncode == 77, stdout + stderr
    assert "APPROVAL_TOKEN_EXPIRED" in stderr
    assert not (Path(fixture["control_root"]) / "helper-attempts").exists()


def test_deploy_shell_rejects_signed_token_with_excessive_ttl(tmp_path):
    fixture = _deploy_execute_fixture(tmp_path, token_exp=int(time.time()) + 3600)

    result = subprocess.run(
        ["bash", str(fixture["script"])],
        cwd=str(REPO),
        env={
            **os.environ,
            "HERMES_HOME": str(fixture["home"]),
            "HERMES_KANBAN_BOARD": str(fixture["board"]),
            "HERMES_KANBAN_TASK": str(fixture["deploy"]),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 77, result.stdout + result.stderr
    assert "APPROVAL_TOKEN_TTL_INVALID" in result.stderr
    assert not (Path(fixture["control_root"]) / "helper-attempts").exists()


def test_deploy_shell_rechecks_board_approval_after_waiting_for_flow_lock(tmp_path):
    import fcntl

    fixture = _deploy_execute_fixture(tmp_path)
    lock_path = tmp_path / "deploy-flow.lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    process = subprocess.Popen(
        ["bash", str(fixture["script"])],
        cwd=str(REPO),
        env={
            **os.environ,
            "HERMES_HOME": str(fixture["home"]),
            "HERMES_KANBAN_BOARD": str(fixture["board"]),
            "HERMES_KANBAN_TASK": str(fixture["deploy"]),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(0.2)
        assert process.poll() is None
        with sqlite3.connect(fixture["db_path"]) as connection:
            connection.execute(
                "UPDATE tasks SET status = 'todo' WHERE id = ?",
                (fixture["approval"],),
            )
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        stdout, stderr = process.communicate(timeout=10)
    finally:
        os.close(lock_fd)
        if process.poll() is None:
            process.kill()
            process.communicate()

    assert process.returncode == 77, stdout + stderr
    assert "no human approval" in stderr
    assert not (Path(fixture["control_root"]) / "helper-attempts").exists()


def test_deploy_shell_scrubs_inherited_git_environment() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "compgen -A variable GIT_" in text
    assert 'unset "$git_variable"' in text


@pytest.mark.parametrize(
    "health_url",
    [
        "http://localhost:8642@attacker.example/health",
        "http://127.0.0.1:8642@attacker.example/health",
        "http://attacker.example:8642/health",
    ],
)
def test_deploy_shell_refuses_health_endpoint_overrides_before_spend(
    tmp_path, health_url
):
    fixture = _deploy_execute_fixture(tmp_path)
    result = subprocess.run(
        ["bash", str(fixture["script"])],
        cwd=str(REPO),
        env={
            **os.environ,
            "HERMES_HOME": str(fixture["home"]),
            "HERMES_KANBAN_BOARD": str(fixture["board"]),
            "HERMES_KANBAN_TASK": str(fixture["deploy"]),
            "ENG_DEPLOY_MAYA_HEALTH_URL": health_url,
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 64, result.stdout + result.stderr
    assert "cannot override the fixed approved endpoint" in result.stderr
    assert Path(fixture["token_file"]).is_file()
    assert not Path(fixture["used_root"]).exists()
    assert not (Path(fixture["control_root"]) / "helper-attempts").exists()


def test_deploy_shell_recovers_crash_between_token_spend_and_helper(tmp_path):
    fixture = _deploy_execute_fixture(tmp_path)
    script = Path(fixture["script"])
    control_root = Path(fixture["control_root"])
    control_manifest_path = control_root / "control-manifest.json"
    original = script.read_text(encoding="utf-8")
    boundary = '    set +e\n    "$PYTHON_BIN" -I "$RELEASE_HELPER" activate \\\n'
    assert original.count(boundary) == 1

    def install_script(text):
        script.write_text(text, encoding="utf-8")
        script.chmod(0o755)
        control_manifest_path.chmod(0o600)
        manifest = json.loads(control_manifest_path.read_text(encoding="ascii"))
        manifest["files"][script.name] = hashlib.sha256(script.read_bytes()).hexdigest()
        control_manifest_path.write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="ascii",
        )
        control_manifest_path.chmod(0o444)

    install_script(original.replace(boundary, '    kill -KILL "$$"\n' + boundary))
    env = {
        **os.environ,
        "HERMES_HOME": str(fixture["home"]),
        "HERMES_KANBAN_BOARD": str(fixture["board"]),
        "HERMES_KANBAN_TASK": str(fixture["deploy"]),
    }
    crashed = subprocess.run(
        ["bash", str(script)], cwd=str(REPO), env=env, capture_output=True, text=True
    )
    assert crashed.returncode == -signal.SIGKILL, crashed.stdout + crashed.stderr  # windows-footgun: ok - POSIX crash test
    assert not (control_root / "helper-attempts").exists()
    records = list(Path(fixture["used_root"]).iterdir())
    assert len(records) == 2
    assert any(path.name.endswith(".intent") for path in records)

    install_script(original)
    resumed = subprocess.run(
        ["bash", str(script)], cwd=str(REPO), env=env, capture_output=True, text=True
    )
    assert resumed.returncode == 42, resumed.stdout + resumed.stderr
    assert "resuming exact previously authorized activation" in resumed.stdout
    assert (control_root / "helper-attempts").read_text() == "1"
    assert Path(fixture["token_file"]).is_file()

    completed = subprocess.run(
        ["bash", str(script)], cwd=str(REPO), env=env, capture_output=True, text=True
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (control_root / "helper-attempts").read_text() == "2"
    assert not Path(fixture["token_file"]).exists()


def test_deploy_shell_refuses_completed_token_replay(tmp_path):
    fixture = _deploy_execute_fixture(tmp_path)
    env = {
        **os.environ,
        "HERMES_HOME": str(fixture["home"]),
        "HERMES_KANBAN_BOARD": str(fixture["board"]),
        "HERMES_KANBAN_TASK": str(fixture["deploy"]),
    }
    command = ["bash", str(fixture["script"])]
    assert subprocess.run(command, cwd=str(REPO), env=env).returncode == 42
    assert subprocess.run(command, cwd=str(REPO), env=env).returncode == 0

    replay = subprocess.run(
        command,
        cwd=str(REPO),
        env={**env, "ENG_DEPLOY_APPROVAL_TOKEN": str(fixture["token"])},
        capture_output=True,
        text=True,
    )
    assert replay.returncode == 77, replay.stdout + replay.stderr
    assert "already completed its one-use deployment" in replay.stderr
    assert (Path(fixture["control_root"]) / "helper-attempts").read_text() == "2"


def test_deploy_shell_does_not_retry_clean_failed_activation(tmp_path):
    fixture = _deploy_execute_fixture(tmp_path)
    env = {
        **os.environ,
        "HERMES_HOME": str(fixture["home"]),
        "HERMES_KANBAN_BOARD": str(fixture["board"]),
        "HERMES_KANBAN_TASK": str(fixture["deploy"]),
        "FAKE_HELPER_CLEAN_FAIL": "1",
    }
    command = ["bash", str(fixture["script"])]

    failed = subprocess.run(
        command, cwd=str(REPO), env=env, capture_output=True, text=True
    )
    assert failed.returncode == 42, failed.stdout + failed.stderr
    assert not Path(fixture["token_file"]).exists()

    replay = subprocess.run(
        command,
        cwd=str(REPO),
        env={
            **env,
            "ENG_DEPLOY_APPROVAL_TOKEN": str(fixture["token"]),
        },
        capture_output=True,
        text=True,
    )
    assert replay.returncode == 77, replay.stdout + replay.stderr
    assert "no resumable activation journal or ledger" in replay.stderr
    assert (Path(fixture["control_root"]) / "helper-attempts").read_text() == "1"


def test_deploy_shell_cleans_retained_token_after_completed_activation(tmp_path):
    fixture = _deploy_execute_fixture(tmp_path)
    env = {
        **os.environ,
        "HERMES_HOME": str(fixture["home"]),
        "HERMES_KANBAN_BOARD": str(fixture["board"]),
        "HERMES_KANBAN_TASK": str(fixture["deploy"]),
    }
    command = ["bash", str(fixture["script"])]
    assert subprocess.run(command, cwd=str(REPO), env=env).returncode == 42
    assert subprocess.run(command, cwd=str(REPO), env=env).returncode == 0

    token_file = Path(fixture["token_file"])
    token_file.write_text(f"{fixture['token']}\n", encoding="ascii")
    token_file.chmod(0o600)
    cleanup = subprocess.run(
        command, cwd=str(REPO), env=env, capture_output=True, text=True
    )

    assert cleanup.returncode == 0, cleanup.stdout + cleanup.stderr
    assert "cleaned retained token" in cleanup.stdout
    assert not token_file.exists()
    assert (Path(fixture["control_root"]) / "helper-attempts").read_text() == "2"


# --------------------------------------------------------------------------- #
# Installer picks up both profiles
# --------------------------------------------------------------------------- #

def test_installer_picks_up_both_profiles(tmp_path):
    script = REPO / "scripts" / "install_profiles.sh"
    target = tmp_path / "profiles"
    env = {**os.environ, "HOME": str(tmp_path / "fake_home")}
    r = subprocess.run(["sh", str(script), str(target)],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, f"installer failed: {r.stderr}"
    for name in ("engineering", "engineering-ops"):
        assert f"installed {name}" in r.stdout, f"{name} not installed:\n{r.stdout}"
        assert (target / name / "SOUL.md").is_file(), f"{name}/SOUL.md not copied"
        assert (target / name / "config.yaml").is_file(), f"{name}/config.yaml not copied"
        assert (target / name / ".no-bundled-skills").is_file(), f"{name}/.no-bundled-skills not copied"
    # Stage skills travel with the profile (self-contained, like the coding profile).
    for name in ENG_STAGE_SKILLS:
        assert (target / "engineering" / "skills" / name / "SKILL.md").is_file(), f"engineering skill {name} not copied"
    for name in OPS_STAGE_SKILLS:
        assert (target / "engineering-ops" / "skills" / name / "SKILL.md").is_file(), f"ops skill {name} not copied"
    for relpath in (
        "skills/eng-pipeline/references/operator-procedures.md",
        "skills/eng-review/references/checklist.md",
        "skills/eng-eval/references/checklist.md",
    ):
        assert (target / "engineering" / relpath).is_file(), f"engineering reference {relpath} not copied"
    # The <REPO> placeholders in config.yaml were resolved to an absolute path.
    eng_cfg = (target / "engineering" / "config.yaml").read_text(encoding="utf-8")
    assert "<REPO>" not in eng_cfg, "installer must substitute <REPO> in engineering/config.yaml"
    ops_cfg = (target / "engineering-ops" / "config.yaml").read_text(encoding="utf-8")
    assert "<REPO>" not in ops_cfg, "installer must substitute <REPO> in engineering-ops/config.yaml"


def test_explicit_refresh_updates_both_profiles_and_preserves_operator_files(tmp_path):
    script = REPO / "scripts" / "install_profiles.sh"
    target = tmp_path / "profiles"
    trusted_tools = tmp_path / "trusted-tools"
    trusted_tools.mkdir(mode=0o700)
    for name in ("git", "claude", "bwrap", "ssh", "scp"):
        executable = trusted_tools / name
        executable.write_text(
            (
                "#!/bin/sh\n"
                "printf '%040d\\n' 0\n"
                if name == "git"
                else "#!/bin/sh\nexit 0\n"
            ),
            encoding="utf-8",
        )
        executable.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "fake_home"),
        "OC_ENGINEERING_ALLOW_PATH_TOOLCHAIN": "1",
        "PATH": f"{trusted_tools}{os.pathsep}{os.environ['PATH']}",
    }
    installed = subprocess.run(
        ["sh", str(script), str(target)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert installed.returncode == 0, installed.stderr

    engineering = target / "engineering"
    operations = target / "engineering-ops"
    for profile, skills in (
        (engineering, ENG_STAGE_SKILLS),
        (operations, OPS_STAGE_SKILLS),
    ):
        for skill in skills:
            (profile / "skills" / skill / "SKILL.md").write_text(
                f"STALE {skill}\n",
                encoding="utf-8",
            )
        custom_skill = profile / "skills" / "operator-custom" / "SKILL.md"
        custom_skill.parent.mkdir(parents=True)
        custom_skill.write_text("OPERATOR CUSTOM SKILL\n", encoding="utf-8")
        (profile / "operator-notes.md").write_text(
            "OPERATOR NOTES\n",
            encoding="utf-8",
        )

    controlled_engineering_files = (
        "runtime/eng_review_workflow",
        "runtime/eng_eval",
        "skills/eng-review/workflows/engineering-review.js",
        "skills/eng-pipeline/references/operator-procedures.md",
        "skills/eng-review/references/checklist.md",
        "skills/eng-eval/references/checklist.md",
    )
    for relpath in controlled_engineering_files:
        (engineering / relpath).write_text("STALE CONTROL\n", encoding="utf-8")
    (engineering / "runtime" / "operator-root").write_text(
        "/stale/operator/root\n",
        encoding="utf-8",
    )
    (engineering / "runtime" / "review-runtime.json").write_text(
        '{"stale":true}\n',
        encoding="utf-8",
    )

    engineering_config = engineering / "config.yaml"
    engineering_config.write_text(
        engineering_config.read_text(encoding="utf-8") + "\noperator_setting: preserved\n",
        encoding="utf-8",
    )
    operations_config_before = operations / "config.yaml"
    operations_config_before.write_text(
        operations_config_before.read_text(encoding="utf-8")
        + "\noperator_setting: preserved\n",
        encoding="utf-8",
    )
    expected_operations_config = operations_config_before.read_bytes()

    refreshed = subprocess.run(
        [
            "sh",
            str(script),
            "--refresh-engineering-control-plane",
            str(target),
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert refreshed.returncode == 0, refreshed.stderr
    assert "refreshed engineering and engineering-ops control planes" in refreshed.stdout

    for skill in ENG_STAGE_SKILLS:
        assert (engineering / "skills" / skill / "SKILL.md").read_bytes() == (
            ENG / "skills" / skill / "SKILL.md"
        ).read_bytes()
    for skill in OPS_STAGE_SKILLS:
        assert (operations / "skills" / skill / "SKILL.md").read_bytes() == (
            OPS / "skills" / skill / "SKILL.md"
        ).read_bytes()
    for relpath in controlled_engineering_files:
        assert (engineering / relpath).read_bytes() == (ENG / relpath).read_bytes()

    assert (engineering / "runtime" / "operator-root").read_text(encoding="utf-8") == (
        f"{REPO}\n"
    )
    review_runtime = json.loads(
        (engineering / "runtime" / "review-runtime.json").read_text(encoding="utf-8")
    )
    assert review_runtime["operator_root"] == str(REPO)
    assert review_runtime["python_executable"] == str(REPO / ".venv" / "bin" / "python")
    assert "operator_setting: preserved" in engineering_config.read_text(encoding="utf-8")
    assert operations_config_before.read_bytes() == expected_operations_config

    for profile in (engineering, operations):
        assert (profile / "skills" / "operator-custom" / "SKILL.md").read_text(
            encoding="utf-8"
        ) == "OPERATOR CUSTOM SKILL\n"
        assert (profile / "operator-notes.md").read_text(encoding="utf-8") == (
            "OPERATOR NOTES\n"
        )


def test_explicit_refresh_second_profile_io_failure_rolls_back_both(tmp_path):
    script = REPO / "scripts" / "install_profiles.sh"
    target = tmp_path / "profiles"
    trusted_tools = tmp_path / "trusted-tools"
    trusted_tools.mkdir(mode=0o700)
    for name in ("git", "claude", "bwrap", "ssh", "scp"):
        executable = trusted_tools / name
        executable.write_text(
            (
                "#!/bin/sh\n"
                "printf '%040d\\n' 0\n"
                if name == "git"
                else "#!/bin/sh\nexit 0\n"
            ),
            encoding="utf-8",
        )
        executable.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "fake_home"),
        "OC_ENGINEERING_ALLOW_PATH_TOOLCHAIN": "1",
        "PATH": f"{trusted_tools}{os.pathsep}{os.environ['PATH']}",
    }
    installed = subprocess.run(
        ["sh", str(script), str(target)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert installed.returncode == 0, installed.stderr

    engineering = target / "engineering"
    operations = target / "engineering-ops"
    (engineering / "skills" / "eng-plan" / "SKILL.md").write_bytes(b"old plan\n")
    (operations / "skills" / "eng-monitor" / "SKILL.md").unlink()
    engineering_before = _tree_snapshot(engineering)
    operations_before = _tree_snapshot(operations)

    # Python imports sitecustomize from PYTHONPATH. Limit the fault to the
    # publisher process and fail its seventh SKILL.md staging move: the six
    # engineering skills have then published, and engineering-ops is starting.
    injection = tmp_path / "injection"
    injection.mkdir()
    (injection / "sitecustomize.py").write_text(
        """import os
import sys

if sys.argv and sys.argv[0].endswith("engineering_publish.py"):
    _real_rename = os.rename
    _skill_moves = 0

    def _injected_rename(src, dst, *args, **kwargs):
        global _skill_moves
        if src == "SKILL.md" and dst == "SKILL.md":
            _skill_moves += 1
            if _skill_moves == 7:
                raise OSError(5, "injected operations publication failure")
        return _real_rename(src, dst, *args, **kwargs)

    os.rename = _injected_rename
""",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(injection)

    refreshed = subprocess.run(
        [
            "sh",
            str(script),
            "--refresh-engineering-control-plane",
            str(target),
        ],
        capture_output=True,
        text=True,
        env=env,
    )

    assert refreshed.returncode != 0
    assert "rolled back to the pre-refresh state" in refreshed.stderr
    assert _tree_snapshot(engineering) == engineering_before
    assert _tree_snapshot(operations) == operations_before
    assert not list(engineering.glob(".engineering-control-plane.*"))
    assert not list(operations.glob(".engineering-control-plane.*"))


def _installed_refresh_target(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    script = REPO / "scripts" / "install_profiles.sh"
    target = tmp_path / "profiles"
    trusted_tools = tmp_path / "trusted-tools"
    trusted_tools.mkdir(mode=0o700)
    for name in ("git", "claude", "bwrap", "ssh", "scp"):
        executable = trusted_tools / name
        executable.write_text(
            (
                "#!/bin/sh\n"
                "printf '%040d\\n' 0\n"
                if name == "git"
                else "#!/bin/sh\nexit 0\n"
            ),
            encoding="utf-8",
        )
        executable.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "fake_home"),
        "OC_ENGINEERING_ALLOW_PATH_TOOLCHAIN": "1",
        "PATH": f"{trusted_tools}{os.pathsep}{os.environ['PATH']}",
    }
    installed = subprocess.run(
        ["sh", str(script), str(target)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert installed.returncode == 0, installed.stderr
    return target, env


def test_refresh_wrapper_recovers_after_publisher_process_death(tmp_path):
    script = REPO / "scripts" / "install_profiles.sh"
    target, env = _installed_refresh_target(tmp_path)
    engineering = target / "engineering"
    operations = target / "engineering-ops"
    (engineering / "skills" / "eng-plan" / "SKILL.md").write_text(
        "old plan\n", encoding="utf-8"
    )
    (operations / "skills" / "eng-monitor" / "SKILL.md").write_text(
        "old monitor\n", encoding="utf-8"
    )

    injection = tmp_path / "process-death-injection"
    injection.mkdir()
    (injection / "sitecustomize.py").write_text(
        """import os
import sys

if sys.argv and sys.argv[0].endswith("engineering_publish.py"):
    _real_rename = os.rename
    _skill_moves = 0

    def _crash_after_engineering(src, dst, *args, **kwargs):
        global _skill_moves
        result = _real_rename(src, dst, *args, **kwargs)
        if src == "SKILL.md" and dst == "SKILL.md":
            _skill_moves += 1
            if _skill_moves == 6:
                os._exit(71)
        return result

    os.rename = _crash_after_engineering
""",
        encoding="utf-8",
    )
    crashed = subprocess.run(
        ["sh", str(script), "--refresh-engineering-control-plane", str(target)],
        capture_output=True,
        text=True,
        env={**env, "PYTHONPATH": str(injection)},
    )
    assert crashed.returncode == 71
    assert (target / ".engineering-publish.transaction.json").is_file()
    assert (engineering / ".engineering-control-plane.staging").is_dir()
    assert (operations / ".engineering-control-plane.staging").is_dir()

    recovered = subprocess.run(
        ["sh", str(script), "--refresh-engineering-control-plane", str(target)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert recovered.returncode == 0, recovered.stderr
    assert (engineering / "skills" / "eng-plan" / "SKILL.md").read_bytes() == (
        ENG / "skills" / "eng-plan" / "SKILL.md"
    ).read_bytes()
    assert (operations / "skills" / "eng-monitor" / "SKILL.md").read_bytes() == (
        OPS / "skills" / "eng-monitor" / "SKILL.md"
    ).read_bytes()
    assert not (target / ".engineering-publish.transaction.json").exists()
    assert not (engineering / ".engineering-control-plane.staging").exists()
    assert not (operations / ".engineering-control-plane.staging").exists()


def test_refresh_wrapper_serializes_competing_processes(tmp_path):
    script = REPO / "scripts" / "install_profiles.sh"
    target, env = _installed_refresh_target(tmp_path)
    marker = tmp_path / "journal-written"
    release = tmp_path / "release-first-refresh"
    injection = tmp_path / "lock-injection"
    injection.mkdir()
    (injection / "sitecustomize.py").write_text(
        f"""import os
import sys
import time

if sys.argv and sys.argv[0].endswith("engineering_publish.py"):
    _real_rename = os.rename
    _paused = False

    def _pause_after_journal(src, dst, *args, **kwargs):
        global _paused
        result = _real_rename(src, dst, *args, **kwargs)
        if src == ".engineering-publish.transaction.new" and not _paused:
            _paused = True
            open({os.fspath(marker)!r}, "w").close()
            deadline = time.time() + 15
            while not os.path.exists({os.fspath(release)!r}):
                if time.time() >= deadline:
                    raise RuntimeError("timed out waiting to release refresh")
                time.sleep(0.02)
        return result

    os.rename = _pause_after_journal
""",
        encoding="utf-8",
    )
    command = ["sh", str(script), "--refresh-engineering-control-plane", str(target)]
    first = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**env, "PYTHONPATH": str(injection)},
    )
    second = None
    try:
        deadline = time.time() + 15
        while not marker.exists() and first.poll() is None and time.time() < deadline:
            time.sleep(0.02)
        assert marker.exists(), first.communicate(timeout=1)

        second = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        time.sleep(0.4)
        assert second.poll() is None, "competing refresh bypassed the transaction lock"
        release.touch()

        first_stdout, first_stderr = first.communicate(timeout=30)
        second_stdout, second_stderr = second.communicate(timeout=30)
    finally:
        release.touch()
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
    assert first.returncode == 0, first_stdout + first_stderr
    assert second.returncode == 0, second_stdout + second_stderr
    assert not (target / ".engineering-publish.transaction.json").exists()
    assert not (target / "engineering" / ".engineering-control-plane.staging").exists()
    assert not (target / "engineering-ops" / ".engineering-control-plane.staging").exists()
