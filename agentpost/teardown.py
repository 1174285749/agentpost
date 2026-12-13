"""One-command teardown of a team lane.

`teardown` is the inverse of `up` plus cleanup: stop both watchdog flavors,
terminate lane processes (notifiers, watchers, attached Devin clients),
delete the lane's Devin sessions, archive the whole root into a tarball, and
remove the root directory. Every destructive step is reported, and the
mailbox directory is never removed unless the archive step succeeded (or was
explicitly skipped with --no-archive).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import hostsetup
from .lifecycle import stop_watchdog, watchdog_running
from .mailbox import Mailbox, clean_scalar
from .sessions import pid_alive
from .team import TeamError, backup_file, is_team_root, load_state, load_team, save_state, state_path

Runner = Callable[..., subprocess.CompletedProcess]
LogFn = Callable[[str], None]

TERM_WAIT_SECONDS = 3.0


def default_runner(command, **kwargs):
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.STDOUT)
    kwargs.setdefault("text", True)
    return subprocess.run(command, **kwargs)


class LaneSession:
    def __init__(self, role: str, session_id: str, retired: bool, executable: str):
        self.role = role
        self.session_id = session_id
        self.retired = retired
        self.executable = executable

    def as_dict(self) -> Dict[str, object]:
        return {
            "role": self.role,
            "session_id": self.session_id,
            "retired": self.retired,
            "executable": self.executable,
        }


class ProcessRef:
    def __init__(self, pid: int, kind: str, command: str):
        self.pid = pid
        self.kind = kind
        self.command = command


class TeardownPlan:
    """Facts gathered before execution; also drives --dry-run output."""

    def __init__(self, root: Path):
        self.root = root
        self.open_letters: Dict[str, List[str]] = {}  # role -> [subjects]
        self.sessions: List[LaneSession] = []
        self.watchdog_pid: Optional[int] = None
        self.launchd_plist: Optional[Path] = None
        self.processes: List[ProcessRef] = []
        self.worktrees: List[Tuple[str, Path, str]] = []  # (role, worktree path, repo)

    @property
    def open_count(self) -> int:
        return sum(len(subjects) for subjects in self.open_letters.values())


def looks_like_root(root: Path) -> bool:
    return (
        is_team_root(root)
        or (root / "agentbus.json").exists()
        or (root / "mailbox").is_dir()
    )


def lane_sessions(root: Path) -> List[LaneSession]:
    """Current and retired sessions for both v2 (state.json) and v0 (agentbus.json) roots."""

    root = Path(root)
    sessions: List[LaneSession] = []
    if is_team_root(root):
        state = load_state(root)
        executables = _v2_executables(root)
        for role, entry in sorted(state.get("sessions", {}).items()):
            if not isinstance(entry, dict):
                continue
            executable = executables.get(role, "devin")
            current = clean_scalar(entry.get("session_id", ""))
            if current:
                sessions.append(LaneSession(role, current, retired=False, executable=executable))
            previous = entry.get("previous", [])
            if isinstance(previous, list):
                for item in previous:
                    if not isinstance(item, dict):
                        continue
                    retired_id = clean_scalar(item.get("session_id", ""))
                    if retired_id and retired_id != current:
                        sessions.append(LaneSession(role, retired_id, retired=True, executable=executable))
        return sessions

    config_path = root / "agentbus.json"
    if config_path.exists():
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
        roles = config.get("roles", {}) if isinstance(config, dict) else {}
        if isinstance(roles, dict):
            for role, target in sorted(roles.items()):
                if not isinstance(target, dict):
                    continue
                session_id = clean_scalar(target.get("session_id", ""))
                if session_id and not session_id.startswith("replace-with"):
                    executable = clean_scalar(target.get("devin_executable", "")) or "devin"
                    sessions.append(LaneSession(role, session_id, retired=False, executable=executable))
    return sessions


def _v2_executables(root: Path) -> Dict[str, str]:
    try:
        data = json.loads((Path(root) / "team.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    defaults = data.get("defaults", {}) if isinstance(data.get("defaults"), dict) else {}
    default_exe = clean_scalar(defaults.get("devin_executable", "")) or "devin"
    result: Dict[str, str] = {}
    roles = data.get("roles", {})
    if isinstance(roles, dict):
        for role, cfg in roles.items():
            if isinstance(cfg, dict):
                result[role] = clean_scalar(cfg.get("devin_executable", "")) or default_exe
    return result


def open_letter_subjects(root: Path) -> Dict[str, List[str]]:
    mailbox = Mailbox(root)
    found: Dict[str, List[str]] = {}
    for role in mailbox.discover_roles():
        subjects = [letter.subject or str(letter.path.name) for letter in mailbox.open_letters(role)]
        if subjects:
            found[role] = subjects
    return found


def scan_lane_processes(
    root: Path,
    session_ids: List[str],
    runner: Runner = default_runner,
    exclude_pids: Optional[List[int]] = None,
) -> List[ProcessRef]:
    """Best-effort ps scan for processes that belong to this lane.

    Two kinds: agentpost/agentbus commands referencing this root (notifiers,
    watchers), and devin client processes referencing one of the lane's
    session ids. Anything merely mentioning the root path without an
    agentpost/devin token (an editor, a shell) is not matched.
    """

    try:
        proc = runner(["ps", "ax", "-o", "pid=,command="], timeout=15)
    except (OSError, subprocess.TimeoutExpired, TypeError):
        return []
    if proc.returncode != 0:
        return []
    excluded = set(exclude_pids or [])
    excluded.add(os.getpid())
    excluded.add(os.getppid())  # e.g. a `bash -c` wrapper quoting this command
    refs: List[ProcessRef] = []
    root_text = str(root)
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        command = parts[1]
        if pid in excluded:
            continue
        # devin clients first: a wake prompt quotes the lane root and the word
        # 'agentpost' verbatim, so checking the root first misclassifies exactly
        # the print clients that own turns. agentpost's own argv never carries a
        # session id, so the two checks do not overlap in the other direction.
        if "devin" in command and any(session_id in command for session_id in session_ids if session_id):
            refs.append(ProcessRef(pid, "devin", command))
            continue
        if root_text in command and ("agentpost" in command or "agentbus" in command):
            refs.append(ProcessRef(pid, "agentpost", command))
    return refs


def terminate_processes(
    refs: List[ProcessRef],
    kill_fn: Callable[[int, int], None] = os.kill,
    alive_fn: Callable[[int], bool] = pid_alive,
    sleep_fn: Callable[[float], None] = time.sleep,
    wait_seconds: float = TERM_WAIT_SECONDS,
) -> Tuple[List[int], List[int]]:
    """SIGTERM every ref, bounded wait, SIGKILL survivors.

    Returns (terminated, killed) pid lists. Pids that were already gone count
    as terminated. Survivors of SIGKILL are reported in `killed` too; callers
    can re-check with pid_alive if they care.
    """

    terminated: List[int] = []
    killed: List[int] = []
    for ref in refs:
        try:
            kill_fn(ref.pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + wait_seconds
    pending = [ref.pid for ref in refs]
    while pending and time.time() < deadline:
        pending = [pid for pid in pending if alive_fn(pid)]
        if pending:
            sleep_fn(0.2)
    still_alive = [pid for pid in (ref.pid for ref in refs) if alive_fn(pid)]
    for pid in [ref.pid for ref in refs]:
        if pid in still_alive:
            try:
                kill_fn(pid, signal.SIGKILL)
            except OSError:
                pass
            killed.append(pid)
        else:
            terminated.append(pid)
    return terminated, killed


def delete_devin_session(executable: str, session_id: str, runner: Runner = default_runner) -> Tuple[bool, str]:
    """Delete one session. 'no session found' counts as success: teardown is idempotent."""

    try:
        proc = runner([executable, "rm", "--force", session_id], timeout=120)
    except (OSError, subprocess.TimeoutExpired, TypeError) as exc:
        return False, "could not run %s rm: %s" % (executable, exc)
    output = (proc.stdout or "").strip()
    if proc.returncode == 0 or "no session found" in output:
        return True, output
    tail = output.splitlines()[-1] if output else "rc=%d" % proc.returncode
    return False, tail


def archive_root(root: Path, archive_dir: Path, stamp: Optional[str] = None) -> Path:
    """Write <root.name>-teardown-<stamp>.tar.gz into archive_dir; never overwrite."""

    root = Path(root)
    archive_dir = Path(archive_dir).expanduser()
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    target = archive_dir / ("%s-teardown-%s.tar.gz" % (root.name, stamp))
    counter = 1
    while target.exists():
        target = archive_dir / ("%s-teardown-%s.%d.tar.gz" % (root.name, stamp, counter))
        counter += 1
    with tarfile.open(str(target), "w:gz") as bundle:
        bundle.add(str(root), arcname=root.name)
    return target


def clear_session_state(root: Path, deleted_ids: List[str]) -> None:
    """Blank exactly the deleted session ids in state files so the archive and
    any surviving directory do not claim live sessions that are gone. Entries
    for sessions that could not be deleted are kept as they are."""

    root = Path(root)
    deleted = set(deleted_ids)
    if not deleted:
        return
    if is_team_root(root):
        path = state_path(root)
        if not path.exists():
            return
        state = load_state(root)
        changed = False
        for entry in state.get("sessions", {}).values():
            if isinstance(entry, dict) and clean_scalar(entry.get("session_id", "")) in deleted:
                entry["session_id"] = ""
                entry["torn_down_at"] = time.strftime("%F %T")
                changed = True
        if changed:
            backup_file(path, root / "state" / "backups")
            save_state(root, state)
        return
    config_path = root / "agentbus.json"
    if not config_path.exists():
        return
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    roles = config.get("roles", {})
    if not isinstance(roles, dict):
        return
    changed = False
    for target in roles.values():
        if isinstance(target, dict) and clean_scalar(target.get("session_id", "")) in deleted:
            target["session_id"] = ""
            target["torn_down_at"] = time.strftime("%F %T")
            changed = True
    if changed:
        backup_file(config_path, root / "state" / "backups")
        config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def lane_worktrees(root: Path) -> List[Tuple[str, Path, str]]:
    """Declared git worktrees that exist outside the root and survive teardown."""

    if not is_team_root(root):
        return []
    try:
        team = load_team(root)
    except TeamError:
        return []
    found: List[Tuple[str, Path, str]] = []
    for name in team.role_names():
        cfg = team.roles[name]
        if not cfg.worktree:
            continue
        wt = cfg.cwd_path()
        if wt.exists() and wt != root and root not in wt.parents:
            found.append((name, wt, cfg.worktree.get("repo", "")))
    return found


def gather_plan(root: Path, runner: Runner = default_runner) -> TeardownPlan:
    root = Path(root).expanduser().resolve()
    plan = TeardownPlan(root)
    plan.open_letters = open_letter_subjects(root)
    plan.sessions = lane_sessions(root)
    plan.worktrees = lane_worktrees(root)
    plan.watchdog_pid = watchdog_running(root)
    plist = hostsetup.launchd_plist_path(root)
    plan.launchd_plist = plist if plist.exists() else None
    session_ids = [session.session_id for session in plan.sessions]
    plan.processes = scan_lane_processes(root, session_ids, runner=runner)
    return plan


def describe_plan(plan: TeardownPlan, log: LogFn) -> None:
    log("teardown plan for %s" % plan.root)
    if plan.open_count:
        log("  open letters: %d" % plan.open_count)
        for role, subjects in sorted(plan.open_letters.items()):
            for subject in subjects[:10]:
                log("    to-%s: %s" % (role, subject))
    else:
        log("  open letters: none")
    if plan.sessions:
        for session in plan.sessions:
            marker = "retired" if session.retired else "current"
            log("  session: %s (%s, role %s)" % (session.session_id, marker, session.role))
    else:
        log("  sessions: none")
    log("  background watchdog: %s" % ("pid %d" % plan.watchdog_pid if plan.watchdog_pid else "not running"))
    log("  launchd watchdog: %s" % (str(plan.launchd_plist) if plan.launchd_plist else "not installed"))
    if plan.processes:
        for ref in plan.processes:
            log("  process: pid %d (%s) %s" % (ref.pid, ref.kind, ref.command[:120]))
    else:
        log("  lane processes: none")
    for role, wt, repo in plan.worktrees:
        log("  worktree left in place: %s (role %s); remove it with: git -C %s worktree remove %s" % (wt, role, repo, wt))


def teardown(
    root: Path,
    *,
    dry_run: bool = False,
    force: bool = False,
    keep_sessions: bool = False,
    keep_dir: bool = False,
    archive: bool = True,
    archive_dir: Optional[Path] = None,
    log: LogFn = print,
    runner: Runner = default_runner,
    kill_fn: Callable[[int, int], None] = os.kill,
    alive_fn: Callable[[int], bool] = pid_alive,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Tear down one lane. Exit codes: 0 done, 1 partial failure, 2 refused."""

    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise TeamError("teardown root %s does not exist or is not a directory" % root)
    if root == Path(root.anchor) or root == Path.home():
        raise TeamError("refusing to tear down %s: not an agentpost team root" % root)
    if not looks_like_root(root):
        raise TeamError(
            "refusing to tear down %s: no team.json, agentbus.json or mailbox/ found; "
            "this does not look like an agentpost root" % root
        )

    archive_dir = Path(archive_dir).expanduser() if archive_dir else root.parent
    if archive_dir == root or root in archive_dir.parents:
        raise TeamError("archive directory %s must not be inside the root being removed" % archive_dir)

    plan = gather_plan(root, runner=runner)
    describe_plan(plan, log)

    if plan.open_count and not force and not dry_run:
        log("")
        log("refusing to tear down: %d open letter(s) still need processing" % plan.open_count)
        log("process or reassign them first, or rerun with --force to archive everything as-is")
        return 2

    if dry_run:
        if plan.open_count and not force:
            log("")
            log("note: real execution would refuse here without --force (%d open letter(s))" % plan.open_count)
        steps = []
        if plan.watchdog_pid:
            steps.append("stop background watchdog (pid %d)" % plan.watchdog_pid)
        if plan.launchd_plist:
            steps.append("uninstall launchd watchdog %s" % plan.launchd_plist)
        if plan.processes:
            steps.append("terminate %d lane process(es)" % len(plan.processes))
        if plan.sessions and not keep_sessions:
            steps.append("delete %d devin session(s)" % len(plan.sessions))
        if archive:
            steps.append("archive root into %s" % archive_dir)
        if not keep_dir:
            steps.append("remove %s" % root)
        log("")
        for step in steps:
            log("would " + step)
        if not steps:
            log("nothing to do")
        return 0

    failures: List[str] = []

    pid = stop_watchdog(root)
    if pid is not None:
        log("stopped background watchdog (pid %d)" % pid)

    if plan.launchd_plist:
        try:
            hostsetup.uninstall_watchdog(root, runner=runner, out=log)
        except Exception as exc:  # launchd removal must not block the rest
            failures.append("launchd watchdog uninstall failed: %s" % exc)
            log("warning: launchd watchdog uninstall failed: %s" % exc)

    if plan.processes:
        terminated, killed = terminate_processes(
            plan.processes, kill_fn=kill_fn, alive_fn=alive_fn, sleep_fn=sleep_fn
        )
        log("terminated %d lane process(es)%s" % (len(terminated), ", %d needed SIGKILL" % len(killed) if killed else ""))

    if keep_sessions:
        if plan.sessions:
            log("keeping %d devin session(s) (--keep-sessions)" % len(plan.sessions))
    else:
        deleted_ids: List[str] = []
        for session in plan.sessions:
            ok, detail = delete_devin_session(session.executable, session.session_id, runner=runner)
            if ok:
                deleted_ids.append(session.session_id)
                log("deleted session %s (role %s)" % (session.session_id, session.role))
            else:
                failures.append("session %s (role %s): %s" % (session.session_id, session.role, detail))
                log("warning: could not delete session %s: %s" % (session.session_id, detail))
        clear_session_state(root, deleted_ids)

    archived: Optional[Path] = None
    if archive:
        try:
            archived = archive_root(root, archive_dir)
            log("archived root to %s" % archived)
        except OSError as exc:
            failures.append("archive failed: %s" % exc)
            log("warning: archive failed: %s" % exc)

    if keep_dir:
        log("keeping root directory %s (--keep-dir)" % root)
    elif archive and archived is None:
        log("NOT removing %s: the archive step did not complete, so the letters would be lost" % root)
        failures.append("root removal skipped because archiving failed")
    else:
        shutil.rmtree(str(root))
        log("removed %s" % root)

    if failures:
        log("")
        log("teardown finished with %d problem(s):" % len(failures))
        for failure in failures:
            log("  - %s" % failure)
        return 1
    log("teardown complete")
    return 0
