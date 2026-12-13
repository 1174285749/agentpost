import json
import time

from agentpost import cli
from agentpost.mailbox import Mailbox
from agentpost.watchdog import scan_once


def configure_target(mailbox, role="alpha", **overrides):
    config = json.loads(mailbox.config_path.read_text())
    target = config["roles"][role]
    target.update(
        {
            "cwd": str(mailbox.root),
            "session_id": "test-session",
            "process_model": "daemon",
        }
    )
    target.update(overrides)
    mailbox.config_path.write_text(json.dumps(config), encoding="utf-8")


def test_scan_once_queues_only_roles_with_open_mail(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha", "beta"])
    mailbox.send("alpha", "tester", "note", "open", "", in_reply_to="")
    done = mailbox.send("beta", "tester", "note", "done", "")
    mailbox.archive(done.message_id)
    queued = []

    roles = scan_once(mailbox, log=lambda line: None, spawn=lambda mb, role: queued.append(role))

    assert roles == ["alpha"]
    assert queued == ["alpha"]


def test_scan_once_starts_requested_rotations_from_the_host(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    marker = mailbox.state_dir / "rotate-requests" / "alpha"
    marker.parent.mkdir(parents=True)
    marker.write_text("requested\n")
    rotated = []

    scan_once(mailbox, log=lambda line: None, spawn=lambda mb, role: None, rotate=lambda root, role: rotated.append(role))

    assert rotated == ["alpha"]


def test_cli_send_queues_notification_using_devin_stub(tmp_path, monkeypatch):
    root = tmp_path / "bus"
    mailbox = Mailbox(root)
    mailbox.init(["alpha"])
    stub = tmp_path / "devin-stub"
    output = tmp_path / "stub-output.txt"
    stub.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$AGENTPOST_STUB_OUTPUT\"\nprintf 'delivered\\n'\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    configure_target(mailbox, devin_executable=str(stub))
    monkeypatch.setenv("AGENTPOST_STUB_OUTPUT", str(output))

    assert cli.main(["--root", str(root), "send", "--to", "alpha", "--from", "tester", "--subject", "wake", "--body", "body"]) == 0

    deadline = time.time() + 5
    while time.time() < deadline and not output.exists():
        time.sleep(0.05)
    assert output.exists(), "asynchronous notification did not invoke the Devin stub"
    invocation = output.read_text()
    assert "-r test-session" in invocation
    assert "agentpost automatic notification" in invocation


def test_watch_exits_when_the_root_disappears(tmp_path):
    """A watchdog for a deleted lane (or a reaped pytest tmp dir) must not spin forever."""
    import shutil

    from agentpost.watchdog import watch

    root = tmp_path / "lane"
    mailbox = Mailbox(root)
    mailbox.init(["alpha"])
    shutil.rmtree(root)

    lines = []
    watch(mailbox, interval=0.01, log=lines.append, sleep=lambda seconds: None)

    assert any("gone" in line for line in lines)
