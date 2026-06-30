"""API-server profile skill-binding.

The chat path (streaming and non-streaming) funnels through
``APIServerAdapter._run_agent``. The wrapper runs the turn inside
``_profile_runtime_scope`` ONLY for opt-in profiles (``security``), binding that
profile's full skill membrane (its config.yaml skills.allow / external_dirs /
bundles, skills/, SOUL.md, .env). Every other slug — including the default agent
and other persona cards — is forwarded unchanged.
"""
import asyncio
import contextlib

import pytest

from gateway.platforms.api_server import APIServerAdapter


def _adapter():
    # _maybe_profile_home / _run_agent use no instance state, so bypass __init__.
    return APIServerAdapter.__new__(APIServerAdapter)


def test_maybe_profile_home_security_resolves(tmp_path, monkeypatch):
    sec = tmp_path / "profiles" / "security"
    sec.mkdir(parents=True)
    (sec / "config.yaml").write_text("skills:\n  allow: [cybersecurity]\n")
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    assert _adapter()._maybe_profile_home("security") == sec


@pytest.mark.parametrize("slug", [None, "", "finance", "default", "../etc", 123])
def test_maybe_profile_home_rejects_non_optin(slug, tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    assert _adapter()._maybe_profile_home(slug) is None


def test_maybe_profile_home_missing_config_returns_none(tmp_path, monkeypatch):
    (tmp_path / "profiles" / "security").mkdir(parents=True)  # no config.yaml
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    assert _adapter()._maybe_profile_home("security") is None


def test_run_agent_binds_security_in_profile_scope(tmp_path, monkeypatch):
    a = _adapter()
    entered = {}

    @contextlib.contextmanager
    def fake_scope(home):
        entered["home"] = home
        yield

    monkeypatch.setattr("gateway.run._profile_runtime_scope", fake_scope)
    monkeypatch.setattr(
        a, "_maybe_profile_home",
        lambda slug: (tmp_path / "p") if slug == "security" else None,
    )

    async def fake_impl(*args, **kwargs):
        return {"slug": kwargs.get("agent_id_slug"), "scoped": "home" in entered}

    monkeypatch.setattr(a, "_run_agent_impl", fake_impl)

    res = asyncio.run(
        a._run_agent(user_message="x", conversation_history=[], agent_id_slug="security")
    )
    assert res["scoped"] is True
    assert entered["home"] == tmp_path / "p"


def test_run_agent_default_path_is_unscoped(tmp_path, monkeypatch):
    a = _adapter()
    entered = {}

    @contextlib.contextmanager
    def fake_scope(home):
        entered["home"] = home
        yield

    monkeypatch.setattr("gateway.run._profile_runtime_scope", fake_scope)
    monkeypatch.setattr(a, "_maybe_profile_home", lambda slug: None)

    async def fake_impl(*args, **kwargs):
        return {"slug": kwargs.get("agent_id_slug"), "scoped": "home" in entered}

    monkeypatch.setattr(a, "_run_agent_impl", fake_impl)

    res = asyncio.run(
        a._run_agent(user_message="x", conversation_history=[], agent_id_slug="finance")
    )
    assert res["scoped"] is False
    assert "home" not in entered
