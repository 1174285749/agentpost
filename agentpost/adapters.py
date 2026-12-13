"""Wake-up adapter interface and the Devin CLI adapter."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .mailbox import AgentpostError, clean_scalar

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class LockInfo:
    pid: int
    command: str
    path: Path


@dataclass(frozen=True)
class WakeResult:
    ok: bool
    returncode: int
    output: str
    transient: bool
    command: List[str]


class AdapterError(AgentpostError):
    """Raised for wake-up adapter configuration errors."""


class WakeAdapter:
    """Minimal interface a harness adapter must implement."""

    name = "base"

    def candidate_process_models(self, target: Dict[str, object]) -> List[Optional[str]]:
        return [None]

    def active_lock(self, target: Dict[str, object]) -> Optional[LockInfo]:
        return None

    def wake(self, target: Dict[str, object], prompt: str, process_model: Optional[str] = None) -> WakeResult:
        raise NotImplementedError


class DevinAdapter(WakeAdapter):
    """Inject a wake-up prompt into an existing Devin CLI session.

    Devin sometimes prints a busy/disconnected transport message while exiting
    with status 0. A zero return code is therefore not sufficient evidence of
    delivery; known transport failure text in the combined output is treated
    as a failed attempt.
    """

    name = "devin"

    TRANSIENT_MARKERS = (
        "Connection error, send a message to continue retrying",
        "Agent connection lost",
        "agent child exited",
        "send a message to continue retrying",
        "Internal error",
        "Incoming transport closed",
        "Wait for the current turn",
    )
    FAILURE_MARKERS = TRANSIENT_MARKERS + ("session_locked",)

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run, home: Optional[Path] = None):
        self.runner = runner
        self.home = home or Path.home()

    def candidate_process_models(self, target: Dict[str, object]) -> List[Optional[str]]:
        configured = clean_scalar(target.get("process_model", ""))
        if configured:
            return [configured]
        # in-process on purpose: the process hosting the agent is the process
        # holding the session lock, so lifecycle management (idle detection,
        # interrupting a wedged turn) is ordinary process management. In the
        # shared-daemon model the turn outlives any client and the lock file
        # names the daemon, which made both impossible.
        return ["in-process"]

    def session_lock_path(self, session_id: str) -> Path:
        return self.home / ".local" / "share" / "devin" / "cli" / "session_locks" / (session_id + ".lock")

    def active_lock(self, target: Dict[str, object]) -> Optional[LockInfo]:
        session_id = clean_scalar(target.get("session_id", ""))
        if not SESSION_ID_RE.fullmatch(session_id):
            return None
        lock_path = self.session_lock_path(session_id)
        try:
            pid_text = lock_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not pid_text.isdigit():
            return None
        pid = int(pid_text)

        try:
            ps = self.runner(
                ["ps", "-p", str(pid), "-o", "command="],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, TypeError):
            return None
        if ps.returncode != 0:
            return None
        command = (ps.stdout or "").strip()
        if "devin daemon run" in command:
            return None
        if not ("devin acp" in command or command.startswith("devin")):
            return None

        # Lock files can outlive the process that created them. Only treat the
        # lock as active when the live client still has this lock file open.
        # If lsof is unavailable, stay conservative because the pid is a Devin
        # client and the lock file exists.
        try:
            lsof = self.runner(
                ["lsof", "-p", str(pid)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, TypeError):
            return LockInfo(pid=pid, command=command, path=lock_path)
        if lsof.returncode == 0 and str(lock_path) not in (lsof.stdout or ""):
            return None
        return LockInfo(pid=pid, command=command, path=lock_path)

    def build_command(self, target: Dict[str, object], process_model: Optional[str], prompt: str) -> List[str]:
        session_id = clean_scalar(target.get("session_id", ""))
        if not SESSION_ID_RE.fullmatch(session_id):
            raise AdapterError("invalid or empty Devin session_id %r" % session_id)
        executable = clean_scalar(target.get("devin_executable", "")) or "devin"
        command = [executable]
        if process_model:
            command.append("--process-model=" + process_model)
        if target.get("sandbox") is True:
            command.append("--sandbox")
        if target.get("respect_workspace_trust") is False:
            command.extend(["--respect-workspace-trust", "false"])
        command.extend(["-r", session_id, "-p", "--", prompt])
        return command

    def wake(self, target: Dict[str, object], prompt: str, process_model: Optional[str] = None) -> WakeResult:
        command = self.build_command(target, process_model, prompt)
        cwd = clean_scalar(target.get("cwd", "")) or None
        try:
            proc = self.runner(
                command,
                cwd=cwd,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            return WakeResult(False, 127, str(exc), False, command)
        output = proc.stdout or ""
        failed_output = any(marker in output for marker in self.FAILURE_MARKERS)
        transient = any(marker in output for marker in self.TRANSIENT_MARKERS)
        ok = proc.returncode == 0 and not failed_output
        return WakeResult(ok, proc.returncode, output, transient, command)


def create_adapter(name: object) -> WakeAdapter:
    adapter_name = clean_scalar(name or "devin") or "devin"
    if adapter_name == "devin":
        return DevinAdapter()
    raise AdapterError("unknown wake-up adapter %r" % adapter_name)
