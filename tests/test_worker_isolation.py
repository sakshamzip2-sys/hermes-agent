"""Worker OS-isolation: the privilege-drop mechanism for the agent factory (ADR-0002 Gate 1).

The dispatcher (running as root on a VM) can spawn an UNTRUSTED stage worker under a
low-privilege uid so it cannot read another profile's .env / the ops production creds.
These tests lock the resolution logic (`_worker_privilege_drop`) since actually setuid-ing
a child requires root + a second account (exercised on the VM, not in CI).
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from hermes_cli import kanban_db as kb  # noqa: E402


def test_unmapped_profile_returns_none_default_behavior():
    """Default (no worker_uid_map, or profile not in it) => no drop, unchanged spawn."""
    assert kb._worker_privilege_drop("engineering", kanban_cfg={}) is None
    assert kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": {}}) is None
    assert kb._worker_privilege_drop(
        "engineering-ops", kanban_cfg={"worker_uid_map": {"engineering": "ocworker"}}
    ) is None  # ops is trusted, not mapped


def test_mapped_profile_as_root_resolves_uid():
    """A mapped profile, dispatcher as root, resolves the target user's (uid, gid)."""
    cfg = {"worker_uid_map": {"engineering": "ocworker"}}
    fake_pw = SimpleNamespace(pw_uid=2000, pw_gid=2000, pw_name="ocworker")
    with mock.patch.object(kb.os, "geteuid", return_value=0), \
         mock.patch("pwd.getpwnam", return_value=fake_pw):
        got = kb._worker_privilege_drop("engineering", kanban_cfg=cfg)
    assert got == (2000, 2000, "ocworker")


def test_mapped_profile_missing_user_fails_closed():
    """A mapped-but-nonexistent user must RAISE (fail closed) — never silently spawn the
    untrusted worker as root, which would defeat the isolation the operator asked for."""
    cfg = {"worker_uid_map": {"engineering": "ghost"}}
    with mock.patch.object(kb.os, "geteuid", return_value=0), \
         mock.patch("pwd.getpwnam", side_effect=KeyError("ghost")):
        with pytest.raises(RuntimeError, match="does not exist"):
            kb._worker_privilege_drop("engineering", kanban_cfg=cfg)


def test_mapped_profile_non_root_returns_none_with_warning():
    """A non-root dispatcher (dev/test) structurally cannot drop; returns None (no drop),
    not a crash — isolation is a VM/root property."""
    cfg = {"worker_uid_map": {"engineering": "ocworker"}}
    with mock.patch.object(kb.os, "geteuid", return_value=1000):
        assert kb._worker_privilege_drop("engineering", kanban_cfg=cfg) is None


def test_empty_or_malformed_map_is_safe():
    for bad in (None, [], "ocworker", {"engineering": ""}, {"engineering": None}):
        assert kb._worker_privilege_drop("engineering", kanban_cfg={"worker_uid_map": bad}) is None
