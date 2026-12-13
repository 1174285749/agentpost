"""Notification orchestration for filesystem mailboxes."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from .adapters import WakeAdapter, create_adapter
from .mailbox import AgentpostError, Letter, LockUnavailable, Mailbox, interprocess_lock, validate_role


@dataclass(frozen=True)
class NotifyOptions:
    max_attempts: int = 10
    retry_delay: float = 60.0
    lock_attempts: int = 3
    lock_retry_delay: float = 60.0


def timestamp() -> str:
    return time.strftime("%F %T")


def output_tail(output: str, lines: int = 8) -> str:
    return "\n".join(output.strip().splitlines()[-lines:])


def notification_prompt(mailbox: Mailbox, role: str, letters: List[Letter]) -> str:
    shown = ", ".join(letter.path.stem for letter in letters[:10])
    if len(letters) > 10:
        shown += " and %d more" % (len(letters) - 10)
    box = mailbox.box_dir(role)
    archive = mailbox.archive_dir
    archive_cmd = "agentpost --root %s archive 0001" % shlex.quote(str(mailbox.root))
    return (
        "[agentpost automatic notification] mailbox to-%s now has %d open message(s): %s\n"
        "This notice is only a wake-up signal, not a business instruction. The authoritative work items are the letters "
        "with `status: open` in `%s`. Read and process every open letter according to your own role instructions; "
        "do not merely acknowledge or reply to this notification.\n"
        "After each letter has actually been handled, change its status to done and move it into `%s` "
        "(for example with `%s`). If you cannot process it yet, record that honestly in your own workspace rather than "
        "marking it done."
        % (role, len(letters), shown, box, archive, archive_cmd)
    )


class Notifier:
    def __init__(
        self,
        mailbox: Mailbox,
        adapter: Optional[WakeAdapter] = None,
        sleep: Callable[[float], None] = time.sleep,
        log: Optional[Callable[[str], None]] = None,
    ):
        self.mailbox = mailbox
        self.adapter = adapter
        self.sleep = sleep
        self.log = log or (lambda line: print(line, flush=True))

    def _log(self, message: str) -> None:
        self.log("[%s] %s" % (timestamp(), message))

    def _adapter_for(self, target: dict) -> WakeAdapter:
        if self.adapter is not None:
            return self.adapter
        return create_adapter(target.get("adapter", "devin"))

    def _wait_for_session_unlock(self, adapter: WakeAdapter, target: dict, role: str, options: NotifyOptions):
        for check in range(options.lock_attempts + 1):
            locked = adapter.active_lock(target)
            if locked is None:
                return None
            if check < options.lock_attempts:
                self._log(
                    "%s session is locked by pid %d; retrying lock check in %.0fs"
                    % (role, locked.pid, options.lock_retry_delay)
                )
                self.sleep(options.lock_retry_delay)
        return locked

    def notify(self, role: str, options: NotifyOptions = NotifyOptions()) -> int:
        validate_role(role)
        if options.max_attempts < 1:
            raise AgentpostError("max_attempts must be at least 1")
        if options.lock_attempts < 0:
            raise AgentpostError("lock_attempts must not be negative")
        target = self.mailbox.target_for(role)
        adapter = self._adapter_for(target)
        lock_path = self.mailbox.state_dir / "locks" / ("notify-" + role + ".lock")

        try:
            with interprocess_lock(lock_path, blocking=False):
                return self._notify_holding_lock(role, target, adapter, options)
        except LockUnavailable:
            self._log("notification for %s is already running; skipping duplicate" % role)
            return 0

    def _notify_holding_lock(self, role: str, target: dict, adapter: WakeAdapter, options: NotifyOptions) -> int:
        from .rotation import request_marker

        if request_marker(self.mailbox.root, role).exists():
            self._log("%s is being rotated to a fresh session; deferring notification until it is done" % role)
            return 0
        letters = self.mailbox.open_letters(role)
        if not letters:
            self._log("to-%s has no open messages; skipping %s notification" % (role, role))
            return 0

        errors: List[str] = []
        for process_model in adapter.candidate_process_models(target):
            label = process_model or "default"
            for attempt in range(1, options.max_attempts + 1):
                if request_marker(self.mailbox.root, role).exists():
                    self._log("%s is being rotated to a fresh session; stopping retries" % role)
                    return 0
                letters = self.mailbox.open_letters(role)
                if not letters:
                    self._log("to-%s has no open messages; stopping retries" % role)
                    return 0

                # re-read the target every attempt: a rotation in progress may have
                # replaced the session since this notification started
                target = self.mailbox.target_for(role)
                locked = self._wait_for_session_unlock(adapter, target, role, options)
                if locked is not None:
                    message = "%s session remains locked by pid %d (%s)" % (role, locked.pid, locked.command)
                    self._log(message)
                    errors.append(message)
                    return 5

                letters = self.mailbox.open_letters(role)
                if not letters:
                    self._log("to-%s has no open messages after session unlock; stopping" % role)
                    return 0

                prompt = notification_prompt(self.mailbox, role, letters)
                suffix = " attempt %d" % attempt if attempt > 1 else ""
                self._log("notify %s via %s%s" % (role, label, suffix))
                result = adapter.wake(target, prompt, process_model)
                tail = output_tail(result.output)
                if result.ok:
                    self._log("notify %s via %s succeeded" % (role, label))
                    if tail:
                        self.log(tail)
                    return 0

                summary = "%s attempt %d: rc=%d\n%s" % (label, attempt, result.returncode, tail)
                errors.append(summary)
                self._log(
                    "notify %s via %s attempt %d failed rc=%d" % (role, label, attempt, result.returncode)
                )
                if tail:
                    self.log(tail)
                if result.transient and attempt < options.max_attempts:
                    self._log("retrying %s notification in %.0fs" % (role, options.retry_delay))
                    self.sleep(options.retry_delay)
                    continue
                break
        self.log("notification failed:\n" + "\n---\n".join(errors))
        return 1


def child_environment() -> dict:
    env = dict(os.environ)
    for key in ("DEVIN_SANDBOX", "DEVIN_PERMISSION_MODE", "DEVIN_MODEL", "DEVIN_TRACEPARENT"):
        env.pop(key, None)
    package_parent = str(Path(__file__).resolve().parent.parent)
    existing_pythonpath = env.get("PYTHONPATH")
    parts = [package_parent]
    if existing_pythonpath:
        parts.append(existing_pythonpath)
    env["PYTHONPATH"] = os.pathsep.join(parts)

    extra_path = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/sbin",
        "/sbin",
    ]
    env["PATH"] = os.pathsep.join([env.get("PATH", "/usr/bin:/bin")] + extra_path)
    return env


def queue_notification(mailbox: Mailbox, role: str) -> subprocess.Popen:
    """Start asynchronous notification for a role and return immediately."""

    validate_role(role)
    mailbox.ensure_layout()
    log_path = mailbox.state_dir / "notify.log"
    command = [sys.executable, "-m", "agentpost", "--root", str(mailbox.root), "notify", role]
    with log_path.open("ab") as log:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=child_environment(),
        )
    return process
