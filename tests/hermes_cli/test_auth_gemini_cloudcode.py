"""Regression for the google-gemini-cli runtime-credential resolver.

``resolve_gemini_oauth_runtime_credentials`` referenced
``DEFAULT_GEMINI_CLOUDCODE_BASE_URL`` which was never defined in hermes_cli/auth.py,
so any call raised ``NameError`` (a pre-existing dead-on-arrival bug that predates
the 2026-07 upstream fork sync). The constant is now defined with the value the
adapter's ``MARKER_BASE_URL`` and upstream's historical constant both use
(``cloudcode-pa://google``). These tests pin that the function resolves without a
NameError and threads that base_url through.
"""

import sys
import types

import pytest


@pytest.fixture()
def _stub_google_oauth(monkeypatch):
    """Stub agent.google_oauth so the resolver runs without real credentials."""
    mod = types.ModuleType("agent.google_oauth")

    class GoogleOAuthError(Exception):
        def __init__(self, message, code=None):
            super().__init__(message)
            self.code = code

    class _Creds:
        expires_ms = 123
        email = "user@example.com"
        project_id = "proj-1"

    mod.GoogleOAuthError = GoogleOAuthError
    mod._credentials_path = lambda: "/tmp/gemini_creds.json"
    mod.get_valid_access_token = lambda force_refresh=False: "access-token-xyz"
    mod.load_credentials = lambda: _Creds()
    monkeypatch.setitem(sys.modules, "agent.google_oauth", mod)
    return mod


def test_constant_matches_adapter_marker():
    from hermes_cli.auth import DEFAULT_GEMINI_CLOUDCODE_BASE_URL

    assert DEFAULT_GEMINI_CLOUDCODE_BASE_URL == "cloudcode-pa://google"


def test_resolve_gemini_oauth_runtime_credentials_no_name_error(_stub_google_oauth):
    from hermes_cli.auth import resolve_gemini_oauth_runtime_credentials

    creds = resolve_gemini_oauth_runtime_credentials()
    assert creds["provider"] == "google-gemini-cli"
    assert creds["base_url"] == "cloudcode-pa://google"
    assert creds["api_key"] == "access-token-xyz"
    assert creds["source"] == "google-oauth"
    assert creds["email"] == "user@example.com"
    assert creds["project_id"] == "proj-1"
