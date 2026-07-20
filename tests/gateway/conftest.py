"""Shared fixtures for gateway tests.

The ``_ensure_telegram_mock`` helper guarantees that a minimal mock of
the ``telegram`` package is registered in :data:`sys.modules` **before**
any test file triggers ``from plugins.platforms.telegram.adapter import ...``.

Without this, ``pytest-xdist`` workers that happen to collect
``test_telegram_caption_merge.py`` (bare top-level import, no per-file
mock) first will cache ``ChatType = None`` from the production
ImportError fallback, causing 30+ downstream test failures wherever
``ChatType.GROUP`` / ``ChatType.SUPERGROUP`` is accessed.

Individual test files may still call their own ``_ensure_telegram_mock``
— it short-circuits when the mock is already present.

Plugin-adapter anti-pattern guard
---------------------------------
Tests for platform plugins (``plugins/platforms/<name>/adapter.py``)
must load the adapter via
:func:`tests.gateway._plugin_adapter_loader.load_plugin_adapter`, not by
adding the plugin directory to ``sys.path`` and doing a bare
``from adapter import ...``. The guard at the bottom of this file
scans test module ASTs at collection time and fails collection with a
pointer to the helper if the anti-pattern is detected.

Rationale: every plugin ships its own ``adapter.py``, and two tests each
inserting their plugin dir on ``sys.path[0]`` race for
``sys.modules["adapter"]`` in the same xdist worker. Whichever collects
first wins; the other fails with ``ImportError``, and the polluted
``sys.path`` cascades into unrelated tests. See PR #17764 for the
incident.
"""

import ast
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Global registry baseline — snapshotted in pytest_configure (before any test
# file is imported) and restored in pytest_collection_finish (after all test
# files have been imported/collected).
#
# Problem: test files that import run_agent / model_tools at MODULE LEVEL (not
# inside a fixture) trigger discover_builtin_tools() DURING pytest collection,
# registering tools like ``read_terminal`` into the global registry before any
# test runs.  When _gateway_cross_file_isolation_guard takes its per-file
# snapshot, the registry is already polluted — the snapshot captures the
# polluted state and the guard "correctly" restores to it, leaving the leak.
#
# Fix: take a clean baseline BEFORE collection (registry is empty at
# pytest_configure time), then AFTER collection restore the registry to that
# baseline.  Each test file's module-scoped guard then snapshots/restores
# starting from a clean state.
# ---------------------------------------------------------------------------
_REGISTRY_BASELINE_TOOLS: "dict | None" = None
_REGISTRY_BASELINE_CHECKS: "dict | None" = None
_REGISTRY_BASELINE_ALIASES: "dict | None" = None


def _registry_pollution_keys(current: dict, baseline: dict) -> list:
    """Return the keys of ``current`` that pollute an existing STATIC toolset.

    This is the single definition of "registry pollution" shared by
    ``pytest_collection_finish`` (post-collection cleanup) and the
    ``_gateway_cross_file_isolation_guard`` teardown (post-FILE cleanup), so
    both agree on what may be removed from the process-global registry.

    A key qualifies only when it is ALL of:
      • absent from ``baseline`` — registered after that snapshot was taken,
      • owned by a toolset that ``toolsets.py`` defines statically, and
      • NOT enumerated in that static toolset's ``tools`` list.

    That is exactly the ``read_terminal`` shape (Leak A above): a tool that
    ``discover_builtin_tools()`` injects into an already-static toolset,
    expanding ``resolve_toolset('terminal')`` beyond the ``hermes-api-server``
    composite and breaking the subset inference in ``_get_platform_tools``.

    Everything else is deliberately left in place — tools in purely dynamic
    toolsets (e.g. ``task_checklist``) and ordinary discovered built-ins.
    Dropping those would shrink the global registry BELOW the built-in set,
    which is irreversible in-process: ``discover_builtin_tools()`` only
    re-imports already-cached modules, so a second call is a no-op and
    nothing re-registers.  A teardown that removed every key missing from an
    (often empty) per-file snapshot therefore wiped the registry for every
    later test file in the same process.
    """
    try:
        from toolsets import TOOLSETS as _TOOLSETS  # type: ignore[assignment]
        _static_toolsets = set(_TOOLSETS.keys())
    except Exception:
        _TOOLSETS = {}
        _static_toolsets = set()

    _to_remove = []
    for _k, _entry in current.items():
        if _k in baseline:
            continue  # was in the snapshot — keep
        _ts = getattr(_entry, "toolset", None)
        if _ts not in _static_toolsets:
            continue  # purely dynamic toolset — keep (e.g. task_checklist)
        try:
            _static_tools = set(_TOOLSETS.get(_ts, {}).get("tools", []))
            if _k not in _static_tools:
                _to_remove.append(_k)
        except Exception:
            pass
    return _to_remove


# ---------------------------------------------------------------------------
# Cross-file isolation guard (file-scoped autouse)
# ---------------------------------------------------------------------------
#
# When the whole tests/gateway/ directory is collected into one pytest run
# (alphabetical order, no per-file subprocess isolation), several files leak
# process-global state that breaks *later* files which pass in isolation:
#
#   Leak A — tools.registry pollution (the ``read_terminal`` leak):
#       Constructing a real ``AIAgent`` (e.g. test_agent_cache.py) imports
#       ``run_agent`` → ``model_tools`` → ``discover_builtin_tools()`` which
#       imports EVERY tool module, including ``tools/read_terminal_tool.py``.
#       That registers a ``read_terminal`` tool into the ``terminal`` toolset
#       of the GLOBAL ``tools.registry``.  ``get_toolset('terminal')`` then
#       merges registry tools, so ``resolve_toolset('terminal')`` becomes
#       ``{terminal, process, read_terminal}`` — no longer a subset of the
#       ``hermes-api-server`` composite (which lacks ``read_terminal``).  The
#       subset-inference in ``_get_platform_tools`` then drops ``terminal``
#       from the api_server default, failing test_api_server_toolset.py.
#       Fix: snapshot the registry's tool dict at file start and restore it at
#       file end so the per-file view of the registry is stable.
#
#   Leak B — telegram mock identity drift (the ParseMode leak):
#       test_dm_topics.py installs its OWN telegram mock that overwrites
#       ``sys.modules['telegram.constants']`` with a *separate* module whose
#       ``ParseMode.MARKDOWN_V2`` is the plain string ``"MarkdownV2"`` (not a
#       MagicMock), AND deletes ``plugins.platforms.telegram.adapter`` from
#       sys.modules to force a reimport bound against the string-valued mock.
#       Later telegram tests assert ``"MARKDOWN_V2" in repr(parse_mode)``,
#       which holds for the conftest MagicMock (repr contains the attribute
#       name) but NOT for the bare string ``"MarkdownV2"``.  Fix: snapshot the
#       telegram/discord mock identities + the telegram adapter module at file
#       start and restore them at file end.
#
# Modeled on tests/tools/conftest.py ``_isolation_guard`` and
# tests/hermes_cli/conftest.py ``_cross_file_isolation_guard``.  Every block
# is wrapped in try/except so the fixture can never itself fail a test.
# Scope is "module" (per FILE): intra-file state sharing is intentionally
# preserved; only cross-FILE leaks are neutralised.

# sys.modules keys whose identity we snapshot/restore so a test that
# del+reimports them (or overwrites the mock) can't leave a stale object
# bound for the next file.
_WATCHED_MODULE_KEYS = (
    "telegram",
    "telegram.ext",
    "telegram.constants",
    "telegram.request",
    "telegram.error",
    "discord",
    "discord.ext",
    "discord.ext.commands",
    "plugins.platforms.telegram.adapter",
    "plugins.platforms.discord.adapter",
)

# Unique sentinel objects — stored as identity tokens on our canonical mocks.
#
# Why ``object()`` and ``is`` instead of a plain ``True`` flag?
# ──────────────────────────────────────────────────────────────
# MagicMock auto-creates ANY non-dunder attribute on first access, returning a
# fresh child MagicMock.  That means:
#   ``getattr(MagicMock(), "_OC_GATEWAY_TEST_MOCK", False)``
# returns a truthy MagicMock, NOT the ``False`` default (the default is only
# used when AttributeError is raised, and MagicMock never raises AttributeError
# for non-dunder names).  So using a plain ``True`` flag cannot distinguish our
# canonical mock from *any other* MagicMock — the ``or getattr(...)`` guard
# would falsely short-circuit whenever test_dm_topics.py (or any other test)
# replaces sys.modules["telegram"] with a fresh MagicMock that hasn't had the
# sentinel explicitly set.
#
# Using ``object()`` + ``is`` fixes this: an auto-generated child MagicMock is
# never ``is`` the sentinel, so the guard only short-circuits for mocks that we
# explicitly tagged.
_TELEGRAM_MOCK_SENTINEL: object = object()
_DISCORD_MOCK_SENTINEL: object = object()


@pytest.fixture(autouse=True, scope="module")
def _gateway_cross_file_isolation_guard():
    """Snapshot and restore process-global state at FILE boundaries.

    Neutralises the cross-file leaks documented above.  ``scope="module"``
    means the snapshot is taken ONCE per test file and restored ONCE at the
    end of that file.
    """
    # --- Snapshot (A) tools.registry tool dict ----------------------------
    registry_snapshot = None
    registry_ref = None
    try:
        from tools.registry import registry as _registry
        registry_ref = _registry
        # registry._tools is the canonical name → entry mapping.
        registry_snapshot = dict(_registry._tools)
    except Exception:
        registry_snapshot = None

    # --- Snapshot (B) watched sys.modules identities ----------------------
    module_snapshot: dict[str, object] = {}
    try:
        for _key in _WATCHED_MODULE_KEYS:
            if _key in sys.modules:
                module_snapshot[_key] = sys.modules[_key]
    except Exception:
        module_snapshot = {}

    # --- Snapshot os.environ + cwd (belt-and-suspenders) ------------------
    try:
        env_snapshot = dict(os.environ)
    except Exception:
        env_snapshot = {}
    try:
        cwd_snapshot = os.getcwd()
    except Exception:
        cwd_snapshot = None

    yield  # ← all tests in this file run here

    # ══ TEARDOWN (once per file) ══════════════════════════════════════════

    # --- Restore (A) tools.registry --------------------------------------
    # Remove the tools added during this file that actually cause Leak A (e.g.
    # read_terminal) and re-add any that were dropped, so the next file sees a
    # stable registry view.
    #
    # NOT "every key missing from registry_snapshot": that snapshot is taken at
    # FILE start, when the registry is frequently still EMPTY (nothing has
    # triggered discovery yet).  A test that builds a real agent then populates
    # the registry via discover_builtin_tools(), and a blanket delete would wipe
    # all ~62 built-ins for every later file in the process — permanently, since
    # rediscovery re-imports cached modules and re-registers nothing.  Use the
    # same surgical rule as pytest_collection_finish instead.
    try:
        if registry_snapshot is not None and registry_ref is not None:
            current = registry_ref._tools
            # Drop only the keys that expand a static toolset (Leak A).
            _polluted = _registry_pollution_keys(current, registry_snapshot)
            for _k in _polluted:
                try:
                    del current[_k]
                except Exception:
                    pass
            if _polluted:
                try:
                    from tools.registry import invalidate_check_fn_cache
                    invalidate_check_fn_cache()
                except Exception:
                    pass
            # Restore keys whose identity changed or that were removed.
            for _k, _v in registry_snapshot.items():
                if current.get(_k) is not _v:
                    try:
                        current[_k] = _v
                    except Exception:
                        pass
    except Exception:
        pass

    # --- Restore (B) watched sys.modules identities ----------------------
    # 1. Restore originals whose identity changed (overwrite/reimport).
    # 2. Remove keys that did NOT exist before this file ran (a fresh mock a
    #    test injected) so they can't bind the next file to a stale object.
    try:
        for _key in _WATCHED_MODULE_KEYS:
            original = module_snapshot.get(_key)
            current = sys.modules.get(_key)
            if original is not None:
                if current is not original:
                    sys.modules[_key] = original
                    # Restore parent-package attribute too (e.g.
                    # ``telegram.constants`` ↔ ``sys.modules['telegram'].constants``).
                    if "." in _key:
                        parent_name, attr = _key.rsplit(".", 1)
                        parent = sys.modules.get(parent_name)
                        if parent is not None:
                            try:
                                setattr(parent, attr, original)
                            except Exception:
                                pass
            else:
                # Key was absent before this file; a test added it. Drop it.
                if current is not None:
                    try:
                        del sys.modules[_key]
                    except Exception:
                        pass
    except Exception:
        pass

    # --- Restore os.environ ----------------------------------------------
    try:
        for _k in list(os.environ.keys()):
            if _k not in env_snapshot:
                try:
                    del os.environ[_k]
                except Exception:
                    pass
        for _k, _v in env_snapshot.items():
            if os.environ.get(_k) != _v:
                try:
                    os.environ[_k] = _v
                except Exception:
                    pass
    except Exception:
        pass

    # --- Restore cwd ------------------------------------------------------
    try:
        if cwd_snapshot is not None and os.getcwd() != cwd_snapshot:
            os.chdir(cwd_snapshot)
    except Exception:
        pass


def make_async_session_db(sync_mock=None):
    """Wrap a sync mock SessionDB in AsyncSessionDB so gateway code that awaits
    the facade works in tests. Returns (facade, sync_mock); configure return
    values and assert calls on sync_mock."""
    from hermes_state import AsyncSessionDB
    sync_mock = sync_mock if sync_mock is not None else MagicMock()
    return AsyncSessionDB(sync_mock), sync_mock


def _ensure_telegram_mock() -> None:
    """Install a comprehensive telegram mock in sys.modules.

    Idempotent — skips when the real library is already imported OR when
    our canonical test mock is already installed.

    IMPORTANT: ``hasattr(MagicMock(), "__file__")`` returns False because
    MagicMock does not auto-generate dunder attributes.  Without the
    sentinel check below, this function would create a FRESH MagicMock on
    every call (including every ``pytest_collectstart`` invocation), causing
    different test-file modules to bind against different mock objects and
    breaking ``isinstance`` checks that depend on class identity.
    """
    if "telegram" in sys.modules and (
        hasattr(sys.modules["telegram"], "__file__")  # real library
        or getattr(sys.modules["telegram"], "_OC_GATEWAY_TEST_MOCK", None) is _TELEGRAM_MOCK_SENTINEL
    ):
        return  # Already set up — skip

    mod = MagicMock()
    mod.ext.ContextTypes.DEFAULT_TYPE = type(None)
    mod.constants.ChatType.PRIVATE = "private"
    mod.constants.ChatType.GROUP = "group"
    mod.constants.ChatType.SUPERGROUP = "supergroup"
    mod.constants.ChatType.CHANNEL = "channel"

    # sys.modules["telegram.constants"] = mod, so ``from telegram.constants import X``
    # resolves to mod.X — NOT mod.constants.X.  Mirror ChatType directly on mod so
    # adapters that do ``from telegram.constants import ChatType`` bind to real strings.
    #
    # IMPORTANT: do NOT set mod.ParseMode to a SimpleNamespace with string values.
    # Several tests assert ``"MARKDOWN_V2" in repr(parse_mode)`` — this pattern relies
    # on ParseMode.MARKDOWN_V2 being a MagicMock auto-attribute whose repr contains the
    # attribute name.  A SimpleNamespace(MARKDOWN_V2="MarkdownV2") would make
    # repr(parse_mode) == "'MarkdownV2'", failing the substring check.  Leave ParseMode
    # as a MagicMock auto-child so ``from telegram.constants import ParseMode`` yields a
    # MagicMock whose .MARKDOWN_V2 attribute name appears in repr().
    from types import SimpleNamespace as _SN
    mod.ChatType = _SN(PRIVATE="private", GROUP="group", SUPERGROUP="supergroup", CHANNEL="channel")

    # Mirror PTB's exception hierarchy: BadRequest is a semantic API error,
    # but inherits from NetworkError in python-telegram-bot 22.x.
    mod.error.TelegramError = type("TelegramError", (Exception,), {})
    mod.error.NetworkError = type("NetworkError", (mod.error.TelegramError,), {})
    mod.error.TimedOut = type("TimedOut", (mod.error.NetworkError,), {})
    mod.error.BadRequest = type("BadRequest", (mod.error.NetworkError,), {})
    mod.error.Forbidden = type("Forbidden", (mod.error.TelegramError,), {})
    mod.error.InvalidToken = type("InvalidToken", (mod.error.TelegramError,), {})

    class RetryAfter(mod.error.TelegramError):
        def __init__(self, retry_after=1):
            self.retry_after = retry_after

    mod.error.RetryAfter = RetryAfter
    mod.error.Conflict = type("Conflict", (mod.error.TelegramError,), {})

    # Update.ALL_TYPES used in start_polling()
    mod.Update.ALL_TYPES = []

    # Sentinel so subsequent calls to _ensure_telegram_mock() recognise our
    # own mock and short-circuit.  Uses ``is _TELEGRAM_MOCK_SENTINEL`` (not a
    # plain truthy check) because MagicMock auto-creates any non-dunder
    # attribute as a child MagicMock — a plain ``True`` flag would cause
    # getattr(any_MagicMock, "_OC_GATEWAY_TEST_MOCK", False) to return a
    # truthy MagicMock even on mocks we didn't tag, making the guard useless.
    mod._OC_GATEWAY_TEST_MOCK = _TELEGRAM_MOCK_SENTINEL

    for name in (
        "telegram",
        "telegram.ext",
        "telegram.constants",
        "telegram.request",
    ):
        sys.modules[name] = mod
    sys.modules["telegram.error"] = mod.error


def _ensure_discord_mock() -> None:
    """Install a comprehensive discord mock in sys.modules.

    Idempotent — skips when the real library is already imported OR when
    our canonical test mock is already installed.

    IMPORTANT: ``hasattr(MagicMock(), "__file__")`` returns False because
    MagicMock does not auto-generate dunder attributes.  Without the
    sentinel check below, this function would create a FRESH MagicMock on
    every call (including every ``pytest_collectstart`` invocation), causing
    different test-file modules to bind against different mock objects and
    breaking ``isinstance`` checks that depend on class identity (e.g.
    ``isinstance(FakeDMChannel(), discord.DMChannel)`` in test_discord_reply_mode).

    Uses ``sys.modules[name] = mod`` (overwrite) instead of
    ``setdefault`` so it wins even if a partial/broken import already
    cached the module.

    This mock is comprehensive — it includes **all** attributes needed by
    every gateway discord test file.  Individual test files should call
    this function (it short-circuits when already present) rather than
    maintaining their own mock setup.
    """
    if "discord" in sys.modules and (
        hasattr(sys.modules["discord"], "__file__")  # real library
        or getattr(sys.modules["discord"], "_OC_GATEWAY_TEST_MOCK", None) is _DISCORD_MOCK_SENTINEL
    ):
        return  # Already set up — skip

    from types import SimpleNamespace

    discord_mod = MagicMock()
    discord_mod.Intents.default.return_value = MagicMock()
    discord_mod.Client = MagicMock
    discord_mod.File = MagicMock
    discord_mod.DMChannel = type("DMChannel", (), {})
    discord_mod.Thread = type("Thread", (), {})
    discord_mod.ForumChannel = type("ForumChannel", (), {})
    discord_mod.Interaction = object
    discord_mod.Message = type("Message", (), {})
    discord_mod.MessageType = SimpleNamespace(
        default=0,
        recipient_add=1,
        channel_name_change=4,
        pins_add=6,
        new_member=7,
        premium_guild_subscription=8,
        reply=19,
        thread_starter_message=21,
    )

    class _FakeAllowedMentions:
        def __init__(self, *, everyone=True, roles=True, users=True, replied_user=True):
            self.everyone = everyone
            self.roles = roles
            self.users = users
            self.replied_user = replied_user

    discord_mod.AllowedMentions = _FakeAllowedMentions

    # Embed: accept the kwargs production code / tests use
    # (title, description, color). MagicMock auto-attributes work too,
    # but some tests construct and inspect .title/.description directly.
    class _FakeEmbed:
        def __init__(self, *, title=None, description=None, color=None, **_):
            self.title = title
            self.description = description
            self.color = color
            self.fields = []
            self.footer = None
        def add_field(self, *, name=None, value=None, inline=False, **_):
            self.fields.append({"name": name, "value": value, "inline": inline})
            return self
        def set_footer(self, *, text=None, icon_url=None, **_):
            self.footer = {"text": text, "icon_url": icon_url}
            return self
    discord_mod.Embed = _FakeEmbed

    # ui.View / ui.Select / ui.Button: real classes (not MagicMock) so
    # tests that subclass ModelPickerView / iterate .children / clear
    # items work.
    class _FakeView:
        def __init__(self, timeout=None):
            self.timeout = timeout
            self.children = []
        def add_item(self, item):
            self.children.append(item)
        def clear_items(self):
            self.children.clear()

    class _FakeSelect:
        def __init__(self, *, placeholder=None, options=None, custom_id=None, **_):
            self.placeholder = placeholder
            self.options = options or []
            self.custom_id = custom_id
            self.callback = None
            self.disabled = False

    class _FakeButton:
        def __init__(self, *, label=None, style=None, custom_id=None, emoji=None,
                     url=None, disabled=False, row=None, sku_id=None, **_):
            self.label = label
            self.style = style
            self.custom_id = custom_id
            self.emoji = emoji
            self.url = url
            self.disabled = disabled
            self.row = row
            self.sku_id = sku_id
            self.callback = None

    class _FakeSelectOption:
        def __init__(self, *, label=None, value=None, description=None, **_):
            self.label = label
            self.value = value
            self.description = description
    discord_mod.SelectOption = _FakeSelectOption

    discord_mod.ui = SimpleNamespace(
        View=_FakeView,
        Select=_FakeSelect,
        Button=_FakeButton,
        button=lambda *a, **k: (lambda fn: fn),
    )
    discord_mod.ButtonStyle = SimpleNamespace(
        success=1, primary=2, secondary=2, danger=3,
        green=1, grey=2, blurple=2, red=3,
    )
    discord_mod.Color = SimpleNamespace(
        orange=lambda: 1, green=lambda: 2, blue=lambda: 3,
        red=lambda: 4, purple=lambda: 5, greyple=lambda: 6,
        gold=lambda: 7,
    )

    # app_commands — needed by _register_slash_commands auto-registration
    class _FakeGroup:
        def __init__(self, *, name, description, parent=None):
            self.name = name
            self.description = description
            self.parent = parent
            self._children: dict = {}
            if parent is not None:
                parent.add_command(self)

        def add_command(self, cmd):
            self._children[cmd.name] = cmd

    class _FakeCommand:
        def __init__(self, *, name, description, callback, parent=None):
            self.name = name
            self.description = description
            self.callback = callback
            self.parent = parent

    discord_mod.app_commands = SimpleNamespace(
        describe=lambda **kwargs: (lambda fn: fn),
        choices=lambda **kwargs: (lambda fn: fn),
        autocomplete=lambda **kwargs: (lambda fn: fn),
        Choice=lambda **kwargs: SimpleNamespace(**kwargs),
        Group=_FakeGroup,
        Command=_FakeCommand,
    )

    ext_mod = MagicMock()
    commands_mod = MagicMock()
    commands_mod.Bot = MagicMock
    ext_mod.commands = commands_mod

    # Sentinel so subsequent calls to _ensure_discord_mock() recognise our
    # own mock and short-circuit.  Uses ``is _DISCORD_MOCK_SENTINEL`` (not a
    # plain truthy check) — see _TELEGRAM_MOCK_SENTINEL comment above for why.
    discord_mod._OC_GATEWAY_TEST_MOCK = _DISCORD_MOCK_SENTINEL

    for name in ("discord", "discord.ext", "discord.ext.commands"):
        sys.modules[name] = discord_mod
    sys.modules["discord.ext"] = ext_mod
    sys.modules["discord.ext.commands"] = commands_mod

    adapter_mod = sys.modules.get("plugins.platforms.discord.adapter")
    if adapter_mod is not None:
        try:
            adapter_mod.discord = discord_mod
            adapter_mod.DISCORD_AVAILABLE = True
            adapter_mod._define_discord_view_classes()
        except Exception:
            pass


# Run at collection time — before any test file's module-level imports.
_ensure_telegram_mock()
_ensure_discord_mock()


def pytest_collectstart(collector):
    """Re-establish the canonical telegram/discord mocks before each module
    is collected (imported).

    Cross-file leak (collection time): ``test_dm_topics.py`` installs its OWN
    telegram mock that overwrites ``sys.modules['telegram.constants']`` with a
    *string-valued* ``ParseMode`` and deletes
    ``plugins.platforms.telegram.adapter`` to force a reimport bound against
    that string mock — all at MODULE IMPORT (collection) time.  Because
    collection is alphabetical, every telegram test file collected AFTER
    ``test_dm_topics`` (e.g. ``test_telegram_model_picker``) then does its
    module-level ``from ...adapter import TelegramAdapter`` against the
    string-valued adapter module.  Those later tests assert
    ``"MARKDOWN_V2" in repr(parse_mode)`` — true for the conftest MagicMock
    mock (repr embeds the attribute name) but FALSE for the bare string
    ``"MarkdownV2"``.

    A module-scoped autouse fixture cannot fix this: the damage is done at
    IMPORT time, before any fixture runs.  ``pytest_collectstart`` fires for a
    Module collector BEFORE the module body executes, so re-asserting the
    canonical mock here (and dropping the polluted adapter so the next file's
    import re-binds against the canonical telegram mock) restores a clean
    baseline for every file.

    Defensive: only acts on pytest Module collectors and never raises.
    """
    try:
        # Only re-establish for file (Module) collectors — Session/Package
        # collectors don't import test bodies.
        if type(collector).__name__ != "Module":
            return
        # Re-assert the canonical telegram/discord mocks (idempotent: each
        # short-circuits if the real library is installed).
        _ensure_telegram_mock()
        _ensure_discord_mock()
        # If a prior file left a telegram adapter bound against a string-valued
        # ParseMode mock (test_dm_topics's separate constants module), drop it
        # so this file's import re-binds against the canonical conftest mock.
        adapter_mod = sys.modules.get("plugins.platforms.telegram.adapter")
        if adapter_mod is not None:
            parse_mode = getattr(adapter_mod, "ParseMode", None)
            mv2 = getattr(parse_mode, "MARKDOWN_V2", None)
            # The canonical conftest mock yields a MagicMock for MARKDOWN_V2
            # (repr contains "MARKDOWN_V2"); the polluted one yields the plain
            # string "MarkdownV2".  Drop only when polluted.
            if isinstance(mv2, str):
                del sys.modules["plugins.platforms.telegram.adapter"]
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Plugin-adapter anti-pattern guard
# ---------------------------------------------------------------------------

_GATEWAY_DIR = Path(__file__).resolve().parent
_GUARD_HINT = (
    "Plugin adapter tests must use "
    "``from tests.gateway._plugin_adapter_loader import load_plugin_adapter`` "
    "and call ``load_plugin_adapter('<plugin_name>')`` instead of inserting "
    "``plugins/platforms/<name>/`` on sys.path and doing a bare ``import "
    "adapter`` / ``from adapter import ...``. See the 'Plugin-adapter "
    "anti-pattern guard' docstring in tests/gateway/conftest.py."
)


def _scan_for_plugin_adapter_antipattern(source: str) -> list[str]:
    """Return a list of offending-line descriptions, or [] if clean.

    Flags two things:
    1. ``sys.path.insert(..., <something mentioning 'plugins/platforms'>)``
    2. ``import adapter`` or ``from adapter import ...`` at module level.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []  # Let pytest surface the real syntax error.

    offenses: list[str] = []

    for node in ast.walk(tree):
        # sys.path.insert(0, ".../plugins/platforms/...")
        if isinstance(node, ast.Call):
            func = node.func
            target_name: str | None = None
            if isinstance(func, ast.Attribute):
                # sys.path.insert / sys.path.append
                if (
                    isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "sys"
                    and func.value.attr == "path"
                    and func.attr in {"insert", "append", "extend"}
                ):
                    target_name = f"sys.path.{func.attr}"

            if target_name is not None:
                call_src = ast.unparse(node)
                # Match both the string-literal form
                # ``.../plugins/platforms/...`` and the Path-operator form
                # ``Path(...) / 'plugins' / 'platforms' / ...`` that
                # plugin tests typically use.
                _src_no_ws = "".join(call_src.split())
                if (
                    "plugins/platforms" in call_src
                    or "plugins\\platforms" in call_src
                    or "'plugins'/'platforms'" in _src_no_ws
                    or '"plugins"/"platforms"' in _src_no_ws
                ):
                    offenses.append(
                        f"line {node.lineno}: {target_name}(...) points into "
                        f"plugins/platforms/"
                    )

    # Bare `import adapter` / `from adapter import ...` anywhere (module level
    # OR inside functions — both are symptoms of the same pattern).
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "adapter":
                    offenses.append(
                        f"line {node.lineno}: ``import adapter`` "
                        f"(bare — resolves to whichever plugin's adapter.py "
                        f"is first on sys.path)"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.module == "adapter" and node.level == 0:
                offenses.append(
                    f"line {node.lineno}: ``from adapter import ...`` "
                    f"(bare — resolves to whichever plugin's adapter.py "
                    f"is first on sys.path)"
                )

    return offenses


def _fingerprint_gateway_tests() -> str:
    """Return a short fingerprint that changes when any gateway test file changes.

    Uses (mtime, size) pairs instead of content hashing — fast to compute
    (stat-only, no reads) and sufficient for cache invalidation across
    per-file subprocess runs.
    """
    import hashlib

    h = hashlib.sha256()
    for path in sorted(_GATEWAY_DIR.rglob("test_*.py")):
        try:
            st = path.stat()
            h.update(f"{path.name}:{st.st_mtime_ns}:{st.st_size}".encode())
        except OSError:
            h.update(f"{path.name}:missing".encode())
    return h.hexdigest()[:16]


def _run_adapter_antipattern_scan() -> list[str]:
    """Scan gateway test files for the plugin-adapter anti-pattern.

    Returns a list of violation strings (empty if clean).
    """
    violations: list[str] = []
    for path in _GATEWAY_DIR.rglob("test_*.py"):
        if path.name in {"_plugin_adapter_loader.py", "conftest.py"}:
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue
        # Fast string pre-filter: skip files that can't possibly violate.
        # A violating file MUST contain both (a) an adapter/plugins/platforms
        # reference AND (b) either sys.path manipulation or a bare adapter import.
        if "adapter" not in source and "plugins/platforms" not in source:
            continue
        if not (
            "sys.path" in source
            or "import adapter" in source
            or "from adapter import" in source
        ):
            continue
        offenses = _scan_for_plugin_adapter_antipattern(source)
        if offenses:
            violations.append(
                f"  {path.relative_to(_GATEWAY_DIR.parent.parent)}:\n    "
                + "\n    ".join(offenses)
            )
    return violations


def pytest_collection_finish(session):
    """Remove ``read_terminal`` and similar terminal-toolset extras added at
    collection time that break the terminal-toolset subset check.

    Problem: some gateway test files import ``run_agent`` at MODULE LEVEL.
    When pytest collects (imports) those files, ``discover_builtin_tools()``
    fires and registers every built-in tool — including ``read_terminal``
    into the ``terminal`` toolset — BEFORE any test runs.

    Impact: ``resolve_toolset("terminal")`` then returns
    ``{terminal, process, read_terminal}``.  This is NOT a subset of
    ``hermes-api-server``'s tools (which omit ``read_terminal``), so
    ``_get_platform_tools({}, "api_server")``'s subset-inference drops
    the ``terminal`` key entirely, causing
    ``test_api_server_toolset::test_fresh_config_api_server_includes_terminal``
    to fail.

    Fix: after all collection is done, surgically remove only those tools
    that (a) were NOT in the pre-collection registry baseline and (b) belong
    to a toolset that is ALSO represented by a statically-defined tool with
    the SAME toolset name — i.e. tools that ``discover_builtin_tools()``
    added to an existing toolset, expanding it beyond the static definition.

    We do NOT remove the whole registry because test files like
    ``test_task_checklist_tool.py`` deliberately import tool modules at
    module level and rely on those tools being present at test time.
    """
    global _REGISTRY_BASELINE_TOOLS, _REGISTRY_BASELINE_CHECKS
    try:
        from tools.registry import registry as _reg, invalidate_check_fn_cache

        if _REGISTRY_BASELINE_TOOLS is None:
            return

        _current = _reg._tools

        # Remove only tools that expand an existing static toolset beyond its
        # toolsets.py definition (e.g. "terminal" has "terminal"/"process"
        # statically, but "read_terminal" was injected at collection time,
        # making the set a non-subset of hermes-api-server).  Tools in the
        # pre-collection baseline, and tools in toolsets that come ONLY from
        # discover_builtin_tools() (e.g. "task_checklist"), are left alone.
        # Shared with the per-file guard teardown so both use ONE rule.
        _to_remove = _registry_pollution_keys(_current, _REGISTRY_BASELINE_TOOLS)

        for _k in _to_remove:
            try:
                del _current[_k]
            except Exception:
                pass

        if _to_remove:
            try:
                invalidate_check_fn_cache()
            except Exception:
                pass
    except Exception:
        pass


def pytest_configure(config):
    """Reject plugin-adapter tests that use the sys.path anti-pattern.

    Runs once per pytest session on the controller, BEFORE any xdist
    worker is spawned. If any file under ``tests/gateway/`` matches the
    anti-pattern, we fail the whole session with a clear message —
    before a polluted ``sys.path`` can cascade across workers.

    **Performance**: in the per-file subprocess isolation model (no xdist),
    every subprocess is a "controller" — so the naive scan would run 257
    times, each costing ~1s of AST walking.  We avoid this with two
    strategies:

    1. **Tight string pre-filter**: a file can only violate if it contains
       *both* an adapter/plugins/platforms reference *and* a sys.path
       manipulation or bare ``import adapter``.  This drops ~95% of files
       from needing AST parsing.
    2. **File-locked cache**: the scan result is cached in
       ``.pytest-cache/gw-adapter-guard-<fingerprint>`` keyed on a
       fingerprint of the gateway test file mtimes/sizes.  Concurrent
       subprocesses acquire a lock; only the first performs the scan;
       the rest wait and read the cached result.
    """
    # Snapshot the tools registry state before any test file is collected
    # (imported).  Used by pytest_collection_finish to restore the registry
    # after collection-time imports have polluted it.
    global _REGISTRY_BASELINE_TOOLS, _REGISTRY_BASELINE_CHECKS, _REGISTRY_BASELINE_ALIASES
    try:
        from tools.registry import registry as _reg
        _REGISTRY_BASELINE_TOOLS = dict(_reg._tools)
        _REGISTRY_BASELINE_CHECKS = dict(_reg._toolset_checks)
        _REGISTRY_BASELINE_ALIASES = dict(_reg._toolset_aliases)
    except Exception:
        pass

    # Only run on the xdist controller (or in non-xdist runs). Skip on
    # worker subprocesses so we don't scan the filesystem N times.
    if hasattr(config, "workerinput"):
        return

    fp = _fingerprint_gateway_tests()
    cache_dir = Path.cwd() / ".pytest-cache"
    cache_file = cache_dir / f"gw-adapter-guard-{fp}"
    lock_file = cache_dir / f".gw-adapter-guard-{fp}.lock"

    cache_dir.mkdir(parents=True, exist_ok=True)

    # Evict stale cache entries from previous fingerprints (best-effort).
    try:
        for old in cache_dir.glob("gw-adapter-guard-*"):
            if old.name != f"gw-adapter-guard-{fp}":
                old.unlink(missing_ok=True)
        for old in cache_dir.glob(".gw-adapter-guard-*.lock"):
            if old.name != f".gw-adapter-guard-{fp}.lock":
                old.unlink(missing_ok=True)
    except OSError:
        pass  # Non-critical; old files are harmless.

    # Use filelock to ensure only one process scans at a time.
    # Concurrent subprocesses all hit pytest_configure simultaneously;
    # without a lock they'd all find no cache and all run the scan.
    try:
        from filelock import FileLock
        lock = FileLock(str(lock_file), timeout=120)
    except ImportError:
        # Fallback: no locking (still correct, just slower under contention).

        class _NoLock:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
        lock = _NoLock()

    with lock:
        if cache_file.exists():
            cached = cache_file.read_text(encoding="utf-8")
            if cached == "clean":
                return
            raise pytest.UsageError(cached)

        # Slow path: this process is the first to acquire the lock.
        violations = _run_adapter_antipattern_scan()

        if violations:
            msg = (
                "Plugin-adapter-import anti-pattern detected in gateway tests:\n"
                + "\n".join(violations)
                + "\n\n"
                + _GUARD_HINT
            )
            cache_file.write_text(msg, encoding="utf-8")
            raise pytest.UsageError(msg)
        else:
            cache_file.write_text("clean", encoding="utf-8")
