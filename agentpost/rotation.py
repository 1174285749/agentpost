"""Automatic session rotation after repeated context compaction.

A long-lived role session that keeps getting compacted loses detail with every
summary. agentpost counts compactions through the harness's PostCompaction
hook; once a role crosses its threshold, it asks the session (by letter) to
write handoff notes and request rotation. The rotation itself runs detached:
it waits until the old session's turn has ended, then replaces the session
with a fresh one that reads the notes first. Old sessions are kept.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .adapters import SessionActivity, WakeAdapter, create_adapter, lock_represents_turn
from .mailbox import LockUnavailable, atomic_write_text, clean_scalar, interprocess_lock, validate_role
from .notify import child_environment, queue_notification, timestamp
from .team import Team, TeamError, backup_file, load_state, load_team, open_mailbox, session_id_for

LogFn = Callable[[str], None]

COMPACTIONS_FILE = "compactions.json"
HOOK_CONFIG = Path(".devin") / "config.local.json"
HOOK_EVENT = "PostCompaction"
NUDGE_EVENT = "PostToolUse"
NUDGE_INTERVAL_SECONDS = 600.0
ROTATE_LOG = "rotate.log"
ROTATE_POLL_SECONDS = 15.0
ROTATE_MAX_WAIT_SECONDS = 6 * 3600.0
FORCE_AFTER_EXTRA_COMPACTIONS = 2
# measured from the rotation request: after this long the PostToolUse hook ends
# the turn in-band with a Claude-format continue:false output (sessions whose
# hooks predate the request never see it, which is what the interrupt below covers)
FORCE_STOP_GRACE_SECONDS = 30 * 60.0
# out-of-band fallback, also measured from the rotation request: after this long
# the executor closes every lane client attached to the old session. In the
# daemon model the turn is released when its last client disconnects. Legacy
# in-process print turns whose lock holder really is the turn process are still
# terminated; foreign interactive clients (such as Devin Desktop's shared ACP
# host) are never killed.
FORCE_INTERRUPT_SECONDS = 60 * 60.0


def notes_path(root: Path, role: str) -> Path:
    return Path(root) / "state" / "handoff" / (role + "-notes.md")


def summaries_path(root: Path, role: str) -> Path:
    return Path(root) / "state" / "handoff" / (role + "-compactions.md")


def request_marker(root: Path, role: str) -> Path:
    return Path(root) / "state" / "rotate-requests" / role


def pending_rotations(root: Path) -> List[str]:
    folder = Path(root) / "state" / "rotate-requests"
    return sorted(path.name for path in folder.iterdir() if path.is_file()) if folder.is_dir() else []


def in_sandbox() -> bool:
    return os.environ.get("DEVIN_SANDBOX", "").strip().lower() in ("1", "true", "yes")


def compactions_path(root: Path) -> Path:
    return Path(root) / "state" / COMPACTIONS_FILE


def hook_command(root: Path) -> str:
    from .lifecycle import agentpost_command

    return "%s --root %s compacted" % (agentpost_command(), shlex.quote(str(root)))


def due_dir(root: Path) -> Path:
    return Path(root) / "state" / "rotate-due"


def nudge_command(root: Path) -> str:
    """PostToolUse hook: a shell glob test, so agentpost only starts while a handoff is due."""

    from .lifecycle import agentpost_command

    script = 'for f in %s/*; do [ -e "$f" ] && exec %s --root %s nudge; break; done; exit 0' % (
        shlex.quote(str(due_dir(root))),
        agentpost_command(),
        shlex.quote(str(root)),
    )
    return "sh -c " + shlex.quote(script)


def _has_command(entries: object, command: str) -> bool:
    if not isinstance(entries, list):
        return False
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(hooks, list) and any(isinstance(h, dict) and h.get("command") == command for h in hooks):
            return True
    return False


def converge_compaction_hooks(root: Path, team: Team, dry_run: bool = False, log: LogFn = print) -> List[str]:
    """Register the rotation hooks in each rotating role's workspace.

    PostCompaction counts compactions; PostToolUse reminds a session in the
    middle of a long turn that its handoff is due. The hooks live in
    `<cwd>/.devin/config.local.json` (the local, untracked override). Entries
    are only ever appended; everything else is left alone. Roles sharing a
    working directory share one entry per team root.
    """

    root = Path(root).expanduser().resolve()
    wanted = ((HOOK_EVENT, hook_command(root)), (NUDGE_EVENT, nudge_command(root)))
    actions: List[str] = []
    seen = set()
    for name in team.role_names():
        cfg = team.roles[name]
        cwd = cfg.cwd_path()
        if cfg.rotate_after_compactions <= 0 or not cwd.is_dir() or cwd.resolve() in seen:
            continue
        seen.add(cwd.resolve())
        config_path = cwd / HOOK_CONFIG
        data: Dict[str, object] = {}
        if config_path.exists():
            try:
                data = json.loads(config_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("config must be a JSON object")
            except ValueError as exc:
                log("warning: cannot add the rotation hooks to %s (%s); automatic rotation is off for role %r"
                    % (config_path, exc, name))
                continue
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            log("warning: %s has an unexpected 'hooks' shape; automatic rotation is off for role %r" % (config_path, name))
            continue
        missing = []
        for event, command in wanted:
            entries = hooks.setdefault(event, [])
            if not isinstance(entries, list):
                log("warning: %s has an unexpected 'hooks.%s' shape; add it by hand" % (config_path, event))
                continue
            if not _has_command(entries, command):
                missing.append((entries, event, command))
        if not missing:
            continue
        actions.append(
            "register %s hook(s) in %s (role %r)" % (", ".join(event for _, event, _ in missing), config_path, name)
        )
        if dry_run:
            continue
        for entries, _event, command in missing:
            entries.append({"matcher": "", "hooks": [{"type": "command", "command": command}]})
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if config_path.exists():
            # kept in the team root: a role's cwd may be a git worktree that must stay clean
            backup_file(config_path, root / "state" / "backups")
        atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return actions


def role_for_session(root: Path, session_id: str) -> Optional[str]:
    sessions = load_state(root).get("sessions", {})
    for role, entry in sessions.items():
        if isinstance(entry, dict) and clean_scalar(entry.get("session_id", "")) == session_id:
            return role
    return None


def rotation_letter_body(root: Path, role: str, count: int) -> str:
    from .lifecycle import agentpost_command

    root_arg = shlex.quote(str(root))
    return "\n".join(
        [
            "This session has been context-compacted %d times. Every compaction drops detail, so this role" % count,
            "will move to a fresh session. Do the following at the next safe point:",
            "",
            "1. Finish the current atomic step (a test run, a commit). Commit work in progress on its branch",
            "   rather than leaving large unexplained uncommitted changes.",
            "2. Bring the handoff notes up to date (they should already be mostly current): %s" % notes_path(root, role),
            "   Cover: the current goal; each open letter and its state; worktrees, branches, PRs and",
            "   commits; uncommitted changes; running processes or jobs and how to check them; temporary",
            "   files or scripts that matter; decisions made and why; next steps in order; what not to do.",
            "3. Archive this letter, then run as your LAST action and end your turn:",
            "   %s --root %s rotate %s" % (agentpost_command(), root_arg, role),
            "   If a sandbox refuses that command, instead create the file %s" % request_marker(root, role),
            "   (any content) with your file-writing tool; the host watchdog then starts the rotation.",
            "   If archiving is refused, leave the letter: the rotation archives it.",
            "",
            "A fresh session takes over automatically after this turn ends and reads your notes first.",
            "Do not start new work after running the rotate command.",
            "If this session keeps working and is compacted %d more times, agentpost rotates it anyway" % FORCE_AFTER_EXTRA_COMPACTIONS,
            "once the current turn ends, using whatever notes exist at that point.",
        ]
    )


def kickoff_letter_body(root: Path, role: str) -> str:
    handoff = Path(root) / "state" / "handoff" / (role + ".md")
    return "\n".join(
        [
            "The previous session for this role was replaced after repeated context compaction;",
            "you are its fresh successor and inherit all open work.",
            "",
            "Before anything else:",
            "1. Read the handoff notes kept current by the previous session: %s" % notes_path(root, role),
            "2. Read the handoff overview generated for the takeover: %s" % handoff,
            "   (it lists recent letters and the open ones you must process).",
            "3. Continue the open work described there, then handle any other open letters.",
            "",
            "Archive this letter once you have read the notes; it carries no task of its own.",
            "Do not request another handoff: the move to a fresh session is already complete.",
        ]
    )


def rotation_overdue(root: Path, role: str) -> bool:
    """True when interrupting a busy turn is justified.

    Either the handoff notes are ready (so the successor can continue the work)
    or the rotation was already forced after the session ignored the handoff
    letter through FORCE_AFTER_EXTRA_COMPACTIONS further compactions.
    """

    root = Path(root)
    try:
        if notes_path(root, role).read_text(encoding="utf-8").strip():
            return True
    except OSError:
        pass
    try:
        entry = json.loads(compactions_path(root).read_text(encoding="utf-8")).get(role, {})
    except (OSError, ValueError):
        return False
    return bool(isinstance(entry, dict) and entry.get("forced_at"))


def record_compaction(
    root: Path, payload: str, notify: Callable = queue_notification, rotate: Optional[Callable] = None
) -> None:
    """Count one compaction for the session in the hook payload.

    Saves the compaction summary for a successor, asks the role to rotate at
    the threshold, and forces rotation if it is still compacting
    FORCE_AFTER_EXTRA_COMPACTIONS times later. While a handoff is due, a
    marker in state/rotate-due/ lets the PostToolUse hook remind the session
    mid-turn (PostCompaction output does not reach the context). Foreign
    sessions are ignored.
    """

    root = Path(root).expanduser().resolve()
    if not (root / "team.json").exists():
        return None
    try:
        data = json.loads(payload or "{}")
    except ValueError:
        return None
    session_id = clean_scalar(data.get("session_id", "")) if isinstance(data, dict) else ""
    role = role_for_session(root, session_id) if session_id else None
    if role is None:
        return None
    try:
        threshold = load_team(root).role(role).rotate_after_compactions
    except TeamError:
        return None

    with interprocess_lock(root / "state" / "locks" / "compactions.lock"):
        path = compactions_path(root)
        try:
            counts = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            counts = {}
        entry = counts.get(role)
        summaries = summaries_path(root, role)
        summaries.parent.mkdir(parents=True, exist_ok=True)
        if not isinstance(entry, dict) or entry.get("session_id") != session_id:
            entry = {"session_id": session_id, "count": 0}
            atomic_write_text(summaries, "# Compaction summaries for role %r, session %s\n" % (role, session_id))
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last_at"] = timestamp()
        summary = data.get("summary")
        with summaries.open("a", encoding="utf-8") as handle:
            handle.write("\n## Compaction %d (%s)\n\n%s\n" % (entry["count"], entry["last_at"], summary or "(no summary)"))
        due = threshold > 0 and entry["count"] >= threshold
        if due and not entry.get("letter"):
            mailbox = open_mailbox(root)
            letter = mailbox.send(
                to=role,
                sender="agentpost",
                message_type="instruction",
                subject="context compacted %d times: write handoff notes and rotate" % entry["count"],
                body=rotation_letter_body(root, role, entry["count"]),
            )
            entry["letter"] = letter.message_id
            entry["requested_at"] = timestamp()
            notify(mailbox, role)
        forced = due and entry["count"] >= threshold + FORCE_AFTER_EXTRA_COMPACTIONS and not entry.get("forced_at")
        if forced:
            (rotate or request_rotation)(root, role, require_notes=False)
            entry["forced_at"] = timestamp()
        counts[role] = entry
        atomic_write_text(path, json.dumps(counts, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        if due:
            marker = due_dir(root) / role
            previous = _read_json(marker)
            if previous.get("session_id") != session_id:
                previous = {}
            previous.update({"session_id": session_id, "count": entry["count"], "letter": entry["letter"]})
            marker.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(marker, json.dumps(previous, sort_keys=True) + "\n")


def _read_json(path: Path) -> Dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def nudge_text(root: Path, role: str, due: Dict[str, object]) -> str:
    from .lifecycle import agentpost_command

    if request_marker(root, role).exists():
        return (
            "[agentpost] This role's move to a fresh session is queued and starts as soon as this turn ends. "
            "Stop now: do not start new work and do not wait for background commands or subagents unless "
            "unavoidable. Make sure %s is current, give a short final answer and end the turn."
            % notes_path(root, role)
        )
    return (
        "[agentpost] This session has been context-compacted %s times and must hand off to a fresh session "
        "(letter %s in your inbox has the details). At the next safe point: update %s, archive letter %s, "
        "run `%s --root %s rotate %s`, then end the turn without starting new work."
        % (
            due.get("count"),
            due.get("letter"),
            notes_path(root, role),
            due.get("letter"),
            agentpost_command(),
            shlex.quote(str(root)),
            role,
        )
    )


def nudge(root: Path, payload: str, now: Callable[[], float] = time.time) -> Optional[str]:
    """PostToolUse hook: remind a session mid-turn that its handoff is due.

    Returns text to inject, at most once per NUDGE_INTERVAL_SECONDS per role.
    """

    root = Path(root).expanduser().resolve()
    try:
        data = json.loads(payload or "{}")
    except ValueError:
        return None
    session_id = clean_scalar(data.get("session_id", "")) if isinstance(data, dict) else ""
    role = role_for_session(root, session_id) if session_id else None
    if role is None:
        return None
    marker = due_dir(root) / role
    with interprocess_lock(root / "state" / "locks" / "compactions.lock"):
        due = _read_json(marker)
        if due.get("session_id") != session_id:
            return None
        last = float(due.get("last_nudge", 0) or 0)
        if now() - last < NUDGE_INTERVAL_SECONDS:
            return None
        due["last_nudge"] = now()
        atomic_write_text(marker, json.dumps(due, sort_keys=True) + "\n")
    return nudge_text(root, role, due)


def rotation_stop_reason(
    root: Path, payload: str, now: Callable[[], float] = time.time, grace: float = FORCE_STOP_GRACE_SECONDS
) -> Optional[str]:
    """Reason to end the turn at the next tool boundary, or None.

    Killing a print-mode client does not stop a daemon-hosted turn (the agent
    loop lives in the shared daemon, not in the client), so the only reliable
    way to end a wedged turn is in-band: the PostToolUse hook answers with a
    Claude-format continue:false once the rotation has been waiting longer
    than the grace and interrupting is justified (rotation_overdue). Unlike
    the text nudge this is not throttled: every tool use after the deadline
    must try to end the turn.
    """

    root = Path(root).expanduser().resolve()
    try:
        data = json.loads(payload or "{}")
    except ValueError:
        return None
    session_id = clean_scalar(data.get("session_id", "")) if isinstance(data, dict) else ""
    role = role_for_session(root, session_id) if session_id else None
    if role is None:
        return None
    # only the session the handoff is due for may be stopped. The PostToolUse
    # hook shell wrapper only runs agentpost while a due marker exists, and the
    # marker names the due session; requiring an exact match also keeps the
    # successor's bootstrap turn from cancelling itself while the rotation
    # request is still up.
    due = _read_json(due_dir(root) / role)
    if due.get("session_id") != session_id:
        return None
    try:
        age = now() - request_marker(root, role).stat().st_mtime
    except OSError:
        return None
    if age < grace or not rotation_overdue(root, role):
        return None
    return (
        "agentpost rotation of role %r is %.0f minutes overdue: the handoff notes and compaction "
        "summaries cover the work, a fresh session continues it, and this turn was ended "
        "deliberately at a tool boundary. Do not resume or retry what you were doing." % (role, age / 60.0)
    )


def spawn_rotation(root: Path, role: str, spawn: Callable = subprocess.Popen) -> int:
    """Start the detached executor for a role; duplicates exit at once on the role's flock."""

    log_path = Path(root) / "state" / ROTATE_LOG
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-m", "agentpost", "--root", str(root), "rotate", role, "--execute"]
    with log_path.open("ab") as log:
        process = spawn(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=child_environment(),
        )
    return process.pid


def request_rotation(
    root: Path, role: str, spawn: Callable = subprocess.Popen, require_notes: bool = True
) -> Optional[int]:
    """Record a rotation request and start it unless running inside a sandbox.

    Creating a session needs the host's network, which a sandboxed agent (or
    a hook running in its sandbox) does not have; there the request file is
    picked up by the host-side watchdog on its next scan.
    """

    root = Path(root).expanduser().resolve()
    validate_role(role)
    load_team(root).role(role)
    if not session_id_for(root, role):
        raise TeamError("role %r has no session yet; run 'agentpost up' first" % role)
    notes = notes_path(root, role)
    if require_notes and (not notes.exists() or not notes.read_text(encoding="utf-8").strip()):
        raise TeamError("write the handoff notes to %s before requesting rotation" % notes)
    marker = request_marker(root, role)
    marker.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(marker, "requested %s\n" % timestamp())
    if in_sandbox():
        return None
    return spawn_rotation(root, role, spawn)


def close_session_windows(
    root: Path, session_id: str, runner: Optional[Callable] = None, terminate: Optional[Callable] = None
) -> List[int]:
    """Terminate Devin clients still attached to a retired session.

    Only the client processes end; the session itself is kept. Print-mode
    (`-p`) clients are included: a forced rotation cannot assume they finished,
    and any client that keeps working in the retired session would split the
    role's work across two sessions.
    """

    from .teardown import default_runner, scan_lane_processes, terminate_processes

    refs = [
        ref
        for ref in scan_lane_processes(root, [session_id], runner=runner or default_runner)
        if ref.kind == "devin" and "-r" in ref.command.split()
    ]
    terminated, killed = (terminate or terminate_processes)(refs)
    return terminated + killed


def archive_rotation_letter(root: Path, role: str, mailbox) -> None:
    """Archive the rotation request letter so the successor does not rotate again."""

    try:
        letter_id = json.loads(compactions_path(root).read_text(encoding="utf-8")).get(role, {}).get("letter")
    except (OSError, ValueError, AttributeError):
        return
    if letter_id and any(letter.message_id == letter_id for letter in mailbox.open_letters(role)):
        mailbox.archive(letter_id)


def clear_request(root: Path, role: str) -> None:
    for path in (request_marker(root, role), due_dir(root) / role):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def adapter_session_activity(adapter: WakeAdapter, target: Dict[str, object]) -> SessionActivity:
    activity_fn = getattr(adapter, "session_activity", None)
    if callable(activity_fn):
        return activity_fn(target)
    locked = adapter.active_lock(target)
    if locked is not None:
        pid = getattr(locked, "pid", 0)
        return SessionActivity("external", "session is held by pid %s" % pid, locked)
    return SessionActivity("idle")


def close_adapter(adapter: Optional[WakeAdapter]) -> None:
    close_fn = getattr(adapter, "close", None)
    if callable(close_fn):
        close_fn()


def execute_rotation(
    root: Path,
    role: str,
    adapter: Optional[WakeAdapter] = None,
    sleep: Callable[[float], None] = time.sleep,
    log: LogFn = lambda line: print(line, flush=True),
    reset_fn: Optional[Callable] = None,
    window_open_fn: Optional[Callable] = None,
    open_window_fn: Optional[Callable] = None,
    close_windows_fn: Callable = close_session_windows,
    notify: Callable = queue_notification,
    max_wait: float = ROTATE_MAX_WAIT_SECONDS,
    force_interrupt: float = FORCE_INTERRUPT_SECONDS,
    terminate_fn: Optional[Callable] = None,
    now: Callable[[], float] = time.time,
) -> int:
    """Wait for the old session to go idle, then replace it. Idempotent per role.

    Daemon-hosted turns are observed through the Devin ACP session metadata:
    the lock file names the long-lived shared daemon rather than the turn, so
    it cannot serve as a busy/idle signal. A turn that never ends would starve
    the rotation forever, so once the rotation has been pending for
    force_interrupt — measured from the request marker, so a long-wedged
    rotation fires at once in a freshly started executor — and rotation_overdue
    justifies it, the executor closes every lane client attached to the old
    session; in the daemon model the turn is released when its last client
    disconnects. Legacy in-process print clients are still ended through their
    lock-holder process; foreign interactive clients are reported but never
    killed. The session itself is kept; the successor picks the work up from
    the handoff notes, worktrees and commits.
    """

    from .lifecycle import reset_role
    from .sessions import open_terminal_window, window_open, write_launcher
    from .teardown import ProcessRef, terminate_processes

    terminate_fn = terminate_fn or terminate_processes
    reset_fn = reset_fn or reset_role
    window_open_fn = window_open_fn or window_open
    open_window_fn = open_window_fn or open_terminal_window
    root = Path(root).expanduser().resolve()
    validate_role(role)
    locks = root / "state" / "locks"

    def emit(message: str) -> None:
        log("[%s] %s" % (timestamp(), message))

    try:
        with interprocess_lock(locks / ("rotate-" + role + ".lock"), blocking=False):
            mailbox = open_mailbox(root)
            target = mailbox.target_for(role)
            old_session = clean_scalar(target.get("session_id", ""))
            adapter = adapter or create_adapter(target.get("adapter", "devin"))
            waited = 0.0
            uninterruptible_reported = False
            while True:
                activity = adapter_session_activity(adapter, target)
                if activity.state == "idle":
                    close_adapter(adapter)
                    if session_id_for(root, role) != old_session:
                        emit("role %r was already rotated; nothing to do" % role)
                        clear_request(root, role)
                        return 0
                    had_window = window_open_fn(old_session)
                    closed = close_windows_fn(root, old_session)
                    if closed:
                        emit(
                            "closed the old %r window (pid %s); session %s is kept"
                            % (role, ", ".join(map(str, closed)), old_session)
                        )
                    archive_rotation_letter(root, role, mailbox)
                    new_session = reset_fn(root, role, log=emit)
                    break
                try:
                    request_age = now() - request_marker(root, role).stat().st_mtime
                except OSError:
                    request_age = 0.0
                if request_age >= force_interrupt and rotation_overdue(root, role):
                    if activity.state in ("working", "unknown"):
                        closed = close_windows_fn(root, old_session)
                        if closed:
                            emit(
                                "closed old %r client(s) (pid %s) to interrupt the busy turn: rotation has been pending %.0f minutes"
                                % (role, ", ".join(map(str, closed)), request_age / 60.0)
                            )
                        elif activity.lock is not None and lock_represents_turn(activity.lock):
                            ref = ProcessRef(activity.lock.pid, "devin", activity.lock.command)
                            terminate_fn([ref])
                            emit(
                                "interrupted the legacy in-process %r turn (pid %d): rotation has been pending %.0f minutes; "
                                "the handoff notes cover the work it was doing" % (role, activity.lock.pid, request_age / 60.0)
                            )
                        elif not uninterruptible_reported:
                            uninterruptible_reported = True
                            emit(
                                "cannot interrupt the busy %r turn automatically (%s); waiting for it to reach a boundary"
                                % (role, activity.detail or "no interruptible client or turn handle")
                            )
                    elif activity.lock is not None and lock_represents_turn(activity.lock):
                        ref = ProcessRef(activity.lock.pid, "devin", activity.lock.command)
                        terminate_fn([ref])
                        emit(
                            "interrupted the legacy in-process %r turn (pid %d): rotation has been pending %.0f minutes; "
                            "the handoff notes cover the work it was doing" % (role, activity.lock.pid, request_age / 60.0)
                        )
                    elif not uninterruptible_reported:
                        uninterruptible_reported = True
                        if activity.state == "external":
                            detail = "foreign interactive clients are left alone"
                        else:
                            detail = "session state could not be determined"
                        emit(
                            "%r session is not interruptible automatically (%s; %s)"
                            % (role, activity.detail or activity.state, detail)
                        )
                if waited >= max_wait:
                    emit("role %r session stayed busy for %.0fs; rotation abandoned" % (role, waited))
                    return 5
                sleep(ROTATE_POLL_SECONDS)
                waited += ROTATE_POLL_SECONDS
            mailbox.send(
                to=role,
                sender="agentpost",
                message_type="instruction",
                subject="handoff complete: you are the fresh session for this role",
                body=kickoff_letter_body(root, role),
            )
            clear_request(root, role)
            if had_window:
                cfg = load_team(root).role(role)
                open_window_fn(write_launcher(root, cfg, new_session))
                emit("opened a window for the new %r session" % role)
            # the kickoff letter guarantees the successor is woken even when no other
            # mail is open; if this wake-up fails to land, the watchdog retries it
            notify(mailbox, role)
            return 0
    except LockUnavailable:
        emit("rotation for %r is already running; skipping duplicate" % role)
        return 0
    finally:
        close_adapter(adapter)
