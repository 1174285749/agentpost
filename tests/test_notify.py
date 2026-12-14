import json
import subprocess
from pathlib import Path

from agentpost import adapters as adapters_module
from agentpost.adapters import DevinAdapter, LockInfo, lock_represents_turn
from agentpost.mailbox import Mailbox, interprocess_lock
from agentpost.notify import Notifier, NotifyOptions, child_environment, notification_prompt


def completed(returncode=0, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


def configure_target(mailbox, role="alpha", **overrides):
    config = json.loads(mailbox.config_path.read_text())
    target = config["roles"][role]
    target.update(
        {
            "cwd": str(mailbox.root),
            "session_id": "test-session",
            "process_model": "daemon",
            "sandbox": True,
            "respect_workspace_trust": False,
        }
    )
    target.update(overrides)
    mailbox.config_path.write_text(json.dumps(config), encoding="utf-8")
    return target


def fast_options(**overrides):
    values = {"max_attempts": 2, "retry_delay": 0, "lock_attempts": 0, "lock_retry_delay": 0}
    values.update(overrides)
    return NotifyOptions(**values)


def test_devin_command_contains_session_and_safety_flags(tmp_path):
    adapter = DevinAdapter()
    target = {
        "cwd": str(tmp_path),
        "session_id": "session-1",
        "sandbox": True,
        "respect_workspace_trust": False,
    }

    command = adapter.build_command(target, "daemon", "wake up")

    assert command[:2] == ["devin", "--process-model=daemon"]
    assert "--sandbox" in command
    assert command[command.index("--respect-workspace-trust") + 1] == "false"
    assert command[-5:-1] == ["-r", "session-1", "-p", "--"]
    assert command[-1] == "wake up"


def test_zero_exit_with_busy_output_is_failure_and_is_retried(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    mailbox.send("alpha", "tester", "note", "work", "body")
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            return completed(0, "Wait for the current turn")
        return completed(0, "delivered")

    adapter = DevinAdapter(runner=runner, home=tmp_path / "home")
    result = Notifier(mailbox, adapter=adapter, sleep=lambda seconds: None, log=lambda line: None).notify(
        "alpha", fast_options()
    )

    assert result == 0
    assert len(calls) == 2


def test_wake_clients_join_the_shared_daemon_so_windows_do_not_block_them(tmp_path):
    """Regression: in-process wake-ups cannot join a session whose interactive
    window is already hosted by the shared daemon, so delivery deadlocks."""
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox, process_model="")
    mailbox.send("alpha", "tester", "note", "work", "body")
    commands = []

    def runner(command, **kwargs):
        commands.append(command)
        return completed(0, "delivered")

    adapter = DevinAdapter(runner=runner, home=tmp_path / "home")
    result = Notifier(mailbox, adapter=adapter, sleep=lambda seconds: None, log=lambda line: None).notify(
        "alpha", fast_options(max_attempts=1)
    )

    assert result == 0
    assert len(commands) == 1
    assert "--process-model=daemon" in commands[0]
    assert "--process-model=in-process" not in commands[0]


def test_open_letters_are_rescanned_during_retries(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    letter = mailbox.send("alpha", "tester", "note", "work", "body")
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            mailbox.archive(letter.message_id)
            return completed(0, "Wait for the current turn")
        return completed(0, "delivered")

    adapter = DevinAdapter(runner=runner, home=tmp_path / "home")
    result = Notifier(mailbox, adapter=adapter, sleep=lambda seconds: None, log=lambda line: None).notify(
        "alpha", fast_options()
    )

    assert result == 0
    assert len(calls) == 1


def test_active_desktop_lock_is_retried_then_reported(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    mailbox.send("alpha", "tester", "note", "work", "body")
    lock = LockInfo(pid=123, command="devin acp", path=tmp_path / "session.lock")

    class LockedAdapter(DevinAdapter):
        def active_lock(self, target):
            return lock

        def wake(self, target, prompt, process_model=None):
            raise AssertionError("must not inject while the session lock is active")

    sleeps = []
    result = Notifier(
        mailbox,
        adapter=LockedAdapter(home=tmp_path / "home"),
        sleep=sleeps.append,
        log=lambda line: None,
    ).notify("alpha", fast_options(lock_attempts=2, lock_retry_delay=7))

    assert result == 5
    assert sleeps == [7, 7]


def test_session_lock_requires_live_process_to_hold_lock_file(tmp_path):
    home = tmp_path / "home"
    lock_dir = home / ".local" / "share" / "devin" / "cli" / "session_locks"
    lock_dir.mkdir(parents=True)
    lock_path = lock_dir / "test-session.lock"
    lock_path.write_text("123\n", encoding="utf-8")

    def runner(command, **kwargs):
        if command[0] == "ps":
            return completed(0, "devin acp\n")
        if command[0] == "lsof":
            return completed(0, "other-file\n")
        raise AssertionError(command)

    adapter = DevinAdapter(runner=runner, home=home)
    assert adapter.active_lock({"session_id": "test-session"}) is None

    def runner_with_open_lock(command, **kwargs):
        if command[0] == "ps":
            return completed(0, "devin acp\n")
        if command[0] == "lsof":
            return completed(0, str(lock_path) + "\n")
        raise AssertionError(command)

    adapter = DevinAdapter(runner=runner_with_open_lock, home=home)
    locked = adapter.active_lock({"session_id": "test-session"})
    assert locked is not None
    assert locked.pid == 123


def test_active_lock_records_the_print_mode_parent_command(tmp_path):
    home = tmp_path / "home"
    lock_dir = home / ".local" / "share" / "devin" / "cli" / "session_locks"
    lock_dir.mkdir(parents=True)
    lock_path = lock_dir / "test-session.lock"
    lock_path.write_text("200\n", encoding="utf-8")

    def runner(command, **kwargs):
        if command[:4] == ["ps", "-p", "200", "-o"]:
            return completed(0, " 100 /Users/me/.local/bin/devin acp --process-model=in-process\n")
        if command[:4] == ["ps", "-p", "100", "-o"]:
            return completed(0, "devin --process-model=in-process -r test-session -p -- wake\n")
        if command[0] == "lsof":
            return completed(0, str(lock_path) + "\n")
        raise AssertionError(command)

    adapter = DevinAdapter(runner=runner, home=home)
    locked = adapter.active_lock({"session_id": "test-session"})
    assert locked is not None
    assert locked.parent_pid == 100
    assert " -p " in locked.parent_command
    assert lock_represents_turn(locked) is True


def test_daemon_host_lock_file_is_not_an_in_process_lock(tmp_path):
    home = tmp_path / "home"
    lock_dir = home / ".local" / "share" / "devin" / "cli" / "session_locks"
    lock_dir.mkdir(parents=True)
    (lock_dir / "test-session.lock").write_text("123\n", encoding="utf-8")

    def runner(command, **kwargs):
        if command[0] == "ps":
            return completed(0, "devin daemon run\n")
        raise AssertionError("lsof should not be needed for a daemon host")

    adapter = DevinAdapter(runner=runner, home=home)
    assert adapter.active_lock({"session_id": "test-session"}) is None


def test_daemon_session_activity_reports_working(tmp_path):
    adapter = DevinAdapter(home=tmp_path / "home")
    adapter._probe_daemon_session = lambda target: {
        "error": "",
        "found": True,
        "status": {"held": True, "state": "working"},
    }

    activity = adapter.session_activity({"session_id": "test-session", "cwd": str(tmp_path)})
    assert activity.state == "working"


def test_daemon_session_activity_treats_unheld_state_as_idle(tmp_path):
    adapter = DevinAdapter(home=tmp_path / "home")
    adapter._probe_daemon_session = lambda target: {
        "error": "",
        "found": True,
        "status": {"held": False, "state": "working"},
    }

    activity = adapter.session_activity({"session_id": "test-session", "cwd": str(tmp_path)})
    assert activity.state == "idle"


def test_daemon_session_activity_is_unknown_when_the_probe_fails(tmp_path):
    adapter = DevinAdapter(home=tmp_path / "home")
    adapter._probe_daemon_session = lambda target: {
        "error": "boom",
        "found": False,
        "status": {},
    }

    activity = adapter.session_activity({"session_id": "test-session", "cwd": str(tmp_path)})
    assert activity.state == "unknown"


class FakeAcpConnections:
    """Stands in for `devin acp` status clients; each instance is one new client."""

    def __init__(self, statuses, fail_on_call=None):
        self.statuses = list(statuses)
        self.fail_on_call = fail_on_call
        self.created = []
        self.closed = 0

    def __call__(self, command, cwd, timeout=12.0):
        owner = self

        class Connection:
            def __init__(self):
                self.methods = []
                self.ids = []
                owner.created.append(self)

            def call(self, request_id, method, params):
                self.methods.append(method)
                self.ids.append(request_id)
                if owner.fail_on_call is not None and (len(owner.created), len(self.methods)) == owner.fail_on_call:
                    raise adapters_module._AcpProbeError("ACP process exited before answering %s" % method)
                if method == "initialize":
                    return {}
                status = owner.statuses.pop(0)
                return {"sessions": [{"sessionId": "test-session", "_meta": {"cognition.ai/daemon/sessionStatus": status}}]}

            def close(self):
                owner.closed += 1

        return Connection()


def test_repeated_daemon_probes_reuse_one_acp_client(tmp_path, monkeypatch):
    """Regression: every new ACP client made the daemon restart the MCP servers
    of all hosted sessions, dropping their live browser connections."""
    fake = FakeAcpConnections([{"held": True, "state": "working"}] * 3)
    monkeypatch.setattr(adapters_module, "_AcpRpc", fake)
    adapter = DevinAdapter(home=tmp_path / "home")
    target = {"session_id": "test-session", "cwd": str(tmp_path)}

    states = [adapter.session_activity(target).state for _ in range(3)]

    assert states == ["working", "working", "working"]
    assert len(fake.created) == 1
    assert fake.created[0].methods.count("initialize") == 1
    assert len(set(fake.created[0].ids)) == len(fake.created[0].ids)
    adapter.close()
    assert fake.closed == 1


def test_a_dead_reused_acp_client_is_replaced_once(tmp_path, monkeypatch):
    fake = FakeAcpConnections([{"held": True, "state": "working"}, {"held": True, "state": "idle"}], fail_on_call=(1, 3))
    monkeypatch.setattr(adapters_module, "_AcpRpc", fake)
    adapter = DevinAdapter(home=tmp_path / "home")
    target = {"session_id": "test-session", "cwd": str(tmp_path)}

    assert adapter.session_activity(target).state == "working"
    assert adapter.session_activity(target).state == "idle"
    assert len(fake.created) == 2
    assert fake.closed == 1


def test_a_failing_fresh_acp_client_is_reported_not_retried(tmp_path, monkeypatch):
    fake = FakeAcpConnections([], fail_on_call=(1, 1))
    monkeypatch.setattr(adapters_module, "_AcpRpc", fake)
    adapter = DevinAdapter(home=tmp_path / "home")

    activity = adapter.session_activity({"session_id": "test-session", "cwd": str(tmp_path)})

    assert activity.state == "unknown"
    assert len(fake.created) == 1


def test_missing_daemon_turn_state_is_unknown_when_the_daemon_holds_the_session(tmp_path):
    home = tmp_path / "home"
    lock_dir = home / ".local" / "share" / "devin" / "cli" / "session_locks"
    lock_dir.mkdir(parents=True)
    lock_path = lock_dir / "test-session.lock"
    lock_path.write_text("123\n", encoding="utf-8")

    def runner(command, **kwargs):
        if command[0] == "ps" and command[2] == "123" and "ppid=" in command:
            return completed(0, " 1 devin daemon run --for-client\n")
        if command[0] == "ps" and command[2] == "1":
            return completed(0, "launchd\n")
        if command[0] == "lsof":
            return completed(0, str(lock_path) + "\n")
        raise AssertionError(command)

    adapter = DevinAdapter(runner=runner, home=home)
    adapter._probe_daemon_session = lambda target: {
        "error": "",
        "found": True,
        "status": {},
    }

    activity = adapter.session_activity({"session_id": "test-session", "cwd": str(tmp_path)})
    assert activity.state == "unknown"
    assert "did not expose turn state" in activity.detail


def test_only_print_mode_lock_holders_are_turn_processes(tmp_path):
    print_child = LockInfo(
        pid=200,
        command="/Users/me/.local/bin/devin acp --process-model=in-process",
        path=tmp_path / "session.lock",
        parent_pid=100,
        parent_command="devin --process-model=in-process -r test-session -p -- wake",
    )
    desktop_host = LockInfo(
        pid=300,
        command="/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin acp",
        path=tmp_path / "session.lock",
        parent_pid=299,
        parent_command="/Applications/Devin.app/Contents/MacOS/Devin",
    )

    assert lock_represents_turn(print_child) is True
    assert lock_represents_turn(desktop_host) is False


def test_daemon_probe_uses_acp_session_list(tmp_path):
    fake_devin = tmp_path / "fake-devin"
    fake_devin.write_text(
        """#!/usr/bin/env python3
import json
import sys

for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message.get("method")
    if method == "initialize":
        result = {"protocolVersion": 1}
    elif method == "session/list":
        result = {
            "sessions": [
                {
                    "sessionId": "test-session",
                    "_meta": {"cognition.ai/daemon/sessionStatus": {"held": True, "state": "working"}},
                }
            ]
        }
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    fake_devin.chmod(0o755)
    adapter = DevinAdapter(home=tmp_path / "home")
    target = {"session_id": "test-session", "cwd": str(tmp_path), "devin_executable": str(fake_devin)}

    probe = adapter._probe_daemon_session(target)

    assert probe["error"] == ""
    assert probe["found"] is True
    assert probe["status"] == {"held": True, "state": "working"}


def test_duplicate_notify_exits_without_injection(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    mailbox.send("alpha", "tester", "note", "work", "body")
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        return completed(0, "delivered")

    adapter = DevinAdapter(runner=runner, home=tmp_path / "home")
    lock_path = mailbox.state_dir / "locks" / "notify-alpha.lock"
    with interprocess_lock(lock_path, blocking=False):
        result = Notifier(mailbox, adapter=adapter, sleep=lambda seconds: None, log=lambda line: None).notify(
            "alpha", fast_options()
        )

    assert result == 0
    assert calls == []


def test_open_letters_are_rescanned_after_session_unlock(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    letter = mailbox.send("alpha", "tester", "note", "work", "body")
    lock = LockInfo(pid=123, command="devin acp", path=tmp_path / "session.lock")
    checks = []

    class UnlockingAdapter(DevinAdapter):
        def active_lock(self, target):
            checks.append("check")
            return lock if len(checks) == 1 else None

        def wake(self, target, prompt, process_model=None):
            raise AssertionError("must not inject for a letter already archived during the lock wait")

    def sleep_and_archive(seconds):
        mailbox.archive(letter.message_id)

    result = Notifier(
        mailbox,
        adapter=UnlockingAdapter(home=tmp_path / "home"),
        sleep=sleep_and_archive,
        log=lambda line: None,
    ).notify("alpha", fast_options(lock_attempts=1))

    assert result == 0
    assert len(checks) == 2


def test_notification_prompt_more_count_excludes_shown_letters(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    letters = [mailbox.send("alpha", "tester", "note", "work %02d" % index, "") for index in range(11)]

    prompt = notification_prompt(mailbox, "alpha", letters)

    assert "and 1 more" in prompt
    assert "work-10" not in prompt


def test_child_environment_includes_launchd_tool_paths(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("DEVIN_SANDBOX", "1")
    monkeypatch.setenv("DEVIN_PERMISSION_MODE", "dangerous")
    monkeypatch.setenv("DEVIN_MODEL", "test-model")
    monkeypatch.setenv("DEVIN_TRACEPARENT", "trace")
    env = child_environment()
    assert "DEVIN_SANDBOX" not in env
    assert "DEVIN_PERMISSION_MODE" not in env
    assert "DEVIN_MODEL" not in env
    assert "DEVIN_TRACEPARENT" not in env
    parts = env["PATH"].split(":")
    assert str(Path.home() / ".local" / "bin") in parts
    assert "/usr/sbin" in parts
    assert env["PATH"].startswith("/usr/bin:/bin")


def test_notification_prompt_is_wake_up_notice_not_business_instruction(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    letter = mailbox.send("alpha", "tester", "note", "work", "body")

    prompt = notification_prompt(mailbox, "alpha", [letter])

    assert "only a wake-up signal, not a business instruction" in prompt
    assert "status: open" in prompt
    assert str(mailbox.box_dir("alpha")) in prompt
    assert "status to done" in prompt
    assert "archive" in prompt
    assert letter.path.stem in prompt


def test_notification_is_deferred_while_a_rotation_is_pending(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    mailbox.send("alpha", "tester", "note", "work", "body")
    calls = []
    marker = mailbox.state_dir / "rotate-requests" / "alpha"
    marker.parent.mkdir(parents=True)
    marker.write_text("requested\n")

    adapter = DevinAdapter(runner=lambda command, **kwargs: calls.append(command) or completed(0, "ok"), home=tmp_path / "home")
    result = Notifier(mailbox, adapter=adapter, sleep=lambda seconds: None, log=lambda line: None).notify(
        "alpha", fast_options()
    )

    assert result == 0
    assert calls == []


def test_retries_target_the_current_session_after_a_rotation(tmp_path):
    """A wake that is retried across a rotation must reach the successor, not the retired session."""
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    mailbox.send("alpha", "tester", "note", "work", "body")
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            configure_target(mailbox, session_id="session-2")  # rotation replaces the session mid-flight
            return completed(0, "Wait for the current turn")
        return completed(0, "delivered")

    adapter = DevinAdapter(runner=runner, home=tmp_path / "home")
    result = Notifier(mailbox, adapter=adapter, sleep=lambda seconds: None, log=lambda line: None).notify(
        "alpha", fast_options()
    )

    assert result == 0
    assert len(calls) == 2
    assert calls[0][calls[0].index("-r") + 1] == "test-session"
    assert calls[1][calls[1].index("-r") + 1] == "session-2"


def test_retries_stop_once_a_rotation_is_requested_mid_flight(tmp_path):
    """While a rotation is pending, waking the doomed session only prolongs the turn it waits on."""
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    configure_target(mailbox)
    mailbox.send("alpha", "tester", "note", "work", "body")
    calls = []
    marker = mailbox.root / "state" / "rotate-requests" / "alpha"

    def runner(command, **kwargs):
        calls.append(command)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("requested\n")
        return completed(0, "Wait for the current turn")

    adapter = DevinAdapter(runner=runner, home=tmp_path / "home")
    result = Notifier(mailbox, adapter=adapter, sleep=lambda seconds: None, log=lambda line: None).notify(
        "alpha", fast_options()
    )

    assert result == 0
    assert len(calls) == 1, "no further wake attempts once a rotation is queued"
