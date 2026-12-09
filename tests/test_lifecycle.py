import json
import subprocess

import pytest

from agentpost.lifecycle import (
    bootstrap_prompt,
    build_handoff,
    down,
    open_role_window,
    reset_role,
    say,
    status_lines,
    up,
    watchdog_running,
)
from agentpost.mailbox import load_letter
from agentpost.team import TeamError, load_team, open_mailbox, save_team, session_id_for


def completed(returncode=0, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


def write_team(root, roles, **extra):
    data = {"version": 2, "team": "test-team", "roles": roles}
    data.update(extra)
    save_team(root, data)


def standard_roles(work):
    return {
        "planner": {"cwd": str(work), "duty": "break down work and assign it"},
        "coder": {"cwd": str(work), "duty": "implement assigned tasks"},
    }


class FakeEnvironment:
    """Fakes for session creation, window checks, osascript, and watchdog spawn."""

    def __init__(self):
        self.created = {}
        self.windows_opened = []
        self.open_windows = set()
        self.watchdog_spawned = []
        self.next_id = 0

    def create_session(self, cfg, prompt):
        self.next_id += 1
        session_id = "sess-%d" % self.next_id
        self.created[cfg.name] = (session_id, prompt)
        return session_id

    def window_open(self, session_id):
        return session_id in self.open_windows

    def open_window(self, launcher):
        self.windows_opened.append(launcher)
        # the launcher names the session inside; track by role order of creation
        text = launcher.read_text()
        for session_id, _prompt in self.created.values():
            if session_id in text:
                self.open_windows.add(session_id)

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

    def spawn(self, command, **kwargs):
        self.watchdog_spawned.append(command)
        return self.FakeProc(424242)


@pytest.fixture
def workspace(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    root = tmp_path / "team"
    write_team(root, standard_roles(work))
    return root, work


def test_bootstrap_prompt_covers_protocol(workspace):
    root, work = workspace
    team = load_team(root)
    cfg = team.role("coder")

    prompt = bootstrap_prompt(root, team, cfg)

    assert '"coder" role' in prompt
    assert "implement assigned tasks" in prompt
    assert str(root / "ROLES.md") in prompt
    assert "status: open" in prompt
    assert "--to <role> --from coder" in prompt
    assert "archive <id>" in prompt
    assert prompt.rstrip().endswith("AGENTPOST_ROLE_READY coder")


def test_bootstrap_prompt_includes_handoff_when_resetting(workspace):
    root, work = workspace
    team = load_team(root)
    prompt = bootstrap_prompt(root, team, team.role("coder"), handoff=root / "state" / "handoff" / "coder.md")
    assert "taking over this role" in prompt
    assert "handoff" in prompt


def test_up_creates_sessions_launchers_windows_and_watchdog(workspace):
    root, work = workspace
    env = FakeEnvironment()
    logs = []
    if str(root).endswith("team"):
        pass
    actions = up(
        root,
        log=logs.append,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
        start_watchdog_fn=lambda r: env.spawn(["x"]).pid and 424242,
    )

    assert session_id_for(root, "planner") == "sess-2"
    assert session_id_for(root, "coder") == "sess-1"
    assert (root / "ROLES.md").exists()
    assert (root / "launchers" / "planner.command").exists()
    assert (root / "mailbox" / "to-coder").is_dir()
    assert len(env.windows_opened) == 2
    assert "AGENTPOST_ROLE_READY" in env.created["planner"][1]


def test_up_is_idempotent(workspace):
    root, work = workspace
    env = FakeEnvironment()

    def start_watchdog(r):
        (r / "state").mkdir(exist_ok=True)
        (r / "state" / "watchdog.pid").write_text("424242\n")
        return 424242

    up(
        root,
        log=lambda line: None,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
        start_watchdog_fn=start_watchdog,
    )
    windows_after_first = len(env.windows_opened)

    # second run: sessions exist, windows detected as open, nothing new created
    up(
        root,
        log=lambda line: None,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
        start_watchdog_fn=start_watchdog,
    )

    assert len(env.created) == 2  # no additional sessions
    assert len(env.windows_opened) == windows_after_first  # no duplicate windows


def test_up_refuses_missing_workdir(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"coder": {"cwd": str(tmp_path / "does-not-exist")}})
    with pytest.raises(TeamError) as err:
        up(root, log=lambda line: None)
    assert "does not exist" in str(err.value)


def test_up_dry_run_changes_nothing(workspace):
    root, work = workspace
    env = FakeEnvironment()
    actions = up(
        root,
        dry_run=True,
        log=lambda line: None,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
    )
    assert actions
    assert not (root / "state" / "state.json").exists()
    assert not (root / "ROLES.md").exists()
    assert not env.created


def test_up_warns_about_letters_to_removed_roles(workspace):
    root, work = workspace
    mailbox = open_mailbox(root)
    mailbox.ensure_layout()
    mailbox.box_dir("ghost").mkdir(parents=True)
    mailbox.send(to="ghost", sender="user", message_type="note", subject="stuck", body="x")

    env = FakeEnvironment()
    logs = []
    up(
        root,
        log=logs.append,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
        start_watchdog_fn=lambda r: 1,
    )
    assert any("ghost" in line and "not in team.json" in line for line in logs)


def test_down_stops_watchdog(workspace):
    root, work = workspace
    child = subprocess.Popen(["sleep", "30"])
    try:
        (root / "state").mkdir(parents=True)
        (root / "state" / "watchdog.pid").write_text("%d\n" % child.pid)
        logs = []
        down(root, log=logs.append)
        assert any("stopped watchdog" in line for line in logs)
        assert watchdog_running(root) is None
        child.wait(timeout=5)
        assert child.returncode is not None
    finally:
        if child.poll() is None:
            child.kill()


def test_status_lines_cover_roles_and_watchdog(workspace):
    root, work = workspace
    env = FakeEnvironment()
    up(
        root,
        log=lambda line: None,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
        start_watchdog_fn=lambda r: 1,
    )
    lines = status_lines(root, window_open_fn=env.window_open)
    text = "\n".join(lines)
    assert "planner" in text and "coder" in text
    assert "sess-1" in text
    assert "open" in text


def test_open_role_window_requires_session_and_detects_open(workspace):
    root, work = workspace
    env = FakeEnvironment()
    with pytest.raises(TeamError):
        open_role_window(root, "coder", open_window_fn=env.open_window, window_open_fn=env.window_open)

    up(
        root,
        log=lambda line: None,
        create_session_fn=env.create_session,
        window_open_fn=lambda sid: False,
        open_window_fn=env.open_window,
        start_watchdog_fn=lambda r: 1,
    )
    env.open_windows.clear()
    open_role_window(root, "coder", open_window_fn=env.open_window, window_open_fn=env.window_open)
    assert env.open_windows

    with pytest.raises(TeamError) as err:
        open_role_window(root, "coder", open_window_fn=env.open_window, window_open_fn=env.window_open)
    assert "already has a window" in str(err.value)


def test_say_writes_user_letter(workspace):
    root, work = workspace
    letter = say(root, "coder", "please review the queue\nwith care", notify=False)
    assert letter.sender == "user"
    assert letter.message_type == "instruction"
    assert letter.subject == "please review the queue"
    assert letter.status == "open"
    assert load_letter(letter.path).body.startswith("please review the queue")


def test_reset_role_writes_handoff_and_replaces_session(workspace):
    root, work = workspace
    env = FakeEnvironment()
    up(
        root,
        log=lambda line: None,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
        start_watchdog_fn=lambda r: 1,
    )
    old_session = session_id_for(root, "coder")
    say(root, "coder", "task one", notify=False)

    logs = []
    new_session = reset_role(root, "coder", log=logs.append, create_session_fn=env.create_session)

    assert new_session != old_session
    assert session_id_for(root, "coder") == new_session
    handoff = (root / "state" / "handoff" / "coder.md").read_text()
    assert "task one" in handoff
    assert "Open letters" in handoff
    state = json.loads((root / "state" / "state.json").read_text())
    assert state["sessions"]["coder"]["previous"][0]["session_id"] == old_session
    assert "taking over this role" in env.created["coder"][1]


def test_sandbox_scope_warning_and_clear(tmp_path):
    from agentpost.lifecycle import sandbox_scope_warnings

    root = tmp_path / "team"
    outside = tmp_path / "outside"
    outside.mkdir()
    inside = root / "proj"
    inside.mkdir(parents=True)

    write_team(root, {
        "out": {"cwd": str(outside), "sandbox": True},
        "in": {"cwd": str(tmp_path), "sandbox": True},
        "free": {"cwd": str(outside), "sandbox": False},
    })
    warnings = sandbox_scope_warnings(root, load_team(root))
    assert len(warnings) == 1
    assert "'out'" in warnings[0]
    assert "sandbox" in warnings[0]


def test_up_logs_sandbox_scope_warning(tmp_path):
    root = tmp_path / "team"
    outside = tmp_path / "outside"
    outside.mkdir()
    write_team(root, {"coder": {"cwd": str(outside), "sandbox": True}})
    env = FakeEnvironment()
    logs = []
    up(
        root,
        dry_run=True,
        log=logs.append,
        create_session_fn=env.create_session,
        window_open_fn=env.window_open,
        open_window_fn=env.open_window,
    )
    assert any("does not contain the team root" in line for line in logs)
