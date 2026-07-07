import importlib.util
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT / "scripts" / "eng_subscribe_operator_channel.py"


def load_script():
    spec = importlib.util.spec_from_file_location("eng_subscribe_operator_channel_for_tests", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_resolves_explicit_chat_id_before_env(monkeypatch):
    mod = load_script()
    monkeypatch.setenv("SLACK_DEV_CHANNEL", "C_DEV")

    chat_id, source = mod._resolve_channel("slack", "C_EXPLICIT")

    assert chat_id == "C_EXPLICIT"
    assert source == "--chat-id"


def test_resolves_slack_dev_channel_before_home(monkeypatch):
    mod = load_script()
    monkeypatch.setenv("SLACK_HOME_CHANNEL", "C_HOME")
    monkeypatch.setenv("SLACK_DEV_CHANNEL", "C_DEV")

    chat_id, source = mod._resolve_channel("slack", None)

    assert chat_id == "C_DEV"
    assert source == "SLACK_DEV_CHANNEL"


def test_subscribe_adds_all_current_tasks(tmp_path, monkeypatch):
    mod = load_script()
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    from hermes_cli import kanban_db as kb

    with kb.connect_closing(board="eng-test") as conn:
        first = kb.create_task(conn, title="plan", assignee="engineering")
        second = kb.create_task(conn, title="build", assignee="engineering")
        archived = kb.create_task(conn, title="old", assignee="engineering")
        assert kb.archive_task(conn, archived)

    rc = mod.subscribe(
        board="eng-test",
        platform="slack",
        chat_id="C_DEV",
        task_ids=[],
        notifier_profile="main",
    )

    assert rc == 0
    with kb.connect_closing(board="eng-test") as conn:
        rows = kb.list_notify_subs(conn)
    assert {(row["task_id"], row["platform"], row["chat_id"]) for row in rows} == {
        (first, "slack", "C_DEV"),
        (second, "slack", "C_DEV"),
    }


def test_script_does_not_print_chat_id_literal():
    text = SCRIPT_PATH.read_text(encoding="utf-8")

    assert "chat_id}" not in text
    assert "chat_id!r" not in text
    assert "to {platform}:{chat_id}" not in text
