import json
import subprocess
from pathlib import Path

from agentpost.adapters import DevinAdapter, LockInfo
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


def test_wake_clients_run_in_process_so_their_lock_is_the_turn(tmp_path):
    """In-process is deliberate: the lock then names the process whose life is
    the turn, which is what rotation's idle detection and interrupt rely on."""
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
    assert "--process-model=in-process" in commands[0]
    assert "daemon" not in " ".join(commands[0])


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
