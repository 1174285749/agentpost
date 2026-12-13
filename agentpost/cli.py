"""Command line interface for agentpost."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional

from . import __version__, hostsetup, lifecycle, rotation, roles as role_ops, teardown as teardown_ops
from .mailbox import AgentpostError, Letter, Mailbox
from .notify import Notifier, NotifyOptions, queue_notification
from .quickstart import EPILOG, GUIDE, INTRO
from .team import TeamError, find_root, migrate_v0, open_mailbox
from .watchdog import watch as watch_loop


def resolve_root(value: Optional[str]) -> Path:
    if value:
        return Path(value).expanduser().resolve()
    env_root = os.environ.get("AGENTPOST_ROOT") or os.environ.get("AGENTBUS_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    found = find_root(Path.cwd())
    if found is not None:
        return found
    return Path.cwd().resolve()


def add_root_argument(parser: argparse.ArgumentParser, suppress_default: bool = False) -> None:
    kwargs = {
        "help": "mailbox root (default: AGENTPOST_ROOT, nearest parent with team.json or agentbus.json, or current directory)"
    }
    if suppress_default:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--root", **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentpost",
        description="Filesystem mailboxes and wake-up notifications for persistent agent sessions.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version="agentpost " + __version__)
    add_root_argument(parser)
    subparsers = parser.add_subparsers(dest="command")

    guide = subparsers.add_parser("guide", help="print the in-terminal user manual")
    guide.set_defaults(func=cmd_guide)

    init = subparsers.add_parser("init", help="initialize a mailbox root")
    add_root_argument(init, suppress_default=True)
    init.add_argument("path", nargs="?", help="root to initialize (default: resolved root)")
    init.add_argument("--role", dest="roles", action="append", default=[], help="role to create; repeatable")
    init.add_argument("--roles", dest="role_list", nargs="+", default=[], help="roles to create")
    init.set_defaults(func=cmd_init)

    send = subparsers.add_parser("send", help="write a letter and queue a wake-up notification")
    add_root_argument(send, suppress_default=True)
    send.add_argument("to_positional", nargs="?", metavar="to", help="recipient role (positional; --to also accepted)")
    send.add_argument("--to", dest="to_flag", help="recipient role")
    send.add_argument("--from", dest="sender", default="user", help="sender name or role (default: user)")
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

    new = subparsers.add_parser("new", help="create a team interactively (questionnaire)")
    add_root_argument(new, suppress_default=True)
    new.add_argument("path", nargs="?", help="team directory to create (default: resolved root)")
    new.add_argument("--preset", help="team preset: a preset directory path, or a name in ~/.config/agentpost/presets/")
    new.add_argument("--no-start", action="store_true", help="write team.json only; do not offer to start the team")
    new.set_defaults(func=cmd_new)

    migrate = subparsers.add_parser("migrate", help="convert a legacy agentbus.json root to team.json")
    add_root_argument(migrate, suppress_default=True)
    migrate.set_defaults(func=cmd_migrate)

    up = subparsers.add_parser("up", help="converge reality to team.json: sessions, windows, watchdog")
    add_root_argument(up, suppress_default=True)
    up.add_argument("--dry-run", action="store_true", help="print what would change without doing it")
    up.add_argument("--no-windows", action="store_true", help="do not open Terminal windows")
    up.set_defaults(func=cmd_up)

    down = subparsers.add_parser("down", help="stop the watchdog; sessions and letters are kept")
    add_root_argument(down, suppress_default=True)
    down.set_defaults(func=cmd_down)

    status = subparsers.add_parser("status", help="show sessions, windows, open letters, watchdog")
    add_root_argument(status, suppress_default=True)
    status.set_defaults(func=cmd_status)

    open_cmd = subparsers.add_parser("open", help="open a Terminal window for one role")
    add_root_argument(open_cmd, suppress_default=True)
    open_cmd.add_argument("role")
    open_cmd.set_defaults(func=cmd_open)

    say = subparsers.add_parser("say", help="write a letter to a role as the user")
    add_root_argument(say, suppress_default=True)
    say.add_argument("role")
    say.add_argument("message", nargs="?", help="message text (default: read from stdin)")
    say.add_argument("--no-notify", action="store_true", help="write only; do not queue a wake-up")
    say.set_defaults(func=cmd_say)

    reset = subparsers.add_parser("reset", help="replace a role's session with a fresh one plus handoff")
    add_root_argument(reset, suppress_default=True)
    reset.add_argument("role")
    reset.set_defaults(func=cmd_reset)

    rotate = subparsers.add_parser(
        "rotate", help="hand a role over to a fresh session once its current turn ends (needs handoff notes)"
    )
    add_root_argument(rotate, suppress_default=True)
    rotate.add_argument("role")
    rotate.add_argument("--execute", action="store_true", help=argparse.SUPPRESS)
    rotate.set_defaults(func=cmd_rotate)

    compacted = subparsers.add_parser("compacted", help="PostCompaction hook entry point (reads the hook payload on stdin)")
    add_root_argument(compacted, suppress_default=True)
    compacted.set_defaults(func=cmd_compacted)

    nudge = subparsers.add_parser("nudge", help="PostToolUse hook entry point: mid-turn handoff reminder (reads stdin)")
    add_root_argument(nudge, suppress_default=True)
    nudge.set_defaults(func=cmd_nudge)

    role = subparsers.add_parser("role", help="maintain team.json roles")
    role_sub = role.add_subparsers(dest="role_command", required=True)

    role_add = role_sub.add_parser("add", help="add a role interactively")
    add_root_argument(role_add, suppress_default=True)
    role_add.set_defaults(func=cmd_role_add)

    role_edit = role_sub.add_parser("edit", help="edit a role interactively; enter keeps current values")
    add_root_argument(role_edit, suppress_default=True)
    role_edit.add_argument("role")
    role_edit.set_defaults(func=cmd_role_edit)

    role_remove = role_sub.add_parser("remove", help="remove a role from team.json")
    add_root_argument(role_remove, suppress_default=True)
    role_remove.add_argument("role")
    role_remove.add_argument("--reassign-to", help="hand open letters to this role instead of blocking")
    role_remove.set_defaults(func=cmd_role_remove)

    role_rename = role_sub.add_parser("rename", help="rename a role, moving its inbox and session routing")
    add_root_argument(role_rename, suppress_default=True)
    role_rename.add_argument("old")
    role_rename.add_argument("new")
    role_rename.set_defaults(func=cmd_role_rename)

    teardown = subparsers.add_parser(
        "teardown",
        help="finish a lane: stop watchdogs, kill lane processes, delete sessions, archive and remove the root",
    )
    add_root_argument(teardown, suppress_default=True)
    teardown.add_argument("--dry-run", action="store_true", help="print the plan without executing it")
    teardown.add_argument("--force", action="store_true", help="proceed even if open letters remain")
    teardown.add_argument("--keep-sessions", action="store_true", help="do not delete Devin sessions")
    teardown.add_argument("--keep-dir", action="store_true", help="archive and clean up, but keep the root directory")
    teardown.add_argument("--no-archive", action="store_true", help="skip the tar.gz archive (letters are lost when the root is removed)")
    teardown.add_argument("--archive-dir", help="directory for the tar.gz archive (default: parent of the root)")
    teardown.set_defaults(func=cmd_teardown)

    doctor = subparsers.add_parser("doctor", help="check host prerequisites and print fixes")
    doctor.add_argument("--fix", action="store_true", help="apply safe automatic repairs (currently: PATH shim)")
    doctor.set_defaults(func=cmd_doctor)

    watchdog = subparsers.add_parser("watchdog", help="install or remove the launchd watchdog")
    watchdog_sub = watchdog.add_subparsers(dest="watchdog_command", required=True)
    for name, helptext in (("install", "install the launchd watchdog"), ("uninstall", "remove the launchd watchdog"), ("status", "show watchdog installation status")):
        sub = watchdog_sub.add_parser(name, help=helptext)
        add_root_argument(sub, suppress_default=True)
        if name == "install":
            sub.add_argument("--interval", type=int, default=120, help="seconds between scans (default: 120)")
        sub.set_defaults(func=cmd_watchdog)
    return parser


def cmd_init(args: argparse.Namespace) -> int:
    explicit = Path(args.path).expanduser().resolve() if args.path else None
    root = explicit or resolve_root(args.root)
    if explicit and args.root and explicit != resolve_root(args.root):
        raise AgentpostError("init path and --root disagree")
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
    to = args.to_flag or args.to_positional
    if not to:
        raise TeamError("recipient required: agentpost send <role> (or --to <role>)")
    mailbox = open_mailbox(resolve_root(args.root))
    letter = mailbox.send(
        to=to,
        sender=args.sender,
        message_type=args.type,
        subject=args.subject,
        body=read_body(args),
        in_reply_to=args.in_reply_to,
    )
    print(letter.path)
    if not args.no_notify:
        try:
            queue_notification(mailbox, to)
            print("queued notification: %s" % to)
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
    mailbox = open_mailbox(resolve_root(args.root))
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
    mailbox = open_mailbox(resolve_root(args.root))
    letter = mailbox.find_letter(args.message_id)
    text = letter.path.read_text(encoding="utf-8")
    sys.stdout.write(text)
    if text and not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    mailbox = open_mailbox(resolve_root(args.root))
    letter = mailbox.archive(args.message_id)
    print(letter.path)
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    if args.timeout < 0 or args.interval <= 0:
        raise AgentpostError("timeout must be non-negative and interval must be positive")
    mailbox = open_mailbox(resolve_root(args.root))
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
    mailbox = open_mailbox(resolve_root(args.root))
    options = NotifyOptions(
        max_attempts=args.max_attempts,
        retry_delay=args.retry_delay,
        lock_attempts=args.lock_attempts,
        lock_retry_delay=args.lock_retry_delay,
    )
    return Notifier(mailbox).notify(args.role, options)


def cmd_watch(args: argparse.Namespace) -> int:
    if args.interval <= 0:
        raise AgentpostError("watch interval must be positive")
    mailbox = open_mailbox(resolve_root(args.root))
    watch_loop(mailbox, interval=args.interval, once=args.once)
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    explicit = Path(args.path).expanduser().resolve() if args.path else None
    root = explicit or resolve_root(args.root)
    if explicit and args.root and explicit != resolve_root(args.root):
        raise AgentpostError("new path and --root disagree")
    preset = None
    if args.preset:
        from .preset import load_preset, resolve_preset

        preset = load_preset(resolve_preset(args.preset))
    role_ops.new_team(root, offer_start=not args.no_start, preset=preset)
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    report = migrate_v0(root)
    print("migrated roles: %s" % ", ".join(report["roles"]))
    if report["sessions"]:
        print("migrated sessions: %s" % ", ".join(report["sessions"]))
    if report["skipped"]:
        print("skipped unusable entries: %s" % ", ".join(report["skipped"]))
    print("legacy config moved to %s" % report["legacy_config"])
    print("next step: edit %s to add role duties, then run 'agentpost --root %s up'" % (root / "team.json", root))
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    if not (root / "team.json").exists() and (root / "agentbus.json").exists():
        print("detected a legacy agentbus.json configuration; migrating it first")
        report = migrate_v0(root)
        print("migrated roles: %s (legacy config moved to %s)" % (", ".join(report["roles"]), report["legacy_config"]))
    lifecycle.up(root, dry_run=args.dry_run, windows=not args.no_windows)
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    return lifecycle.down(resolve_root(args.root))


def cmd_status(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    for line in lifecycle.status_lines(root):
        print(line)
    print(hostsetup.watchdog_install_status(root))
    return 0


def cmd_open(args: argparse.Namespace) -> int:
    launcher = lifecycle.open_role_window(resolve_root(args.root), args.role)
    print("opened %s" % launcher)
    return 0


def cmd_say(args: argparse.Namespace) -> int:
    message = args.message
    if message is None:
        if sys.stdin.isatty():
            raise AgentpostError("usage: agentpost say <role> \"message\" (or pipe the message on stdin)")
        message = sys.stdin.read()
    if not message.strip():
        raise AgentpostError("message must not be empty")
    letter = lifecycle.say(resolve_root(args.root), args.role, message, notify=not args.no_notify)
    print(letter.path)
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    lifecycle.reset_role(resolve_root(args.root), args.role)
    print("run 'agentpost open %s' if you want a window for the new session" % args.role)
    return 0


def cmd_rotate(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    if args.execute:
        return rotation.execute_rotation(root, args.role)
    pid = rotation.request_rotation(root, args.role)
    runner = "pid %d" % pid if pid else "the watchdog starts it within a few minutes"
    print("rotation of %r requested (%s); it runs after the current turn ends, log %s"
          % (args.role, runner, root / "state" / rotation.ROTATE_LOG))
    return 0


def cmd_compacted(args: argparse.Namespace) -> int:
    try:
        rotation.record_compaction(resolve_root(args.root), sys.stdin.read())
    except Exception as exc:  # a hook must never disturb the session it runs in
        print("agentpost compacted: %s" % exc, file=sys.stderr)
    return 0


def cmd_nudge(args: argparse.Namespace) -> int:
    try:
        root = resolve_root(args.root)
        payload = sys.stdin.read()
        stop = rotation.rotation_stop_reason(root, payload)
        context = None if stop else rotation.nudge(root, payload)
    except Exception as exc:  # a hook must never disturb the session it runs in
        print("agentpost nudge: %s" % exc, file=sys.stderr)
        return 0
    if stop:
        print(json.dumps({"continue": False, "stopReason": stop}))
    elif context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": rotation.NUDGE_EVENT, "additionalContext": context}}))
    return 0


def cmd_role_add(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    role_ops.add_role(root)
    print("run 'agentpost --root %s up' to apply" % root)
    return 0


def cmd_role_edit(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    role_ops.edit_role(root, args.role)
    print("run 'agentpost --root %s up' to apply" % root)
    return 0


def cmd_role_remove(args: argparse.Namespace) -> int:
    role_ops.remove_role(resolve_root(args.root), args.role, reassign_to=args.reassign_to)
    return 0


def cmd_role_rename(args: argparse.Namespace) -> int:
    role_ops.rename_role(resolve_root(args.root), args.old, args.new)
    return 0


def cmd_teardown(args: argparse.Namespace) -> int:
    return teardown_ops.teardown(
        resolve_root(args.root),
        dry_run=args.dry_run,
        force=args.force,
        keep_sessions=args.keep_sessions,
        keep_dir=args.keep_dir,
        archive=not args.no_archive,
        archive_dir=Path(args.archive_dir) if args.archive_dir else None,
    )


def cmd_guide(args: argparse.Namespace) -> int:
    sys.stdout.write(GUIDE)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    return hostsetup.run_doctor(fix=args.fix)


def cmd_watchdog(args: argparse.Namespace) -> int:
    root = resolve_root(args.root)
    if args.watchdog_command == "install":
        hostsetup.install_watchdog(root, interval=args.interval)
    elif args.watchdog_command == "uninstall":
        hostsetup.uninstall_watchdog(root)
    else:
        print(hostsetup.watchdog_install_status(root))
    return 0


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        sys.stdout.write(INTRO)
        return 0
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except (AgentpostError, OSError) as exc:
        print("agentpost: error: %s" % exc, file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
