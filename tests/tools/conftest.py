"""Shared fixtures for tests/tools/ web-provider tests.

Per-file subprocess isolation means each test file gets a fresh interpreter,
so module-level state (like the web-search-provider registry) is empty when
a file starts.  The ``web_registry_populated`` fixture registers all bundled
providers before each test and resets the registry afterwards — tests that
depend on the registry being populated should use it explicitly or via
``@pytest.mark.usefixtures("web_registry_populated")``.
"""

import copy
from unittest.mock import patch

import pytest


def register_all_web_providers():
    """Register all bundled web-search providers into the global registry.

    This is the single source of truth for the provider list used by
    test classes that need the registry populated for dispatch checks.
    """
    from agent.web_search_registry import register_provider, _reset_for_tests
    from plugins.web.brave_free.provider import BraveFreeWebSearchProvider
    from plugins.web.ddgs.provider import DDGSWebSearchProvider
    from plugins.web.exa.provider import ExaWebSearchProvider
    from plugins.web.firecrawl.provider import FirecrawlWebSearchProvider
    from plugins.web.parallel.provider import ParallelWebSearchProvider
    from plugins.web.searxng.provider import SearXNGWebSearchProvider
    from plugins.web.tavily.provider import TavilyWebSearchProvider
    from plugins.web.xai.provider import XAIWebSearchProvider

    _reset_for_tests()
    for cls in (
        BraveFreeWebSearchProvider,
        DDGSWebSearchProvider,
        ExaWebSearchProvider,
        FirecrawlWebSearchProvider,
        ParallelWebSearchProvider,
        SearXNGWebSearchProvider,
        TavilyWebSearchProvider,
        XAIWebSearchProvider,
    ):
        register_provider(cls())


@pytest.fixture
def web_registry_populated():
    """Populate the web-search-provider registry for one test, then reset."""
    register_all_web_providers()
    yield
    from agent.web_search_registry import _reset_for_tests
    _reset_for_tests()


@pytest.fixture
def disable_lazy_stt_install():
    """Disarm the runtime lazy-install probe so static ``_HAS_FASTER_WHISPER``
    patches accurately simulate 'faster-whisper not installed'.

    Without this, ``_try_lazy_install_stt()`` calls
    ``importlib.util.find_spec("faster_whisper")``, which returns truthy
    whenever the package is installed in the dev / CI environment —
    defeating the test's ``_HAS_FASTER_WHISPER=False`` patch.

    Opt in at module scope with
    ``pytestmark = pytest.mark.usefixtures("disable_lazy_stt_install")``.
    """
    with patch("tools.transcription_tools._try_lazy_install_stt", return_value=False):
        yield


# ---------------------------------------------------------------------------
# Cross-file isolation: autouse fixture that snapshots and restores known
# process-global state that can leak between test FILES when they run in the
# same process.  Covers:
#
#   (a) tools.delegate_tool._load_config — the real ~/.hermes/config.yaml has
#       non-default delegation values (subagent_unrestricted_tools: true,
#       max_spawn_depth: 2) that _load_config() returns via CLI_CONFIG or
#       hermes_cli.config.load_config().  We mock _load_config to return {} so
#       tests that expect defaults see defaults.  Tests that need specific values
#       already mock it via @patch("tools.delegate_tool._load_config", ...) which
#       takes precedence over this fixture's mock (test's @patch is the innermost
#       context manager and always wins).
#
#   (b) hermes_cli.config caches — _LOAD_CONFIG_CACHE / _RAW_CONFIG_CACHE
#       snapshot and restore to prevent warm-cache mismatches across tests.
#
#   (c) tools.file_tools._file_ops_cache — docker/workspace cwd entries from
#       terminal-tool tests pollute _resolve_path() in subsequent file-tool tests.
#
#   (d) tools.terminal_tool._active_environments — same docker cwd leak as (c).
#
#   (e) tools.terminal_tool._sudo_password_cache — cached sudo passwords from
#       one test bleed into test_cached_sudo_password_isolated_by_session_key.
#
#   (f) gateway.session_context ContextVars — test_cron_approval_mode.py calls
#       clear_session_vars() which sets ContextVars to "" (not _UNSET), blocking
#       os.environ fallback in get_session_env() for all later tests.
#
#   (g) tools.memory_tool._VERSIONING_ENABLED — module-level lazy singleton;
#       reset to None so it re-evaluates from a clean state per test.
#
#   (h) tools.registry._check_fn_cache — TTL-cached check_fn results.
#
#   (i) tools.delegate_tool heartbeat constants — restored so timing-sensitive
#       tests always see the canonical defaults.
#
# Note: TERMINAL_DOCKER_MOUNT_CWD_TO_WORKSPACE is handled by the root
# tests/conftest.py which adds it to the monkeypatch.delenv list (as of the
# same commit that added this comment).  No env-level restore is needed here.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolation_guard():
    """Snapshot and restore all known process-global state between tests.

    Designed to be defensive: every restore path is wrapped in try/except so
    a missing module never causes a test to fail with an import error from the
    fixture itself.
    """
    # ---- (a) Mock _load_config to return {} for delegation defaults -----
    # Tests that need specific values already mock it via @patch(...) which
    # takes precedence (the test's decorator is the innermost context manager).
    _load_config_patcher = None
    try:
        _load_config_patcher = patch("tools.delegate_tool._load_config", return_value={})
        _load_config_patcher.start()
    except Exception:
        _load_config_patcher = None

    # ---- (b) hermes_cli.config caches -----------------------------------
    config_cache_snapshot = None
    raw_cache_snapshot = None
    try:
        import hermes_cli.config as _hc
        with _hc._CONFIG_LOCK:
            config_cache_snapshot = copy.copy(_hc._LOAD_CONFIG_CACHE)
            raw_cache_snapshot = copy.copy(_hc._RAW_CONFIG_CACHE)
    except Exception:
        pass

    # ---- (c) tools.file_tools._file_ops_cache ---------------------------
    file_ops_snapshot = None
    file_ops_lock_ref = None
    try:
        import tools.file_tools as _ft
        file_ops_lock_ref = _ft._file_ops_lock
        with file_ops_lock_ref:
            file_ops_snapshot = dict(_ft._file_ops_cache)
    except Exception:
        pass

    # ---- (d) tools.terminal_tool._active_environments -------------------
    active_envs_snapshot = None
    active_envs_lock_ref = None
    try:
        import tools.terminal_tool as _tt
        active_envs_lock_ref = _tt._env_lock
        with active_envs_lock_ref:
            active_envs_snapshot = dict(_tt._active_environments)
    except Exception:
        pass

    # ---- (e) tools.terminal_tool._sudo_password_cache -------------------
    sudo_cache_snapshot = None
    sudo_lock_ref = None
    try:
        import tools.terminal_tool as _tt2
        sudo_lock_ref = _tt2._sudo_password_cache_lock
        with sudo_lock_ref:
            sudo_cache_snapshot = dict(_tt2._sudo_password_cache)
    except Exception:
        pass

    # ---- (f) gateway.session_context ContextVars ------------------------
    # Snapshot ALL known ContextVars so that tests calling set_session_vars /
    # clear_session_vars (e.g. test_cron_approval_mode.py) don't leak "" into
    # subsequent tests that rely on os.environ fallback.
    # NOTE: _SESSION_PROFILE_DIR was removed from gateway.session_context; the
    # import must not reference it or the whole block silently fails to capture.
    ctx_var_tokens = None
    try:
        from gateway.session_context import (
            _SESSION_PLATFORM, _SESSION_CHAT_ID, _SESSION_CHAT_NAME,
            _SESSION_THREAD_ID, _SESSION_USER_ID, _SESSION_USER_NAME,
            _SESSION_KEY, _SESSION_ID, _SESSION_MESSAGE_ID,
        )
        _ctx_extra = []
        try:
            from gateway.session_context import _SESSION_SOURCE
            _ctx_extra.append((_SESSION_SOURCE, _SESSION_SOURCE.get()))
        except Exception:
            pass
        try:
            from gateway.session_context import _SESSION_ASYNC_DELIVERY
            _ctx_extra.append((_SESSION_ASYNC_DELIVERY, _SESSION_ASYNC_DELIVERY.get()))
        except Exception:
            pass
        try:
            from gateway.session_context import (
                _CRON_AUTO_DELIVER_PLATFORM,
                _CRON_AUTO_DELIVER_CHAT_ID,
                _CRON_AUTO_DELIVER_THREAD_ID,
            )
            _ctx_extra.extend([
                (_CRON_AUTO_DELIVER_PLATFORM, _CRON_AUTO_DELIVER_PLATFORM.get()),
                (_CRON_AUTO_DELIVER_CHAT_ID, _CRON_AUTO_DELIVER_CHAT_ID.get()),
                (_CRON_AUTO_DELIVER_THREAD_ID, _CRON_AUTO_DELIVER_THREAD_ID.get()),
            ])
        except Exception:
            pass
        ctx_var_tokens = [
            (_SESSION_PLATFORM, _SESSION_PLATFORM.get()),
            (_SESSION_CHAT_ID, _SESSION_CHAT_ID.get()),
            (_SESSION_CHAT_NAME, _SESSION_CHAT_NAME.get()),
            (_SESSION_THREAD_ID, _SESSION_THREAD_ID.get()),
            (_SESSION_USER_ID, _SESSION_USER_ID.get()),
            (_SESSION_USER_NAME, _SESSION_USER_NAME.get()),
            (_SESSION_KEY, _SESSION_KEY.get()),
            (_SESSION_ID, _SESSION_ID.get()),
            (_SESSION_MESSAGE_ID, _SESSION_MESSAGE_ID.get()),
        ] + _ctx_extra
    except Exception:
        pass

    # ---- (g) tools.memory_tool: _VERSIONING_ENABLED + sys.modules + pkg attr ---
    # test_memory_tool_import_fallback.py does:
    #   del sys.modules["tools.memory_tool"]
    #   importlib.import_module("tools.memory_tool")  # loads module_B
    # This updates BOTH sys.modules["tools.memory_tool"] AND the `tools` package's
    # `memory_tool` attribute.  monkeypatch only restores sys.modules, NOT the
    # package attribute.  pytest's monkeypatch.setattr("tools.memory_tool.X", ...)
    # resolves via getattr(tools_pkg, "memory_tool") — so it patches module_B,
    # while save_to_disk / _path_for reference get_memory_dir from module_A.
    # Our post-yield restores both so the next test patches the correct module.
    versioning_enabled_snapshot = None
    _mm_original_object = None
    _tools_pkg_mm_attr = None  # the `tools` package's .memory_tool attribute
    try:
        import tools as _tools_pkg
        import tools.memory_tool as _mm
        _mm_original_object = _mm  # hold a reference to the actual module OBJECT
        _tools_pkg_mm_attr = getattr(_tools_pkg, "memory_tool", None)
        versioning_enabled_snapshot = _mm._VERSIONING_ENABLED
    except Exception:
        pass

    # ---- (h) tools.registry._check_fn_cache ----------------------------
    check_fn_cache_snapshot = None
    try:
        from tools.registry import _check_fn_cache, _check_fn_cache_lock
        with _check_fn_cache_lock:
            check_fn_cache_snapshot = dict(_check_fn_cache)
    except Exception:
        pass

    # ---- (i) tools.delegate_tool heartbeat constants --------------------
    heartbeat_constants_snapshot = {}
    try:
        import tools.delegate_tool as _dt
        for _attr in (
            "_HEARTBEAT_INTERVAL",
            "_HEARTBEAT_STALE_CYCLES_IDLE",
            "_HEARTBEAT_STALE_CYCLES_IN_TOOL",
        ):
            if hasattr(_dt, _attr):
                heartbeat_constants_snapshot[_attr] = getattr(_dt, _attr)
    except Exception:
        pass

    # ---- (j) tools.sandbox_resolver._auto_choice -----------------------
    # ``resolve_terminal_backend("auto")`` probes Docker once and caches the
    # result in this module-level global.  When Docker is running locally,
    # the cached value is "docker", so ANY subsequent test that calls
    # _get_file_ops() (without TERMINAL_ENV set) gets a DockerEnvironment
    # and writes land INSIDE the container — the host-side path never exists.
    # The hermetic conftest.py already deletes TERMINAL_ENV before each test
    # (to prevent developer env leaking in), but the cached probe persists.
    # We snapshot the value before the test and restore it after so the probe
    # result is per-test, not per-process.
    _sandbox_auto_choice_snapshot = None
    try:
        import tools.sandbox_resolver as _sr
        _sandbox_auto_choice_snapshot = _sr._auto_choice
    except Exception:
        pass

    # ---- (k) TERMINAL_ENV env var default --------------------------------
    # When TERMINAL_ENV is absent (cleared by hermetic conftest), the code
    # defaults to "auto" which probes Docker.  Tests that write to the host
    # filesystem (file_tools, cross_profile_guard, etc.) expect a local
    # shell environment, not Docker.  We set TERMINAL_ENV=local here so all
    # tests in tests/tools/ default to the local (host) backend unless they
    # explicitly override it via monkeypatch.setenv("TERMINAL_ENV", ...).
    # The hermetic conftest removes the var first; this sets it immediately
    # after, before the test body executes.
    import os as _os_iso
    _terminal_env_before = _os_iso.environ.get("TERMINAL_ENV", _SENTINEL := object())
    if not _os_iso.environ.get("TERMINAL_ENV"):
        _os_iso.environ["TERMINAL_ENV"] = "local"

    # ============================================================
    yield
    # ============================================================

    # ---- Restore (a) _load_config mock ------------------------------
    try:
        if _load_config_patcher is not None:
            _load_config_patcher.stop()
    except Exception:
        pass

    # ---- Restore (b) hermes_cli.config caches -----------------------
    try:
        import hermes_cli.config as _hc2
        if config_cache_snapshot is not None or raw_cache_snapshot is not None:
            with _hc2._CONFIG_LOCK:
                if config_cache_snapshot is not None:
                    _hc2._LOAD_CONFIG_CACHE.clear()
                    _hc2._LOAD_CONFIG_CACHE.update(config_cache_snapshot)
                if raw_cache_snapshot is not None:
                    _hc2._RAW_CONFIG_CACHE.clear()
                    _hc2._RAW_CONFIG_CACHE.update(raw_cache_snapshot)
    except Exception:
        pass

    # ---- Restore (c) tools.file_tools._file_ops_cache ---------------
    try:
        if file_ops_snapshot is not None and file_ops_lock_ref is not None:
            import tools.file_tools as _ft2
            with file_ops_lock_ref:
                _ft2._file_ops_cache.clear()
                _ft2._file_ops_cache.update(file_ops_snapshot)
    except Exception:
        pass

    # ---- Restore (d) tools.terminal_tool._active_environments -------
    try:
        if active_envs_snapshot is not None and active_envs_lock_ref is not None:
            import tools.terminal_tool as _tt3
            with active_envs_lock_ref:
                _tt3._active_environments.clear()
                _tt3._active_environments.update(active_envs_snapshot)
    except Exception:
        pass

    # ---- Restore (e) tools.terminal_tool._sudo_password_cache -------
    try:
        if sudo_cache_snapshot is not None and sudo_lock_ref is not None:
            import tools.terminal_tool as _tt4
            with sudo_lock_ref:
                _tt4._sudo_password_cache.clear()
                _tt4._sudo_password_cache.update(sudo_cache_snapshot)
    except Exception:
        pass

    # ---- Restore (f) gateway.session_context ContextVars ------------
    try:
        if ctx_var_tokens is not None:
            for _var, _val in ctx_var_tokens:
                try:
                    _var.set(_val)
                except Exception:
                    pass
    except Exception:
        pass

    # ---- Restore (g) tools.memory_tool._VERSIONING_ENABLED + sys.modules ----
    # 1. Restore _VERSIONING_ENABLED on the ORIGINAL module object.
    # 2. Put the original module back into sys.modules so the NEXT test's
    #    monkeypatch.setattr("tools.memory_tool.get_memory_dir", ...) patches
    #    the right module (the one MemoryStore methods were compiled against).
    try:
        import sys as _sys_mm2
        import tools as _tools_pkg2
        if _mm_original_object is not None:
            _mm_original_object._VERSIONING_ENABLED = versioning_enabled_snapshot
            # Restore sys.modules entry to the original module.
            # monkeypatch (if it ran after us) will also restore it — harmless.
            _sys_mm2.modules["tools.memory_tool"] = _mm_original_object
            # CRITICAL: Also restore the `tools` package's `.memory_tool` attribute.
            # importlib.import_module("tools.memory_tool") sets both sys.modules AND
            # the package attribute; monkeypatch only restores sys.modules, so the
            # package attr stays as module_B.  pytest's monkeypatch.setattr resolves
            # via getattr(tools_pkg, "memory_tool"), so it would patch the wrong module.
            if _tools_pkg_mm_attr is not None:
                _tools_pkg2.memory_tool = _tools_pkg_mm_attr
    except Exception:
        pass

    # ---- Restore (h) tools.registry._check_fn_cache ------------------
    try:
        from tools.registry import _check_fn_cache, _check_fn_cache_lock
        if check_fn_cache_snapshot is not None:
            with _check_fn_cache_lock:
                _check_fn_cache.clear()
                _check_fn_cache.update(check_fn_cache_snapshot)
    except Exception:
        pass

    # ---- Restore (i) tools.delegate_tool heartbeat constants ---------
    try:
        import tools.delegate_tool as _dt2
        for _attr, _val in heartbeat_constants_snapshot.items():
            try:
                setattr(_dt2, _attr, _val)
            except Exception:
                pass
    except Exception:
        pass

    # ---- Restore (j) tools.sandbox_resolver._auto_choice ------------
    try:
        import tools.sandbox_resolver as _sr2
        _sr2._auto_choice = _sandbox_auto_choice_snapshot
    except Exception:
        pass

    # ---- Restore (k) TERMINAL_ENV env var ---------------------------
    try:
        import os as _os_iso2
        if _terminal_env_before is _SENTINEL:
            # It was absent before — remove it again.
            _os_iso2.environ.pop("TERMINAL_ENV", None)
        else:
            _os_iso2.environ["TERMINAL_ENV"] = _terminal_env_before
    except Exception:
        pass
