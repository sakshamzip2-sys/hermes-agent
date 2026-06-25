"""Fixtures shared across hermes_cli kanban tests."""

from __future__ import annotations

import os
import sys

import pytest

# Module prefixes whose sys.modules identity we snapshot and restore.
# Any module whose name starts with one of these tokens is covered.
#
# Note: "tools" is intentionally excluded.  The tools.registry singleton is
# infrastructure that is populated once and must persist across test file
# boundaries.  No test does ``del sys.modules["tools.*"]`` + reimport, so
# identity drift never occurs for tools.* modules.  Including it in the
# watched set caused the fixture to remove tools.* when they were first
# imported during a test file, leaving tools.registry with an empty registry
# for all subsequent files.
_WATCHED_PREFIXES = (
    "hermes_cli",
    "agent",
    "cli",
    "hermes_constants",
    "toolsets",
    "gateway",
    "plugins",
)


def _watched(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in _WATCHED_PREFIXES)


def _restore_module_identity(snapshot: dict) -> None:
    """Restore sys.modules AND parent package attributes for all watched keys.

    When a test does ``del sys.modules['pkg.sub']`` + reimport, Python
    updates both ``sys.modules['pkg.sub']`` AND ``sys.modules['pkg'].sub``
    (the attribute on the parent package).  Restoring only sys.modules is
    insufficient: ``from pkg import sub`` reads the package attribute, not
    sys.modules directly, so callers that do ``from pkg import sub; reload(sub)``
    end up with a module object that is NOT in sys.modules → ImportError.

    This helper restores BOTH layers for every key in ``snapshot``.
    """
    # Collect current state of all watched keys.
    try:
        current_watched = {
            k: v
            for k, v in list(sys.modules.items())
            if _watched(k)
        }
    except Exception:
        return

    # a) Restore or re-insert keys whose identity changed.
    for key, original_obj in snapshot.items():
        current_obj = sys.modules.get(key)
        if current_obj is None or current_obj is not original_obj:
            try:
                sys.modules[key] = original_obj
            except Exception:
                pass
            # Also restore the parent package attribute (e.g. hermes_cli.main).
            if "." in key:
                parent_name, attr = key.rsplit(".", 1)
                parent = sys.modules.get(parent_name)
                if parent is not None:
                    try:
                        setattr(parent, attr, original_obj)
                    except Exception:
                        pass

    # b) Remove keys added by the test file (not in the original snapshot).
    for key in list(current_watched.keys()):
        if key not in snapshot:
            try:
                del sys.modules[key]
            except Exception:
                pass
            # Clear the corresponding package attribute too.
            if "." in key:
                parent_name, attr = key.rsplit(".", 1)
                parent = sys.modules.get(parent_name)
                if parent is not None:
                    try:
                        if getattr(parent, attr, None) is current_watched[key]:
                            delattr(parent, attr)
                    except Exception:
                        pass


@pytest.fixture
def all_assignees_spawnable(monkeypatch):
    """Pretend every assignee maps to a real OpenComputer profile.

    Most dispatcher tests use synthetic assignees ("alice", "bob") that
    don't correspond to actual profile directories on disk. Without this
    patch, the dispatcher's profile-exists guard (PR #20105) routes
    those tasks into ``skipped_nonspawnable`` instead of spawning, which
    would break tests that assert spawn behavior.
    """
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)


@pytest.fixture(autouse=True)
def _suppress_concurrent_hermes_gate(request, monkeypatch):
    """Default ``_detect_concurrent_hermes_instances`` to ``[]`` for every test.

    The Windows update path now refuses to proceed when another
    ``hermes.exe`` is detected (issue #26670). On a developer's Windows
    machine running the test suite via ``hermes`` itself, this would
    flag the running agent as a concurrent instance and abort every
    ``cmd_update`` test. Tests that want to exercise the gate explicitly
    re-patch ``_detect_concurrent_hermes_instances`` with their own
    return value — autouse here gives a clean default without touching
    the rest of the suite.

    Tests that need to call the REAL function (e.g. unit tests for the
    helper itself) opt out with ``@pytest.mark.real_concurrent_gate``.
    """
    if request.node.get_closest_marker("real_concurrent_gate"):
        return
    try:
        from hermes_cli import main as _cli_main
    except Exception:
        return
    # raising=False: under pytest's per-test spawn isolation, a concurrent
    # xdist worker importing a module that transitively touches hermes_cli.main
    # can briefly expose a partially-initialized module object here — one where
    # _detect_concurrent_hermes_instances isn't defined yet. A bare setattr
    # would raise AttributeError and error the (unrelated) test. The attribute
    # always exists once main.py finishes importing, so a no-op when it's
    # transiently absent is the correct, race-free default.
    monkeypatch.setattr(
        _cli_main,
        "_detect_concurrent_hermes_instances",
        lambda *_a, **_k: [],
        raising=False,
    )


@pytest.fixture(autouse=True, scope="module")
def _cross_file_isolation_guard():
    """Snapshot and restore process-global state at FILE boundaries.

    This fixture neutralises cross-file isolation leaks that occur when
    all tests/hermes_cli/ files are collected into a single pytest run
    (alphabetical order).  It uses ``scope="module"`` so the snapshot is
    taken ONCE per test FILE and restored ONCE at the end of that file —
    intra-file state sharing (tests within the same file sharing imported
    modules) is intentionally preserved.

    Leak class 1 — sys.modules identity drift (del+reimport):
        Tests that call ``del sys.modules['hermes_cli.main']`` + re-import
        create a *different* module object in sys.modules AND as an attribute
        on the parent package (``hermes_cli.main``).  Any subsequent test
        file that bound a name to the *original* object (e.g.
        ``from hermes_cli import main as cli_main`` at collection time) now
        holds a stale reference.  ``patch("hermes_cli.main.X")`` patches the
        new sys.modules object; the stale reference calls the real unpatched
        code → StopIteration and other failures.
        This fixture restores BOTH ``sys.modules["hermes_cli.main"]`` AND
        ``sys.modules["hermes_cli"].main`` to the original object.

    Leak class 2 — module-level mutable caches:
        ``hermes_cli.models`` stores ``_openrouter_catalog_cache`` /
        ``_free_tier_cache`` at module scope; ``hermes_cli.mcp_startup``
        stores ``_mcp_discovery_started`` / ``_mcp_discovery_thread``.
        Tests that warm these caches without reloading leak the values into
        subsequent test files.

    The fixture is intentionally defensive: every block is wrapped in
    try/except so it can never cause a test to fail.
    """
    # ── snapshot sys.modules identity for watched prefixes ────────────────
    try:
        watched_snapshot: dict[str, object] = {
            k: v
            for k, v in list(sys.modules.items())
            if _watched(k)
        }
    except Exception:
        watched_snapshot = {}

    # ── snapshot __dict__ of key modules that tests may reload in-place ───
    # importlib.reload() modifies a module IN-PLACE (same module object id)
    # but re-executes all module-level code, replacing class/function
    # definitions with new objects.  Test files that import those names at
    # collection time (e.g. ``from hermes_cli.main import _UpdateOutputStream``)
    # hold stale references; isinstance() then returns False for instances of
    # the new class.  Snapshotting __dict__ lets us undo in-place reloads.
    _ATTR_SNAPSHOT_MODULES = (
        "hermes_cli.main",
        "hermes_constants",
    )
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

    # ── snapshot web_server.app.state (FastAPI app state singleton) ───────
    # Leak class 3 — process-global app.state attributes:
    #   ``web_server.app`` is a module-level FastAPI singleton; its
    #   ``app.state`` carries ``bound_host`` / ``bound_port`` / ``auth_required``
    #   read by the DNS-rebinding host_header_middleware and the auth gate.
    #   Dashboard test files set these (e.g. bound_host="127.0.0.1") and
    #   restore to the *previous* value — but the previous value is whatever
    #   the prior file left, so a stale ``bound_host`` makes a TestClient
    #   request to a different Host get a 400, and a stale ``auth_required``
    #   flips the gate.  Snapshot the whole ``app.state.__dict__`` and restore
    #   it verbatim at the file boundary.
    app_state_snapshot: dict | None = None
    try:
        import hermes_cli.web_server as _ws_mod  # noqa: PLC0415

        _state = getattr(getattr(_ws_mod, "app", None), "state", None)
        _state_dict = getattr(_state, "_state", None)
        if isinstance(_state_dict, dict):
            app_state_snapshot = dict(_state_dict)
    except Exception:
        app_state_snapshot = None

    # ── snapshot dashboard-auth provider registry (module-level dict) ─────
    # Leak class 4 — module-level singleton registry:
    #   ``hermes_cli.dashboard_auth.registry._providers`` is a process-global
    #   dict.  Tests register/clear providers but don't always restore the
    #   original membership; a leaked registration then collides
    #   ("already registered") or a leaked clear empties the registry so the
    #   ``/api/auth/providers`` route fails closed (503 → KeyError 'providers')
    #   while the test believes it registered a provider on a *different*
    #   registry object (sys.modules identity drift).  Snapshot the dict
    #   contents and restore them verbatim.
    auth_registry_snapshot: dict | None = None
    try:
        import hermes_cli.dashboard_auth.registry as _reg_mod  # noqa: PLC0415

        if isinstance(getattr(_reg_mod, "_providers", None), dict):
            auth_registry_snapshot = dict(_reg_mod._providers)
    except Exception:
        auth_registry_snapshot = None

    # ── snapshot tools.registry contents (process-global tool registry) ───
    # Leak class 5 — runtime tool registrations leak across files:
    #   ``tools.registry.registry`` is a process-global singleton.  Core
    #   tools register at IMPORT time (so they appear in every file's
    #   snapshot and persist), but some tests trigger RUNTIME registration
    #   of additional tools — e.g. test_plugins.py calls
    #   ``PluginManager().discover_and_load()`` which registers ``read_terminal``
    #   (and others) into the ``terminal`` toolset.  Because the registry is
    #   intentionally never module-reloaded (it must stay populated), those
    #   runtime additions leak forward.  A later file that resolves a built-in
    #   toolset then gets a SUPERSET of tools: e.g.
    #   ``resolve_toolset("terminal")`` becomes {terminal, process,
    #   read_terminal} instead of {terminal, process}, so
    #   test_tools_config.py's recovery-subset assertions fail.
    #   Snapshot the registry's three mutable dicts here and restore them at
    #   the file boundary (clear leaked additions, re-apply originals).
    #   Import-time core tools survive because they are present at snapshot.
    tools_registry_snapshot: dict | None = None
    try:
        from tools.registry import registry as _tool_registry  # noqa: PLC0415

        with _tool_registry._lock:
            tools_registry_snapshot = {
                "tools": dict(_tool_registry._tools),
                "checks": dict(_tool_registry._toolset_checks),
                "aliases": dict(_tool_registry._toolset_aliases),
            }
    except Exception:
        tools_registry_snapshot = None

    yield  # ← all tests in this file run here

    # ══ TEARDOWN (once per file) ══════════════════════════════════════════

    # 1. Reset module-level caches to cold-start state.
    #    Do this BEFORE restoring sys.modules so we hit the current
    #    (possibly reloaded) module objects.
    try:
        import hermes_cli.models as _models_mod  # noqa: PLC0415
        _models_mod._openrouter_catalog_cache = None  # type: ignore[attr-defined]
        _models_mod._free_tier_cache = None  # type: ignore[attr-defined]
        _models_mod._nous_recommended_cache = {}  # type: ignore[attr-defined]
        _models_mod._pricing_cache = {}  # type: ignore[attr-defined]
        _models_mod._copilot_context_cache = {}  # type: ignore[attr-defined]
        _models_mod._copilot_context_cache_time = 0.0  # type: ignore[attr-defined]
    except Exception:
        pass

    try:
        import hermes_cli.mcp_startup as _mcp_mod  # noqa: PLC0415
        _mcp_mod._mcp_discovery_started = False  # type: ignore[attr-defined]
        _mcp_mod._mcp_discovery_thread = None  # type: ignore[attr-defined]
    except Exception:
        pass

    # Additional caches that tests commonly pollute.
    try:
        import hermes_cli.model_catalog as _mc_mod  # noqa: PLC0415
        _mc_mod._catalog_cache = None  # type: ignore[attr-defined]
        _mc_mod._catalog_cache_source_mtime = 0.0  # type: ignore[attr-defined]
    except Exception:
        pass

    try:
        import hermes_cli.banner as _banner_mod  # noqa: PLC0415
        _banner_mod._latest_release_cache = None  # type: ignore[attr-defined]
    except Exception:
        pass

    # 2a. Restore attributes of modules that may have been reloaded in-place.
    #     For each attribute whose identity changed (class/function re-defined
    #     by reload), restore the original object reference.  Skip dunder
    #     attributes that legitimately differ (e.g. __spec__, __loader__).
    _SKIP_ATTRS = frozenset({
        "__builtins__", "__spec__", "__loader__", "__cached__",
        "__file__", "__doc__", "__package__", "__name__",
    })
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
            # Remove attributes added by the reload that weren't in the snapshot.
            for _attr in list(vars(_mod).keys()):
                if _attr not in _attr_snap and _attr not in _SKIP_ATTRS:
                    try:
                        delattr(_mod, _attr)
                    except Exception:
                        pass
        except Exception:
            pass

    # 2b. Restore sys.modules identity AND parent package attributes for all
    #    watched prefixes.
    try:
        _restore_module_identity(watched_snapshot)
    except Exception:
        pass

    # 3. Restore os.environ (belt-and-suspenders; the per-test monkeypatch
    #    from _hermetic_environment handles most mutations, but direct
    #    os.environ mutations in module-scope setup can bypass it).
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

    # 5. Restore web_server.app.state (process-global FastAPI app state).
    #    Done AFTER sys.modules identity restore so we mutate the canonical
    #    app object the next file will import.  Restore the underlying
    #    ``Starlette.state._state`` dict in place: clear leaked keys, re-apply
    #    the snapshot values.
    if app_state_snapshot is not None:
        try:
            import hermes_cli.web_server as _ws_mod  # noqa: PLC0415

            _state = getattr(getattr(_ws_mod, "app", None), "state", None)
            _state_dict = getattr(_state, "_state", None)
            if isinstance(_state_dict, dict):
                _state_dict.clear()
                _state_dict.update(app_state_snapshot)
        except Exception:
            pass

    # 6. Restore the dashboard-auth provider registry to its file-start
    #    membership (clear leaked registrations, re-apply originals).
    if auth_registry_snapshot is not None:
        try:
            import hermes_cli.dashboard_auth.registry as _reg_mod  # noqa: PLC0415

            _reg = getattr(_reg_mod, "_providers", None)
            if isinstance(_reg, dict):
                _reg.clear()
                _reg.update(auth_registry_snapshot)
        except Exception:
            pass

    # 7. Restore tools.registry contents to file-start membership (remove
    #    runtime tool registrations leaked by this file, e.g. read_terminal
    #    pulled in by test_plugins' discover_and_load). Bump the generation
    #    counter so any generation-keyed memoization re-resolves.
    if tools_registry_snapshot is not None:
        try:
            from tools.registry import registry as _tool_registry  # noqa: PLC0415

            with _tool_registry._lock:
                _tool_registry._tools.clear()
                _tool_registry._tools.update(tools_registry_snapshot["tools"])
                _tool_registry._toolset_checks.clear()
                _tool_registry._toolset_checks.update(tools_registry_snapshot["checks"])
                _tool_registry._toolset_aliases.clear()
                _tool_registry._toolset_aliases.update(tools_registry_snapshot["aliases"])
                _tool_registry._generation += 1
        except Exception:
            pass
