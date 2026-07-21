"""Malformed/legacy stored route profiles must not crash webhook read paths.

A profile value written by an older version (or by hand) into
``webhook_subscriptions.json`` can fail today's strict profile validation.
The read/list paths — ``oc webhook list`` and ``GET /api/webhooks`` — must
degrade to a deterministic ``<invalid>`` marker for that route instead of
raising, must never echo the raw stored value, and must leave valid routes'
output byte-identical. Write paths (subscribe/create) stay strict.
"""

import json

import pytest
from argparse import Namespace

from hermes_cli.webhook import (
    _INVALID_PROFILE_MARKER,
    _load_subscriptions,
    _save_subscriptions,
    webhook_command,
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_cli.webhook._is_webhook_enabled", lambda: True)


def _store_route(name, route):
    subs = _load_subscriptions()
    subs[name] = route
    _save_subscriptions(subs)


def _base_route(**extra):
    route = {
        "description": "stored route",
        "events": [],
        "secret": "s3cr3t",
        "prompt": "",
        "skills": [],
        "deliver": "log",
        "created_at": "2026-07-21T00:00:00Z",
    }
    route.update(extra)
    return route


def _run_list(capsys):
    webhook_command(Namespace(webhook_action="list"))
    return capsys.readouterr().out


# ---------------------------------------------------------------------------
# CLI: oc webhook list
# ---------------------------------------------------------------------------


class TestCliListMalformedProfiles:
    def test_invalid_string_profile_does_not_crash(self, capsys):
        _store_route("hook", _base_route(profiles="Bad Name!"))
        out = _run_list(capsys)
        assert "hook" in out
        assert _INVALID_PROFILE_MARKER in out
        assert "Bad Name!" not in out

    def test_reserved_profile_name_does_not_crash(self, capsys):
        _store_route("hook", _base_route(profiles="hermes"))
        out = _run_list(capsys)
        assert "hook" in out
        assert _INVALID_PROFILE_MARKER in out
        assert "/p/hermes/" not in out

    def test_wrong_scalar_type_does_not_crash(self, capsys):
        _store_route("hook", _base_route(profiles=42))
        out = _run_list(capsys)
        assert "hook" in out
        assert _INVALID_PROFILE_MARKER in out
        assert "/p/42/" not in out

    def test_malformed_list_does_not_crash(self, capsys):
        _store_route("hook", _base_route(profiles=[42, None, {"nested": True}]))
        out = _run_list(capsys)
        assert "hook" in out
        assert _INVALID_PROFILE_MARKER in out

    def test_mixed_valid_invalid_list_keeps_valid(self, capsys):
        _store_route("hook", _base_route(profiles=["work", "Bad Name!"]))
        out = _run_list(capsys)
        assert "/p/work/webhooks/hook" in out
        assert _INVALID_PROFILE_MARKER in out
        assert "Bad Name!" not in out

    def test_malformed_route_does_not_hide_other_routes(self, capsys):
        _store_route("broken", _base_route(profiles="Bad Name!"))
        _store_route("healthy", _base_route(profiles=["work"]))
        out = _run_list(capsys)
        assert "broken" in out
        assert "healthy" in out
        assert "/p/work/webhooks/healthy" in out

    def test_raw_malformed_value_never_echoed(self, capsys):
        # Control chars / secret-looking content in a stored value must not
        # reach the terminal.
        hostile = "sk-LEAKED\x1b[31mEVIL"
        _store_route("hook", _base_route(profiles=[hostile]))
        out = _run_list(capsys)
        assert "sk-LEAKED" not in out
        assert "\x1b[31m" not in out
        assert _INVALID_PROFILE_MARKER in out

    def test_valid_legacy_singular_profile_unchanged(self, capsys):
        _store_route("hook", _base_route(profile="work"))
        out = _run_list(capsys)
        assert "Profile URL (work):" in out
        assert "/p/work/webhooks/hook" in out
        assert _INVALID_PROFILE_MARKER not in out

    def test_valid_plural_profiles_unchanged(self, capsys):
        _store_route("hook", _base_route(profiles=["work", "research"]))
        out = _run_list(capsys)
        assert "/p/work/webhooks/hook" in out
        assert "/p/research/webhooks/hook" in out
        assert _INVALID_PROFILE_MARKER not in out


# ---------------------------------------------------------------------------
# API: GET /api/webhooks
# ---------------------------------------------------------------------------


def _client():
    try:
        from starlette.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi/starlette not installed")
    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return client


class TestApiListMalformedProfiles:
    def test_invalid_string_profile_returns_200_with_marker(self):
        _store_route("hook", _base_route(profiles="Bad Name!"))
        r = _client().get("/api/webhooks")
        assert r.status_code == 200
        (sub,) = [s for s in r.json()["subscriptions"] if s["name"] == "hook"]
        assert _INVALID_PROFILE_MARKER in sub["profiles"]
        assert "Bad Name!" not in json.dumps(r.json())

    def test_reserved_and_wrong_type_return_200(self):
        _store_route("reserved", _base_route(profiles=["hermes"]))
        _store_route("scalar", _base_route(profiles=42))
        r = _client().get("/api/webhooks")
        assert r.status_code == 200
        by_name = {s["name"]: s for s in r.json()["subscriptions"]}
        assert _INVALID_PROFILE_MARKER in by_name["reserved"]["profiles"]
        assert _INVALID_PROFILE_MARKER in by_name["scalar"]["profiles"]
        assert by_name["reserved"]["profile_urls"] == []
        assert by_name["scalar"]["profile_urls"] == []

    def test_mixed_list_keeps_valid_profile_and_url(self):
        _store_route("hook", _base_route(profiles=["work", "Bad Name!"]))
        r = _client().get("/api/webhooks")
        assert r.status_code == 200
        (sub,) = [s for s in r.json()["subscriptions"] if s["name"] == "hook"]
        assert "work" in sub["profiles"]
        assert _INVALID_PROFILE_MARKER in sub["profiles"]
        # URLs are only generated for valid profiles — never for the marker.
        assert [u for u in sub["profile_urls"] if "/p/work/" in u]
        assert not [u for u in sub["profile_urls"] if _INVALID_PROFILE_MARKER in u]

    def test_malformed_route_does_not_break_listing_of_others(self):
        _store_route("broken", _base_route(profiles={"weird": "shape"}))
        _store_route("healthy", _base_route(profiles=["work"]))
        r = _client().get("/api/webhooks")
        assert r.status_code == 200
        by_name = {s["name"]: s for s in r.json()["subscriptions"]}
        assert by_name["healthy"]["profiles"] == ["work"]
        assert _INVALID_PROFILE_MARKER in by_name["broken"]["profiles"]

    def test_valid_legacy_and_plural_output_preserved(self):
        _store_route("legacy", _base_route(profile="work"))
        _store_route("plural", _base_route(profiles=["work", "research"]))
        r = _client().get("/api/webhooks")
        assert r.status_code == 200
        by_name = {s["name"]: s for s in r.json()["subscriptions"]}
        assert by_name["legacy"]["profiles"] == ["work"]
        assert by_name["legacy"]["profile_urls"] == [
            f"{r.json()['base_url']}/p/work/webhooks/legacy"
        ]
        assert by_name["plural"]["profiles"] == ["work", "research"]
        assert len(by_name["plural"]["profile_urls"]) == 2
