"""Team lifecycle: up, down, status, open, say, reset.

`up` converges reality to team.json, docker-compose style: missing sessions
are created once, generated files are rewritten, missing windows are opened,
and the watchdog is started. Running it twice is a no-op apart from
regenerating generated files.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .mailbox import atomic_write_text, clean_scalar, validate_role
from .notify import child_environment, queue_notification
from .rotation import converge_compaction_hooks, notes_path, summaries_path
from .sessions import (
    create_session,
    open_terminal_window,
    pid_alive,
    window_open,
    write_launcher,
)
from .team import (
    Team,
    TeamError,
    backup_file,
    open_mailbox,
    record_session,
    session_id_for,
    write_roster,
    load_team,
)

LogFn = Callable[[str], None]

WATCHDOG_PID_FILE = "watchdog.pid"
WATCHDOG_LOG_FILE = "watchdog.log"
WATCHDOG_INTERVAL = "120"


def agentpost_command() -> str:
    """How agents should invoke the agentpost CLI on this machine."""

    executable = shutil.which("agentpost")
    if executable:
        return executable
    return " ".join(shlex.quote(part) for part in [sys.executable, "-m", "agentpost"])


def working_style(notes: str) -> List[str]:
    """Working-style rules shared by the bootstrap message and ROLES.md."""

    return [
        "Working style:",
        "- When open work splits into independent pieces (different files or areas, no ordering",
        "  dependency), run them in parallel with background subagents instead of one after another.",
        "  You are explicitly allowed to use subagents for this. Keep letters, archiving, decisions and",
        "  anything touching shared state in your own session, and respect the concurrency limits in",
        "  your duty or the project's rules.",
        "- Keep your handoff notes current in %s: after each handled letter," % notes,
        "  commit or PR, and decision, update the goal, open work, branches/PRs, running jobs, next",
        "  steps and what not to do. Short and current beats long and stale: a fresh session may take",
        "  over this role at any time and starts from these notes.",
        "- If agentpost writes to you that the session has been compacted too often, follow that letter:",
        "  bring the notes up to date and request rotation, so a fresh session continues the work.",
        "",
    ]


def bootstrap_prompt(root: Path, team: Team, cfg, handoff: Optional[Path] = None) -> str:
    bus = agentpost_command()
    root_arg = shlex.quote(str(root))
    roster = root / "ROLES.md"
    box = root / "mailbox" / ("to-" + cfg.name)
    duty = cfg.duty_text(root) or "(no duty configured in team.json yet; ask the user to add one)"
    lines = [
        'You are the "%s" role in the agentpost team "%s".' % (cfg.name, team.name),
        "",
        "Your duty:",
        duty,
        "",
        "Team roster: %s" % roster,
        "Read the roster at the start of EVERY wake-up. Roles and duties can change",
        "after this first message; the roster file is always current, this message is not.",
        "",
        "How you receive work:",
        "- Letters arrive as markdown files with `status: open` in %s" % box,
        '- A "[agentpost automatic notification]" message is ONLY a wake-up signal, never the work itself.',
        "- Read every open letter and act on it according to your duty.",
        "- After a letter is actually handled, archive it: %s --root %s archive <id>" % (bus, root_arg),
        "- Never archive a letter you could not actually process; instead send a letter back",
        "  to the sender explaining the blocker.",
        "",
        "How to contact teammates:",
        "- %s --root %s send --to <role> --from %s --type task --subject \"...\" --body \"...\"" % (bus, root_arg, cfg.name),
        "- Use --in-reply-to <id> when answering a letter.",
        "- List your inbox with: %s --root %s list %s" % (bus, root_arg, cfg.name),
        "",
    ]
    lines.extend(working_style(str(notes_path(root, cfg.name))))
    if handoff is not None:
        lines.extend(
            [
                "You are taking over this role from a previous session. When you start working,",
                "first read the handoff notes at %s and the recent letters it points to," % handoff,
                "then continue any open work; the handoff letter in your inbox is the first work item.",
                "",
            ]
        )
    lines.append("Reply to this bootstrap message with exactly: AGENTPOST_ROLE_READY %s" % cfg.name)
    return "\n".join(lines)


def _git(run: Callable, repo: Path, *args: str) -> subprocess.CompletedProcess:
    return run(
        ["git", "-C", str(repo)] + list(args),
        capture_output=True,
        text=True,
        check=False,
    )


def converge_worktrees(
    team: Team,
    dry_run: bool = False,
    log: LogFn = print,
    run: Callable = subprocess.run,
) -> List[str]:
    """Create missing git worktrees declared in team.json, with their dependency links.

    Only creates what is missing: an existing working directory is owned by the
    user and is never touched, even if it is not the worktree the spec describes.
    """

    actions: List[str] = []
    for name in team.role_names():
        cfg = team.roles[name]
        spec = cfg.worktree
        if not spec:
            continue
        wt = cfg.cwd_path()
        repo = Path(spec["repo"]).expanduser()
        if wt.exists():
            continue
        branch = spec["branch"]
        base = spec.get("base") or ""
        actions.append("create git worktree %s (branch %s, repo %s) for role %r" % (wt, branch, repo, name))
        if dry_run:
            continue
        probe = _git(run, repo, "rev-parse", "--git-dir")
        if probe.returncode != 0:
            raise TeamError(
                "role %r: %s is not a git repository; cannot create worktree %s\n%s"
                % (name, repo, wt, (probe.stderr or "").strip())
            )
        have_branch = _git(run, repo, "show-ref", "--verify", "refs/heads/" + branch).returncode == 0
        command = ["worktree", "add", str(wt)]
        if not have_branch:
            command += ["-b", branch]
        if base:
            command.append(base)
        elif have_branch:
            command.append(branch)
        result = _git(run, repo, *command)
        if result.returncode != 0:
            raise TeamError(
                "role %r: git worktree add failed for %s\n%s" % (name, wt, (result.stderr or result.stdout or "").strip())
            )
        for relative in spec.get("links", []):
            source = repo / relative
            target = wt / relative
            if target.exists() or target.is_symlink():
                continue
            if not source.exists() and not source.is_symlink():
                log("warning: role %r: link source %s does not exist; skipping" % (name, source))
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(source), str(target))
    return actions


def validate_workdirs(team: Team) -> List[str]:
    problems = []
    for name in team.role_names():
        cfg = team.roles[name]
        if not cfg.cwd_path().is_dir() and not cfg.worktree:
            # a declared worktree is created by converge_worktrees before this runs;
            # in dry-run it is part of the plan rather than a problem
            problems.append("role %r: directory %s does not exist" % (name, cfg.cwd_path()))
        # duty_file readability is checked here so `up` fails before creating anything
        cfg.duty_text(team.root)
    return problems


def home_collapsed(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def write_scope_entry(root: Path) -> str:
    return "Write(%s/**)" % home_collapsed(root)


def _entry_matches(entry: str, root: Path) -> bool:
    """Does an existing Write(...) allow entry already cover the team root?"""

    if not entry.startswith("Write(") or not entry.endswith(")"):
        return False
    pattern = entry[len("Write(") : -1].strip()
    for suffix in ("/**", "/*", "/"):
        if pattern.endswith(suffix):
            pattern = pattern[: -len(suffix)]
            break
    try:
        covered = Path(pattern).expanduser()
    except (OSError, RuntimeError):
        return False
    return covered == root or covered in root.parents


def converge_write_scopes(root: Path, team: Team, dry_run: bool = False, log: LogFn = print) -> List[str]:
    """Ensure every sandboxed role can write inside the team root.

    A devin sandbox derives writable paths from the workspace plus granted
    Write(...) scopes, so a role whose working directory does not contain the
    team root cannot archive letters unless its workspace config grants the
    root. Allow entries only ever widen access, so merging is safe: missing
    entries are appended, everything already in the file is left untouched.
    """

    root = Path(root).expanduser().resolve()
    actions: List[str] = []
    for name in team.role_names():
        cfg = team.roles[name]
        if not cfg.sandbox:
            continue
        cwd = cfg.cwd_path().resolve()
        if root == cwd or cwd in root.parents:
            continue
        if not cwd.is_dir():
            continue  # validate_workdirs already reports the missing directory
        wanted = write_scope_entry(root)
        config_path = cwd / ".devin" / "config.json"
        data: Dict[str, object] = {}
        existing = False
        if config_path.exists():
            try:
                parsed = json.loads(config_path.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("config must be a JSON object")
                data = parsed
                existing = True
            except (ValueError, json.JSONDecodeError) as exc:
                log(
                    "warning: role %r needs %s in %s to archive letters, but that file is not valid JSON (%s); "
                    "add the entry by hand" % (name, wanted, config_path, exc)
                )
                continue
        permissions = data.setdefault("permissions", {})
        if not isinstance(permissions, dict):
            log(
                "warning: role %r needs %s in %s, but its 'permissions' is not an object; add the entry by hand"
                % (name, wanted, config_path)
            )
            continue
        allow = permissions.setdefault("allow", [])
        if not isinstance(allow, list):
            log(
                "warning: role %r needs %s in %s, but its 'permissions.allow' is not a list; add the entry by hand"
                % (name, wanted, config_path)
            )
            continue
        if any(isinstance(item, str) and _entry_matches(item, root) for item in allow):
            continue  # already covered, possibly by the user's own broader entry
        actions.append("grant write scope for %s in %s (role %r)" % (root, config_path, name))
        if dry_run:
            continue
        allow.append(wanted)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if existing:
            backup_file(config_path, config_path.parent / "backups")
        atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        if session_id_for(root, name):
            log(
                "note: role %r already has a session, which keeps its creation-time sandbox; "
                "run 'agentpost reset %s' for the new scope to take effect" % (name, name)
            )
    return actions


def watchdog_pid_path(root: Path) -> Path:
    return Path(root) / "state" / WATCHDOG_PID_FILE


def watchdog_running(root: Path) -> Optional[int]:
    try:
        pid = int(watchdog_pid_path(root).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def start_watchdog(root: Path, spawn=subprocess.Popen) -> int:
    """Start the background watchdog unless one is already alive; return its pid."""

    existing = watchdog_running(root)
    if existing:
        return existing
    log_path = Path(root) / "state" / WATCHDOG_LOG_FILE
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "agentpost",
        "--root",
        str(root),
        "watch",
        "--interval",
        WATCHDOG_INTERVAL,
    ]
    with log_path.open("ab") as log:
        process = spawn(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=child_environment(),
        )
    watchdog_pid_path(root).write_text(str(process.pid) + "\n", encoding="utf-8")
    return process.pid


def stop_watchdog(root: Path) -> Optional[int]:
    pid = watchdog_running(root)
    if pid is None:
        return None
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        watchdog_pid_path(root).unlink()
    except OSError:
        pass
    return pid


def up(
    root: Path,
    dry_run: bool = False,
    windows: bool = True,
    log: LogFn = print,
    create_session_fn: Callable = create_session,
    window_open_fn: Callable = window_open,
    open_window_fn: Callable = open_terminal_window,
    start_watchdog_fn: Callable = start_watchdog,
) -> List[str]:
    """Converge reality to team.json. Returns the list of actions taken/planned."""

    root = Path(root).expanduser().resolve()
    team = load_team(root)
    worktree_actions = converge_worktrees(team, dry_run=dry_run, log=log)
    for message in worktree_actions:
        log(("would " if dry_run else "") + message)
    problems = validate_workdirs(team)
    if problems:
        raise TeamError("team.json problems:\n" + "\n".join(problems))
    actions: List[str] = list(worktree_actions)
    mailbox = open_mailbox(root)

    def step(message: str) -> None:
        actions.append(message)
        log(("would " if dry_run else "") + message)

    for message in converge_write_scopes(root, team, dry_run=dry_run, log=log):
        step(message)
    for message in converge_compaction_hooks(root, team, dry_run=dry_run, log=log):
        step(message)

    if dry_run:
        step("ensure mailbox layout in %s" % root)
    else:
        mailbox.ensure_layout()
    for name in team.role_names():
        box = mailbox.box_dir(name)
        if not box.is_dir():
            step("create inbox %s" % box)
            if not dry_run:
                box.mkdir(parents=True, exist_ok=True)

    step("generate ROLES.md")
    if not dry_run:
        write_roster(team)

    for name in team.role_names():
        cfg = team.roles[name]
        session_id = session_id_for(root, name)
        if not session_id:
            step("create %s session for role %r" % (cfg.harness, name))
            if dry_run:
                session_id = "<new-session>"
            else:
                session_id = create_session_fn(cfg, bootstrap_prompt(root, team, cfg))
                record_session(root, name, session_id)
                log("  role %r session: %s" % (name, session_id))
        launcher = Path(root) / "launchers" / (name + ".command")
        step("write launcher %s" % launcher)
        if not dry_run:
            write_launcher(root, cfg, session_id)
        if not windows:
            continue
        if not dry_run and window_open_fn(session_id):
            log("  role %r window already open" % name)
            continue
        step("open window for role %r" % name)
        if not dry_run:
            open_window_fn(launcher)

    if watchdog_running(root):
        log("watchdog already running (pid %d)" % watchdog_running(root))
    else:
        step("start watchdog (interval %ss)" % WATCHDOG_INTERVAL)
        if not dry_run:
            pid = start_watchdog_fn(root)
            log("  watchdog pid %d, log %s" % (pid, root / "state" / WATCHDOG_LOG_FILE))

    known = set(team.role_names())
    stray: Dict[str, int] = {}
    if mailbox.mailbox_dir.is_dir():
        for path in sorted(mailbox.mailbox_dir.iterdir()):
            if path.is_dir() and path.name.startswith("to-") and path.name[3:] not in known:
                count = len([letter for letter in mailbox.letters_in_box(path.name[3:]) if letter.status == "open"])
                if count:
                    stray[path.name[3:]] = count
    for role, count in stray.items():
        log("warning: %d open letter(s) for %r, which is not in team.json; re-add the role or archive them" % (count, role))

    if not dry_run and not actions:
        log("nothing to do")
    return actions


def down(root: Path, log: LogFn = print) -> int:
    root = Path(root).expanduser().resolve()
    pid = stop_watchdog(root)
    if pid is None:
        log("watchdog is not running")
    else:
        log("stopped watchdog (pid %d)" % pid)
    log("sessions and letters are kept; run 'agentpost up' to resume")
    return 0


def status_lines(root: Path, window_open_fn: Callable = window_open) -> List[str]:
    root = Path(root).expanduser().resolve()
    team = load_team(root)
    mailbox = open_mailbox(root)
    lines = ["team: %s  root: %s" % (team.name, root), ""]
    lines.append("%-16s %-24s %-8s %s" % ("role", "session", "window", "open letters"))
    for name in team.role_names():
        session_id = session_id_for(root, name)
        shown_session = session_id or "(none; run agentpost up)"
        if session_id and window_open_fn(session_id):
            window = "open"
        elif session_id:
            window = "closed"
        else:
            window = "-"
        count = len(mailbox.open_letters(name))
        lines.append("%-16s %-24s %-8s %d" % (name, shown_session[:24], window, count))
    pid = watchdog_running(root)
    lines.append("")
    lines.append("watchdog: %s" % ("running (pid %d)" % pid if pid else "not running"))
    return lines


def open_role_window(
    root: Path,
    role: str,
    open_window_fn: Callable = open_terminal_window,
    window_open_fn: Callable = window_open,
) -> Path:
    root = Path(root).expanduser().resolve()
    team = load_team(root)
    cfg = team.role(role)
    session_id = session_id_for(root, role)
    if not session_id:
        raise TeamError("role %r has no session yet; run 'agentpost up' first" % role)
    if window_open_fn(session_id):
        raise TeamError("role %r already has a window open" % role)
    launcher = write_launcher(root, cfg, session_id)
    open_window_fn(launcher)
    return launcher


def say(root: Path, role: str, message: str, notify: bool = True):
    """Write a letter from the user to a role and queue its wake-up."""

    root = Path(root).expanduser().resolve()
    team = load_team(root)
    team.role(role)  # validates the role exists
    mailbox = open_mailbox(root)
    first_line = clean_scalar(message.splitlines()[0] if message.splitlines() else message)
    subject = first_line[:60] or "user instruction"
    letter = mailbox.send(
        to=role,
        sender="user",
        message_type="instruction",
        subject=subject,
        body=message,
    )
    if notify:
        queue_notification(mailbox, role)
    return letter


def build_handoff(root: Path, role: str) -> Path:
    """Summarize recent letters involving a role into state/handoff/<role>.md."""

    mailbox = open_mailbox(root)
    entries = []
    for letter in mailbox.all_letters():
        if letter.to == role or letter.sender == role:
            entries.append(letter)
    entries.sort(key=lambda letter: letter.message_id)
    recent = entries[-15:]
    lines = [
        "# Handoff for role %r (generated %s)" % (role, time.strftime("%F %T")),
        "",
        "You are the new session for this role. Skim the recent letters below,",
        "read the full files for anything still relevant, then continue open work.",
        "Letters live in %s and %s." % (root / "mailbox", root / "mailbox" / "archive"),
        "",
    ]
    notes = notes_path(root, role)
    if notes.exists():
        lines.extend(
            [
                "## Notes written by the previous session (read these first)",
                "",
                str(notes),
                "",
            ]
        )
    summaries = summaries_path(root, role)
    if summaries.exists():
        lines.extend(
            [
                "## Compaction summaries of the previous session (consult when the notes are not enough)",
                "",
                "%s (each entry names the file holding the full conversation history)" % summaries,
                "",
            ]
        )
    lines.extend(
        [
            "| id | to | from | status | subject |",
            "|---|---|---|---|---|",
        ]
    )
    for letter in recent:
        lines.append(
            "| %s | %s | %s | %s | %s |"
            % (letter.message_id, letter.to, letter.sender, letter.status, letter.subject)
        )
    open_letters = mailbox.open_letters(role)
    lines.append("")
    if open_letters:
        lines.append("## Open letters addressed to you (must be processed)")
        for letter in open_letters:
            lines.append("- %s: %s (%s)" % (letter.message_id, letter.subject, letter.path))
    else:
        lines.append("No open letters are currently addressed to you.")
    lines.append("")
    handoff_dir = Path(root) / "state" / "handoff"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    path = handoff_dir / (role + ".md")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def reset_role(
    root: Path,
    role: str,
    log: LogFn = print,
    create_session_fn: Callable = create_session,
) -> str:
    """Replace a role's session with a fresh one that reads a handoff first."""

    root = Path(root).expanduser().resolve()
    validate_role(role)
    team = load_team(root)
    cfg = team.role(role)
    old_session = session_id_for(root, role)
    handoff = build_handoff(root, role)
    log("wrote handoff %s" % handoff)
    session_id = create_session_fn(cfg, bootstrap_prompt(root, team, cfg, handoff=handoff))
    record_session(root, role, session_id, retired=old_session or None)
    write_launcher(root, cfg, session_id)
    if old_session:
        log("role %r session replaced: %s -> %s (old session is kept, not deleted)" % (role, old_session, session_id))
    else:
        log("role %r session created: %s" % (role, session_id))
    return session_id
