"""Devin session lifecycle: creation, discovery, and terminal windows.

All subprocess interaction goes through injectable runners so tests never
need a real Devin installation.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

from .mailbox import atomic_write_text, clean_scalar
from .team import TeamError

Runner = Callable[..., subprocess.CompletedProcess]

SESSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def default_runner(command, **kwargs):
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.STDOUT)
    kwargs.setdefault("text", True)
    return subprocess.run(command, **kwargs)


def devin_executable(cfg) -> str:
    return getattr(cfg, "devin_executable", "") or "devin"


def session_flags(cfg, default_process_model: str = "") -> List[str]:
    """Flags shared by session creation and window attachment.

    The process model default belongs to the call site: print-mode turns
    (creation, wake-ups) run in-process so the lock holder's life is the turn,
    while interactive windows stay in the shared daemon so they do not hold
    the session lock. An explicit process_model in the team config wins either
    way.
    """

    flags: List[str] = []
    process_model = clean_scalar(getattr(cfg, "process_model", "")) or default_process_model
    if process_model:
        flags.append("--process-model=" + process_model)
    if getattr(cfg, "sandbox", False):
        flags.append("--sandbox")
    if getattr(cfg, "respect_workspace_trust", True) is False:
        flags.extend(["--respect-workspace-trust", "false"])
    permission_mode = clean_scalar(getattr(cfg, "permission_mode", ""))
    if permission_mode:
        flags.extend(["--permission-mode", permission_mode])
    model = clean_scalar(getattr(cfg, "model", ""))
    if model:
        flags.extend(["--model", model])
    return flags


def parse_session_listing(output: str) -> Set[str]:
    """Extract session ids from `devin list --format json` output.

    The exact schema is not part of the Devin CLI contract, so parsing is
    defensive: any string value under an id-like key of a session object is
    accepted, as are bare string entries.
    """

    try:
        data = json.loads(output)
    except (ValueError, TypeError):
        return set()
    if isinstance(data, dict):
        for key in ("sessions", "results", "items", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        return set()
    found: Set[str] = set()
    for entry in data:
        if isinstance(entry, str) and SESSION_TOKEN_RE.fullmatch(entry):
            found.add(entry)
            continue
        if not isinstance(entry, dict):
            continue
        for key in ("session_id", "id", "session", "name"):
            value = entry.get(key)
            if isinstance(value, str) and SESSION_TOKEN_RE.fullmatch(value):
                found.add(value)
                break
    return found


def list_sessions(cwd: Path, executable: str, runner: Runner = default_runner) -> Set[str]:
    try:
        proc = runner(
            [executable, "list", "--format", "json"],
            cwd=str(cwd),
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired, TypeError):
        return set()
    if proc.returncode != 0:
        return set()
    return parse_session_listing(proc.stdout or "")


def create_session(cfg, prompt: str, runner: Runner = default_runner) -> str:
    """Create a persistent session for a role by running its bootstrap turn.

    The new session id is found by diffing `devin list` before and after the
    bootstrap turn; ambiguity is reported honestly rather than guessed.
    """

    cwd = cfg.cwd_path()
    executable = devin_executable(cfg)
    before = list_sessions(cwd, executable, runner)
    command = [executable] + session_flags(cfg, "in-process") + ["-p", "--", prompt]
    try:
        proc = runner(command, cwd=str(cwd))
    except OSError as exc:
        raise TeamError("could not run %s for role %r: %s" % (executable, cfg.name, exc))
    output = (proc.stdout or "").strip()
    tail = "\n".join(output.splitlines()[-8:])
    if proc.returncode != 0:
        raise TeamError(
            "bootstrap turn for role %r failed rc=%d:\n%s" % (cfg.name, proc.returncode, tail)
        )
    after = list_sessions(cwd, executable, runner)
    new_ids = sorted(after - before)
    if len(new_ids) == 1:
        return new_ids[0]
    if not new_ids:
        raise TeamError(
            "bootstrap turn for role %r finished but no new session appeared in 'devin list'.\n"
            "output tail:\n%s" % (cfg.name, tail)
        )
    raise TeamError(
        "cannot tell which session belongs to role %r; new sessions appeared: %s"
        % (cfg.name, ", ".join(new_ids))
    )


def write_launcher(root: Path, cfg, session_id: str) -> Path:
    """Write launchers/<role>.command: a double-clickable window script."""

    launchers = Path(root) / "launchers"
    launchers.mkdir(parents=True, exist_ok=True)
    path = launchers / (cfg.name + ".command")
    command = [devin_executable(cfg)] + session_flags(cfg, "daemon") + ["-r", session_id]
    lines = [
        "#!/bin/bash",
        "# Generated by agentpost. Do not edit; run 'agentpost up' to regenerate.",
        "cd %s || exit 1" % shlex.quote(str(cfg.cwd_path())),
        "exec " + " ".join(shlex.quote(part) for part in command),
        "",
    ]
    atomic_write_text(path, "\n".join(lines))
    os.chmod(str(path), 0o755)
    return path


def window_open(session_id: str, runner: Runner = default_runner) -> bool:
    """Best-effort check: is an interactive client attached to this session?

    Heuristic: a live process whose command line references the session with
    `-r` but without `-p` (print turns are notifications, not windows).
    """

    try:
        proc = runner(["ps", "ax", "-o", "command="], timeout=15)
    except (OSError, subprocess.TimeoutExpired, TypeError):
        return False
    if proc.returncode != 0:
        return False
    for line in (proc.stdout or "").splitlines():
        if "devin" not in line or session_id not in line:
            continue
        if "-r" not in line.split():
            continue
        if "-p" in line.split() or "--print" in line.split():
            continue
        return True
    return False


def applescript_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def open_terminal_window(launcher_path: Path, runner: Runner = default_runner) -> None:
    script_command = 'tell application "Terminal" to do script "%s"' % applescript_escape(str(launcher_path))
    try:
        proc = runner(["osascript", "-e", script_command, "-e", 'tell application "Terminal" to activate'])
    except OSError as exc:
        raise TeamError("could not run osascript to open a Terminal window: %s" % exc)
    if proc.returncode != 0:
        output = (proc.stdout or "").strip().splitlines()
        tail = output[-1] if output else "unknown error"
        raise TeamError(
            "osascript could not open a Terminal window: %s\n"
            "check System Settings > Privacy & Security > Automation for Terminal access" % tail
        )


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
