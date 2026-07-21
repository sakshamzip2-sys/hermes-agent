"""Phase 1: HTTP-inbound /p/<profile>/ routing for the webhook adapter."""
import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, build_session_key


class TestSessionSourceProfileField:
    def test_profile_roundtrips(self):
        s = SessionSource(
            platform=Platform.WEBHOOK if hasattr(Platform, "WEBHOOK") else Platform.TELEGRAM,
            chat_id="c1",
            chat_type="webhook",
            profile="coder",
        )
        restored = SessionSource.from_dict(s.to_dict())
        assert restored.profile == "coder"

    def test_profile_absent_not_serialized(self):
        s = SessionSource(platform=Platform.TELEGRAM, chat_id="c1", chat_type="dm")
        assert "profile" not in s.to_dict()

    def test_source_profile_drives_session_key_namespace(self):
        s = SessionSource(platform=Platform.TELEGRAM, chat_id="99", chat_type="dm")
        # build_session_key takes profile explicitly; the adapter passes
        # source.profile through. Verify the namespace follows it.
        assert build_session_key(s, profile="coder") == "agent:coder:telegram:dm:99"


class TestWebhookProfileResolution:
    """_resolve_request_profile validates the /p/<profile>/ prefix."""

    def _adapter(self, multiplex: bool, served=("default", "coder")):
        from gateway.platforms.webhook import WebhookAdapter, _PROFILE_REJECTED

        class _FakeReq:
            def __init__(self, profile):
                self.match_info = {"profile": profile} if profile is not None else {}

        cfg = GatewayConfig(multiplex_profiles=multiplex)

        class _Runner:
            config = cfg

        # Construct minimally; we only call _resolve_request_profile.
        adapter = WebhookAdapter.__new__(WebhookAdapter)
        adapter.gateway_runner = _Runner()
        return adapter, _FakeReq, _PROFILE_REJECTED, served

    def test_no_prefix_returns_none(self):
        adapter, Req, _REJ, _ = self._adapter(multiplex=True)
        assert adapter._resolve_request_profile(Req(None)) is None

    def test_prefix_ignored_when_multiplex_off(self):
        adapter, Req, _REJ, _ = self._adapter(multiplex=False)
        # Even a bogus profile is ignored (not 404'd) when multiplexing is off.
        assert adapter._resolve_request_profile(Req("anything")) is None

    def test_known_profile_accepted(self, monkeypatch):
        adapter, Req, _REJ, served = self._adapter(multiplex=True)
        monkeypatch.setattr(
            "hermes_cli.profiles.profiles_to_serve",
            lambda multiplex: [(n, None) for n in served],
        )
        assert adapter._resolve_request_profile(Req("coder")) == "coder"

    def test_unknown_profile_rejected(self, monkeypatch):
        adapter, Req, REJ, served = self._adapter(multiplex=True)
        monkeypatch.setattr(
            "hermes_cli.profiles.profiles_to_serve",
            lambda multiplex: [(n, None) for n in served],
        )
        assert adapter._resolve_request_profile(Req("ghost")) is REJ


class TestWebhookRouteProfileEntitlement:
    """A route secret must not grant access to an arbitrary served profile.

    ``_resolve_request_profile`` only answers "does this gateway serve that
    profile"; the route table is global (loaded from the default profile's
    home). Without a route->profile entitlement check, any caller holding one
    route's HMAC secret could steer its event into any other served profile's
    isolated DB, credentials and config.
    """

    @staticmethod
    def _allows(route_config, profile):
        from gateway.platforms.webhook import WebhookAdapter

        return WebhookAdapter._route_allows_profile(route_config, profile)

    def test_undeclared_route_cannot_reach_a_prefixed_profile(self):
        # The cross-tenant vector: a plain route + /p/<other>/ prefix.
        assert self._allows({"secret": "s"}, "coder") is False

    def test_declared_profile_cannot_fall_back_to_default(self):
        assert self._allows({"profiles": ["coder"]}, None) is False

    def test_default_declaration_allows_unprefixed_route(self):
        assert self._allows({"profiles": ["default", "coder"]}, None) is True

    def test_undeclared_route_keeps_legacy_default_behavior(self):
        assert self._allows({"secret": "s"}, None) is True

    def test_route_reaches_only_its_declared_profile(self):
        route = {"secret": "s", "profile": "coder"}
        assert self._allows(route, "coder") is True
        assert self._allows(route, "default") is False

    def test_route_may_declare_several_profiles(self):
        route = {"secret": "s", "profiles": ["coder", "research"]}
        assert self._allows(route, "coder") is True
        assert self._allows(route, "research") is True
        assert self._allows(route, "finance") is False

    def test_surrounding_whitespace_is_tolerated(self):
        assert self._allows({"profile": " coder "}, "coder") is True

    def test_legacy_mixed_case_profile_is_canonicalized(self):
        assert self._allows({"profile": "Coder"}, "coder") is True
        assert self._allows({"profiles": ["Research", "Coder"]}, "coder") is True

    def test_invalid_or_reserved_profile_declarations_fail_closed(self):
        for declared in ("Bad Name!", "hermes", ["Bad Name!"], ["hermes"]):
            assert self._allows({"profiles": declared}, "coder") is False

    def test_unexpected_declaration_types_fail_closed(self):
        for declared in (7, {"coder": True}, None, [7], [None]):
            assert self._allows({"profiles": declared}, "coder") is False
