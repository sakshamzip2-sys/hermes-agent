"""Tests for per-agent profile DB routing in the API server.

Each frontend "agent" maps to its own backend profile = its own
``{hermes_home}/agent-profiles/{slug}/state.db`` (its own sessions, message
history and FTS5 search), fully isolated from the shared main-agent db and from
every other agent. Session reads and deletes are routed to the correct profile
db via the ``X-OpenComputer-Agent-Id`` header so that:

  * resuming an agent chat returns the messages its turns persisted, and
  * deleting an agent chat purges it from BOTH the shared db (where its
    metadata row lives for the global session list) and the agent's profile db
    (where its turns live) — leaving no orphaned messages behind.
"""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from hermes_state import SessionDB


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def session_db(tmp_path):
    """The shared main-agent state.db (what _ensure_session_db returns)."""
    db = SessionDB(tmp_path / "state.db")
    try:
        yield db
    finally:
        close = getattr(db, "close", None)
        if callable(close):
            close()


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Point the home resolvers at the temp dir so agent-profiles land there.

    _get_agent_profile_db now anchors the agent-profile dir to
    get_default_hermes_root() (so a per-turn HERMES_HOME override cannot nest it
    under <root>/profiles/<slug>); _locate_session still scans via
    get_hermes_home(). Both import their resolver from hermes_constants at call
    time, so patching the module attributes is deterministic regardless of the
    aiohttp handler's task context (a ContextVar override would be racy here).
    With no override active the two resolve identically, so pinning both to the
    same temp dir mirrors production.
    """
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def adapter(session_db):
    a = APIServerAdapter(PlatformConfig(enabled=True))
    a._session_db = session_db
    try:
        yield a
    finally:
        for db in a._agent_profile_dbs.values():
            close = getattr(db, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


def _create_session_app(adapter: APIServerAdapter) -> web.Application:
    app = web.Application()
    app.router.add_get("/api/sessions/{session_id}", adapter._handle_get_session)
    app.router.add_delete("/api/sessions/{session_id}", adapter._handle_delete_session)
    app.router.add_patch("/api/sessions/{session_id}", adapter._handle_patch_session)
    app.router.add_get(
        "/api/sessions/{session_id}/messages", adapter._handle_session_messages
    )
    return app


# ---------------------------------------------------------------------------
# _parse_oc_agent_id — pure slug validation (path-traversal / injection guard)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("atlas", "atlas"),
        ("Atlas", "atlas"),  # lowercased
        ("forge-2", "forge-2"),
        ("a1", "a1"),
        ("  scout  ", "scout"),  # stripped
        ("x" * 64, "x" * 64),  # exactly the 64-char limit is allowed
    ],
)
def test_parse_oc_agent_id_accepts_valid_slugs(raw, expected):
    assert APIServerAdapter._parse_oc_agent_id({"oc_agent_id": raw}) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "../etc/passwd",
        "atlas/../forge",
        "a/b",
        "a.b",
        "a_b",  # underscore not in the allowed charset
        "-leading",  # must start with [a-z0-9]
        "UPPER CASE",
        "x" * 65,  # over the 64-char limit
        None,
        123,
        {"nested": "obj"},
    ],
)
def test_parse_oc_agent_id_rejects_unsafe(raw):
    assert APIServerAdapter._parse_oc_agent_id({"oc_agent_id": raw}) is None


def test_parse_oc_agent_id_missing_key_is_none():
    assert APIServerAdapter._parse_oc_agent_id({}) is None


# ---------------------------------------------------------------------------
# _get_agent_profile_db — isolation, caching, on-disk layout
# ---------------------------------------------------------------------------


def test_profile_dbs_are_isolated_and_cached(adapter, hermes_home):
    atlas = adapter._get_agent_profile_db("atlas")
    forge = adapter._get_agent_profile_db("forge")

    assert atlas is not None and forge is not None
    assert atlas is not forge
    # Caching: a repeat call returns the very same connection object.
    assert adapter._get_agent_profile_db("atlas") is atlas
    # The default/main agent (no slug) uses the shared db → None here.
    assert adapter._get_agent_profile_db(None) is None
    assert adapter._get_agent_profile_db("") is None

    # Data written to one profile is invisible to the other and to the shared db.
    atlas.create_session("s1", "api_server")
    assert atlas.get_session("s1") is not None
    assert forge.get_session("s1") is None
    assert adapter._session_db.get_session("s1") is None

    # On disk, each agent has its own state.db under agent-profiles/<slug>/.
    assert (hermes_home / "agent-profiles" / "atlas" / "state.db").exists()
    assert (hermes_home / "agent-profiles" / "forge" / "state.db").exists()


def test_profile_db_has_fts_search_tables(adapter, hermes_home):
    """Each agent profile gets full FTS5 search, just like the main agent."""
    atlas = adapter._get_agent_profile_db("atlas")
    atlas.create_session("s1", "api_server")
    atlas.append_message("s1", role="user", content="searchable haystack needle")

    # search_messages is the FTS5-backed search used across the product; it
    # returns a highlighted ``snippet`` (e.g. ">>>needle<<<") plus context.
    hits = atlas.search_messages("needle")
    assert hits, "FTS5 search returned no hits for an indexed message"
    assert any("needle" in (h.get("snippet") or "") for h in hits)


# ---------------------------------------------------------------------------
# Routing via X-OpenComputer-Agent-Id header
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_messages_routed_to_profile_db(adapter, hermes_home):
    """GET messages with the agent header reads the agent's profile db."""
    atlas = adapter._get_agent_profile_db("atlas")
    sid = "api_test_msgs"
    atlas.create_session(sid, "api_server")
    atlas.append_message(sid, role="user", content="profile-only message")

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        # WITH header → reads the atlas profile db → finds the message.
        r1 = await cli.get(
            f"/api/sessions/{sid}/messages",
            headers={"X-OpenComputer-Agent-Id": "atlas"},
        )
        assert r1.status == 200
        d1 = await r1.json()
        assert any(m.get("content") == "profile-only message" for m in d1["data"])

        # WITHOUT header → the handler now LOCATES the session's home profile db
        # (_locate_session) so a gateway-streamed id, whose agent slug the
        # frontend cannot supply (it never enters the session->persona map),
        # still returns its messages instead of 404ing ("Chat not found"). The
        # real isolation boundary is _check_auth + one-VM-per-customer, not the
        # header; the LIST endpoint still scopes the sidebar by header.
        r2 = await cli.get(f"/api/sessions/{sid}/messages")
        assert r2.status == 200
        d2 = await r2.json()
        assert any(m.get("content") == "profile-only message" for m in d2["data"])


@pytest.mark.asyncio
async def test_get_session_routed_to_profile_db(adapter, hermes_home):
    """GET a single session with the agent header reads the agent's profile db.

    Regression: a gateway-streamed agent chat lives only in the agent's profile
    db. Without honoring the header, _handle_get_session read the shared db and
    404'd on open even though the chat was listed in the agent's sidebar
    dropdown ("Chat not found").
    """
    atlas = adapter._get_agent_profile_db("atlas")
    sid = "api_test_get_session"
    atlas.create_session(sid, "api_server")
    assert adapter._session_db.get_session(sid) is None  # not in the shared db

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        # WITH header → reads the atlas profile db → found.
        r1 = await cli.get(
            f"/api/sessions/{sid}",
            headers={"X-OpenComputer-Agent-Id": "atlas"},
        )
        assert r1.status == 200
        assert (await r1.json())["session"]["id"] == sid

        # WITHOUT header → the handler now LOCATES the session's home profile db
        # so a direct open of a gateway-streamed agent chat resolves instead of
        # 404ing as "Chat not found". (Cross-customer isolation = _check_auth +
        # one-VM-per-customer, unchanged; only this within-tenant lookup widened.)
        r2 = await cli.get(f"/api/sessions/{sid}")
        assert r2.status == 200
        assert (await r2.json())["session"]["id"] == sid


@pytest.mark.asyncio
async def test_get_session_falls_back_to_shared_db(adapter, hermes_home):
    """A normal chat in the shared db is still readable even if an (irrelevant)
    agent header is present and that profile db lacks the session."""
    shared = adapter._session_db
    sid = "api_test_shared_session"
    shared.create_session(sid, "api_server")

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        # Header points at a profile db that does NOT have this session → the
        # handler falls back to the shared db and still finds it.
        r = await cli.get(
            f"/api/sessions/{sid}",
            headers={"X-OpenComputer-Agent-Id": "atlas"},
        )
        assert r.status == 200
        assert (await r.json())["session"]["id"] == sid


@pytest.mark.asyncio
async def test_no_header_resolves_session_to_home_profile(adapter, hermes_home):
    """Direct GET + messages WITHOUT the agent header resolve a profile-only
    session's home db — the fix for disappearing chats / "Chat not found".

    The frontend cannot attach the agent slug for gateway-streamed ``api-*`` ids
    (they never enter its session->persona map), so the server resolves the home
    db itself. Within one customer's single-tenant VM this exposes nothing new;
    the real boundary is _check_auth.
    """
    forge = adapter._get_agent_profile_db("forge")
    sid = "api_homeless_open"
    forge.create_session(sid, "api_server")
    forge.append_message(sid, role="user", content="forge-only msg")

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        r = await cli.get(f"/api/sessions/{sid}")
        assert r.status == 200
        assert (await r.json())["session"]["id"] == sid
        rm = await cli.get(f"/api/sessions/{sid}/messages")
        assert rm.status == 200
        assert any(
            m.get("content") == "forge-only msg" for m in (await rm.json())["data"]
        )


def test_locate_session_returns_home_and_is_deterministic(adapter, hermes_home):
    """_locate_session finds a session's owning db (profiles scanned BEFORE the
    shared db, so resolution is deterministic) and returns (slug, db); a None
    slug means the shared/base db."""
    shared = adapter._session_db
    atlas = adapter._get_agent_profile_db("atlas")

    # profile-only session -> (slug, profile_db)
    atlas.create_session("loc_profile", "api_server")
    slug, db = adapter._locate_session("loc_profile")
    assert slug == "atlas"
    assert db is atlas

    # shared-only session -> (None, shared_db)
    shared.create_session("loc_shared", "api_server")
    slug, db = adapter._locate_session("loc_shared")
    assert slug is None
    assert db is shared

    # nowhere -> (None, None)
    assert adapter._locate_session("loc_missing") == (None, None)

    # ambiguous (same id in both dbs): profiles win -> deterministic.
    shared.create_session("loc_both", "api_server")
    atlas.create_session("loc_both", "api_server")
    slug, db = adapter._locate_session("loc_both")
    assert slug == "atlas"
    assert db is atlas


@pytest.mark.asyncio
async def test_session_chat_history_reads_from_owning_profile_db(adapter, hermes_home):
    """Regression: the follow-up-turn history load must come from the db that
    OWNS the session (the profile db for a gallery/specialized agent), not the
    shared base db.

    A specialized-agent chat persists its session AND every turn into
    ``agent-profiles/<slug>/state.db`` (the write path routes there via
    ``_effective_agent_slug``). If ``_conversation_history_for_session`` reads
    the shared db instead, turn 2 loads EMPTY history and the model replies
    "There's no prior content ... to convert" (e.g. to "make it into an Excel
    file"). This read(shared)/write(profile) split-brain kept RECURRING because
    every other read path (GET /messages, /v1/chat/completions) was made
    profile-aware while this one helper was missed each time. This test pins the
    helper so it can never silently regress."""
    shared = adapter._session_db
    atlas = adapter._get_agent_profile_db("atlas")

    # A profile-owned session with a completed first turn, and NOTHING for that
    # id in the shared db — the exact bug condition.
    atlas.create_session("chat_ctx", "api_server")
    atlas.append_message("chat_ctx", role="user", content="make me a table of the Q3 numbers")
    atlas.append_message("chat_ctx", role="assistant", content="Here is the table of Q3 numbers ...")
    assert shared.get_messages_as_conversation("chat_ctx") == []  # shared db is empty for this id

    # header-independent load (self-resolves the owner via _locate_session)
    history = await adapter._conversation_history_for_session("chat_ctx")
    contents = " ".join(str(m.get("content")) for m in history)
    assert "Q3 numbers" in contents, (
        f"follow-up turn lost prior history (got {history!r}) — the "
        "read(shared)/write(profile) split-brain regressed"
    )

    # and when the caller passes the already-located owner db, identical result
    _slug, owner_db = adapter._locate_session("chat_ctx")
    assert await adapter._conversation_history_for_session("chat_ctx", owner_db) == history

    # a main/shared session is unaffected (no profile owner -> shared db)
    shared.create_session("chat_shared", "api_server")
    shared.append_message("chat_shared", role="user", content="shared hello")
    hist_shared = await adapter._conversation_history_for_session("chat_shared")
    assert any("shared hello" in str(m.get("content")) for m in hist_shared)


def test_home_db_for_session_resolves_profile_owner_without_header(adapter, hermes_home):
    """Regression: session-scoped READS (artifacts, messages) must resolve the
    db that OWNS the session even when the X-OpenComputer-Agent-Id header is
    absent or wrong. Otherwise a gallery agent's artifacts read from the shared
    db and vanish (empty list / 404 preview / 404 download) — the same
    read(shared)/write(profile) split-brain as the conversation-history bug.

    ``_handle_artifact_list`` / preview / download route their db lookup through
    ``_home_db_for_session``; this pins that resolver.
    """
    class _Req:
        def __init__(self, headers=None):
            self.headers = headers or {}

    shared = adapter._session_db
    atlas = adapter._get_agent_profile_db("atlas")
    atlas.create_session("art_sess", "api_server")

    # No header at all -> must still resolve the atlas profile db (its home).
    assert adapter._home_db_for_session(_Req(), "art_sess") is atlas
    # A WRONG header (points at a profile that doesn't own it) -> still atlas.
    assert (
        adapter._home_db_for_session(
            _Req({"X-OpenComputer-Agent-Id": "sales"}), "art_sess"
        )
        is atlas
    )
    # A shared/main session with no profile owner -> shared db.
    shared.create_session("art_shared", "api_server")
    assert adapter._home_db_for_session(_Req(), "art_shared") is shared


def test_effective_agent_slug_routes_writes_to_session_home(adapter, hermes_home):
    """WRITE routing follows the session's home so writes land where reads look.

    Regression (split-brain): write handlers that dropped the slug persisted
    turns into the shared main state.db while history was read from the profile
    db, so the same id accumulated rows in two dbs. _effective_agent_slug fills
    a MISSING slug from _locate_session; an explicit slug always wins; ids that
    live only in the shared db (or nowhere) stay on main.
    """
    shared = adapter._session_db
    sales = adapter._get_agent_profile_db("sales")

    # Session lives ONLY in the sales profile db (a specialized-agent chat).
    sales.create_session("api-splitfix", "api_server")

    # No slug pinned -> adopt the session's real home (sales), NOT main.
    assert adapter._effective_agent_slug("api-splitfix", None) == "sales"

    # Explicit slug always wins (never overridden), even if it disagrees.
    assert adapter._effective_agent_slug("api-splitfix", "security") == "security"

    # Session only in the shared/main db -> stays on main (None).
    shared.create_session("api-mainonly", "api_server")
    assert adapter._effective_agent_slug("api-mainonly", None) is None

    # Unknown id / no session id -> unchanged (None), so a genuine new main
    # chat is never dragged into some other profile.
    assert adapter._effective_agent_slug("api-nowhere", None) is None
    assert adapter._effective_agent_slug(None, None) is None
    assert adapter._effective_agent_slug("", "sales") == "sales"


@pytest.mark.asyncio
async def test_create_session_routes_to_profile_db_with_header(adapter, hermes_home):
    """POST /api/sessions honors X-OpenComputer-Agent-Id so the metadata row is
    created in the agent's profile db (where its turns persist), not the shared
    main db — otherwise metadata and messages split across dbs."""
    shared = adapter._session_db
    sales = adapter._get_agent_profile_db("sales")
    app = web.Application()
    app.router.add_post("/api/sessions", adapter._handle_create_session)

    async with TestClient(TestServer(app)) as cli:
        r = await cli.post(
            "/api/sessions",
            json={"id": "api-createprof"},
            headers={"X-OpenComputer-Agent-Id": "sales"},
        )
        assert r.status == 201
    assert sales.get_session("api-createprof") is not None
    assert shared.get_session("api-createprof") is None  # NOT minted in main

    # No header -> shared main db (unchanged behavior).
    async with TestClient(TestServer(app)) as cli:
        r = await cli.post("/api/sessions", json={"id": "api-createmain"})
        assert r.status == 201
    assert shared.get_session("api-createmain") is not None
    assert sales.get_session("api-createmain") is None

    # Cross-store guard: an id already living in the shared db cannot be
    # re-created under a profile (that would mint a split-brain duplicate).
    shared.create_session("api-existsinmain", "api_server")
    async with TestClient(TestServer(app)) as cli:
        r = await cli.post(
            "/api/sessions",
            json={"id": "api-existsinmain"},
            headers={"X-OpenComputer-Agent-Id": "sales"},
        )
        assert r.status == 409
    assert sales.get_session("api-existsinmain") is None  # not duplicated


@pytest.mark.asyncio
async def test_fork_lands_in_parent_home_db(adapter, hermes_home):
    """Forking a profile-owned chat creates the fork in the SAME profile db as
    its parent (resolved via _locate_session), not the shared main db."""
    sales = adapter._get_agent_profile_db("sales")
    sales.create_session("api-forksrc", "api_server")
    sales.append_message("api-forksrc", role="user", content="parent msg")

    app = web.Application()
    app.router.add_post("/api/sessions/{session_id}/fork", adapter._handle_fork_session)
    async with TestClient(TestServer(app)) as cli:
        r = await cli.post("/api/sessions/api-forksrc/fork", json={"id": "api-forkchild"})
        assert r.status == 201
    # Fork + its carried-forward transcript live in the parent's profile db.
    assert sales.get_session("api-forkchild") is not None
    assert adapter._session_db.get_session("api-forkchild") is None  # NOT main
    assert len(sales.get_messages("api-forkchild")) == 1


@pytest.mark.asyncio
async def test_rename_and_delete_profile_only_session_without_header(adapter, hermes_home):
    """PATCH (rename) and DELETE of a profile-only session resolve the home db
    even WITHOUT the agent header.

    Regression: the BFF's rename PATCH /api/sessions/{id} hit the shared db and
    404'd for a specialized-agent chat (its row lives only in the profile db),
    so the UI rename silently failed to persist. PATCH/DELETE now use the same
    _locate_session routing as the read handlers.
    """
    atlas = adapter._get_agent_profile_db("atlas")
    sid = "api_rename_target"
    atlas.create_session(sid, "api_server")
    assert adapter._session_db.get_session(sid) is None  # profile-only

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        # Rename WITHOUT the agent header -> resolves the atlas db, 200, persists.
        r = await cli.patch(f"/api/sessions/{sid}", json={"title": "Renamed In Profile"})
        assert r.status == 200
        assert atlas.get_session(sid)["title"] == "Renamed In Profile"
        # The shared db must NOT have gained a row from the rename.
        assert adapter._session_db.get_session(sid) is None

        # Delete WITHOUT the agent header -> resolves + removes from the atlas db.
        rd = await cli.delete(f"/api/sessions/{sid}")
        assert rd.status == 200
        assert (await rd.json())["deleted"] is True
        assert atlas.get_session(sid) is None


# ---------------------------------------------------------------------------
# Delete purges BOTH dbs (the split-brain cleanup fix)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_purges_shared_and_profile_dbs(adapter, hermes_home):
    shared = adapter._session_db
    atlas = adapter._get_agent_profile_db("atlas")
    sid = "api_test_splitbrain"

    # Split-brain: metadata row in the shared db, turns in the profile db.
    shared.create_session(sid, "api_server")
    atlas.create_session(sid, "api_server")
    atlas.append_message(sid, role="user", content="hello atlas")
    assert shared.get_session(sid) is not None
    assert atlas.get_session(sid) is not None
    assert len(atlas.get_messages(sid)) == 1

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.delete(
            f"/api/sessions/{sid}", headers={"X-OpenComputer-Agent-Id": "atlas"}
        )
        assert resp.status == 200
        assert (await resp.json())["deleted"] is True

    # Purged from BOTH — no orphaned rows left in the profile db.
    assert shared.get_session(sid) is None
    assert atlas.get_session(sid) is None
    assert atlas.get_messages(sid) == []


@pytest.mark.asyncio
async def test_delete_clears_in_memory_artifact_caches(adapter, hermes_home):
    """Deleting a session drops its in-memory artifact descriptors so deleted
    sessions don't leak memory or resurface via _collect_session_artifacts."""
    sid = "api_artifact_leak"
    adapter._session_db.create_session(sid, "api_server")
    adapter._session_artifacts[sid] = [{"artifact_id": "art1"}]
    adapter._artifacts_by_id["art1"] = {"session": sid, "path": "/tmp/x"}
    adapter._artifacts_by_id["art_other"] = {"session": "other-session", "path": "/tmp/y"}

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        r = await cli.delete(f"/api/sessions/{sid}")
        assert r.status == 200

    assert sid not in adapter._session_artifacts
    assert "art1" not in adapter._artifacts_by_id
    assert "art_other" in adapter._artifacts_by_id  # unrelated session untouched


@pytest.mark.asyncio
async def test_delete_profile_only_session(adapter, hermes_home):
    """A session that only ever lived in the profile db is still deletable."""
    atlas = adapter._get_agent_profile_db("atlas")
    sid = "api_profile_only"
    atlas.create_session(sid, "api_server")
    atlas.append_message(sid, role="user", content="x")

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.delete(
            f"/api/sessions/{sid}", headers={"X-OpenComputer-Agent-Id": "atlas"}
        )
        assert resp.status == 200
        assert (await resp.json())["deleted"] is True
    assert atlas.get_session(sid) is None


@pytest.mark.asyncio
async def test_delete_shared_only_session_without_header(adapter, hermes_home):
    """Regression: a normal (non-agent) session still deletes via the shared db."""
    shared = adapter._session_db
    sid = "api_shared_only"
    shared.create_session(sid, "api_server")

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.delete(f"/api/sessions/{sid}")
        assert resp.status == 200
        assert (await resp.json())["deleted"] is True
    assert shared.get_session(sid) is None


@pytest.mark.asyncio
async def test_delete_missing_session_returns_404(adapter, hermes_home):
    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.delete(
            "/api/sessions/does_not_exist",
            headers={"X-OpenComputer-Agent-Id": "atlas"},
        )
        assert resp.status == 404


@pytest.mark.asyncio
async def test_delete_partial_failure_returns_500_not_false_success(adapter, hermes_home):
    """If a store that HELD the session fails to delete it (and still holds it),
    the handler must return 500 — never a false deleted:true, which would let
    the chat resurrect via _locate_session (dual-store half-delete)."""
    shared = adapter._session_db
    shared.create_session("api_halfdel", "api_server")

    def _boom(_sid):
        raise RuntimeError("simulated store delete failure")

    shared.delete_session = _boom  # type: ignore[assignment]

    app = _create_session_app(adapter)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.delete("/api/sessions/api_halfdel")
        assert resp.status == 500
        body = await resp.json()
        assert "partial" in str(body).lower()
    # The row was NOT reported gone and indeed still exists (needs retry).
    assert shared.get_session("api_halfdel") is not None
