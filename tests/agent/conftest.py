"""Cross-file isolation guard for tests/agent/ test suite.

This conftest prevents process-global state from leaking between test FILES
when the full ``tests/agent/`` directory is collected into a single pytest run
(alphabetical order).  Each test file may mutate module-level singletons,
call ``importlib.reload()``, write directly to ``os.environ``, or trigger
side-effectful imports; this guard snapshots and restores the critical globals
at FILE boundaries (scope="module") so each file starts from a clean state.

Leak classes addressed:

(a) macOS Keychain read — ``_read_claude_code_credentials_from_keychain``
    invokes the ``security`` CLI and finds the developer's real Claude Code
    credential in the macOS Keychain.  Tests that only mock ``Path.home`` but
    NOT the Keychain call see a real live token instead of None/mock, breaking
    assertions about credential resolution priority.
    Fix: autouse per-TEST fixture that mocks the Keychain reader to return None
    by default; tests that explicitly test Keychain behavior already mock
    ``subprocess.run`` inside the call, so the outer mock is harmless.

(b) Docker/sandbox backend detection — ``tools.sandbox_resolver._probe_docker_available``
    returns True when Colima/Docker is running on the developer's machine.
    ``resolve_backend_name("auto", write_back=True)`` detects Docker and writes
    ``TERMINAL_ENV=docker`` directly into ``os.environ`` (bypassing monkeypatch),
    making ``build_environment_hints()`` emit the Docker block for all later tests
    that cleared ``TERMINAL_ENV`` expecting "local" (WSL/Linux/macOS) output.
    Also ``tools.sandbox_resolver._auto_choice`` is a module-level cache that
    persists the "docker" result across tests.
    Fix: per-TEST fixture mocks ``_probe_docker_available`` → False and resets
    the ``_auto_choice`` cache.

(c) ``agent.model_metadata`` in-place reload — some tests (test_minimax_provider,
    test_model_metadata itself) call ``importlib.reload(mm)`` to test module-init
    behaviour.  Reload re-executes module-level code IN-PLACE (same object id)
    so all module attributes are replaced with new objects.  Any subsequent test
    that already bound ``from agent.model_metadata import get_model_context_length``
    holds a stale reference; ``@patch("agent.model_metadata.fetch_model_metadata")``
    patches the NEW (reloaded) attribute, but the OLD ``get_model_context_length``
    looks up names through the module dict at call time — so the patch IS visible,
    but the module-level caches (``_model_metadata_cache``, etc.) were re-initialised
    to empty dicts by the reload.  Guard restores ``__dict__`` at file boundary.

(d) ``agent.models_dev`` module-level caches — similar to (c): module-level dicts
    get warm across files.  Reset at file boundaries.

(e) sys.modules identity for ``agent.*``, ``hermes_cli.*``, ``toolsets.*``, etc. —
    tests that delete + reimport a module break references held by earlier test files.
    Guard snapshots and restores identity at FILE boundaries.

(f) os.environ at FILE boundary — ``write_back=True`` in sandbox_resolver and
    other direct ``os.environ[...] = ...`` calls bypass monkeypatch.  The per-test
    ``_hermetic_environment`` fixture (root conftest) covers monkeypatched env writes;
    this fixture covers direct writes between tests in different files.

All guard sections are wrapped in try/except so a missing module never causes a
test failure from the fixture itself.
"""

from __future__ import annotations

import os
import sys

import pytest


# ---------------------------------------------------------------------------
# Module prefixes that tests/agent/ may reload or delete+reimport.
# We snapshot and restore sys.modules identity at file boundaries for these.
# "tools" is excluded for the same reason as in tests/hermes_cli/conftest.py:
# the tools.registry singleton is intentionally persistent; including it would
# remove the registry entries that the whole suite depends on.
# ---------------------------------------------------------------------------
_WATCHED_PREFIXES = (
    "agent",
    "hermes_cli",
    "hermes_constants",
    "toolsets",
    "gateway",
    "plugins",
    "tools.sandbox_resolver",
    # The e2e loop-dampening test deletes + reimports run_agent and tools.* to
    # force a fresh import. agent.* is already restored at file boundary, but
    # run_agent and tools.file_tools were NOT — leaving them as the reimported
    # objects while agent.* is the original creates a module-identity mismatch:
    # tools.file_tools.get_read_block_error stays bound to a stale agent.file_safety
    # (→ credential read-block uses the real home, "File not found" instead of the
    # "credential store" denial), and run_agent's delegate/hook wiring drifts
    # (subagent stop-hook roles come back as 'leaf'). Restoring these two at the
    # file boundary (via the same identity+parent-attr restore as agent.*) keeps
    # the whole graph consistent. NOTE: these are single modules, not the
    # tools.registry package, so restoring them does not disturb the persistent
    # registry singleton.
    "run_agent",
    "tools.file_tools",
    # Same polluter (loop-dampening del+reimport of tools.*) drifts these:
    #   tools.delegate_tool — subagent_stop hook fires with child_role 'leaf'
    #     instead of the configured role-a/role-b (delegate role wiring drift).
    #   tools.skills_tool   — the shared-skill-loader test patches SKILLS_DIR on
    #     a stale module while agent.skill_commands calls the current one.
    #   tools.approval      — CLI /yolo tests capture the original module at
    #     collection time, while _toggle_yolo imports the current sys.modules
    #     object at runtime; reimport drift makes the toggle write to one module
    #     and the assertion read from another.
    # All are single modules, not the tools.registry package singleton.
    "tools.delegate_tool",
    "tools.skills_tool",
    "tools.approval",
)


def _watched(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in _WATCHED_PREFIXES)


def _restore_module_identity(snapshot: dict) -> None:
    """Restore sys.modules AND parent package attributes for all watched keys."""
    try:
        current_watched = {
            k: v
            for k, v in list(sys.modules.items())
            if _watched(k)
        }
    except Exception:
        return

    for key, original_obj in snapshot.items():
        current_obj = sys.modules.get(key)
        if current_obj is None or current_obj is not original_obj:
            try:
                sys.modules[key] = original_obj
            except Exception:
                pass
            if "." in key:
                parent_name, attr = key.rsplit(".", 1)
                parent = sys.modules.get(parent_name)
                if parent is not None:
                    try:
                        setattr(parent, attr, original_obj)
                    except Exception:
                        pass

    for key in list(current_watched.keys()):
        if key not in snapshot:
            try:
                del sys.modules[key]
            except Exception:
                pass
            if "." in key:
                parent_name, attr = key.rsplit(".", 1)
                parent = sys.modules.get(parent_name)
                if parent is not None:
                    try:
                        if getattr(parent, attr, None) is current_watched[key]:
                            delattr(parent, attr)
                    except Exception:
                        pass


# ---------------------------------------------------------------------------
# (a) + (b) Per-test autouse fixtures — run for every test in this directory.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _keychain_isolation(request, monkeypatch):
    """Mock macOS Keychain read to return None by default.

    Skipped for ``test_anthropic_keychain.py`` because that file specifically
    tests the Keychain read path (including priority ordering) and patches
    ``subprocess.run`` at a lower level — our outer mock would shadow it.
    All other tests that only mock ``Path.home`` but NOT the Keychain would
    otherwise see the developer's real Claude Code credential from the Keychain.
    """
    test_file = getattr(request.fspath, "basename", "")
    if test_file == "test_anthropic_keychain.py":
        return
    try:
        import agent.anthropic_adapter as _aa
        monkeypatch.setattr(
            _aa,
            "_read_claude_code_credentials_from_keychain",
            lambda: None,
        )
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _docker_backend_isolation(monkeypatch):
    """Prevent Docker auto-detection from polluting TERMINAL_ENV and the probe cache.

    When Colima/Docker is running on the developer's machine, ``resolve_backend_name``
    returns "docker" and writes it into ``os.environ["TERMINAL_ENV"]`` directly.
    This breaks tests that delete ``TERMINAL_ENV`` and expect "local" backend behavior.

    The fixture:
      1. Mocks ``_probe_docker_available`` → False so auto-resolve returns "local".
      2. Resets the ``_auto_choice`` cache so the mock takes effect.
    Tests that explicitly set ``TERMINAL_ENV=docker`` or test the Docker path are
    unaffected because ``resolve_backend_name`` short-circuits on a non-"auto" value.
    Also resets ``agent.prompt_builder._BACKEND_PROBE_CACHE`` so prompt_builder
    doesn't serve a cached docker result from a previous test.
    """
    try:
        import tools.sandbox_resolver as _sr
        monkeypatch.setattr(_sr, "_probe_docker_available", lambda: False)
        # Reset the module-level cache so the mock takes effect immediately.
        with _sr._CACHE_LOCK:
            _sr._auto_choice = None
    except Exception:
        pass

    try:
        import agent.prompt_builder as _pb
        if hasattr(_pb, "_clear_backend_probe_cache"):
            _pb._clear_backend_probe_cache()
    except Exception:
        pass

    yield

    # Restore the cache to None after the test so the next test gets a fresh probe.
    try:
        import tools.sandbox_resolver as _sr2
        with _sr2._CACHE_LOCK:
            _sr2._auto_choice = None
    except Exception:
        pass


# ---------------------------------------------------------------------------
# (c)(d)(e)(f) Per-file (scope="module") isolation guard.
# ---------------------------------------------------------------------------

# Modules that tests/agent/ reload in-place via importlib.reload().
# We snapshot their __dict__ so we can undo the reload at the end of the file.
_ATTR_SNAPSHOT_MODULES = (
    "agent.model_metadata",
    "agent.models_dev",
    "agent.curator",
    "hermes_constants",
)

_SKIP_ATTRS = frozenset({
    "__builtins__", "__spec__", "__loader__", "__cached__",
    "__file__", "__doc__", "__package__", "__name__",
})


@pytest.fixture(autouse=True, scope="module")
def _cross_file_isolation_guard():
    """Snapshot and restore process-global state at FILE boundaries.

    Uses scope="module" so the snapshot is taken ONCE per test FILE and
    restored ONCE when the file ends.  Intra-file state sharing (tests within
    the same file sharing reloaded modules) is intentionally preserved.
    """
    # ── snapshot sys.modules identity ─────────────────────────────────────
    try:
        watched_snapshot: dict[str, object] = {
            k: v
            for k, v in list(sys.modules.items())
            if _watched(k)
        }
    except Exception:
        watched_snapshot = {}

    # ── snapshot __dict__ of modules that tests may reload in-place ────────
    module_attr_snapshots: dict[str, dict] = {}
    for _mod_name in _ATTR_SNAPSHOT_MODULES:
        _mod = sys.modules.get(_mod_name)
        if _mod is not None:
            try:
                module_attr_snapshots[_mod_name] = dict(_mod.__dict__)
            except Exception:
                pass

    # ── snapshot os.environ ───────────────────────────────────────────────
    try:
        env_snapshot = dict(os.environ)
    except Exception:
        env_snapshot = {}

    # ── snapshot cwd ──────────────────────────────────────────────────────
    try:
        cwd_snapshot = os.getcwd()
    except Exception:
        cwd_snapshot = None

    yield  # ← all tests in this file run here

    # ══ TEARDOWN ══════════════════════════════════════════════════════════

    # 1. Reset well-known module-level caches BEFORE restoring sys.modules.

    try:
        import agent.model_metadata as _mm
        _mm._model_metadata_cache = {}
        _mm._model_metadata_cache_time = 0
        _mm._novita_metadata_cache = {}
        _mm._novita_metadata_cache_time = 0
        _mm._endpoint_model_metadata_cache = {}
        _mm._endpoint_model_metadata_cache_time = {}
    except Exception:
        pass

    try:
        import agent.models_dev as _md
        if hasattr(_md, "_models_dev_cache"):
            _md._models_dev_cache = {}
        if hasattr(_md, "_models_dev_cache_time"):
            _md._models_dev_cache_time = 0.0
        if hasattr(_md, "_novita_models_dev_cache"):
            _md._novita_models_dev_cache = {}
        if hasattr(_md, "_novita_models_dev_cache_time"):
            _md._novita_models_dev_cache_time = 0.0
    except Exception:
        pass

    try:
        import tools.sandbox_resolver as _sr
        with _sr._CACHE_LOCK:
            _sr._auto_choice = None
    except Exception:
        pass

    try:
        import agent.prompt_builder as _pb
        if hasattr(_pb, "_clear_backend_probe_cache"):
            _pb._clear_backend_probe_cache()
    except Exception:
        pass

    # 2a. Restore attributes of modules that may have been reloaded in-place.
    for _mod_name, _attr_snap in module_attr_snapshots.items():
        _mod = sys.modules.get(_mod_name)
        if _mod is None:
            continue
        try:
            for _attr, _orig_val in _attr_snap.items():
                if _attr in _SKIP_ATTRS:
                    continue
                try:
                    if getattr(_mod, _attr, _orig_val) is not _orig_val:
                        setattr(_mod, _attr, _orig_val)
                except Exception:
                    pass
            for _attr in list(vars(_mod).keys()):
                if _attr not in _attr_snap and _attr not in _SKIP_ATTRS:
                    try:
                        delattr(_mod, _attr)
                    except Exception:
                        pass
        except Exception:
            pass

    # 2b. Restore sys.modules identity AND parent package attributes.
    try:
        _restore_module_identity(watched_snapshot)
    except Exception:
        pass

    # 3. Restore os.environ.
    try:
        for k in list(os.environ.keys()):
            if k not in env_snapshot:
                try:
                    del os.environ[k]
                except Exception:
                    pass
        for k, v in env_snapshot.items():
            if os.environ.get(k) != v:
                try:
                    os.environ[k] = v
                except Exception:
                    pass
    except Exception:
        pass

    # 4. Restore cwd.
    try:
        if cwd_snapshot is not None and os.getcwd() != cwd_snapshot:
            os.chdir(cwd_snapshot)
    except Exception:
        pass
