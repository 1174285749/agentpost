"""Idempotent mailbox watchdog."""
from __future__ import annotations

import time
from typing import Callable, List, Optional

from .mailbox import AgentpostError, Mailbox
from .notify import queue_notification, timestamp
from .rotation import pending_rotations, spawn_rotation


def scan_once(
    mailbox: Mailbox,
    log: Optional[Callable[[str], None]] = None,
    spawn: Callable[[Mailbox, str], object] = queue_notification,
    rotate: Callable = spawn_rotation,
) -> List[str]:
    """Queue one wake-up for every role that currently has open mail.

    Notification processes serialize themselves with per-role flock locks, so
    repeated watchdog rounds are safe even if a previous notifier is still in
    its bounded retry loop.
    """

    emit = log or (lambda line: print(line, flush=True))
    queued: List[str] = []
    errors: List[str] = []
    for role in mailbox.discover_roles():
        if not mailbox.has_open(role):
            continue
        try:
            spawn(mailbox, role)
        except Exception as exc:
            errors.append("%s: %s" % (role, exc))
            emit("[%s] watchdog could not queue notification: %s: %s" % (timestamp(), role, exc))
            continue
        emit("[%s] watchdog queued notification: %s (to-%s)" % (timestamp(), role, role))
        queued.append(role)
    for role in pending_rotations(mailbox.root):
        try:
            rotate(mailbox.root, role)
        except Exception as exc:
            errors.append("rotate %s: %s" % (role, exc))
            continue
        emit("[%s] watchdog started requested rotation: %s" % (timestamp(), role))
    if errors:
        raise AgentpostError("could not queue notification for " + ", ".join(errors))
    return queued


def watch(
    mailbox: Mailbox,
    interval: float = 120.0,
    once: bool = False,
    log: Optional[Callable[[str], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    emit = log or (lambda line: print(line, flush=True))
    children = []

    def spawn_and_track(root: Mailbox, role: str):
        process = queue_notification(root, role)
        children.append(process)
        return process

    while True:
        if not mailbox.root.exists():
            # a watchdog for a deleted lane has nothing to do; spinning on the
            # scan errors would leak the process forever (test lanes included)
            emit("[%s] watchdog root %s is gone; exiting" % (timestamp(), mailbox.root))
            return
        for process in list(children):
            if process.poll() is not None:
                children.remove(process)
        try:
            scan_once(mailbox, log=emit, spawn=spawn_and_track)
        except Exception as exc:
            if once:
                raise
            emit("[%s] watchdog scan failed: %s" % (timestamp(), exc))
        if once:
            return
        sleep(interval)
