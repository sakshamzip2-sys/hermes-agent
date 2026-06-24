"""Integration tests for the gateway auto-route glue (_maybe_auto_route).

These prove the wiring between the router brain (gateway.agent_router) and the
per-chat persona mechanism, with the LLM call stubbed out:

* enabled + confident specialist -> returns (slug, dir, note) and persists a
  user-scoped sticky binding so follow-ups continue as that agent
* disabled / classifier-chose-main / unknown-agent / any exception -> falls open
  to the default agent (None, None, None)
* per-user "already decided" cache: a user is classified at most once per
  conversation, but each user in a shared channel is evaluated independently

_maybe_auto_route only uses lazily-created instance state, so we drive it on an
``__new__`` instance and monkeypatch its module-level collaborators.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import gateway.run as gateway_run
from gateway import agent_router as ar
from gateway import persona_bindings as pb
from gateway.config import Platform
from gateway.session import SessionSource


def _runner():
    return gateway_run.GatewayRunner.__new__(gateway_run.GatewayRunner)


def _event(text):
    return SimpleNamespace(text=text)


def _slack_source(chat_id="C123", user_id="U1"):
    return SessionSource(
        platform=Platform.SLACK,
        chat_id=chat_id,
        chat_type="channel",
        user_id=user_id,
    )


def _patch_decision(monkeypatch, decision):
    async def _fake_route_message(text, platform, *, config, **kwargs):
        return decision

    monkeypatch.setattr(ar, "route_message", _fake_route_message)


def _enable(monkeypatch, **overrides):
    cfg = {"personas": {"auto_route": {"enabled": True, "platforms": ["slack"], **overrides}}}
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: cfg)
    return cfg


@pytest.mark.asyncio
async def test_routes_confident_specialist_and_returns_note(monkeypatch):
    _enable(monkeypatch)
    _patch_decision(monkeypatch, ar.RouteDecision("finance", 0.9, "dcf", "llm"))
    monkeypatch.setattr(pb, "agent_exists", lambda slug: True)
    bound = {}
    monkeypatch.setattr(
        pb, "set_bound_slug",
        lambda src, slug, **kw: bound.update(slug=slug, scope=kw.get("scope")) or True,
    )

    slug, profile_dir, note = await _runner()._maybe_auto_route(
        _slack_source(), _event("Build a DCF model for Apple"),
    )
    assert slug == "finance"
    assert profile_dir is not None and str(profile_dir).endswith("agent-profiles/finance")
    assert note and "finance" in note and "/agent off" in note
    # Sticky binding persisted, and user-scoped so it can't leak across users.
    assert bound == {"slug": "finance", "scope": "user"}


@pytest.mark.asyncio
async def test_disabled_returns_main(monkeypatch):
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {})
    called = {"n": 0}

    async def _should_not_run(*a, **k):
        called["n"] += 1
        return ar.RouteDecision("finance", 1.0)

    monkeypatch.setattr(ar, "route_message", _should_not_run)
    slug, profile_dir, note = await _runner()._maybe_auto_route(
        _slack_source(), _event("value this"),
    )
    assert (slug, profile_dir, note) == (None, None, None)
    assert called["n"] == 0  # classifier never consulted when disabled


@pytest.mark.asyncio
async def test_sticky_skips_when_user_already_decided(monkeypatch):
    """A user is classified at most once per conversation: the second call for the
    same user-chat does not re-run the classifier."""
    _enable(monkeypatch)  # sticky defaults True
    called = {"n": 0}

    async def _count(*a, **k):
        called["n"] += 1
        return ar.RouteDecision(None, 0.2, "general", "llm")  # stays main (no binding)

    monkeypatch.setattr(ar, "route_message", _count)
    runner = _runner()
    src = _slack_source()
    await runner._maybe_auto_route(src, _event("hello there friends"))
    await runner._maybe_auto_route(src, _event("another general message"))
    assert called["n"] == 1  # second turn short-circuited by the decided cache


@pytest.mark.asyncio
async def test_each_user_evaluated_independently_in_shared_channel(monkeypatch):
    """Two users in the same channel each get their own routing decision."""
    _enable(monkeypatch)
    called = {"n": 0}

    async def _count(*a, **k):
        called["n"] += 1
        return ar.RouteDecision(None, 0.2, "general", "llm")

    monkeypatch.setattr(ar, "route_message", _count)
    runner = _runner()
    await runner._maybe_auto_route(_slack_source(chat_id="C", user_id="U_a"), _event("a question here"))
    await runner._maybe_auto_route(_slack_source(chat_id="C", user_id="U_b"), _event("b question here"))
    assert called["n"] == 2  # both users classified despite the shared channel


@pytest.mark.asyncio
async def test_non_sticky_routes_every_turn_without_binding(monkeypatch):
    _enable(monkeypatch, sticky=False)
    _patch_decision(monkeypatch, ar.RouteDecision("legal", 0.85, "nda", "llm"))
    monkeypatch.setattr(pb, "agent_exists", lambda slug: True)
    bind_calls = {"n": 0}
    monkeypatch.setattr(pb, "set_bound_slug", lambda *a, **k: bind_calls.update(n=bind_calls["n"] + 1))

    slug, _, _ = await _runner()._maybe_auto_route(_slack_source(), _event("Draft an NDA"))
    assert slug == "legal"
    assert bind_calls["n"] == 0  # non-sticky never persists a binding


@pytest.mark.asyncio
async def test_classifier_chose_main_is_no_route(monkeypatch):
    _enable(monkeypatch)
    _patch_decision(monkeypatch, ar.RouteDecision(None, 0.2, "general", "llm"))
    slug, profile_dir, note = await _runner()._maybe_auto_route(
        _slack_source(), _event("what's the weather like"),
    )
    assert (slug, profile_dir, note) == (None, None, None)


@pytest.mark.asyncio
async def test_unknown_agent_is_no_route(monkeypatch):
    _enable(monkeypatch)
    _patch_decision(monkeypatch, ar.RouteDecision("astrology", 0.99, "x", "llm"))
    monkeypatch.setattr(pb, "agent_exists", lambda slug: False)
    slug, _, _ = await _runner()._maybe_auto_route(
        _slack_source(), _event("read my stars"),
    )
    assert slug is None


@pytest.mark.asyncio
async def test_announce_off_returns_no_note(monkeypatch):
    _enable(monkeypatch, announce=False)
    _patch_decision(monkeypatch, ar.RouteDecision("finance", 0.9, "dcf", "llm"))
    monkeypatch.setattr(pb, "agent_exists", lambda slug: True)
    monkeypatch.setattr(pb, "set_bound_slug", lambda *a, **k: True)
    slug, _, note = await _runner()._maybe_auto_route(
        _slack_source(), _event("Build a DCF model"),
    )
    assert slug == "finance"
    assert note is None


@pytest.mark.asyncio
async def test_router_exception_falls_open_to_main(monkeypatch):
    _enable(monkeypatch)

    async def _boom(*a, **k):
        raise RuntimeError("classifier exploded")

    monkeypatch.setattr(ar, "route_message", _boom)
    slug, profile_dir, note = await _runner()._maybe_auto_route(
        _slack_source(), _event("Build a DCF model"),
    )
    assert (slug, profile_dir, note) == (None, None, None)


@pytest.mark.asyncio
async def test_sticky_binding_persists_end_to_end(monkeypatch):
    """Real binding store (temp HERMES_HOME): after routing, the chat is bound,
    so the next turn resolves to the specialist with no further classifier call."""
    _enable(monkeypatch)
    _patch_decision(monkeypatch, ar.RouteDecision("finance", 0.9, "dcf", "llm"))
    # agent_exists + set_bound_slug NOT mocked -> exercise the real catalog + store.
    source = _slack_source(chat_id="C-real")
    assert pb.get_bound_slug(source) is None

    slug, _, _ = await _runner()._maybe_auto_route(
        source, _event("Build a DCF model for Apple"),
    )
    assert slug == "finance"
    # The binding is now persisted; the next turn resolves it without routing.
    assert pb.get_bound_slug(source) == "finance"


@pytest.mark.asyncio
async def test_sticky_binding_does_not_leak_across_users(monkeypatch):
    """SECURITY: User A's auto-routed sticky binding must NOT apply to User B in
    the same Slack channel. Uses the real binding store (user-scoped keys)."""
    _enable(monkeypatch)
    _patch_decision(monkeypatch, ar.RouteDecision("finance", 0.9, "dcf", "llm"))
    user_a = SessionSource(platform=Platform.SLACK, chat_id="C-shared", chat_type="channel", user_id="U_alice")
    user_b = SessionSource(platform=Platform.SLACK, chat_id="C-shared", chat_type="channel", user_id="U_bob")

    slug, _, _ = await _runner()._maybe_auto_route(user_a, _event("Build a DCF model"))
    assert slug == "finance"
    # User A is bound (user-scoped); User B in the SAME channel is NOT.
    assert pb.get_bound_slug(user_a) == "finance"
    assert pb.get_bound_slug(user_b) is None
