"""`factory setup-executor` — one-time setup of the executor Unix account."""
from __future__ import annotations

import argparse

from ..common import _print_json


def cmd_setup_executor(args: argparse.Namespace) -> int:
    """Одноразовая настройка отдельного Unix-пользователя исполнителя."""
    import os

    from ...errors import FactoryError
    from ...runtime.isolation import setup_executor_user

    try:
        import pwd
    except ImportError as exc:
        raise FactoryError("setup-executor requires a POSIX environment") from exc

    try:
        operator = pwd.getpwuid(os.getuid()).pw_name
    except (OSError, KeyError) as exc:
        raise FactoryError(f"cannot resolve current Unix operator user for uid {os.getuid()}") from exc
    result = setup_executor_user(args.user, operator)
    if args.json:
        _print_json(result)
    else:
        print(f"SETUP OK: пользователь {result['user']} (uid {result['uid']})")
        for action in result["actions"]:
            print(f"- {action}")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "setup-executor",
        help="one-time setup for running the executor as a separate Unix user (polkit rule, user, ACLs)",
    )
    parser.add_argument("--user", default="factory-executor", help="executor account name")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=cmd_setup_executor)
