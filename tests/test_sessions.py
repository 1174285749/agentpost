import json
import os
import subprocess

import pytest

from agentpost.sessions import (
    create_session,
    parse_session_listing,
    pid_alive,
    session_flags,
    window_open,
    write_launcher,
)
from agentpost.team import TeamError


def completed(returncode=0, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


class Cfg:
    def __init__(self, root, **overrides):
        self.name = "coder"
        self.devin_executable = ""
        self.process_model = ""
        self.sandbox = True
        self.respect_workspace_trust = False
        self.permission_mode = ""
        self.model = ""
        self._root = root
        for key, value in overrides.items():
            setattr(self, key, value)

    def cwd_path(self):
        return self._root


class FakeDevin:
    """Stateful fake for `devin` and `ps` invocations."""

    def __init__(self, existing=()):
        self.sessions = set(existing)
        self.commands = []
        self.next_id = 0
        self.print_rc = 0

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if command[1:3] == ["list", "--format"]:
            return completed(0, json.dumps([{"session_id": s} for s in sorted(self.sessions)]))
        if "-p" in command:
            if self.print_rc != 0:
                return completed(self.print_rc, "boom")
            self.next_id += 1
            self.sessions.add("sess-%d" % self.next_id)
            return completed(0, "AGENTPOST_ROLE_READY coder")
        return completed(0, "")


def test_parse_session_listing_accepts_common_shapes():
    assert parse_session_listing('[{"session_id": "a"}, {"id": "b"}, {"name": "c"}]') == {"a", "b", "c"}
    assert parse_session_listing('{"sessions": [{"session_id": "x"}]}') == {"x"}
    assert parse_session_listing('["plain-string"]') == {"plain-string"}
    assert parse_session_listing("not json") == set()
    assert parse_session_listing("{}") == set()


def test_session_flags():
    cfg = Cfg(None, permission_mode="autonomous", model="devin-1")
    flags = session_flags(cfg)
    assert "--process-model=daemon" in flags
    assert "--sandbox" in flags
    assert flags[flags.index("--respect-workspace-trust") + 1] == "false"
    assert flags[flags.index("--permission-mode") + 1] == "autonomous"
    assert flags[flags.index("--model") + 1] == "devin-1"

    bare = session_flags(Cfg(None, sandbox=False, respect_workspace_trust=True, process_model=""))
    assert bare == ["--process-model=daemon"]
    explicit = session_flags(Cfg(None, sandbox=False, respect_workspace_trust=True, process_model="in-process"))
    assert explicit == ["--process-model=in-process"]


def test_create_session_diffs_devin_list(tmp_path):
    fake = FakeDevin(existing=["other-session"])
    cfg = Cfg(tmp_path)

    session_id = create_session(cfg, "bootstrap prompt", runner=fake)

    assert session_id == "sess-1"
    print_commands = [c for c in fake.commands if "-p" in c]
    assert len(print_commands) == 1
    assert print_commands[0][-1] == "bootstrap prompt"
    assert print_commands[0][0] == "devin"
    assert "--process-model=daemon" in print_commands[0]


def test_create_session_failure_and_ambiguity_are_honest(tmp_path):
    fake = FakeDevin()
    fake.print_rc = 1
    with pytest.raises(TeamError) as err:
        create_session(Cfg(tmp_path), "x", runner=fake)
    assert "failed rc=1" in str(err.value)

    class Ambiguous(FakeDevin):
        def __call__(self, command, **kwargs):
            result = super().__call__(command, **kwargs)
            if "-p" in command:
                self.sessions.add("someone-else")
            return result

    with pytest.raises(TeamError) as err:
        create_session(Cfg(tmp_path), "x", runner=Ambiguous())
    assert "cannot tell" in str(err.value)


def test_write_launcher_is_executable_shell_script(tmp_path):
    root = tmp_path / "team"
    root.mkdir()
    cfg = Cfg(tmp_path, devin_executable="/usr/local/bin/devin")

    path = write_launcher(root, cfg, "sess-7")

    text = path.read_text()
    assert text.startswith("#!/bin/bash")
    assert "-r sess-7" in text
    assert "/usr/local/bin/devin" in text
    assert os.stat(path).st_mode & 0o111


def test_window_open_heuristic():
    def runner_with_ps(output):
        def runner(command, **kwargs):
            return completed(0, output)

        return runner

    attached = "devin --process-model=daemon --sandbox -r sess-1\n"
    injecting = "devin --process-model=daemon -r sess-1 -p -- wake\n"
    unrelated = "vim somefile\n"

    assert window_open("sess-1", runner=runner_with_ps(attached)) is True
    assert window_open("sess-1", runner=runner_with_ps(injecting)) is False
    assert window_open("sess-9", runner=runner_with_ps(attached + unrelated)) is False


def test_pid_alive():
    assert pid_alive(os.getpid()) is True
    assert pid_alive(0) is False
    assert pid_alive(-5) is False
