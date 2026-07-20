"""Focused isolation tests for multiplexed gateway session persistence."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import (
    GatewayRunner,
    MultiplexConfigError,
    _ProfileSessionBundle,
)
from gateway.session import AsyncSessionStore, SessionSource, SessionStore
from hermes_state import AsyncSessionDB, SessionDB


def _source(profile: str) -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="shared-chat",
        chat_type="dm",
        user_id="shared-user",
        profile=profile,
    )


def _make_bundle(profile_name: str, profile_home: Path) -> _ProfileSessionBundle:
    config = GatewayConfig(multiplex_profiles=True)
    db = SessionDB(db_path=profile_home / "state.db")
    store = SessionStore(
        profile_home / "sessions",
        config,
        session_db=db,
    )
    return _ProfileSessionBundle(
        profile_name=profile_name,
        profile_home=profile_home,
        session_db=db,
        async_session_db=AsyncSessionDB(db),
        session_store=store,
        async_session_store=AsyncSessionStore(store),
    )


def _make_runner(tmp_path: Path) -> GatewayRunner:
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._profile_session_bundles = {
        "default": _make_bundle("default", tmp_path / "default"),
        "coder": _make_bundle("coder", tmp_path / "coder"),
    }
    runner._multiplex_active_profile_name = "default"
    runner._closed_session_db_ids = set()
    runner._persona_profile_dbs = {}
    default_bundle = runner._profile_session_bundles["default"]
    runner.session_store = default_bundle.session_store
    runner._async_session_store = default_bundle.async_session_store
    runner._session_db = default_bundle.async_session_db
    return runner


@pytest.fixture
def mux_runner(tmp_path):
    runner = _make_runner(tmp_path)
    yield runner
    runner._close_session_databases()


def test_session_store_uses_explicit_session_db_without_constructing_another(
    tmp_path,
    monkeypatch,
):
    injected = object()

    def _unexpected_constructor(*_args, **_kwargs):
        raise AssertionError("SessionStore constructed an implicit SessionDB")

    monkeypatch.setattr("hermes_state.SessionDB", _unexpected_constructor)
    store = SessionStore(
        tmp_path / "sessions",
        GatewayConfig(),
        session_db=injected,
    )

    assert store._db is injected


def test_bundle_construction_uses_two_profile_local_db_paths(
    tmp_path,
    monkeypatch,
):
    homes = [
        ("default", tmp_path / "default"),
        ("coder", tmp_path / "profiles" / "coder"),
    ]
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._profile_session_bundles = {}
    runner._closed_session_db_ids = set()
    runner._persona_profile_dbs = {}

    monkeypatch.setattr("hermes_cli.profiles.profiles_to_serve", lambda multiplex: homes)
    monkeypatch.setattr(
        "hermes_cli.profiles.get_active_profile_name",
        lambda: "default",
    )
    monkeypatch.setattr(
        "gateway.config.load_gateway_config",
        lambda: GatewayConfig(multiplex_profiles=True),
    )
    monkeypatch.setattr(
        "gateway.run._profile_runtime_scope",
        lambda _home: nullcontext(),
    )

    runner._initialize_profile_session_bundles(lambda _key: False)
    try:
        default = runner._profile_session_bundles["default"]
        coder = runner._profile_session_bundles["coder"]
        assert default.session_db.db_path == homes[0][1] / "state.db"
        assert coder.session_db.db_path == homes[1][1] / "state.db"
        assert default.session_store.sessions_dir == homes[0][1] / "sessions"
        assert coder.session_store.sessions_dir == homes[1][1] / "sessions"
        assert default.session_store._db is default.session_db
        assert coder.session_store._db is coder.session_db
    finally:
        runner._close_session_databases()


def test_same_session_id_and_messages_are_isolated(mux_runner):
    shared_id = "same-session-id"
    expected = {}

    for profile, content in (("default", "default message"), ("coder", "coder message")):
        with mux_runner._profile_session_scope(_source(profile)):
            db = mux_runner._session_db._db
            db.create_session(shared_id, source="gateway")
            db.append_message(shared_id, "user", content)
            expected[profile] = db

    assert expected["default"].db_path != expected["coder"].db_path
    assert [
        message["content"] for message in expected["default"].get_messages(shared_id)
    ] == ["default message"]
    assert [
        message["content"] for message in expected["coder"].get_messages(shared_id)
    ] == ["coder message"]


def test_title_search_binding_and_compression_state_are_isolated(mux_runner):
    shared_id = "same-metadata-id"
    observations = {}

    for profile, title, thread_id, holder in (
        ("default", "Default title", "thread-default", "holder-default"),
        ("coder", "Coder title", "thread-coder", "holder-coder"),
    ):
        with mux_runner._profile_session_scope(_source(profile)):
            db = mux_runner._session_db._db
            db.create_session(shared_id, source="gateway")
            assert db.set_session_title(shared_id, title)
            db.bind_telegram_topic(
                chat_id="same-chat",
                thread_id="same-thread",
                user_id="same-user",
                session_key=f"agent:{profile}:telegram:dm:same-user",
                session_id=shared_id,
            )
            assert db.try_acquire_compression_lock(shared_id, holder)
            observations[profile] = {
                "title": db.get_session_title(shared_id),
                "search_titles": {
                    row["title"] for row in db.search_sessions(source="gateway")
                },
                "binding": db.get_telegram_topic_binding(
                    chat_id="same-chat",
                    thread_id="same-thread",
                ),
                "holder": db.get_compression_lock_holder(shared_id),
            }

    assert observations["default"]["title"] == "Default title"
    assert observations["coder"]["title"] == "Coder title"
    assert observations["default"]["search_titles"] == {"Default title"}
    assert observations["coder"]["search_titles"] == {"Coder title"}
    assert observations["default"]["binding"]["session_key"].startswith(
        "agent:default:"
    )
    assert observations["coder"]["binding"]["session_key"].startswith("agent:coder:")
    assert observations["default"]["holder"] == "holder-default"
    assert observations["coder"]["holder"] == "holder-coder"


@pytest.mark.asyncio
async def test_concurrent_tasks_and_to_thread_keep_bundle_identity(mux_runner):
    release = asyncio.Event()
    entered = 0

    async def _observe(profile):
        nonlocal entered
        with mux_runner._profile_session_scope(_source(profile)):
            expected = (
                mux_runner.session_store,
                mux_runner._session_db,
                mux_runner.async_session_store,
            )
            entered += 1
            while entered < 2:
                await asyncio.sleep(0)
            release.set()
            await release.wait()
            thread_seen = await asyncio.to_thread(
                lambda: (
                    mux_runner.session_store,
                    mux_runner._session_db,
                    mux_runner.async_session_store,
                )
            )
            await asyncio.sleep(0)
            task_seen = (
                mux_runner.session_store,
                mux_runner._session_db,
                mux_runner.async_session_store,
            )
            return expected, thread_seen, task_seen

    default_seen, coder_seen = await asyncio.gather(
        _observe("default"),
        _observe("coder"),
    )

    assert default_seen[0] == default_seen[1] == default_seen[2]
    assert coder_seen[0] == coder_seen[1] == coder_seen[2]
    assert default_seen[0][0] is not coder_seen[0][0]
    assert default_seen[0][1] is not coder_seen[0][1]
    assert default_seen[0][2] is not coder_seen[0][2]


def test_context_binding_is_owned_by_one_runner(tmp_path):
    first = _make_runner(tmp_path / "first")
    second = _make_runner(tmp_path / "second")
    try:
        with first._profile_session_scope(_source("coder")):
            with pytest.raises(MultiplexConfigError, match="different GatewayRunner"):
                _ = second.session_store
    finally:
        first._close_session_databases()
        second._close_session_databases()


def test_unknown_profile_fails_closed_without_default_fallback(mux_runner):
    default_store = mux_runner.session_store

    with pytest.raises(MultiplexConfigError, match="not served"):
        with mux_runner._profile_session_scope(_source("missing")):
            pytest.fail("unknown profile unexpectedly entered a session scope")

    assert mux_runner.session_store is default_store


def test_bundle_construction_failure_closes_opened_db_and_raises(
    tmp_path,
    monkeypatch,
):
    class _DB:
        def __init__(self, db_path):
            self.db_path = db_path
            self.close_calls = 0

        def close(self):
            self.close_calls += 1

    opened = []

    def _session_db(db_path):
        if Path(db_path).parent.name == "coder":
            raise OSError("coder DB unavailable")
        db = _DB(db_path)
        opened.append(db)
        return db

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._profile_session_bundles = {}
    monkeypatch.setattr(
        "hermes_cli.profiles.profiles_to_serve",
        lambda multiplex: [
            ("default", tmp_path / "default"),
            ("coder", tmp_path / "coder"),
        ],
    )
    monkeypatch.setattr(
        "hermes_cli.profiles.get_active_profile_name",
        lambda: "default",
    )
    monkeypatch.setattr(
        "gateway.config.load_gateway_config",
        lambda: GatewayConfig(multiplex_profiles=True),
    )
    monkeypatch.setattr(
        "gateway.run._profile_runtime_scope",
        lambda _home: nullcontext(),
    )
    monkeypatch.setattr("hermes_state.SessionDB", _session_db)

    with pytest.raises(MultiplexConfigError, match="isolated session storage"):
        runner._initialize_profile_session_bundles(lambda _key: False)

    assert len(opened) == 1
    assert opened[0].close_calls == 1
    assert runner._profile_session_bundles == {}


@pytest.mark.asyncio
async def test_non_multiplex_handler_and_properties_are_unchanged():
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=False)
    store = SimpleNamespace()
    async_store = AsyncSessionStore(store)
    async_db = object()
    runner.session_store = store
    runner._async_session_store = async_store
    runner._session_db = async_db
    seen = []

    async def _inner(event):
        seen.append(event)
        assert runner.session_store is store
        assert runner.async_session_store is async_store
        assert runner._session_db is async_db
        return "legacy-result"

    runner._handle_message_inner = _inner
    event = SimpleNamespace(source=_source("ignored"))

    assert await runner._handle_message(event) == "legacy-result"
    assert seen == [event]


@pytest.mark.asyncio
async def test_partial_mock_config_does_not_enable_multiplex_isolation():
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = MagicMock()
    runner._handle_message_inner = MagicMock(
        side_effect=lambda _event: asyncio.sleep(0, result="legacy-result")
    )
    event = SimpleNamespace(source=_source(""))

    assert await runner._handle_message(event) == "legacy-result"


def test_secondary_adapter_callback_binds_its_profile(mux_runner):
    source = _source("")
    source.profile = None
    seen = {}

    def _recover(bound_source):
        seen["profile"] = bound_source.profile
        seen["store"] = mux_runner.session_store
        seen["db"] = mux_runner._session_db
        return None

    mux_runner._recover_telegram_topic_thread_id = _recover
    callback = mux_runner._make_profile_topic_recovery_fn("coder")

    assert callback(source) is None
    assert source.profile == "coder"
    assert seen["profile"] == "coder"
    assert seen["store"] is mux_runner._profile_session_bundles["coder"].session_store
    assert seen["db"] is mux_runner._profile_session_bundles["coder"].async_session_db


@pytest.mark.asyncio
async def test_detached_source_helper_resolves_profile_explicitly(mux_runner):
    seen = {}

    async def _inner(source, session_id, title):
        seen["source"] = source
        seen["session_id"] = session_id
        seen["title"] = title
        seen["store"] = mux_runner.session_store
        seen["db"] = mux_runner._session_db

    mux_runner._rename_telegram_topic_for_session_title_inner = _inner
    source = _source("coder")

    await mux_runner._rename_telegram_topic_for_session_title(
        source,
        "session-id",
        "Session title",
    )

    assert seen["source"] is source
    assert seen["session_id"] == "session-id"
    assert seen["title"] == "Session title"
    assert seen["store"] is mux_runner._profile_session_bundles["coder"].session_store
    assert seen["db"] is mux_runner._profile_session_bundles["coder"].async_session_db


@pytest.mark.asyncio
async def test_secondary_adapter_receives_concrete_profile_store(
    mux_runner,
    monkeypatch,
):
    class _Adapter:
        platform = Platform.TELEGRAM
        name = "telegram"

        def __init__(self):
            self.config = PlatformConfig(enabled=True, token="coder-token")
            self.session_store = None

        def set_message_handler(self, handler):
            self.message_handler = handler

        def set_fatal_error_handler(self, handler):
            self.fatal_error_handler = handler

        def set_session_store(self, store):
            self.session_store = store

        def set_busy_session_handler(self, handler):
            self.busy_session_handler = handler

        def set_topic_recovery_fn(self, callback):
            self.topic_recovery_fn = callback

        def set_authorization_check(self, callback):
            self.authorization_check = callback

        async def connect(self, *, is_reconnect=False):
            return True

    adapter = _Adapter()
    profile_config = GatewayConfig(multiplex_profiles=True)
    profile_config.platforms = {
        Platform.TELEGRAM: PlatformConfig(enabled=True, token="coder-token")
    }
    mux_runner._profile_adapters = {}
    mux_runner._busy_text_mode = "interrupt"
    monkeypatch.setattr(
        "gateway.config.load_gateway_config",
        lambda: profile_config,
    )
    monkeypatch.setattr(mux_runner, "_create_adapter", lambda *_args: adapter)
    monkeypatch.setattr(
        mux_runner,
        "_make_adapter_auth_check",
        lambda _platform: None,
    )

    connected = await mux_runner._start_one_profile_adapters(
        "coder",
        mux_runner._profile_session_bundles["coder"].profile_home,
        {},
    )

    assert connected == 1
    assert adapter.session_store is mux_runner._profile_session_bundles[
        "coder"
    ].session_store


def test_persona_db_precedes_selected_profile_db(mux_runner):
    persona_db = object()

    with mux_runner._profile_session_scope(_source("coder")):
        assert mux_runner._session_db_for_turn(persona_db) is persona_db
        assert mux_runner._session_db_for_turn() is mux_runner._profile_session_bundles[
            "coder"
        ].async_session_db


def test_shutdown_closes_each_cached_db_exactly_once():
    class _DB:
        def __init__(self):
            self.close_calls = 0

        def close(self):
            self.close_calls += 1

    default_db = _DB()
    coder_db = _DB()
    persona_db = _DB()
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._closed_session_db_ids = set()
    runner._profile_session_bundles = {
        "default": _ProfileSessionBundle(
            "default",
            Path("/profiles/default"),
            default_db,
            SimpleNamespace(_db=default_db),
            SimpleNamespace(_db=default_db),
            SimpleNamespace(),
        ),
        "coder": _ProfileSessionBundle(
            "coder",
            Path("/profiles/coder"),
            coder_db,
            SimpleNamespace(_db=coder_db),
            SimpleNamespace(_db=coder_db),
            SimpleNamespace(),
        ),
    }
    runner.session_store = SimpleNamespace(_db=default_db)
    runner._session_db = SimpleNamespace(_db=default_db)
    runner._persona_profile_dbs = {
        "persona": persona_db,
        "duplicate": coder_db,
    }

    runner._close_session_databases()
    runner._close_session_databases()

    assert default_db.close_calls == 1
    assert coder_db.close_calls == 1
    assert persona_db.close_calls == 1
