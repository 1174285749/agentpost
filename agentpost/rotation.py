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
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .adapters import WakeAdapter, create_adapter
from .mailbox import LockUnavailable, atomic_write_text, clean_scalar, interprocess_lock, validate_role
from .notify import child_environment, queue_notification, timestamp
from .team import Team, TeamError, backup_file, load_state, load_team, open_mailbox, session_id_for

LogFn = Callable[[str], None]

COMPACTIONS_FILE = "compactions.json"
HOOK_CONFIG = Path(".devin") / "config.local.json"
HOOK_EVENT = "PostCompaction"
ROTATE_LOG = "rotate.log"
ROTATE_POLL_SECONDS = 15.0
ROTATE_MAX_WAIT_SECONDS = 6 * 3600.0


def notes_path(root: Path, role: str) -> Path:
    return Path(root) / "state" / "handoff" / (role + "-notes.md")


def compactions_path(root: Path) -> Path:
    return Path(root) / "state" / COMPACTIONS_FILE


def hook_command(root: Path) -> str:
    from .lifecycle import agentpost_command

    return "%s --root %s compacted" % (agentpost_command(), shlex.quote(str(root)))


def _has_command(entries: object, command: str) -> bool:
    if not isinstance(entries, list):
        return False
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(hooks, list) and any(isinstance(h, dict) and h.get("command") == command for h in hooks):
            return True
    return False


def converge_compaction_hooks(root: Path, team: Team, dry_run: bool = False, log: LogFn = print) -> List[str]:
    """Register the PostCompaction hook in each rotating role's workspace.

    The hook lives in `<cwd>/.devin/config.local.json` (the local, untracked
    override). Entries are only ever appended; everything else is left alone.
    Roles sharing a working directory share one entry per team root.
    """

    root = Path(root).expanduser().resolve()
    command = hook_command(root)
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
                log("warning: cannot add the compaction hook to %s (%s); automatic rotation is off for role %r"
                    % (config_path, exc, name))
                continue
        hooks = data.setdefault("hooks", {})
        entries = hooks.setdefault(HOOK_EVENT, []) if isinstance(hooks, dict) else None
        if not isinstance(entries, list):
            log("warning: %s has an unexpected 'hooks' shape; automatic rotation is off for role %r" % (config_path, name))
            continue
        if _has_command(entries, command):
            continue
        actions.append("register compaction hook in %s (role %r)" % (config_path, name))
        if dry_run:
            continue
        entries.append({"matcher": "", "hooks": [{"type": "command", "command": command}]})
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if config_path.exists():
            backup_file(config_path, config_path.parent / "backups")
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
            "2. Write the handoff notes (overwrite the file): %s" % notes_path(root, role),
            "   Cover: the current goal; each open letter and its state; worktrees, branches, PRs and",
            "   commits; uncommitted changes; running processes or jobs and how to check them; temporary",
            "   files or scripts that matter; decisions made and why; next steps in order; what not to do.",
            "3. Archive this letter, then run as your LAST action and end your turn:",
            "   %s --root %s rotate %s" % (agentpost_command(), root_arg, role),
            "",
            "A fresh session takes over automatically after this turn ends and reads your notes first.",
            "Do not start new work after running the rotate command.",
        ]
    )


def record_compaction(root: Path, payload: str, notify: Callable = queue_notification) -> Optional[str]:
    """Count one compaction for the session in the hook payload.

    Returns text to inject into the compacted session's context, or None.
    Sessions that do not belong to this team are ignored.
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
        if not isinstance(entry, dict) or entry.get("session_id") != session_id:
            entry = {"session_id": session_id, "count": 0}
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last_at"] = timestamp()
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
        counts[role] = entry
        atomic_write_text(path, json.dumps(counts, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    if not due:
        return None
    return (
        "[agentpost] This session has been compacted %d times. Letter %s in your inbox asks you to write "
        "handoff notes and rotate to a fresh session. Do it at the next safe point." % (entry["count"], entry["letter"])
    )


def request_rotation(root: Path, role: str, spawn: Callable = subprocess.Popen) -> int:
    """Queue a detached rotation that runs once the role's current turn ends."""

    root = Path(root).expanduser().resolve()
    validate_role(role)
    load_team(root).role(role)
    if not session_id_for(root, role):
        raise TeamError("role %r has no session yet; run 'agentpost up' first" % role)
    notes = notes_path(root, role)
    if not notes.exists() or not notes.read_text(encoding="utf-8").strip():
        raise TeamError("write the handoff notes to %s before requesting rotation" % notes)
    log_path = root / "state" / ROTATE_LOG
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


def close_session_windows(
    root: Path, session_id: str, runner: Optional[Callable] = None, terminate: Optional[Callable] = None
) -> List[int]:
    """Terminate interactive Devin clients still attached to a retired session.

    Only the client process ends; the session itself is kept. Print turns
    (`-p`) are left alone: rotation already waited for those to finish.
    """

    from .teardown import default_runner, scan_lane_processes, terminate_processes

    refs = [
        ref
        for ref in scan_lane_processes(root, [session_id], runner=runner or default_runner)
        if ref.kind == "devin" and "-r" in ref.command.split() and not {"-p", "--print"} & set(ref.command.split())
    ]
    terminated, killed = (terminate or terminate_processes)(refs)
    return terminated + killed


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
) -> int:
    """Wait for the old session to go idle, then replace it. Idempotent per role."""

    from .lifecycle import reset_role
    from .sessions import open_terminal_window, window_open, write_launcher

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
            while True:
                # holding the notify lock keeps the watchdog from waking the old session again
                try:
                    with interprocess_lock(locks / ("notify-" + role + ".lock"), blocking=False):
                        if adapter.active_lock(target) is None:
                            if session_id_for(root, role) != old_session:
                                emit("role %r was already rotated; nothing to do" % role)
                                return 0
                            had_window = window_open_fn(old_session)
                            new_session = reset_fn(root, role, log=emit)
                            break
                except LockUnavailable:
                    pass
                if waited >= max_wait:
                    emit("role %r session stayed busy for %.0fs; rotation abandoned" % (role, waited))
                    return 5
                sleep(ROTATE_POLL_SECONDS)
                waited += ROTATE_POLL_SECONDS
            closed = close_windows_fn(root, old_session)
            if closed:
                emit("closed the old %r window (pid %s); session %s is kept" % (role, ", ".join(map(str, closed)), old_session))
            if had_window:
                cfg = load_team(root).role(role)
                open_window_fn(write_launcher(root, cfg, new_session))
                emit("opened a window for the new %r session" % role)
            if mailbox.has_open(role):
                notify(mailbox, role)
            return 0
    except LockUnavailable:
        emit("rotation for %r is already running; skipping duplicate" % role)
        return 0
