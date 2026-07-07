#!/usr/bin/env python3
"""Subscribe engineering kanban cards to the configured operator channel.

The engineering pipeline uses Kanban as the execution queue. Human-visible wakeups
for blocked/gave_up/timed_out/crashed cards are delivered through kanban
notification subscriptions. This helper makes that wiring concrete for live hosts:
it resolves a Slack development channel (or an explicit operator channel) from the
Hermes env and subscribes every current card on a board.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


CHANNEL_ENV_BY_PLATFORM = {
    "slack": (
        "ENG_OPERATOR_CHAT_ID",
        "SLACK_DEV_CHANNEL",
        "SLACK_ENGINEERING_CHANNEL",
        "OPENCOMPUTER_DEV_SLACK_CHANNEL",
        "SLACK_HOME_CHANNEL",
    ),
    "telegram": ("ENG_OPERATOR_CHAT_ID", "TELEGRAM_HOME_CHANNEL"),
    "discord": ("ENG_OPERATOR_CHAT_ID", "DISCORD_HOME_CHANNEL"),
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _load_env(hermes_home: str | None) -> None:
    if str(_repo_root()) not in sys.path:
        sys.path.insert(0, str(_repo_root()))
    from hermes_cli.env_loader import load_hermes_dotenv

    load_hermes_dotenv(hermes_home=hermes_home)


def _resolve_channel(platform: str, explicit_chat_id: str | None) -> tuple[str, str]:
    platform = platform.strip().lower()
    if explicit_chat_id:
        return explicit_chat_id, "--chat-id"
    for key in CHANNEL_ENV_BY_PLATFORM.get(platform, ("ENG_OPERATOR_CHAT_ID",)):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value, key
    keys = ", ".join(CHANNEL_ENV_BY_PLATFORM.get(platform, ("ENG_OPERATOR_CHAT_ID",)))
    raise SystemExit(
        f"no operator chat id configured for platform {platform!r}; set one of: {keys}"
    )


def _task_ids(board: str, include_archived: bool, explicit: list[str]) -> list[str]:
    if explicit:
        return list(dict.fromkeys(explicit))

    from hermes_cli import kanban_db as kb

    with kb.connect_closing(board=board) as conn:
        tasks = kb.list_tasks(conn, include_archived=include_archived)
    return [task.id for task in tasks]


def subscribe(
    *,
    board: str,
    platform: str,
    chat_id: str,
    task_ids: list[str],
    notifier_profile: str,
    include_archived: bool = False,
    thread_id: str | None = None,
) -> int:
    from hermes_cli import kanban_db as kb

    ids = _task_ids(board, include_archived, task_ids)
    if not ids:
        print(f"eng_subscribe_operator_channel: no tasks found on board {board!r}")
        return 2
    with kb.connect_closing(board=board) as conn:
        for task_id in ids:
            if kb.get_task(conn, task_id) is None:
                print(
                    f"eng_subscribe_operator_channel: no such task {task_id!r} on board {board!r}",
                    file=sys.stderr,
                )
                return 1
            kb.add_notify_sub(
                conn,
                task_id=task_id,
                platform=platform,
                chat_id=chat_id,
                thread_id=thread_id,
                notifier_profile=notifier_profile,
            )
    print(
        f"eng_subscribe_operator_channel: subscribed {len(ids)} task(s) on board "
        f"{board!r} to {platform} via {notifier_profile}."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", default=os.environ.get("HERMES_KANBAN_BOARD", "default"))
    parser.add_argument("--platform", default=os.environ.get("ENG_OPERATOR_PLATFORM", "slack"))
    parser.add_argument("--chat-id", default=None)
    parser.add_argument("--thread-id", default=os.environ.get("ENG_OPERATOR_THREAD_ID") or None)
    parser.add_argument(
        "--notifier-profile",
        default=os.environ.get("ENG_OPERATOR_NOTIFIER_PROFILE", "main"),
    )
    parser.add_argument("--hermes-home", default=os.environ.get("HERMES_HOME"))
    parser.add_argument("--task-id", action="append", default=[])
    parser.add_argument("--include-archived", action="store_true")
    args = parser.parse_args(argv)

    _load_env(args.hermes_home)
    platform = args.platform.strip().lower()
    chat_id, source = _resolve_channel(platform, args.chat_id)
    rc = subscribe(
        board=args.board,
        platform=platform,
        chat_id=chat_id,
        task_ids=args.task_id,
        notifier_profile=args.notifier_profile,
        include_archived=args.include_archived,
        thread_id=args.thread_id,
    )
    if rc == 0:
        print(f"eng_subscribe_operator_channel: channel source={source}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
