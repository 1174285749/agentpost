"""Command line interface for agentbus."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional

from . import __version__
from .mailbox import AgentbusError, Letter, Mailbox
from .notify import Notifier, NotifyOptions, queue_notification
from .watchdog import watch as watch_loop


def resolve_root(value: Optional[str]) -> Path:
    if value:
        return Path(value).expanduser().resolve()
    env_root = os.environ.get("AGENTBUS_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    current = Path.cwd().resolve()
    for candidate in (current,) + tuple(current.parents):
        if (candidate / "agentbus.json").exists():
            return candidate
    return current


def add_root_argument(parser: argparse.ArgumentParser, suppress_default: bool = False) -> None:
    kwargs = {
        "help": "mailbox root (default: AGENTBUS_ROOT, nearest parent with agentbus.json, or current directory)"
    }
    if suppress_default:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--root", **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentbus",
        description="Filesystem mailboxes and wake-up notifications for persistent agent sessions.",
    )
    parser.add_argument("--version", action="version", version="agentbus " + __version__)
    add_root_argument(parser)
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init", help="initialize a mailbox root")
    add_root_argument(init, suppress_default=True)
    init.add_argument("path", nargs="?", help="root to initialize (default: resolved root)")
    init.add_argument("--role", dest="roles", action="append", default=[], help="role to create; repeatable")
    init.add_argument("--roles", dest="role_list", nargs="+", default=[], help="roles to create")
    init.set_defaults(func=cmd_init)

    send = subparsers.add_parser("send", help="write a letter and queue a wake-up notification")
    add_root_argument(send, suppress_default=True)
    send.add_argument("--to", required=True, help="recipient role")
    send.add_argument("--from", dest="sender", required=True, help="sender name or role")
    send.add_argument("--type", default="message", help="letter type (default: message)")
    send.add_argument("--subject", required=True, help="one-line subject")
    body = send.add_mutually_exclusive_group()
    body.add_argument("--body", help="markdown body text")
    body.add_argument("--body-file", help="read markdown body from a file, or '-' for stdin")
    send.add_argument("--in-reply-to", default="", help="numeric id of the letter being answered")
    send.add_argument("--no-notify", action="store_true", help="write only; do not queue a wake-up")
    send.set_defaults(func=cmd_send)

    list_cmd = subparsers.add_parser("list", help="list letters")
    add_root_argument(list_cmd, suppress_default=True)
    list_cmd.add_argument("role", nargs="?", help="only list this recipient role")
    list_cmd.add_argument("--status", choices=("open", "done", "all"), default="open", help="status filter")
    list_cmd.add_argument("--json", action="store_true", help="emit JSON")
    list_cmd.set_defaults(func=cmd_list)

    read = subparsers.add_parser("read", help="print a complete letter by numeric id or filename stem")
    add_root_argument(read, suppress_default=True)
    read.add_argument("message_id")
    read.set_defaults(func=cmd_read)

    archive = subparsers.add_parser("archive", help="mark a letter done and move it to archive")
    add_root_argument(archive, suppress_default=True)
    archive.add_argument("message_id")
    archive.set_defaults(func=cmd_archive)

    wait = subparsers.add_parser("wait", help="bounded wait for open mail in a role inbox")
    add_root_argument(wait, suppress_default=True)
    wait.add_argument("role")
    wait.add_argument("--timeout", type=float, default=1800.0, help="seconds before exit 4 (default: 1800)")
    wait.add_argument("--interval", type=float, default=5.0, help="poll interval seconds (default: 5)")
    wait.set_defaults(func=cmd_wait)

    notify = subparsers.add_parser("notify", help="notify one role synchronously")
    add_root_argument(notify, suppress_default=True)
    notify.add_argument("role")
    notify.add_argument("--max-attempts", type=int, default=10, help="attempts per process model (default: 10)")
    notify.add_argument("--retry-delay", type=float, default=60.0, help="seconds between transient retries")
    notify.add_argument("--lock-attempts", type=int, default=3, help="extra session-lock checks before giving up")
    notify.add_argument("--lock-retry-delay", type=float, default=60.0, help="seconds between session-lock checks")
    notify.set_defaults(func=cmd_notify)

    watch = subparsers.add_parser("watch", help="scan mailboxes and queue missed wake-ups")
    add_root_argument(watch, suppress_default=True)
    watch.add_argument("--once", action="store_true", help="scan once and exit (suitable for launchd StartInterval)")
    watch.add_argument("--interval", type=float, default=120.0, help="continuous scan interval seconds (default: 120)")
    watch.set_defaults(func=cmd_watch)
    return parser


def cmd_init(args: argparse.Namespace) -> int:
    explicit = Path(args.path).expanduser().resolve() if args.path else None
    root = explicit or resolve_root(args.root)
    if explicit and args.root and explicit != resolve_root(args.root):
        raise AgentbusError("init path and --root disagree")
    roles: List[str] = []
    roles.extend(args.roles or [])
    roles.extend(args.role_list or [])
    mailbox = Mailbox(root)
    mailbox.init(roles)
    print("initialized %s" % mailbox.root)
    print("config %s" % mailbox.config_path)
    if roles:
        print("roles %s" % ",".join(sorted(set(roles))))
    return 0


def read_body(args: argparse.Namespace) -> str:
    if args.body is not None:
        return args.body
    if args.body_file:
        if args.body_file == "-":
            return sys.stdin.read()
        return Path(args.body_file).expanduser().read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def cmd_send(args: argparse.Namespace) -> int:
    mailbox = Mailbox(resolve_root(args.root))
    letter = mailbox.send(
        to=args.to,
        sender=args.sender,
        message_type=args.type,
        subject=args.subject,
        body=read_body(args),
        in_reply_to=args.in_reply_to,
    )
    print(letter.path)
    if not args.no_notify:
        try:
            queue_notification(mailbox, args.to)
            print("queued notification: %s" % args.to)
        except Exception as exc:
            print("warning: letter was written but notification could not be queued: %s" % exc, file=sys.stderr)
    return 0


def wanted_status(status_filter: str, letter: Letter) -> bool:
    if status_filter == "all":
        return True
    return letter.status == status_filter


def collect_letters(mailbox: Mailbox, role: Optional[str], status_filter: str) -> List[Letter]:
    rows: List[Letter] = []
    roles = [role] if role else mailbox.discover_roles()
    for item_role in roles:
        rows.extend(letter for letter in mailbox.letters_in_box(item_role) if wanted_status(status_filter, letter))
    rows.extend(
        letter
        for letter in mailbox.archived_letters()
        if wanted_status(status_filter, letter) and (not role or letter.to == role)
    )
    unique = {str(letter.path): letter for letter in rows}
    return sorted(unique.values(), key=lambda letter: (letter.message_id, str(letter.path)))


def cmd_list(args: argparse.Namespace) -> int:
    mailbox = Mailbox(resolve_root(args.root))
    if args.role:
        mailbox.require_role(args.role)
    rows = collect_letters(mailbox, args.role, args.status)
    if args.json:
        print(json.dumps([letter.as_dict() for letter in rows], indent=2, ensure_ascii=False))
        return 0
    print("id\tto\tstatus\tfrom\ttype\tdate\tsubject")
    for letter in rows:
        print(
            "%s\t%s\t%s\t%s\t%s\t%s\t%s"
            % (
                letter.message_id,
                letter.to,
                letter.status,
                letter.sender,
                letter.message_type,
                letter.date,
                letter.subject,
            )
        )
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    mailbox = Mailbox(resolve_root(args.root))
    letter = mailbox.find_letter(args.message_id)
    text = letter.path.read_text(encoding="utf-8")
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    mailbox = Mailbox(resolve_root(args.root))
    letter = mailbox.archive(args.message_id)
    print(letter.path)
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    if args.timeout < 0 or args.interval <= 0:
        raise AgentbusError("timeout must be non-negative and interval must be positive")
    mailbox = Mailbox(resolve_root(args.root))
    mailbox.require_role(args.role)
    deadline = time.time() + args.timeout
    while True:
        found = mailbox.open_letters(args.role)
        if found:
            for letter in found:
                print(letter.path)
            return 0
        remaining = deadline - time.time()
        if remaining <= 0:
            print("timeout: no open messages in to-%s within %.0fs" % (args.role, args.timeout), file=sys.stderr)
            return 4
        time.sleep(min(args.interval, remaining))


def cmd_notify(args: argparse.Namespace) -> int:
    mailbox = Mailbox(resolve_root(args.root))
    options = NotifyOptions(
        max_attempts=args.max_attempts,
        retry_delay=args.retry_delay,
        lock_attempts=args.lock_attempts,
        lock_retry_delay=args.lock_retry_delay,
    )
    return Notifier(mailbox).notify(args.role, options)


def cmd_watch(args: argparse.Namespace) -> int:
    if args.interval <= 0:
        raise AgentbusError("watch interval must be positive")
    mailbox = Mailbox(resolve_root(args.root))
    watch_loop(mailbox, interval=args.interval, once=args.once)
    return 0


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except (AgentbusError, OSError) as exc:
        print("agentbus: error: %s" % exc, file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
