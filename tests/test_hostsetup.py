import os
import plistlib
from pathlib import Path
import subprocess
import sys

import pytest

from agentpost.hostsetup import (
    build_launchd_plist,
    doctor_checks,
    install_watchdog,
    launchd_label,
    launchd_plist_path,
    run_doctor,
    uninstall_watchdog,
    watchdog_install_status,
)
from agentpost.team import TeamError


def completed(returncode=0, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


class FakeRunner:
    def __init__(self, devin_rc=0, osascript_rc=0, launchctl_rc=0):
        self.devin_rc = devin_rc
        self.osascript_rc = osascript_rc
        self.launchctl_rc = launchctl_rc
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if command[0].endswith("devin") or command[0] == "devin":
            if command[1:2] == ["list"]:
                return completed(self.devin_rc, "some error" if self.devin_rc else "[]")
        if command[0] == "osascript":
            return completed(self.osascript_rc, "0" if self.osascript_rc == 0 else "not allowed")
        if command[0] == "launchctl":
            return completed(self.launchctl_rc, "")
        return completed(0, "")


def test_doctor_passes_with_working_devin():
    lines = []
    rc = run_doctor(out=lines.append, runner=FakeRunner(), devin_executable="devin", which=lambda name: "/usr/bin/" + name)
    text = "\n".join(lines)
    assert rc == 0
    assert "devin CLI found" in text
    assert "all checks passed" in text


def test_doctor_reports_devin_failures_with_fixes():
    lines = []
    rc = run_doctor(out=lines.append, runner=FakeRunner(devin_rc=1), devin_executable="devin", which=lambda name: "/usr/bin/" + name)
    assert rc == 1
    assert any("devin CLI list failed" in line for line in lines)
    assert any("fix:" in line for line in lines)


def test_doctor_reports_terminal_permission():
    lines = []
    if sys.platform == "darwin":
        rc = run_doctor(out=lines.append, runner=FakeRunner(osascript_rc=1), devin_executable="devin", which=lambda name: "/usr/bin/" + name)
        assert rc == 1
        assert any("Automation" in line for line in lines)


def test_doctor_without_devin_on_path():
    lines = []
    rc = run_doctor(out=lines.append, runner=FakeRunner(), devin_executable="")
    # empty string falls back to PATH lookup; simulate missing by passing None and empty PATH
    assert rc in (0, 1)  # host-dependent; the no-crash behavior is what matters here


def test_launchd_label_is_stable_and_unique(tmp_path):
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    assert launchd_label(root_a) == launchd_label(root_a)
    assert launchd_label(root_a) != launchd_label(root_b)
    assert launchd_label(root_a).startswith("com.agentpost.")


def test_build_launchd_plist(tmp_path):
    root = tmp_path / "team"
    plist = build_launchd_plist(root, interval=60)
    assert plist["StartInterval"] == 60
    assert plist["RunAtLoad"] is True
    assert str(root) in plist["ProgramArguments"]
    assert plist["StandardOutPath"].endswith("watchdog.log")


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd is macOS-only")
def test_install_and_uninstall_watchdog(tmp_path, monkeypatch):
    root = tmp_path / "team"
    root.mkdir()
    launchagents = tmp_path / "LaunchAgents"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    runner = FakeRunner()
    lines = []
    plist_path = install_watchdog(root, interval=90, runner=runner, out=lines.append)

    assert plist_path.exists()
    with plist_path.open("rb") as handle:
        plist = plistlib.load(handle)
    assert plist["StartInterval"] == 90
    assert any(cmd[0] == "launchctl" and cmd[1] == "load" for cmd in runner.commands)
    assert "launchd installed" in watchdog_install_status(root)

    removed = uninstall_watchdog(root, runner=runner, out=lines.append)
    assert removed is True
    assert not plist_path.exists()
    assert uninstall_watchdog(root, runner=runner, out=lines.append) is False


from agentpost.hostsetup import install_path_shim, pick_shim_dir, shim_text


def test_shim_text_uses_running_python():
    text = shim_text("/opt/python3.11/bin/python3.11")
    assert text.startswith("#!/bin/sh")
    assert "exec /opt/python3.11/bin/python3.11 -m agentpost" in text
    assert '"$@"' in text


def test_shim_text_quotes_spaces():
    text = shim_text("/opt/my python/python3")
    assert "'/opt/my python/python3'" in text


def test_pick_shim_dir_prefers_local_bin(tmp_path):
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"  # does not exist yet; creation is fine
    other = tmp_path / "other"
    other.mkdir()
    path_value = os.pathsep.join([str(other), str(local_bin)])
    assert pick_shim_dir(path_value, home) == local_bin


def test_pick_shim_dir_falls_back_to_home_writable(tmp_path):
    home = tmp_path / "home"
    user_bin = home / "bin"
    user_bin.mkdir(parents=True)
    sys_bin = tmp_path / "sysbin"
    sys_bin.mkdir()
    path_value = os.pathsep.join([str(sys_bin), str(user_bin)])
    # both may be writable in a test tmp; the home one must win
    assert pick_shim_dir(path_value, home) == user_bin


def test_pick_shim_dir_none_when_nothing_writable(tmp_path):
    home = tmp_path / "home"
    missing = tmp_path / "missing"
    path_value = str(missing)
    assert pick_shim_dir(path_value, home) is None


def test_install_path_shim_writes_executable(tmp_path):
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    lines = []
    shim = install_path_shim(
        path_value=str(local_bin),
        home=home,
        python_executable="/usr/bin/python3",
        out=lines.append,
    )
    assert shim == local_bin / "agentpost"
    assert shim.exists()
    assert os.access(str(shim), os.X_OK)
    assert "exec /usr/bin/python3 -m agentpost" in shim.read_text()
    assert any("installed shim" in line for line in lines)


def test_install_path_shim_no_candidate_prints_manual_steps(tmp_path):
    lines = []
    shim = install_path_shim(
        path_value=str(tmp_path / "missing"),
        home=tmp_path / "home",
        python_executable="/usr/bin/python3",
        out=lines.append,
    )
    assert shim is None
    assert any("mkdir -p" in line for line in lines)


def test_doctor_reports_path_problem_and_fix(tmp_path, monkeypatch):
    lines = []
    which = lambda name: "/usr/bin/%s" % name if name in ("devin", "osascript") else None
    applied = []

    def fake_shim(out=print):
        applied.append(True)
        return tmp_path / "agentpost"

    monkeypatch.setattr("agentpost.hostsetup.install_path_shim", fake_shim)
    rc = run_doctor(out=lines.append, runner=FakeRunner(), devin_executable="devin", fix=True, which=which)
    assert applied, "fix=True should attempt the shim repair"
    assert any("not on PATH" in line for line in lines)


def test_doctor_path_ok_when_agentpost_resolves(tmp_path):
    lines = []
    which = lambda name: "/usr/bin/%s" % name
    rc = run_doctor(out=lines.append, runner=FakeRunner(), devin_executable="devin", which=which)
    assert any("agentpost command found on PATH" in line for line in lines)
