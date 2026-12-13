import os
import signal
import subprocess

import pytest


@pytest.fixture(autouse=True)
def reap_lane_watchdogs(tmp_path):
    """Kill watchdog daemons a test spawned for its temporary lane.

    Tests that exercise the real `up` converge path start a detached
    `agentpost watch` process against the pytest tmp root. Without a reaper
    each test run leaks a handful of them forever. The pid-file check is
    matched against the process command so a recycled or fake pid never
    kills the wrong thing.
    """

    yield
    for pid_file in tmp_path.rglob("watchdog.pid"):
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        try:
            ps = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if "agentpost" not in (ps.stdout or ""):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
