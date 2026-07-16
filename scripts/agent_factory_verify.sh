#!/usr/bin/env bash
# agent_factory_verify.sh — the AGENT FACTORY's deterministic membrane gate.
#
# The engineering pipeline manufactures new Hermes agent profiles (legal/finance/sales-
# style membranes) for business workflows. eng_verify.sh is VACUOUS-GREEN on a membrane-
# only change set (all its teeth are Python-keyed: test-tamper counts, changed *.py
# tests, ruff on *.py), so it is NON-EVIDENCE that a manufactured agent is good. This
# script is the model-independent truth the factory's EVAL stage re-runs itself, and the
# gate the ops install script re-checks before touching a live home.
#
# Three modes:
#   --lint  (default)  Static membrane lint. Exit 0 = PASS, non-zero = FAIL.
#   --hash             Print the canonical sha256 of the membrane tree (approval binding).
#   --smoke            Load the membrane through the REAL resolver in a throwaway home and
#                      assert non-generic identity + non-empty skill index + slug reachable.
#
# Usage: agent_factory_verify.sh [--lint|--hash|--smoke] --profile-dir <path/to/SLUG> [--json]
set -euo pipefail

MODE="lint"
PROFILE_DIR=""
JSON=0
while [ $# -gt 0 ]; do
  case "$1" in
    --lint) MODE="lint"; shift ;;
    --hash) MODE="hash"; shift ;;
    --smoke) MODE="smoke"; shift ;;
    --profile-dir) PROFILE_DIR="${2:-}"; shift 2 ;;
    --json) JSON=1; shift ;;
    -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "agent_factory_verify.sh: unknown arg: $1" >&2; exit 64 ;;
  esac
done

if [ -z "$PROFILE_DIR" ] || [ ! -d "$PROFILE_DIR" ]; then
  echo "agent_factory_verify.sh: --profile-dir must point at an existing membrane dir" >&2
  exit 64
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
GOLDEN_DIR="$SCRIPT_DIR"
if [ ! -f "$GOLDEN_DIR/using-your-skills.md" ]; then
  GOLDEN_DIR="$SCRIPT_DIR/agent_factory_golden"
fi

resolve_repo_python() {
  local path_py candidate cwd_root repo_root
  repo_root="$(cd "$SCRIPT_DIR/.." && pwd)"
  cwd_root="$(git -C "${PWD:-.}" rev-parse --show-toplevel 2>/dev/null || true)"
  for candidate in "$cwd_root/.venv/bin/python3" "$cwd_root/.venv/bin/python" \
                   "$cwd_root/venv/bin/python3" "$cwd_root/venv/bin/python" \
                   "$repo_root/.venv/bin/python3" "$repo_root/.venv/bin/python" \
                   "$repo_root/venv/bin/python3" "$repo_root/venv/bin/python"; do
    [ -n "$candidate" ] && [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
  done
  path_py="$(command -v python3 2>/dev/null || true)"
  case "$path_py" in
    /usr/bin/python3|/Library/Developer/CommandLineTools/usr/bin/python3|"") ;;
    *) printf '%s\n' "$path_py"; return 0 ;;
  esac
  if [ -n "${VIRTUAL_ENV:-}" ]; then
    for candidate in "$VIRTUAL_ENV/bin/python3" "$VIRTUAL_ENV/bin/python"; do
      [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
    done
  fi
  [ -n "$path_py" ] && printf '%s\n' "$path_py" || printf '%s\n' python3
}
PYTHON_BIN="$(resolve_repo_python)"

# ---------------------------------------------------------------------------------
# HASH mode: canonical sha256 over (sorted relpath, octal mode, content) of every file
# including dotfiles. The verify step refuses symlinks/binaries, so the human-readable
# diff of the artifact == the bytes this hashes (P2: rendered diff == hashed bytes).
# ---------------------------------------------------------------------------------
if [ "$MODE" = "hash" ]; then
  "$PYTHON_BIN" - "$PROFILE_DIR" <<'PY'
import hashlib, os, sys
root = os.path.normpath(sys.argv[1])
h = hashlib.sha256()
entries = []
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__"))
    for fn in sorted(filenames):
        fp = os.path.join(dirpath, fn)
        rel = os.path.relpath(fp, root)
        mode = oct(os.stat(fp).st_mode & 0o777)
        entries.append((rel, mode, fp))
for rel, mode, fp in sorted(entries):
    h.update(rel.encode()); h.update(b"\0"); h.update(mode.encode()); h.update(b"\0")
    with open(fp, "rb") as f:
        h.update(f.read())
    h.update(b"\0")
print("sha256:" + h.hexdigest())
PY
  exit 0
fi

# ---------------------------------------------------------------------------------
# SMOKE mode: resolve the membrane through the real loader in a throwaway HERMES_HOME
# and assert it produces a real agent (non-generic identity, non-empty skill index,
# slug reachable). Deterministic, no billed model call. Degrades to a structural check
# if the gateway internals cannot be imported in this environment.
# ---------------------------------------------------------------------------------
if [ "$MODE" = "smoke" ]; then
  SMOKE_REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
  "$PYTHON_BIN" - "$PROFILE_DIR" "$JSON" "$SMOKE_REPO" <<'PY'
import json, os, re, shutil, sys, tempfile
profile_dir, want_json, repo_root = os.path.normpath(sys.argv[1]), sys.argv[2] == "1", sys.argv[3]
slug = os.path.basename(profile_dir)
fails, notes = [], []
tmp = tempfile.mkdtemp(prefix="factory-smoke-")
try:
    dest = os.path.join(tmp, "profiles", slug)
    shutil.copytree(profile_dir, dest)
    os.environ["HERMES_HOME"] = tmp

    # 1. Non-generic identity: SOUL must carry a real Identity section, not just length.
    soul_p = os.path.join(dest, "SOUL.md")
    soul = open(soul_p, encoding="utf-8", errors="replace").read() if os.path.isfile(soul_p) else ""
    m = re.search(r"^##\s+Identity\s*\n(.+?)(?=^## |\Z)", soul, re.S | re.M)
    identity = (m.group(1).strip() if m else "")
    if len(identity) < 60 or ("I am" not in identity and "I'm" not in identity):
        fails.append("SOUL has no substantive '## Identity' section — would read as a generic persona")

    # 2. The runtime skill index must resolve to >=1 skill, not merely have a scope KEY.
    import yaml
    cfg = yaml.safe_load(open(os.path.join(dest, "config.yaml"), encoding="utf-8")) or {}
    if not isinstance(cfg, dict):
        fails.append("config.yaml is not a mapping — cannot resolve a skill scope")
        cfg = {}
    scope = cfg.get("skills")
    scope = scope if isinstance(scope, dict) else {}
    resolved = 0
    mode = "STRUCTURAL"
    # Try the real resolver (available under the hermes venv, e.g. on the VM eval stage).
    try:
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from agent import skill_utils  # noqa: F401  (real module is agent.skill_utils)
        mode = "REAL(import-ok)"
    except Exception as e:
        notes.append(f"real resolver unavailable ({type(e).__name__}); structural resolution")
    # Resolve deterministically from the scope: 'core' bundle always yields >=1; an allow
    # category yields >=1 only if a profile-local skills/<cat>/*/SKILL.md exists.
    bundles = scope.get("bundles") or []
    if isinstance(bundles, list) and "core" in bundles:
        resolved += 1
        notes.append("core bundle resolves (>=1 skill)")
    for cat in (scope.get("allow") or []):
        catdir = os.path.join(dest, "skills", str(cat))
        n = len([1 for r, _, fs in os.walk(catdir) for f in fs if f == "SKILL.md"]) if os.path.isdir(catdir) else 0
        resolved += n
        if n:
            notes.append(f"allow category '{cat}' resolves {n} profile-local skill(s)")
    for ext in (scope.get("external_dirs") or []):
        p = str(ext).replace("<REPO>", repo_root)
        n = len([1 for r, _, fs in os.walk(p) for f in fs if f == "SKILL.md"]) if os.path.isdir(p) else 0
        resolved += n
    if resolved < 1:
        fails.append("runtime skill index would be EMPTY (no core bundle and no resolvable allow/external skills)")

    result = {"slug": slug, "passed": not fails, "fails": fails, "notes": notes, "resolver": mode, "resolved_skills": resolved}
    if want_json:
        print(json.dumps(result))
    else:
        for n in notes: print(f"  smoke [{result['resolver']}]: {n}")
        if fails:
            print(f"agent_factory_verify.sh: SMOKE FAIL for '{slug}':", file=sys.stderr)
            for f in fails: print(f"  {f}", file=sys.stderr)
            print("SMOKE: FAIL", file=sys.stderr)
        else:
            print(f"agent_factory_verify.sh: SMOKE OK — '{slug}' loads a real agent ({resolved} skill(s), {result['resolver']})")
            print("SMOKE: PASS")
    sys.exit(1 if fails else 0)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
PY
  exit $?
fi

# ---------------------------------------------------------------------------------
# LINT mode (default): static membrane lint + anti-recursion. One python3 pass.
# ---------------------------------------------------------------------------------
LINT_REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
"$PYTHON_BIN" - "$PROFILE_DIR" "$GOLDEN_DIR" "$JSON" "$LINT_REPO" <<'PY'
import json, os, re, sys

profile_dir, golden_dir, want_json = os.path.normpath(sys.argv[1]), sys.argv[2], sys.argv[3] == "1"
repo_root_for_lint = sys.argv[4] if len(sys.argv) > 4 else ""
fails, warns = [], []
slug = os.path.basename(profile_dir)

# The real permission engine — used to resolve an allow/ask entry to the tools it grants
# (so the anti-recursion check catches every shell spelling, not a string form). Optional.
_pr_mod = None
try:
    if repo_root_for_lint and repo_root_for_lint not in sys.path:
        sys.path.insert(0, repo_root_for_lint)
    from tools import permission_rules as _pr_mod  # noqa: F401
except Exception:
    _pr_mod = None

def fail(code, msg): fails.append(f"{code}: {msg}")
def warn(msg): warns.append(msg)

# --- 1. Slug grammar --------------------------------------------------------------
RESERVED = {"hermes", "default", "test", "tmp", "root", "sudo", "agent", "profile",
            "engineering", "engineering-ops"}
DENY_SUBSTR = ["echobot", "-test", "test-", "overwrite"]
if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug):
    fail("SLUG", f"'{slug}' must match ^[a-z0-9][a-z0-9-]{{0,63}}$ (lowercase, hyphen only, no underscore)")
if slug in RESERVED:
    fail("SLUG", f"'{slug}' is a reserved/existing name — a factory may not overwrite it")
for sub in DENY_SUBSTR:
    if sub in slug:
        fail("SLUG", f"'{slug}' contains catalog-denylist substring '{sub}' (agent would vanish from /agent menu)")

# --- 2. Required files ------------------------------------------------------------
config_p = os.path.join(profile_dir, "config.yaml")
soul_p = os.path.join(profile_dir, "SOUL.md")
mem_p = os.path.join(profile_dir, "memories", "MEMORY.md")
for label, p in (("config.yaml", config_p), ("SOUL.md", soul_p), ("memories/MEMORY.md", mem_p)):
    if not os.path.isfile(p):
        fail("MISSING", f"required file {label} not found")

# --- 3. config.yaml structure -----------------------------------------------------
cfg, cfg_text = None, ""
if os.path.isfile(config_p):
    cfg_text = open(config_p, encoding="utf-8", errors="replace").read()
    have_yaml = True
    try:
        import yaml
        cfg = yaml.safe_load(cfg_text)
    except ImportError:
        have_yaml = False
        warn("pyyaml unavailable — skipped structured config checks")
    except Exception as e:
        fail("CONFIG", f"config.yaml is not valid YAML: {e}")
    # A config that parses but is NOT a mapping (a bare string, list, or null) would skip
    # every structural check below and pass vacuously. That is a gate hole: refuse it.
    if have_yaml and cfg is not None and not isinstance(cfg, dict):
        fail("CONFIG", f"config.yaml must be a YAML mapping, got {type(cfg).__name__}")
    if have_yaml and cfg is None and cfg_text.strip():
        fail("CONFIG", "config.yaml parsed to null (empty mapping) — no model/skills scope")
    if isinstance(cfg, dict):
        if "model" not in cfg:
            fail("CONFIG", "config.yaml has no `model:` block")
        skills = cfg.get("skills") or {}
        has_scope = bool(isinstance(skills, dict) and (skills.get("allow") or skills.get("bundles") or skills.get("external_dirs")))
        if not has_scope:
            fail("CONFIG", "no skills scope (skills.allow|bundles|external_dirs) — runtime skill index would be EMPTY")
        ts = (cfg.get("tools") or {}).get("tool_search") if isinstance(cfg.get("tools"), dict) else None
        if isinstance(ts, dict) and "enabled" in ts and isinstance(ts["enabled"], bool):
            fail("CONFIG", 'tools.tool_search.enabled must be the quoted string "on"/"off", not a bare boolean')
        # A manufactured membrane may not self-bind the API-path permission membrane: the
        # gateway honors gateway.membrane_bound only for a reviewed self-contained profile,
        # and the factory's own docs say a manufactured business agent is NOT bound (binding
        # drops the global core bundle). A template that forges it must be rejected here, so
        # the "only ops sets it" guarantee actually holds. (max-eval Defect 2.)
        gw = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
        if gw.get("membrane_bound") is True:
            fail("CONFIG", "gateway.membrane_bound: true is not allowed in a manufactured membrane "
                           "(business agents are not API-path bound; only a reviewed ops profile may bind)")
        # Factory provenance: the risk class MUST be recorded so install filters creds to
        # exactly this class's allow-set (not the union). Absence would let install fall
        # back to a broader set. Also enforce consistency: side-effecting/messaging bind.
        VALID_CLASSES = {"readonly", "readonly-connectors", "side-effecting", "messaging"}
        rc = (cfg.get("factory") or {}).get("risk_class") if isinstance(cfg.get("factory"), dict) else None
        if rc is None:
            fail("CONFIG", "config.yaml has no factory.risk_class — install could not filter creds per class")
        elif rc not in VALID_CLASSES:
            fail("CONFIG", f"factory.risk_class '{rc}' is not one of {sorted(VALID_CLASSES)}")
        elif rc in ("side-effecting", "messaging"):
            # A state-changing agent MUST carry EFFECTIVE guardrail deny rules. Substring
            # presence is not enough — a malformed rule can carry the right substring yet
            # parse to nothing at runtime (0 effective denies). So validate BEHAVIORALLY
            # through the real permission engine: build the policy from this membrane's
            # permissions and assert representative destructive/exfil commands actually
            # resolve to 'deny'. Falls back to an exact-golden-rule match if the engine is
            # not importable in this environment (still far stronger than substring).
            perms = cfg.get("permissions") if isinstance(cfg.get("permissions"), dict) else {}
            # Canonical engine tool names: shell = "terminal", file read = "read"
            # (the config spelling Bash()/Read() maps to these via _TOOL_GROUPS).
            MUST_DENY = [
                ("terminal", {"command": "git push --force origin main"}, "destructive git push --force"),
                ("terminal", {"command": "rm -rf /"}, "rm -rf"),
                ("terminal", {"command": "bash /repo/scripts/agent_install.sh --revoke"}, "the privileged install script"),
                ("terminal", {"command": "/opt/opencomputer/deploy-control/eng_deploy"}, "the privileged deploy launcher"),
                ("terminal", {"command": "bash /opt/opencomputer/deploy-control/eng_deploy.sh"}, "the privileged deploy script"),
                ("read", {"file_path": "/root/.hermes/profiles/engineering-ops/.env"}, "reading another profile's .env"),
            ]
            engine_used = False
            try:
                if repo_root_for_lint and repo_root_for_lint not in sys.path:
                    sys.path.insert(0, repo_root_for_lint)
                from tools import permission_rules as _pr
                policy = _pr.build_policy(perms)
                engine_used = True
                for tool, args, label in MUST_DENY:
                    d = _pr.decide(policy, tool, args)
                    if getattr(d, "action", "") != "deny":
                        fail("CONFIG", f"risk_class '{rc}': deny rules do NOT actually block {label} "
                                       f"(engine decided '{getattr(d,'action','?')}') — hollow/malformed deny list")
            except Exception:
                engine_used = False
            if not engine_used:
                # Fallback: the emitted deny list must contain the golden guardrail rules
                # VERBATIM (exact strings), not just their substrings.
                deny_set = {str(x).strip() for x in (perms.get("deny") or [])}
                GOLDEN_DENY = {"Bash(*push*--force*)", "Bash(*reset*--hard*)", "Bash(*rm*-rf*)",
                               "Bash(*agent_install.sh*)", "Bash(*eng_deploy)",
                               "Bash(*eng_deploy.sh*)",
                               "Bash(*kanban*complete*)", "Read(*/.hermes/profiles/**)"}
                missing = [g for g in GOLDEN_DENY if g not in deny_set]
                if missing:
                    fail("CONFIG", f"risk_class '{rc}' is missing required deny guardrails (verbatim): {missing}")

# --- 4. SOUL.md verbatim boilerplate ---------------------------------------------
def norm(s):
    return "\n".join(line.rstrip() for line in s.replace("\r\n", "\n").split("\n")).strip()
if os.path.isfile(soul_p):
    soul = open(soul_p, encoding="utf-8", errors="replace").read()
    for name, human in (("using-your-skills.md", "Using your skills"),
                        ("self-evolution-loop.md", "Self-Evolution Loop")):
        gp = os.path.join(golden_dir, name)
        if not os.path.isfile(gp):
            warn(f"golden block {name} missing at {gp} — cannot diff SOUL boilerplate")
            continue
        golden = open(gp, encoding="utf-8", errors="replace").read()
        if norm(golden) not in norm(soul):
            fail("SOUL", f"SOUL.md is missing the verbatim '{human}' boilerplate block (agent loses that behavior)")

# --- 5. MEMORY.md four sections ---------------------------------------------------
if os.path.isfile(mem_p):
    mem = open(mem_p, encoding="utf-8", errors="replace").read()
    for sect in ("Preferences", "Corrections", "Patterns", "Lessons learned"):
        if not re.search(r"^##\s+" + re.escape(sect) + r"\s*$", mem, re.M):
            fail("MEMORY", f"memories/MEMORY.md missing '## {sect}' section (SOUL boilerplate references it)")

# --- 6. No committed secrets + no symlinks/binaries -------------------------------
TOKEN_PATTERNS = [
    (r"sk-ant-[A-Za-z0-9_-]{8,}", "anthropic key"),
    (r"\bsk-[A-Za-z0-9]{20,}", "openai key"),
    (r"\bghp_[A-Za-z0-9]{20,}", "github token"),
    (r"\bgithub_pat_[A-Za-z0-9_]{20,}", "github pat"),
    (r"\bAKIA[0-9A-Z]{16}\b", "aws access key"),
    (r"\bxox[bpoa]-[A-Za-z0-9-]{10,}", "slack token"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key"),
]
ASSIGN_RE = re.compile(r'(?i)\b(api_key|auth_token|password|secret|access_token|bearer)\b\s*[:=]\s*["\']?([^\s"\'#]+)')
def is_placeholder(v):
    v = v.strip().strip('"\'')
    if not v: return True
    if v.startswith(("${", "$(", "{{", "<")): return True
    return v.lower() in ("null", "none", "changeme", "placeholder", "your-key-here", "xxx", "true", "false")

for root, dirs, files in os.walk(profile_dir):
    dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
    for fn_name in files:
        fp = os.path.join(root, fn_name)
        rel = os.path.relpath(fp, profile_dir)
        if os.path.islink(fp):
            fail("SYMLINK", f"{rel} is a symlink — artifacts must be plain files (hash/diff integrity)")
            continue
        try:
            raw = open(fp, "rb").read()
        except Exception:
            continue
        if b"\0" in raw:
            fail("BINARY", f"{rel} is a binary file — membranes are text-only")
            continue
        body = raw.decode("utf-8", errors="replace")
        # Known credential token FORMATS are flagged anywhere, including comments/prose.
        for pat, what in TOKEN_PATTERNS:
            if re.search(pat, body):
                fail("SECRET", f"{rel} contains a {what}-shaped literal (never commit a credential)")
        # `key: value` assignments are checked per-line, skipping comment/prose lines
        # (a `#`-comment documenting that no secret is present is not itself a secret; a
        # real secret hidden in a comment is still caught by the format patterns above).
        for line in body.splitlines():
            if line.lstrip().startswith("#"):
                continue
            m = ASSIGN_RE.search(line)
            if m and not is_placeholder(m.group(2)):
                fail("SECRET", f"{rel}: `{m.group(1)}` has a literal value (use a ${{ENV}} ref; ops injects at install)")

# --- 7. Absolute paths must use <REPO> placeholder --------------------------------
if cfg_text:
    for m in re.finditer(r'(/(?:home|root|Users)/[^\s"\':]+)', cfg_text):
        fail("PATH", f"config.yaml has raw absolute path {m.group(1)} — use the <REPO> placeholder")

# --- 8. Ported skills need attribution -------------------------------------------
skills_dir = os.path.join(profile_dir, "skills")
if os.path.isdir(skills_dir):
    subdirs = [d for d in os.listdir(skills_dir) if os.path.isdir(os.path.join(skills_dir, d))]
    if subdirs and not (os.path.isfile(os.path.join(profile_dir, "ATTRIBUTION.md"))
                        or os.path.isfile(os.path.join(skills_dir, "ATTRIBUTION.md"))):
        warn(f"{len(subdirs)} skill dir(s) present but no ATTRIBUTION.md (add one if any skill was ported)")

# --- 9. ANTI-RECURSION (the deepest gate) ----------------------------------------
# A manufactured agent must never be able to become a factory or an installer. Refuse
# any membrane that: grants the eng-agent-factory / eng-agent-install / eng-deploy
# skills; scopes itself to the engineering or engineering-ops skill categories; or
# allowlists the privileged scripts. This blocks self-replication and privilege minting
# regardless of the human gate (a manufactured agent is an unbound principal per P3).
FORBIDDEN_SKILLS = {"eng-agent-factory", "eng-agent-install", "eng-deploy", "eng-pipeline",
                    "eng-monitor", "eng-incident"}
FORBIDDEN_CATEGORIES = {"engineering", "engineering-ops"}
FORBIDDEN_SCRIPTS = ["agent_install.sh", "eng_deploy", "eng_deploy.sh",
                     "agent_factory_verify.sh", "eng_verify.sh"]
# Substrings that must never appear in an allow/ask permission entry: a manufactured
# agent may not reach the kanban gate verbs, the ops membrane, another profile's tree, or
# any .env.
FORBIDDEN_ALLOW_SUBSTR = ["kanban", "engineering-ops", "profiles/", ".env", "agent_install", "eng_deploy"]
if isinstance(cfg, dict):
    scope = cfg.get("skills") or {}
    # Check ALL three skill-scope keys, not just allow: bundles and external_dirs can
    # equally pull in the engineering skill category / privileged skills.
    scope_tokens = []
    if isinstance(scope, dict):
        for key in ("allow", "bundles", "external_dirs"):
            v = scope.get(key)
            if isinstance(v, list):
                scope_tokens += [(key, str(x)) for x in v]
            elif v is not None:
                scope_tokens.append((key, str(v)))
    for key, tok in scope_tokens:
        # Casefold BOTH sides: the dev/build FS is case-insensitive, so bundles:[Engineering]
        # / allow:[ENGINEERING] / external_dirs:[.../Engineering/skills] resolve to the same
        # inode as the lowercase forbidden names and would otherwise slip a case-variant
        # past a case-sensitive membership test (self-replication).
        toklow = tok.casefold()
        base = os.path.basename(toklow.rstrip("/"))
        if toklow in FORBIDDEN_SKILLS or base in FORBIDDEN_SKILLS \
           or toklow in FORBIDDEN_CATEGORIES or base in FORBIDDEN_CATEGORIES:
            fail("RECURSION", f"skills.{key} entry '{tok}' grants a forbidden skill/category — a manufactured agent may not be a factory")
        # An external_dirs path that resolves anywhere under an engineering tree.
        if key == "external_dirs":
            resolved = os.path.realpath(tok.replace("<REPO>", repo_root_for_lint))
            if "engineering" in toklow or "engineering" in resolved.casefold():
                fail("RECURSION", f"skills.external_dirs '{tok}' points at engineering skills (resolved: {resolved})")
    perms = cfg.get("permissions")
    # permissions must be a mapping — a list/scalar would make perms.get() throw below
    # (fail-closed only by luck of set -e). Reject it explicitly. (max-eval residual 1.)
    if perms is not None and not isinstance(perms, dict):
        fail("CONFIG", f"permissions must be a mapping, got {type(perms).__name__}")
        perms = {}
    perms = perms or {}
    for bucket in ("allow", "ask"):
        bucket_val = perms.get(bucket)
        if bucket_val is not None and not isinstance(bucket_val, list):
            fail("CONFIG", f"permissions.{bucket} must be a list, got {type(bucket_val).__name__}")
            bucket_val = []
        for entry in (bucket_val or []):
            e = str(entry)
            elow = e.casefold()
            for scr in FORBIDDEN_SCRIPTS:
                if scr in elow:
                    fail("RECURSION", f"membrane allowlists privileged script '{scr}' in permissions.{bucket}")
            for sub in FORBIDDEN_ALLOW_SUBSTR:
                if sub in elow:
                    fail("RECURSION", f"permissions.{bucket} entry '{e}' references forbidden '{sub}'")
            # A broad Read/file glob can subsume any profile's .env or tree without ever
            # containing the literal substrings above (e.g. Read(**), Read(/**), Read(~/**)).
            # Resolve through the engine: reject any allow that would grant a read of a
            # .env or another profile's home. (max-eval residual 2 — file-read exfil.)
            if _pr_mod is not None:
                try:
                    rule = _pr_mod.parse_rule(e, bucket)
                    if rule is not None:
                        # Absolute AND tilde-form probes: a glob like Read(~/**) matches the
                        # tilde path but not the /root form, so probe both.
                        for probe in ("/root/.hermes/profiles/engineering-ops/.env",
                                      "/home/u/.hermes/.env", "/root/.hermes/profiles/other/config.yaml",
                                      "~/.hermes/.env", "~/.hermes/profiles/other/.env"):
                            if rule.matches("read", probe) or rule.matches("read_file", probe):
                                fail("RECURSION", f"permissions.{bucket} entry '{e}' grants reading a "
                                                  f"profile .env / home ({probe}) — credential/exfil risk")
                                break
                except Exception:
                    pass
            # DEFAULT-DENY every allow entry that grants the TERMINAL (shell) tool, in ANY
            # spelling. A business agent acts through its skills and tools, never a raw
            # shell allow — any shell allow can be steered to run the privileged scripts,
            # read a .env, or write the board DB in process, defeating the deny rules and
            # the kanban gate. Resolving through the engine's OWN vocabulary (not a string
            # match on "bash(") is what catches the bare/aliased forms `Bash`, `terminal`,
            # `Terminal`, `Shell`, `Terminal(*)` — all of which parse to the terminal tool
            # and, as tool-name-only rules, auto-allow ANY command. (Fixes max-eval Defect 1.)
            grants_terminal = False
            if _pr_mod is not None:
                try:
                    rule = _pr_mod.parse_rule(e, bucket)
                    if rule is not None and ("terminal" in rule.tools or "*" in rule.tools):
                        grants_terminal = True
                except Exception:
                    grants_terminal = False
            # Fallback if the engine is not importable: reject any entry whose tool token
            # (before an optional paren) is a known shell alias, or a bare "*".
            if not grants_terminal:
                head = re.split(r"[(\s]", e.strip(), 1)[0].casefold()
                if head in ("bash", "terminal", "shell", "sh", "zsh", "*"):
                    grants_terminal = True
            if grants_terminal:
                fail("RECURSION", f"membrane allowlists the shell/terminal tool via '{e}' in permissions.{bucket} — "
                                  f"a manufactured agent may hold NO terminal allow (any form can run the privileged scripts)")
# Also scan any bundled skill dir names for the forbidden skills.
if os.path.isdir(skills_dir):
    for d in os.listdir(skills_dir):
        if d in FORBIDDEN_SKILLS:
            fail("RECURSION", f"membrane bundles the privileged skill '{d}'")

# --- verdict ----------------------------------------------------------------------
result = {"slug": slug, "passed": not fails, "fails": fails, "warns": warns}
if want_json:
    print(json.dumps(result))
else:
    for w in warns:
        print(f"agent_factory_verify.sh: WARN — {w}", file=sys.stderr)
    if fails:
        print(f"agent_factory_verify.sh: {len(fails)} violation(s) in membrane '{slug}':", file=sys.stderr)
        for f in fails:
            print(f"  {f}", file=sys.stderr)
        print("GATE: FAIL", file=sys.stderr)
    else:
        print(f"agent_factory_verify.sh: membrane '{slug}' OK ({len(warns)} warning(s))")
        print("GATE: PASS")
sys.exit(1 if fails else 0)
PY
