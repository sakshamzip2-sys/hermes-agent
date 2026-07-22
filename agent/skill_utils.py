"""Lightweight skill metadata utilities shared by prompt_builder and skills_tool.

This module intentionally avoids importing the tool registry, CLI config, or any
heavy dependency chain.  It is safe to import at module level without triggering
tool registration or provider resolution.
"""

import hashlib
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from hermes_constants import get_config_path, get_skills_dir, is_termux

logger = logging.getLogger(__name__)

# ── Platform mapping ──────────────────────────────────────────────────────

PLATFORM_MAP = {
    "macos": "darwin",
    "linux": "linux",
    "windows": "win32",
}

EXCLUDED_SKILL_DIRS = frozenset(
    (
        ".git",
        ".github",
        ".hub",
        ".archive",
        ".venv",
        "venv",
        "node_modules",
        "site-packages",
        "__pycache__",
        ".tox",
        ".nox",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    )
)

# Supporting files live inside a skill package and are loaded explicitly via
# skill_view(skill, file_path=...). They are not standalone skills and must not
# be scanned for active SKILL.md/DESCRIPTION.md entries, even if a Curator or
# archive workflow preserves a complete old skill package under references/.
SKILL_SUPPORT_DIRS = frozenset(("references", "templates", "assets", "scripts"))


def _is_skill_rollback_component(component: str) -> bool:
    """Return whether a path component is a publish-transaction rollback slot."""
    return component.startswith(".") and ".rollback." in component


def is_excluded_skill_path(path) -> bool:
    """True if *path* should be skipped by active skill scanners.

    Use this on every ``SKILL.md`` path produced by direct ``rglob`` scans to
    prune dependency, virtualenv, VCS, cache, and progressive-disclosure
    support-package paths. Centralising the check here keeps every
    skill-scanning site in sync with the shared exclusion set.

    Accepts a Path or string.
    """
    try:
        parts = path.parts  # Path
    except AttributeError:
        from pathlib import PurePath
        parts = PurePath(str(path)).parts
    return (
        any(
            part in EXCLUDED_SKILL_DIRS or _is_skill_rollback_component(part)
            for part in parts
        )
        or is_skill_support_path(path)
    )


def is_skill_support_path(path) -> bool:
    """True if *path* is under a support dir of an actual skill root.

    ``references/``, ``templates/``, ``assets/``, and ``scripts/`` are
    progressive-disclosure support areas when they sit directly inside a skill
    directory containing ``SKILL.md``. They are not active discovery roots for
    standalone skills. A preserved package such as
    ``some-skill/references/old-skill-package/SKILL.md`` is documentation data
    unless the caller explicitly loads it via ``file_path``.

    Legitimate categories or skill names such as ``skills/scripts/foo`` remain
    discoverable because their ``scripts`` component is not directly under a
    directory that contains ``SKILL.md``.
    """
    path_obj = path if isinstance(path, Path) else Path(str(path))
    parts = path_obj.parts
    # Last component may be a file or candidate skill directory name. Only
    # components before the leaf can be containing support directories.
    for idx, part in enumerate(parts[:-1]):
        if part not in SKILL_SUPPORT_DIRS or idx == 0:
            continue
        skill_root = Path(*parts[:idx])
        if (skill_root / "SKILL.md").exists():
            return True
    return False


# ── Lazy YAML loader ─────────────────────────────────────────────────────

_yaml_load_fn = None


def yaml_load(content: str):
    """Parse YAML with lazy import and CSafeLoader preference."""
    global _yaml_load_fn
    if _yaml_load_fn is None:
        import yaml

        loader = getattr(yaml, "CSafeLoader", None) or yaml.SafeLoader

        def _load(value: str):
            return yaml.load(value, Loader=loader)

        _yaml_load_fn = _load
    return _yaml_load_fn(content)


# ── Frontmatter parsing ──────────────────────────────────────────────────


def parse_frontmatter(content: str) -> Tuple[Dict[str, Any], str]:
    """Parse YAML frontmatter from a markdown string.

    Uses yaml with CSafeLoader for full YAML support (nested metadata, lists)
    with a fallback to simple key:value splitting for robustness.

    A single leading UTF-8 BOM (U+FEFF) is stripped before parsing. Windows
    GUI editors (Notepad, PowerShell ``>``) prepend one when saving a SKILL.md
    as UTF-8, and ``read_text(encoding="utf-8")`` preserves it (only
    ``utf-8-sig`` strips it). Left in place, the BOM defeats the ``---`` fence
    check below and the whole frontmatter is silently discarded — name,
    description, ``platforms`` gating, env-var setup, and conditional
    activation all vanish. See CONTRIBUTING.md "File encoding".

    Returns:
        (frontmatter_dict, remaining_body)
    """
    frontmatter: Dict[str, Any] = {}

    # Strip only a leading BOM; a BOM mid-content is data, not a marker.
    if content.startswith("\ufeff"):
        content = content[1:]
    body = content

    # Strip a leading UTF-8 BOM (U+FEFF). ``read_text("utf-8")`` keeps the BOM
    # (only ``utf-8-sig`` removes it), which would make the ``---`` fence check
    # below fail and silently drop the frontmatter of BOM-prefixed SKILL.md
    # files (common in editors that author non-ASCII content). Only LEADING BOMs
    # are stripped here, and (below) any BOM *inside the frontmatter block*; BOMs
    # in the body are left untouched — a skill body may legitimately contain
    # U+FEFF (e.g. a code example that lists invisible characters to detect).
    if content.startswith("﻿"):
        content = content.lstrip("﻿")
        body = content

    # Locate the opening fence, tolerating a BOM that sits *after* leading
    # whitespace (e.g. an editor that saved ``\n﻿---`` or ``﻿\n---``). A bare
    # ``startswith("---")`` would miss those and silently drop the frontmatter,
    # the same failure class the leading-BOM strip above guards against.
    open_match = re.match(r"[\s﻿]*---", content)
    if open_match is None:
        return frontmatter, body
    open_end = open_match.end()

    # Match the closing fence, also tolerating a stray BOM/space before it
    # (e.g. ``\n﻿---\n``) so a BOM hugging the closing fence cannot blank out
    # the whole block.
    end_match = re.search(r"\n[\s﻿]*---\s*\n", content[open_end:])
    if not end_match:
        return frontmatter, body

    # Strip any BOM that slipped *inside* the frontmatter block, which would
    # otherwise corrupt a parsed value (e.g. ``name: ﻿foo``) or break the YAML.
    # The body slice is taken before this so body BOMs are preserved — a skill
    # body may legitimately contain U+FEFF (e.g. an invisible-character data
    # literal in a prompt-injection-detection example).
    yaml_content = content[open_end : end_match.start() + open_end].replace("﻿", "")
    body = content[end_match.end() + open_end :]

    try:
        parsed = yaml_load(yaml_content)
        if isinstance(parsed, dict):
            frontmatter = parsed
    except Exception:
        # Fallback: simple key:value parsing for malformed YAML
        for line in yaml_content.strip().split("\n"):
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            frontmatter[key.strip()] = value.strip()

    return frontmatter, body


# ── Platform matching ─────────────────────────────────────────────────────


def skill_matches_platform_list(platforms: Any) -> bool:
    """Return True when *platforms* is compatible with the current OS."""
    if not platforms:
        return True
    if not isinstance(platforms, list):
        platforms = [platforms]
    current = sys.platform
    running_in_termux = is_termux()
    for platform in platforms:
        normalized = str(platform).lower().strip()
        mapped = PLATFORM_MAP.get(normalized, normalized)
        if current.startswith(mapped):
            return True
        # Termux runs a Linux userland on Android. Accept linux-tagged
        # skills regardless of whether sys.platform is "linux" (pre-3.13
        # Termux) or "android" (Python 3.13+ Termux, and any other
        # Android runtime).
        if running_in_termux and mapped == "linux":
            return True
        # Explicit termux/android tags match a Termux session too.
        if running_in_termux and mapped in ("termux", "android"):
            return True
    return False


def skill_matches_platform(frontmatter: Dict[str, Any]) -> bool:
    """Return True when the skill is compatible with the current OS.

    Skills declare platform requirements via a top-level ``platforms`` list
    in their YAML frontmatter::

        platforms: [macos]          # macOS only
        platforms: [macos, linux]   # macOS and Linux

    If the field is absent or empty the skill is compatible with **all**
    platforms (backward-compatible default).

    Termux note: on Termux/Android, ``sys.platform`` is ``"linux"`` on
    older Pythons but became ``"android"`` on Python 3.13+. Termux is a
    Linux userland riding on the Android kernel, so skills tagged
    ``linux`` are treated as compatible in Termux regardless of which
    ``sys.platform`` value Python reports. Individual Linux commands
    inside a skill may still misbehave (no systemd, BusyBox utils, no
    apt/dnf, etc.) but that is on the skill, not on platform gating.
    """
    return skill_matches_platform_list(frontmatter.get("platforms"))


# ── Environment matching ──────────────────────────────────────────────────

# Recognized environment tags and how each is detected. An environment tag is
# a *relevance* gate, not a hard-compatibility gate (that is what ``platforms:``
# is for). A skill tagged for an environment it isn't relevant to is hidden from
# the skills index / offer surfaces so it does not add noise for users who will
# never need it — but it can ALWAYS still be loaded explicitly (``skill_view``,
# ``--skills``), because an explicit request is explicit consent.
#
# Detection is cached for the process lifetime via ``_ENV_DETECT_CACHE``.
_KNOWN_ENVIRONMENTS = frozenset({"kanban", "docker", "s6"})

_ENV_DETECT_CACHE: Dict[str, bool] = {}


def _detect_environment(env: str) -> bool:
    """Return True when the named runtime environment is currently active.

    Cached per process. Unknown env names return True (fail-open: never hide a
    skill because of a tag we don't understand).
    """
    if env in _ENV_DETECT_CACHE:
        return _ENV_DETECT_CACHE[env]

    result = True
    if env == "kanban":
        # Kanban is "active" either as a dispatcher-spawned worker (the
        # dispatcher sets ``HERMES_KANBAN_TASK`` / ``HERMES_KANBAN_BOARD`` in the
        # worker env) or as an orchestrator profile that has opted into the
        # kanban toolset. Mirror the same signals the kanban tools themselves
        # gate on (``tools/kanban_tools.py``) so the offer filter agrees with
        # tool availability.
        if os.getenv("HERMES_KANBAN_TASK") or os.getenv("HERMES_KANBAN_BOARD"):
            result = True
        else:
            try:
                from tools.kanban_tools import _profile_has_kanban_toolset

                result = bool(_profile_has_kanban_toolset())
            except Exception:
                result = False
    elif env == "docker":
        try:
            from hermes_constants import is_container

            result = is_container()
        except Exception:
            result = False
    elif env == "s6":
        # The OpenComputer Docker image runs s6-overlay as PID 1 (/init). s6 plants
        # its runtime scaffolding under /run/s6 and ships its admin tree under
        # /package/admin/s6-overlay. Either marker means we're inside an
        # s6-supervised container.
        result = os.path.isdir("/run/s6") or os.path.isdir(
            "/package/admin/s6-overlay"
        )

    _ENV_DETECT_CACHE[env] = result
    return result


def skill_matches_environment(frontmatter: Dict[str, Any]) -> bool:
    """Return True when the skill is relevant to the current runtime environment.

    Skills may declare an ``environments`` list in their YAML frontmatter::

        environments: [kanban]        # only relevant when kanban is active
        environments: [s6]            # only relevant inside the s6 Docker image
        environments: [docker]        # only relevant inside any container

    If the field is absent or empty the skill is relevant in **all**
    environments (backward-compatible default).

    This is an OFFER-time filter: it controls whether a skill shows up in the
    skills index / autocomplete / slash-command list. It is intentionally NOT
    enforced by ``skill_view`` or ``--skills`` preloading — an explicit load is
    explicit consent, and load-bearing force-loads (e.g. a dispatcher pinning
    a task to a specialist skill via ``--skills``) must always succeed
    regardless of how the offer surfaces filter the skill.

    A skill matches when ANY of its declared environments is currently active
    (OR semantics, mirroring ``platforms``). Unknown env tags fail open.
    """
    environments = frontmatter.get("environments")
    if not environments:
        return True
    if not isinstance(environments, list):
        environments = [environments]
    for env in environments:
        normalized = str(env).lower().strip()
        if not normalized:
            continue
        if normalized not in _KNOWN_ENVIRONMENTS:
            # Tag we don't understand — don't hide the skill over it.
            return True
        if _detect_environment(normalized):
            return True
    return False


# ── Per-profile skill scope ────────────────────────────────────────────────
#
# A profile curates its own skill set in its config.yaml, exactly like it owns
# its own SOUL.md and memory. Under the top-level ``skills:`` block a profile
# may declare::
#
#     skills:
#       bundles: [coding]                        # reusable bundle files
#       allow:   [software-development, github]  # extra categories or skill names
#
# Each entry is a TOKEN matched against a skill's category dir, its directory
# name, or its frontmatter ``name``. A bundle file (``skill_bundles/<name>.yml``)
# groups tokens for reuse and maintenance::
#
#     name: coding
#     categories: [software-development, devops, github, mlops]
#     skills: [verification-before-completion, swe-full-cycle]
#
# This is an OFFER-time filter, the same contract as ``platforms``/
# ``environments``: it scopes what a profile SURFACES in its skill index and
# slash-command list, so the model only sees its own profile's skills. An
# explicit ``skill_view`` / ``--skills`` force-load is still consent and is not
# blocked, so load-bearing injections never break.
#
# DEFAULT-OFF: a profile (or the main agent) with no ``bundles`` and no
# ``allow`` resolves to ``None`` here, which surfaces ALL skills, identical to
# the prior behavior. Resolution reads the ACTIVE profile's config
# (``load_config`` is HERMES_HOME-aware), so each profile home scopes itself
# just like its SOUL and memory do.


def _skill_bundle_dirs() -> "list[Path]":
    """Bundle search path: the user's ``~/.hermes/skill_bundles`` first (so a
    user override wins), then the repo's bundled ``skill_bundles/``."""
    dirs: "list[Path]" = []
    try:
        from hermes_constants import get_hermes_home

        dirs.append(get_hermes_home() / "skill_bundles")
    except Exception:
        pass
    dirs.append(Path(__file__).resolve().parent.parent / "skill_bundles")
    return dirs


def load_skill_bundle(name: str) -> Dict[str, Any]:
    """Load a skill bundle YAML by name.

    Returns ``{}`` when the bundle cannot be found or parsed; a missing bundle
    never crashes the prompt build, it simply contributes no tokens. The name is
    sanitized so a config value can never escape the bundle dirs.
    """
    import yaml

    safe = str(name).strip()
    if not safe or "/" in safe or "\\" in safe or safe.startswith("."):
        return {}
    for d in _skill_bundle_dirs():
        for ext in (".yml", ".yaml"):
            p = d / f"{safe}{ext}"
            try:
                if p.is_file():
                    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                    return data if isinstance(data, dict) else {}
            except Exception as e:
                logger.debug("Could not read skill bundle %s: %s", p, e)
    return {}


class ProfileScopeUnavailableError(RuntimeError):
    """A profile's scope config EXISTS but could not be read or parsed.

    This is a trust-boundary failure, not a "no scope configured" signal: the
    curated ``skills.allow`` / ``skills.bundles`` for the active profile are
    unknown, so nothing may be assumed about what the profile is allowed to
    reach. Raised by :func:`_active_profile_config`; it never escapes
    :func:`resolve_profile_skill_scope`, which converts it into the deny-all
    :data:`PROFILE_SCOPE_UNAVAILABLE` sentinel scope (see that function for why
    a sentinel rather than a propagating exception).
    """


# A scope token that can never equal (or prefix-match) a real skill name,
# directory name, or category — categories are path-ish but never contain NUL.
# ``skill_in_profile_scope`` therefore rejects EVERY skill against a scope
# holding only this token, while the scope stays truthy (an empty frozenset
# would read as "no scope" and fail open).
_SCOPE_UNAVAILABLE_TOKEN = "\x00hermes:profile-scope-unavailable"

#: Deny-all sentinel scope returned when the active profile's scope config
#: exists but cannot be read or parsed. Truthy, matches nothing.
PROFILE_SCOPE_UNAVAILABLE: "frozenset[str]" = frozenset({_SCOPE_UNAVAILABLE_TOKEN})


def profile_scope_is_unavailable(scope: "frozenset[str] | None") -> bool:
    """True when ``scope`` is the deny-all "scope could not be read" sentinel."""
    return bool(scope) and _SCOPE_UNAVAILABLE_TOKEN in scope


def _active_profile_config() -> "Dict[str, Any] | None":
    """Resolve the config dict that carries the ACTIVE profile's skill scope.

    On the gateway, each agent-profile turn sets a task-local profile home dir
    (``gateway.session_context``); read that profile's ``config.yaml`` DIRECTLY
    so scoping does not depend on (or alter) the HERMES_HOME override that the
    gateway also applies. Off the gateway (CLI / cron / tests), fall back to the
    HERMES_HOME-aware ``load_config()``, which returns ``None`` on failure.

    Two failure modes that used to look identical are now kept apart:

    * the gateway session module is simply absent (CLI / cron / tests) — this is
      LEGITIMATE and falls through to the ``load_config()`` branch;
    * a per-turn profile ``config.yaml`` exists but cannot be read or parsed —
      this raises :class:`ProfileScopeUnavailableError`, because degrading it to
      "no scope" silently deletes the curated-profile trust boundary.

    A profile dir with NO ``config.yaml`` still means "no scope" (``{}``): that
    is a legitimate unscoped profile, not a failure.
    """
    # 1) Gateway agent-profile turn: an explicit per-turn profile home dir.
    #    Only the LOOKUP is best-effort here — off the gateway there is no
    #    session module (or no session), which legitimately means "not a
    #    profile turn" and falls through to step 2.
    try:
        from gateway.session_context import get_session_env

        profile_dir = get_session_env("HERMES_SESSION_PROFILE_DIR", "") or ""
    except Exception:
        profile_dir = ""

    if profile_dir:
        # From here on, failures are NOT best-effort: we are on a profile turn
        # and the profile's own scope config is the trust boundary.
        import yaml

        cfg_path = Path(profile_dir) / "config.yaml"
        try:
            exists = cfg_path.is_file()
        except OSError as e:  # unreadable/traversal-denied parent dir
            raise ProfileScopeUnavailableError(
                f"cannot stat profile scope config {cfg_path}: {e}"
            ) from e
        if not exists:
            # Profile dir set but no config.yaml ⇒ no scope (default-off).
            return {}
        try:
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            # Malformed YAML, permission denied, truncated/partial write, bad
            # encoding — the curated scope is unknown. Fail closed upstream.
            raise ProfileScopeUnavailableError(
                f"cannot read profile scope config {cfg_path}: {e}"
            ) from e
        if not isinstance(data, dict):
            # Parsed, but not a mapping (e.g. a bare list) ⇒ the absence of a
            # `skills:` key cannot be trusted; same trust failure as a parse error.
            raise ProfileScopeUnavailableError(
                f"profile scope config {cfg_path} is not a mapping "
                f"(got {type(data).__name__})"
            )
        return data
    # 2) CLI / cron / tests: HERMES_HOME-aware config. Separate, lower-risk path
    #    — it is not the per-turn gateway profile boundary, and load_config()
    #    already reports/handles a corrupt config itself, so a failure here keeps
    #    the historical "return None ⇒ default-off" behavior deliberately.
    try:
        from hermes_cli.config import load_config

        return load_config()
    except Exception:
        return None


# Skills that EVERY scoped profile can always reach, even if its scope never
# lists them. This is how "the meta-skill is part of all specialized agents"
# stays true for FUTURE profiles too: any new profile that declares a scope gets
# the in-task composer for free, with zero per-profile wiring. Keep this set tiny
# — only genuinely universal capabilities belong here, never a vertical skill.
_ALWAYS_IN_SCOPE: "frozenset[str]" = frozenset({"compose-skills"})

_SKILL_NAME_ALIASES = {
    "hermes-agent": "opencomputer-agent",
}


def canonical_skill_name(name: str) -> str:
    """Resolve stable public compatibility names to the catalog name."""
    return _SKILL_NAME_ALIASES.get(name, name)


def resolve_profile_skill_scope(
    config: "Dict[str, Any] | None" = None,
) -> "frozenset[str] | None":
    """Resolve the active profile's allowed-skill token set.

    Returns ``None`` when the profile declares no scope (default-off ⇒ surface
    all skills). Otherwise returns a frozenset of tokens drawn from
    ``skills.allow`` (inline names/categories) plus the union of every bundle in
    ``skills.bundles`` (each bundle's ``categories`` and ``skills``), always
    unioned with ``_ALWAYS_IN_SCOPE`` so the universal composer is reachable in
    every scoped profile (present and future).

    When the active profile's scope config exists but cannot be read or parsed,
    returns the deny-all :data:`PROFILE_SCOPE_UNAVAILABLE` sentinel — NOT
    ``None``. ``None`` means "this profile declares no scope", and returning it
    for an unreadable config would silently surface every skill to a curated
    profile. A sentinel scope rather than a raised exception because callers
    split into two kinds and every one of them handles a scope value correctly:
    enforcement paths (``skill_view``/``skill_run`` gates) deny, and display
    paths (``_find_all_skills``, ``build_skills_system_prompt``) show nothing.
    Several display callers — notably prompt construction at session start — do
    NOT guard this call, so raising would abort a whole gateway turn instead of
    denying one skill. Denying beats crashing; both beat failing open.
    """
    if config is None:
        try:
            config = _active_profile_config()
        except ProfileScopeUnavailableError:
            logger.warning(
                "profile skill scope unavailable; denying all skills for this "
                "profile (fail closed)",
                exc_info=True,
            )
            return PROFILE_SCOPE_UNAVAILABLE
    skills_cfg = (config or {}).get("skills")
    if not isinstance(skills_cfg, dict):
        return None
    allow = skills_cfg.get("allow") or []
    bundles = skills_cfg.get("bundles") or []
    if isinstance(allow, str):
        allow = [allow]
    if isinstance(bundles, str):
        bundles = [bundles]
    if not allow and not bundles:
        return None
    tokens: "set[str]" = set()
    for a in allow:
        t = str(a).strip()
        if t:
            tokens.add(canonical_skill_name(t))
    for bname in bundles:
        bundle = load_skill_bundle(bname)
        for c in bundle.get("categories") or []:
            t = str(c).strip()
            if t:
                tokens.add(t)
        for s in bundle.get("skills") or []:
            t = str(s).strip()
            if t:
                tokens.add(t)
    if not tokens:
        return None
    # Union in the always-available universal skills so a scoped profile can
    # always reach the composer even if it never listed it. Future profiles that
    # declare any scope inherit this automatically.
    return frozenset(tokens | _ALWAYS_IN_SCOPE)


def skill_in_profile_scope(
    scope: "frozenset[str] | None", *names: "str | None"
) -> bool:
    """Return True when no scope is configured (``scope`` is falsy) or when any
    of ``names`` (a skill's category, directory name, or frontmatter name) is in
    the allowed token set.

    Categories can be NESTED (e.g. ``legal/litigation-legal`` or
    ``knowledge-work/data/skills``). A scope token grants the whole nested pack:
    the token ``legal`` matches the category ``legal/litigation-legal`` (and
    deeper), so a profile that allows its vertical gets that vertical's entire
    skill tree regardless of how the pack is sub-foldered. The ``"/"`` boundary
    keeps it precise (``legal`` never matches ``legaltech``)."""
    if not scope:
        return True
    canonical_scope = frozenset(canonical_skill_name(token) for token in scope)
    for n in names:
        if not n:
            continue
        canonical_name = canonical_skill_name(n)
        if canonical_name in canonical_scope:
            return True
        for token in canonical_scope:
            if canonical_name.startswith(token + "/"):
                return True
    return False


# ── Disabled skills ───────────────────────────────────────────────────────


_RAW_CONFIG_CACHE: Dict[Tuple[str, int, int, str], Dict[str, Any]] = {}


def _raw_config_cache_clear() -> None:
    """Test hook — drop the shared raw config cache."""
    _RAW_CONFIG_CACHE.clear()


def _load_raw_config() -> Dict[str, Any]:
    """Read config.yaml with a shared content-signature keyed cache.

    This module intentionally avoids importing ``hermes_cli.config`` on the
    skill prompt/build path. The cache key includes a short content digest so
    same-size rewrites in the same filesystem timestamp tick cannot serve stale
    skill settings.
    """
    config_path = get_config_path()
    if not config_path.exists():
        return {}
    try:
        stat = config_path.stat()
        content = config_path.read_text(encoding="utf-8")
        digest = hashlib.blake2b(content.encode("utf-8"), digest_size=16).hexdigest()
        cache_key = (str(config_path), stat.st_mtime_ns, stat.st_size, digest)
    except Exception as e:
        logger.debug("Could not read skill config %s: %s", config_path, e)
        return {}

    cached = _RAW_CONFIG_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        parsed = yaml_load(content)
    except Exception as e:
        logger.debug("Could not parse skill config %s: %s", config_path, e)
        return {}
    if not isinstance(parsed, dict):
        return {}

    _RAW_CONFIG_CACHE.clear()
    _RAW_CONFIG_CACHE[cache_key] = parsed
    return parsed


def get_disabled_skill_names(platform: str | None = None) -> Set[str]:
    """Read disabled skill names from config.yaml.

    Args:
        platform: Explicit platform name (e.g. ``"telegram"``).  When
            *None*, resolves from ``HERMES_PLATFORM`` or
            ``HERMES_SESSION_PLATFORM`` env vars.  Returns the global
            disabled list, unioned with the platform-specific list when a
            platform is resolved (a globally-disabled skill stays disabled
            on every platform).

    Reads the config file directly (no CLI config imports) to stay
    lightweight.
    """
    parsed = _load_raw_config()
    if not parsed:
        return set()

    skills_cfg = parsed.get("skills")
    if not isinstance(skills_cfg, dict):
        return set()

    from gateway.session_context import get_session_env
    resolved_platform = (
        platform
        or os.getenv("HERMES_PLATFORM")
        or get_session_env("HERMES_SESSION_PLATFORM")
    )
    global_disabled = {
        canonical_skill_name(name)
        for name in _normalize_string_set(skills_cfg.get("disabled"))
    }
    if resolved_platform:
        platform_disabled = (skills_cfg.get("platform_disabled") or {}).get(
            resolved_platform
        )
        if platform_disabled is not None:
            return global_disabled | {
                canonical_skill_name(name)
                for name in _normalize_string_set(platform_disabled)
            }
    return global_disabled


def _normalize_string_set(values) -> Set[str]:
    if values is None:
        return set()
    if isinstance(values, str):
        values = [values]
    return {str(v).strip() for v in values if str(v).strip()}


# ── External skills directories ──────────────────────────────────────────

# (config_path_str, mtime_ns) -> resolved external dirs list.  Keyed by
# mtime_ns so a config.yaml edit mid-run is picked up automatically;
# otherwise every call would re-read + re-YAML-parse the 15KB config,
# which becomes the dominant cost of ``hermes`` startup when ~120 skills
# each trigger a category lookup during banner construction (10+ seconds
# of pure waste).
_EXTERNAL_DIRS_CACHE: Dict[Tuple[str, int], List[Path]] = {}


def _external_dirs_cache_clear() -> None:
    """Test hook — drop the in-process cache."""
    _EXTERNAL_DIRS_CACHE.clear()
    _raw_config_cache_clear()


def _config_external_skills_dirs() -> List[Path]:
    """Read ``skills.external_dirs`` from the active config.yaml (``get_config_path()``).

    Each entry is expanded (``~`` and ``${VAR}``) and resolved to an absolute
    path.  Only directories that actually exist are returned.  Duplicates and
    paths that resolve to the local ``~/.hermes/skills/`` are silently skipped.

    Cached in-process, keyed on ``config.yaml`` mtime — the function is
    called once per skill during banner / tool-registry scans, and YAML
    parsing a non-trivial config dominates ``hermes`` cold-start time
    when the cache is absent.
    """
    config_path = get_config_path()
    if not config_path.exists():
        return []

    # Cache key: (absolute path, mtime_ns).  stat() is ~2us vs ~85ms for
    # the full YAML parse, so the fast path is nearly free.
    try:
        stat = config_path.stat()
        cache_key: Tuple[str, int] = (str(config_path), stat.st_mtime_ns)
    except OSError:
        cache_key = None  # type: ignore[assignment]

    if cache_key is not None:
        cached = _EXTERNAL_DIRS_CACHE.get(cache_key)
        if cached is not None:
            # Return a copy so callers can't mutate the cached list.
            return list(cached)

    parsed = _load_raw_config()
    if not parsed:
        return []

    skills_cfg = parsed.get("skills")
    if not isinstance(skills_cfg, dict):
        return []

    raw_dirs = skills_cfg.get("external_dirs")
    if not raw_dirs:
        result: List[Path] = []
        if cache_key is not None:
            _EXTERNAL_DIRS_CACHE[cache_key] = list(result)
        return result
    if isinstance(raw_dirs, str):
        raw_dirs = [raw_dirs]
    if not isinstance(raw_dirs, list):
        return []

    from hermes_constants import get_hermes_home

    hermes_home = get_hermes_home()
    local_skills = get_skills_dir().resolve()
    seen: Set[Path] = set()
    result = []

    for entry in raw_dirs:
        entry = str(entry).strip()
        if not entry:
            continue
        # Expand ~ and environment variables
        expanded = os.path.expanduser(os.path.expandvars(entry))
        p = Path(expanded)
        # Resolve relative paths against HERMES_HOME, not cwd
        if not p.is_absolute():
            p = (hermes_home / p).resolve()
        else:
            p = p.resolve()
        if p == local_skills:
            continue
        if p in seen:
            continue
        if p.is_dir():
            seen.add(p)
            result.append(p)
        else:
            logger.debug("External skills dir does not exist, skipping: %s", p)

    if cache_key is not None:
        _EXTERNAL_DIRS_CACHE[cache_key] = list(result)
    return result


def _session_profile_external_skills_dirs() -> List[Path]:
    """External skill dirs declared by the ACTIVE gateway agent-profile.

    A profile-scoped listing pins the profile dir via ``gateway.session_context``
    (the same signal ``resolve_profile_skill_scope`` reads). A profile can admit
    skills from its own ``skills.external_dirs`` (e.g. the security profile's
    vendored cybersecurity pack). Merged in ``get_external_skills_dirs`` so those
    skills surface WITHOUT repointing ``get_skills_dir()`` (a HERMES_HOME override
    would move the local skills dir to the profile's own empty ``skills/`` and strip
    the shared ``core`` bundle from the menu). Read directly (uncached, tiny) and
    only when a session profile dir is active, so the hot CLI/cron path is untouched.
    """
    try:
        from gateway.session_context import get_session_env

        prof_dir = get_session_env("HERMES_SESSION_PROFILE_DIR", "")
    except Exception:
        prof_dir = ""
    if not prof_dir:
        return []
    cfg = Path(prof_dir) / "config.yaml"
    try:
        import yaml

        if not cfg.is_file():
            return []
        if cfg.resolve() == get_config_path().resolve():
            return []
        data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    skills_cfg = data.get("skills") if isinstance(data, dict) else None
    if not isinstance(skills_cfg, dict):
        return []
    raw_dirs = skills_cfg.get("external_dirs")
    if not raw_dirs:
        return []
    if isinstance(raw_dirs, str):
        raw_dirs = [raw_dirs]
    if not isinstance(raw_dirs, list):
        return []
    local_skills = get_skills_dir().resolve()
    out: List[Path] = []
    for entry in raw_dirs:
        entry = str(entry).strip()
        if not entry:
            continue
        pth = Path(os.path.expanduser(os.path.expandvars(entry)))
        try:
            pth = pth.resolve()
        except (OSError, RuntimeError):
            continue
        if pth == local_skills or not pth.is_dir():
            continue
        out.append(pth)
    return out


def get_external_skills_dirs() -> List[Path]:
    """All external skill dirs in effect: the active config's ``skills.external_dirs``
    plus the active gateway profile's own ``skills.external_dirs`` (merged, deduped)."""
    result = _config_external_skills_dirs()
    extra = _session_profile_external_skills_dirs()
    if not extra:
        return result
    seen = {q.resolve() for q in result}
    for q in extra:
        rq = q.resolve()
        if rq not in seen:
            seen.add(rq)
            result.append(q)
    return result


def get_all_skills_dirs() -> List[Path]:
    """Return all skill directories: local ``~/.hermes/skills/`` first, then external.

    The local dir is always first (and always included even if it doesn't exist
    yet — callers handle that).  External dirs follow in config order.
    """
    dirs = [get_skills_dir()]
    dirs.extend(get_external_skills_dirs())
    return dirs


def normalize_skill_lookup_name(identifier: str) -> str:
    """Normalize a skill identifier to a ``skill_view()``-safe relative path.

    Slash commands and cron jobs may store absolute paths to skills that live
    under ``~/.hermes/skills/`` (including via symlinks) or configured
    ``skills.external_dirs``. ``skill_view()`` rejects absolute names for
    security, so callers must translate trusted absolute paths to their
    relative form first.
    """
    raw_identifier = (identifier or "").strip()
    if not raw_identifier:
        return raw_identifier

    identifier_path = Path(raw_identifier).expanduser()
    if not identifier_path.is_absolute():
        return raw_identifier.lstrip("/")

    # Look the primary skills root up on tools.skills_tool at CALL time
    # (not via get_skills_dir()): callers and tests patch
    # ``tools.skills_tool.SKILLS_DIR`` and skill_view() itself resolves
    # against that module attribute, so normalization must agree with the
    # exact root skill_view() will enforce.  Import deferred to avoid a
    # module cycle (tools.skills_tool imports agent.skill_utils).
    try:
        from tools import skills_tool as _skills_tool
        primary_root = Path(_skills_tool.SKILLS_DIR)
    except Exception:
        primary_root = get_skills_dir()

    trusted_roots = [primary_root]
    try:
        trusted_roots.extend(get_external_skills_dirs())
    except Exception:
        pass

    # Prefer the lexical path under a trusted skill root before resolving
    # symlinks. Slash-command discovery can legitimately find a skill via
    # ~/.hermes/skills/<name> where <name> is a symlink to a checked-out
    # skill elsewhere. Resolving first turns that trusted visible path into
    # an arbitrary absolute path that skill_view() refuses to load.
    for root in trusted_roots:
        try:
            return str(identifier_path.relative_to(root))
        except ValueError:
            continue

    try:
        return str(identifier_path.resolve().relative_to(primary_root.resolve()))
    except Exception:
        logger.debug(
            "Skill identifier %r is an absolute path outside trusted skills "
            "roots — passing through unchanged (skill_view will reject it)",
            raw_identifier,
        )
        return raw_identifier


def _resolve_for_skill_ownership(path) -> Path:
    path_obj = path if isinstance(path, Path) else Path(str(path))
    try:
        return path_obj.expanduser().resolve()
    except (OSError, RuntimeError):
        return path_obj.expanduser().absolute()


def is_external_skill_path(path) -> bool:
    """Return True when ``path`` lives under a configured external skills dir.

    ``skills.external_dirs`` are externally owned: Hermes can discover and view
    their skills, and foreground user-directed tool calls may still edit them,
    but autonomous lifecycle maintenance must treat them as read-only. This
    helper centralizes the ownership boundary so curator/reporting/tool paths do
    not each need to re-interpret the config.
    """
    candidate = _resolve_for_skill_ownership(path)
    for root in get_external_skills_dirs():
        resolved_root = _resolve_for_skill_ownership(root)
        try:
            candidate.relative_to(resolved_root)
            return True
        except ValueError:
            continue
    return False


# ── Condition extraction ──────────────────────────────────────────────────


def extract_skill_conditions(frontmatter: Dict[str, Any]) -> Dict[str, List]:
    """Extract conditional activation fields from parsed frontmatter."""
    metadata = frontmatter.get("metadata")
    # Handle cases where metadata is not a dict (e.g., a string from malformed YAML)
    if not isinstance(metadata, dict):
        metadata = {}
    hermes = metadata.get("hermes") or {}
    if not isinstance(hermes, dict):
        hermes = {}
    return {
        "fallback_for_toolsets": hermes.get("fallback_for_toolsets", []),
        "requires_toolsets": hermes.get("requires_toolsets", []),
        "fallback_for_tools": hermes.get("fallback_for_tools", []),
        "requires_tools": hermes.get("requires_tools", []),
    }


# ── Skill config extraction ───────────────────────────────────────────────


def extract_skill_config_vars(frontmatter: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract config variable declarations from parsed frontmatter.

    Skills declare config.yaml settings they need via::

        metadata:
          hermes:
            config:
              - key: wiki.path
                description: Path to the LLM Wiki knowledge base directory
                default: "~/wiki"
                prompt: Wiki directory path

    Returns a list of dicts with keys: ``key``, ``description``, ``default``,
    ``prompt``.  Invalid or incomplete entries are silently skipped.
    """
    metadata = frontmatter.get("metadata")
    if not isinstance(metadata, dict):
        return []
    hermes = metadata.get("hermes")
    if not isinstance(hermes, dict):
        return []
    raw = hermes.get("config")
    if not raw:
        return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []

    result: List[Dict[str, Any]] = []
    seen: set = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key", "")).strip()
        if not key or key in seen:
            continue
        # Must have at least key and description
        desc = str(item.get("description", "")).strip()
        if not desc:
            continue
        entry: Dict[str, Any] = {
            "key": key,
            "description": desc,
        }
        default = item.get("default")
        if default is not None:
            entry["default"] = default
        prompt_text = item.get("prompt")
        if isinstance(prompt_text, str) and prompt_text.strip():
            entry["prompt"] = prompt_text.strip()
        else:
            entry["prompt"] = desc
        seen.add(key)
        result.append(entry)
    return result


def discover_all_skill_config_vars() -> List[Dict[str, Any]]:
    """Scan all enabled skills and collect their config variable declarations.

    Walks every skills directory, parses each SKILL.md frontmatter, and returns
    a deduplicated list of config var dicts.  Each dict also includes a
    ``skill`` key with the skill name for attribution.

    Disabled and platform-incompatible skills are excluded.
    """
    all_vars: List[Dict[str, Any]] = []
    seen_keys: set = set()

    disabled = get_disabled_skill_names()
    for skills_dir in get_all_skills_dirs():
        if not skills_dir.is_dir():
            continue
        for skill_file in iter_skill_index_files(skills_dir, "SKILL.md"):
            try:
                raw = skill_file.read_text(encoding="utf-8")
                frontmatter, _ = parse_frontmatter(raw)
            except Exception:
                continue

            skill_name = frontmatter.get("name") or skill_file.parent.name
            if str(skill_name) in disabled:
                continue
            if not skill_matches_platform(frontmatter):
                continue

            config_vars = extract_skill_config_vars(frontmatter)
            for var in config_vars:
                if var["key"] not in seen_keys:
                    var["skill"] = str(skill_name)
                    all_vars.append(var)
                    seen_keys.add(var["key"])

    return all_vars


# Storage prefix: all skill config vars are stored under skills.config.*
# in config.yaml.  Skill authors declare logical keys (e.g. "wiki.path");
# the system adds this prefix for storage and strips it for display.
SKILL_CONFIG_PREFIX = "skills.config"


def _resolve_dotpath(config: Dict[str, Any], dotted_key: str):
    """Walk a nested dict following a dotted key.  Returns None if any part is missing."""
    parts = dotted_key.split(".")
    current = config
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None
    return current


def resolve_skill_config_values(
    config_vars: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Resolve current values for skill config vars from config.yaml.

    Skill config is stored under ``skills.config.<key>`` in config.yaml.
    Returns a dict mapping **logical** keys (as declared by skills) to their
    current values (or the declared default if the key isn't set).
    Path values are expanded via ``os.path.expanduser``.
    """
    config = _load_raw_config()

    resolved: Dict[str, Any] = {}
    for var in config_vars:
        logical_key = var["key"]
        storage_key = f"{SKILL_CONFIG_PREFIX}.{logical_key}"
        value = _resolve_dotpath(config, storage_key)

        if value is None or (isinstance(value, str) and not value.strip()):
            value = var.get("default", "")

        # Expand ~ in path-like values
        if isinstance(value, str) and ("~" in value or "${" in value):
            value = os.path.expanduser(os.path.expandvars(value))

        resolved[logical_key] = value

    return resolved


# ── Description extraction ────────────────────────────────────────────────


def extract_skill_description(frontmatter: Dict[str, Any]) -> str:
    """Extract a truncated description from parsed frontmatter."""
    raw_desc = frontmatter.get("description", "")
    if not raw_desc:
        return ""
    desc = str(raw_desc).strip().strip("'\"")
    if len(desc) > 60:
        return desc[:57] + "..."
    return desc


# ── File iteration ────────────────────────────────────────────────────────


def iter_skill_index_files(skills_dir: Path, filename: str):
    """Walk skills_dir yielding sorted paths matching *filename*.

    Excludes OpenComputer metadata, VCS, virtualenv/dependency, cache, and skill
    support directories. Support directories (references/templates/assets/
    scripts) can contain arbitrary markdown and even archived package
    ``SKILL.md`` files, but they are progressive-disclosure data loaded through
    ``skill_view(..., file_path=...)`` rather than active skill roots.
    """
    skills_dir_str = str(skills_dir)
    matches: list[str] = []
    for root, dirs, files in os.walk(skills_dir_str, followlinks=True):
        has_skill_md = "SKILL.md" in files
        dirs[:] = [
            d
            for d in dirs
            if d not in EXCLUDED_SKILL_DIRS
            and not _is_skill_rollback_component(d)
            and not (has_skill_md and d in SKILL_SUPPORT_DIRS)
        ]
        if filename in files:
            matches.append(os.path.join(root, filename))
    for path in sorted(matches):
        yield Path(path)


# ── Namespace helpers for plugin-provided skills ───────────────────────────

_NAMESPACE_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def parse_qualified_name(name: str) -> Tuple[Optional[str], str]:
    """Split ``'namespace:skill-name'`` into ``(namespace, bare_name)``.

    Returns ``(None, name)`` when there is no ``':'``.
    """
    if ":" not in name:
        return None, name
    return tuple(name.split(":", 1))  # type: ignore[return-value]


def is_valid_namespace(candidate: Optional[str]) -> bool:
    """Check whether *candidate* is a valid namespace (``[a-zA-Z0-9_-]+``)."""
    if not candidate:
        return False
    return bool(_NAMESPACE_RE.match(candidate))
