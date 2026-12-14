"""Wake-up adapter interface and the Devin CLI adapter."""
from __future__ import annotations

import json
import queue as queue_module
import re
import subprocess
import threading
import time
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
    parent_pid: Optional[int] = None
    parent_command: str = ""


@dataclass(frozen=True)
class SessionActivity:
    state: str
    detail: str = ""
    lock: Optional[LockInfo] = None


@dataclass(frozen=True)
class WakeResult:
    ok: bool
    returncode: int
    output: str
    transient: bool
    command: List[str]


class AdapterError(AgentpostError):
    """Raised for wake-up adapter configuration errors."""


class _AcpProbeError(RuntimeError):
    pass


class _AcpRpc:
    def __init__(self, command: List[str], cwd: Optional[str], timeout: float = 12.0):
        self.timeout = timeout
        try:
            self.process = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise _AcpProbeError(str(exc))
        self.messages = queue_module.Queue()
        self.reader = threading.Thread(target=self._read_messages, daemon=True)
        self.reader.start()

    def _read_messages(self) -> None:
        try:
            for line in self.process.stdout or []:
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    pass
        except Exception:
            pass
        self.messages.put(None)

    def call(self, request_id: int, method: str, params: Dict[str, object]) -> Dict[str, object]:
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _AcpProbeError("timed out waiting for %s" % method)
            try:
                message = self.messages.get(timeout=remaining)
            except queue_module.Empty:
                raise _AcpProbeError("timed out waiting for %s" % method)
            if message is None:
                raise _AcpProbeError("ACP process exited before answering %s" % method)
            if not isinstance(message, dict) or message.get("id") != request_id:
                continue
            if "error" in message:
                raise _AcpProbeError(str(message["error"]))
            result = message.get("result", {})
            return result if isinstance(result, dict) else {}

    def _write(self, message: Dict[str, object]) -> None:
        try:
            stdin = self.process.stdin
            if stdin is None:
                raise _AcpProbeError("ACP process has no stdin pipe")
            stdin.write(json.dumps(message) + "\n")
            stdin.flush()
        except (OSError, BrokenPipeError) as exc:
            raise _AcpProbeError(str(exc))

    def close(self) -> None:
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
        except OSError:
            pass
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                try:
                    self.process.terminate()
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=1)
                except OSError:
                    pass
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


def lock_represents_turn(lock: LockInfo) -> bool:
    for command in (getattr(lock, "command", ""), getattr(lock, "parent_command", "")):
        parts = command.split()
        if "-p" in parts or "--print" in parts:
            return True
    return False


class WakeAdapter:
    """Minimal interface a harness adapter must implement."""

    name = "base"

    def candidate_process_models(self, target: Dict[str, object]) -> List[Optional[str]]:
        return [None]

    def active_lock(self, target: Dict[str, object]) -> Optional[LockInfo]:
        return None

    def session_activity(self, target: Dict[str, object]) -> SessionActivity:
        locked = self.active_lock(target)
        if locked is not None:
            return SessionActivity("external", "session is held by pid %d" % locked.pid, locked)
        return SessionActivity("idle")

    def wake(self, target: Dict[str, object], prompt: str, process_model: Optional[str] = None) -> WakeResult:
        raise NotImplementedError

    def close(self) -> None:
        """Release resources kept between calls, such as a reused status connection."""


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
        self._status_rpc: Optional[_AcpRpc] = None
        self._status_rpc_key: Optional[tuple] = None
        self._status_request_id = 0

    def candidate_process_models(self, target: Dict[str, object]) -> List[Optional[str]]:
        configured = clean_scalar(target.get("process_model", ""))
        if configured:
            return [configured]
        # daemon on purpose: only daemon-hosted sessions can be joined by a
        # wake-up client while an interactive window is open. An in-process
        # window (notably Devin Desktop's ACP host) owns the session lock and
        # makes external delivery impossible by construction.
        return ["daemon"]

    def session_lock_path(self, session_id: str) -> Path:
        return self.home / ".local" / "share" / "devin" / "cli" / "session_locks" / (session_id + ".lock")

    def active_lock(self, target: Dict[str, object], include_daemon: bool = False) -> Optional[LockInfo]:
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
                ["ps", "-p", str(pid), "-o", "ppid=", "-o", "command="],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, TypeError):
            return None
        if ps.returncode != 0:
            return None
        ps_line = (ps.stdout or "").strip()
        ps_parts = ps_line.split(None, 1)
        parent_pid = None
        parent_command = ""
        command = ps_line
        if len(ps_parts) == 2 and ps_parts[0].isdigit():
            parent_pid = int(ps_parts[0])
            command = ps_parts[1].strip()
        if parent_pid:
            try:
                parent_ps = self.runner(
                    ["ps", "-p", str(parent_pid), "-o", "command="],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                if parent_ps.returncode == 0:
                    parent_command = (parent_ps.stdout or "").strip()
            except (OSError, TypeError):
                pass
        is_daemon = "devin daemon run" in command
        if is_daemon and not include_daemon:
            return None
        if not is_daemon and not ("devin acp" in command or command.startswith("devin")):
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
            if is_daemon and not include_daemon:
                return None
            return LockInfo(pid=pid, command=command, path=lock_path, parent_pid=parent_pid, parent_command=parent_command)
        if lsof.returncode == 0 and str(lock_path) not in (lsof.stdout or ""):
            return None
        if is_daemon and not include_daemon:
            return None
        return LockInfo(pid=pid, command=command, path=lock_path, parent_pid=parent_pid, parent_command=parent_command)

    def daemon_lock(self, target: Dict[str, object]) -> Optional[LockInfo]:
        locked = self.active_lock(target, include_daemon=True)
        if locked is not None and "devin daemon run" in locked.command:
            return locked
        return None

    def _probe_daemon_session(self, target: Dict[str, object]) -> Dict[str, object]:
        result: Dict[str, object] = {"error": "", "found": False, "status": {}}
        session_id = clean_scalar(target.get("session_id", ""))
        if not SESSION_ID_RE.fullmatch(session_id):
            result["error"] = "invalid session id"
            return result
        executable = clean_scalar(target.get("devin_executable", "")) or "devin"
        raw_cwd = clean_scalar(target.get("cwd", ""))
        cwds: List[Optional[str]] = []
        if raw_cwd:
            cwds.append(raw_cwd)
            try:
                resolved = str(Path(raw_cwd).resolve())
                if resolved not in cwds:
                    cwds.append(resolved)
            except OSError:
                pass
        else:
            cwds.append(None)

        # Every newly initialized ACP client makes the Devin daemon restart the
        # MCP servers of the sessions it hosts, which drops their live browser
        # connections. Repeated probes (rotation polls every few seconds)
        # therefore reuse one connection; a stale one is replaced once.
        for attempt in range(2):
            reused = self._status_rpc is not None and self._status_rpc_key == (executable, raw_cwd)
            try:
                rpc = self._status_connection(executable, raw_cwd)
                status = self._find_session_status(rpc, cwds, session_id)
            except (OSError, _AcpProbeError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
                self.close()
                if reused and attempt == 0:
                    continue
                result["error"] = str(exc)
                return result
            if status is not None:
                result["found"] = True
                result["status"] = status
            return result
        return result

    def _status_connection(self, executable: str, raw_cwd: str) -> _AcpRpc:
        key = (executable, raw_cwd)
        if self._status_rpc is not None and self._status_rpc_key == key:
            return self._status_rpc
        self.close()
        rpc = _AcpRpc([executable, "acp", "--process-model=daemon"], raw_cwd or None)
        self._status_rpc, self._status_rpc_key = rpc, key
        rpc.call(
            self._next_status_request_id(),
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "agentpost", "version": "0"},
            },
        )
        return rpc

    def _next_status_request_id(self) -> int:
        self._status_request_id += 1
        return self._status_request_id

    def _find_session_status(self, rpc: _AcpRpc, cwds: List[Optional[str]], session_id: str) -> Optional[Dict[str, object]]:
        for cwd in cwds:
            cursor = ""
            for _ in range(20):
                params: Dict[str, object] = {}
                if cwd:
                    params["cwd"] = cwd
                if cursor:
                    params["cursor"] = cursor
                listing = rpc.call(self._next_status_request_id(), "session/list", params)
                sessions = listing.get("sessions", [])
                if not isinstance(sessions, list):
                    sessions = []
                for entry in sessions:
                    if not isinstance(entry, dict) or entry.get("sessionId") != session_id:
                        continue
                    meta = entry.get("_meta", {})
                    status = meta.get("cognition.ai/daemon/sessionStatus", {}) if isinstance(meta, dict) else {}
                    return status if isinstance(status, dict) else {}
                next_cursor = listing.get("nextCursor")
                if not next_cursor:
                    break
                cursor = str(next_cursor)
            else:
                raise _AcpProbeError("session/list did not finish after 20 pages")
        return None

    def close(self) -> None:
        rpc, self._status_rpc, self._status_rpc_key = self._status_rpc, None, None
        if rpc is not None:
            rpc.close()

    def session_activity(self, target: Dict[str, object]) -> SessionActivity:
        probe = self._probe_daemon_session(target)
        status = probe.get("status", {})
        if probe.get("found") and isinstance(status, dict) and status.get("held") is True:
            state = clean_scalar(status.get("state", ""))
            if state == "idle":
                return SessionActivity("idle", "daemon reports the session idle")
            return SessionActivity("working", "daemon reports session state %r" % (state or "unknown"))

        locked = self.active_lock(target)
        if locked is not None:
            detail = "session is exclusively held by pid %d (%s)" % (locked.pid, locked.command or "unknown command")
            return SessionActivity("external", detail, locked)
        if probe.get("error"):
            return SessionActivity("unknown", "daemon status probe failed: %s" % probe["error"])
        if isinstance(status, dict) and status.get("held") is False:
            return SessionActivity("idle", "daemon reports the session is not held")
        if self.daemon_lock(target) is not None:
            detail = "daemon holds the session but did not expose turn state"
            if not probe.get("found"):
                detail = "daemon holds the session, but session/list did not expose it"
            return SessionActivity("unknown", detail)
        return SessionActivity("idle", "no daemon-held turn or exclusive session lock")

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
