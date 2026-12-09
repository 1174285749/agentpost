import json
import os
import subprocess
import tarfile

import pytest

from agentpost.mailbox import Mailbox
from agentpost.team import TeamError, save_team, state_path
from agentpost.teardown import (
    archive_root,
    clear_session_state,
    describe_plan,
    gather_plan,
    lane_sessions,
    scan_lane_processes,
    teardown,
    terminate_processes,
    ProcessRef,
)


def completed(returncode=0, stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


def write_team(root, roles):
    save_team(root, {"version": 2, "team": "test-team", "roles": roles})


def write_state(root, sessions):
    state_dir = root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path(root).write_text(json.dumps({"version": 2, "sessions": sessions}, indent=2), encoding="utf-8")


class FakeRunner:
    """ps output plus devin/launchctl behavior controlled per test."""

    def __init__(self, ps_output="", rm_results=None):
        self.ps_output = ps_output
        self.rm_results = rm_results or {}  # session_id -> (rc, stdout)
        self.commands = []
        self.rm_calls = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if command[0] == "ps":
            return completed(0, self.ps_output)
        if command[0] == "launchctl":
            return completed(0, "")
        if command[1:2] == ["rm"]:
            session_id = command[-1]
            self.rm_calls.append(session_id)
            rc, out = self.rm_results.get(session_id, (0, "Deleted"))
            return completed(rc, out)
        return completed(0, "")


class FakeKiller:
    """Records kills; a pid dies on SIGTERM unless marked stubborn."""

    def __init__(self, stubborn=()):
        self.kills = []
        self.stubborn = set(stubborn)

    def __call__(self, pid, sig):
        self.kills.append((pid, sig))

    def alive(self, pid):
        import signal as signal_module

        for killed_pid, sig in self.kills:
            if killed_pid != pid:
                continue
            if sig == signal_module.SIGKILL:
                return False
            if sig == signal_module.SIGTERM and pid not in self.stubborn:
                return False
        return True


def no_sleep(seconds):
    return None


@pytest.fixture
def v2_root(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    root = tmp_path / "lane"
    write_team(root, {"coder": {"cwd": str(work), "duty": "implement"}})
    write_state(root, {"coder": {"session_id": "sess-live", "previous": [{"session_id": "sess-old"}]}})
    mailbox = Mailbox(root)
    mailbox.ensure_layout()
    mailbox.box_dir("coder").mkdir(parents=True, exist_ok=True)
    return root


def test_lane_sessions_reads_current_and_retired(v2_root):
    sessions = lane_sessions(v2_root)
    by_id = {session.session_id: session for session in sessions}
    assert set(by_id) == {"sess-live", "sess-old"}
    assert by_id["sess-live"].retired is False
    assert by_id["sess-old"].retired is True
    assert by_id["sess-live"].role == "coder"


def test_lane_sessions_reads_legacy_v0(tmp_path):
    root = tmp_path / "lane"
    mailbox = Mailbox(root)
    mailbox.init(["dev"])
    config = json.loads((root / "agentbus.json").read_text())
    config["roles"]["dev"]["session_id"] = "sess-v0"
    config["roles"]["dev"]["devin_executable"] = "/opt/devin"
    (root / "agentbus.json").write_text(json.dumps(config), encoding="utf-8")

    sessions = lane_sessions(root)

    assert len(sessions) == 1
    assert sessions[0].session_id == "sess-v0"
    assert sessions[0].executable == "/opt/devin"


def test_lane_sessions_ignores_placeholder(tmp_path):
    root = tmp_path / "lane"
    Mailbox(root).init(["dev"])  # default target uses the replace-with placeholder
    assert lane_sessions(root) == []


def test_scan_classifies_lane_processes(tmp_path):
    root = tmp_path / "lane"
    ps = "\n".join(
        [
            "501 python3 -m agentpost --root %s notify dev" % root,
            "502 devin --process-model=daemon -r sess-live",
            "503 vim %s/mailbox/to-dev/0001-x.md" % root,
            "504 python3 -m agentpost --root /other/root notify dev",
            "505 devin -r other-session",
        ]
    )
    refs = scan_lane_processes(root, ["sess-live"], runner=FakeRunner(ps_output=ps))
    by_pid = {ref.pid: ref.kind for ref in refs}
    assert by_pid == {501: "agentpost", 502: "devin"}


def test_scan_excludes_own_process(tmp_path):
    root = tmp_path / "lane"
    ps = "%d python3 -m agentpost --root %s teardown" % (os.getpid(), root)
    refs = scan_lane_processes(root, [], runner=FakeRunner(ps_output=ps))
    assert refs == []


def test_terminate_escalates_to_sigkill_for_stubborn():
    import signal

    killer = FakeKiller(stubborn={2})
    refs = [ProcessRef(1, "devin", "x"), ProcessRef(2, "devin", "y")]
    terminated, killed = terminate_processes(refs, kill_fn=killer, alive_fn=killer.alive, sleep_fn=no_sleep, wait_seconds=0.3)
    assert terminated == [1]
    assert killed == [2]
    assert (2, signal.SIGKILL) in killer.kills


def test_archive_root_contains_root_and_never_overwrites(tmp_path):
    root = tmp_path / "lane"
    (root / "mailbox").mkdir(parents=True)
    (root / "mailbox" / "x.md").write_text("letter", encoding="utf-8")
    first = archive_root(root, tmp_path, stamp="20261209-120000")
    second = archive_root(root, tmp_path, stamp="20261209-120000")
    assert first != second
    with tarfile.open(str(first)) as bundle:
        names = bundle.getnames()
    assert "lane/mailbox/x.md" in names


def test_teardown_refuses_open_letters_without_force(v2_root):
    mailbox = Mailbox(v2_root)
    mailbox.send(to="coder", sender="user", message_type="task", subject="finish this", body="body")
    lines = []
    rc = teardown(v2_root, log=lines.append, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 2
    assert any("refusing" in line for line in lines)
    assert v2_root.is_dir()  # nothing happened


def test_teardown_dry_run_changes_nothing(v2_root):
    lines = []
    rc = teardown(v2_root, dry_run=True, log=lines.append, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0
    assert any("would remove" in line for line in lines)
    assert v2_root.is_dir()
    assert (v2_root / "state" / "state.json").exists()


def test_teardown_happy_path_removes_root_and_archives(v2_root, tmp_path):
    runner = FakeRunner()
    lines = []
    rc = teardown(v2_root, log=lines.append, runner=runner, kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0
    assert not v2_root.exists()
    archives = list(tmp_path.glob("lane-teardown-*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(str(archives[0])) as bundle:
        names = bundle.getnames()
    assert "lane/team.json" in names
    assert set(runner.rm_calls) == {"sess-live", "sess-old"}


def test_teardown_missing_session_is_idempotent_success(v2_root):
    runner = FakeRunner(rm_results={"sess-live": (1, "Error: no session found matching 'sess-live'")})
    rc = teardown(v2_root, log=lambda line: None, runner=runner, kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0


def test_teardown_keep_dir_clears_session_state(v2_root):
    runner = FakeRunner()
    rc = teardown(v2_root, keep_dir=True, log=lambda line: None, runner=runner, kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0
    assert v2_root.is_dir()
    state = json.loads(state_path(v2_root).read_text())
    assert state["sessions"]["coder"]["session_id"] == ""
    assert state["sessions"]["coder"]["torn_down_at"]


def test_teardown_keep_sessions_skips_rm(v2_root):
    runner = FakeRunner()
    rc = teardown(v2_root, keep_sessions=True, log=lambda line: None, runner=runner, kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0
    assert runner.rm_calls == []
    state = json.loads(state_path(v2_root).read_text()) if state_path(v2_root).exists() else None
    assert state is None  # root was removed; state file went into the archive


def test_teardown_failed_rm_keeps_state_entry(v2_root):
    runner = FakeRunner(rm_results={"sess-live": (1, "some transport error"), "sess-old": (0, "Deleted")})
    lines = []
    rc = teardown(v2_root, keep_dir=True, log=lines.append, runner=runner, kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 1
    state = json.loads(state_path(v2_root).read_text())
    assert state["sessions"]["coder"]["session_id"] == "sess-live"  # survivor stays visible
    assert any("sess-live" in line for line in lines if "warning" in line)


def test_teardown_refuses_plain_directory(tmp_path):
    plain = tmp_path / "random"
    plain.mkdir()
    (plain / "important.txt").write_text("do not delete", encoding="utf-8")
    with pytest.raises(TeamError):
        teardown(plain, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert (plain / "important.txt").exists()


def test_teardown_no_archive_still_removes_root(v2_root, tmp_path):
    rc = teardown(v2_root, archive=False, log=lambda line: None, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0
    assert not v2_root.exists()
    assert not list(tmp_path.glob("lane-teardown-*.tar.gz"))


def test_teardown_archive_failure_keeps_root(v2_root, monkeypatch):
    def broken_add(self, name, arcname=None):
        raise OSError("disk full")

    monkeypatch.setattr(tarfile.TarFile, "add", broken_add)
    lines = []
    rc = teardown(v2_root, log=lines.append, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 1
    assert v2_root.is_dir()
    assert any("NOT removing" in line for line in lines)


def test_teardown_v0_legacy_root(tmp_path):
    root = tmp_path / "lane"
    mailbox = Mailbox(root)
    mailbox.init(["dev"])
    config = json.loads((root / "agentbus.json").read_text())
    config["roles"]["dev"]["session_id"] = "sess-v0"
    (root / "agentbus.json").write_text(json.dumps(config), encoding="utf-8")

    runner = FakeRunner()
    rc = teardown(root, log=lambda line: None, runner=runner, kill_fn=FakeKiller(), sleep_fn=no_sleep)

    assert rc == 0
    assert runner.rm_calls == ["sess-v0"]
    assert not root.exists()


def test_teardown_v0_keep_dir_blanks_session(tmp_path):
    root = tmp_path / "lane"
    mailbox = Mailbox(root)
    mailbox.init(["dev"])
    config = json.loads((root / "agentbus.json").read_text())
    config["roles"]["dev"]["session_id"] = "sess-v0"
    (root / "agentbus.json").write_text(json.dumps(config), encoding="utf-8")

    rc = teardown(root, keep_dir=True, log=lambda line: None, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)

    assert rc == 0
    config = json.loads((root / "agentbus.json").read_text())
    assert config["roles"]["dev"]["session_id"] == ""
    assert (root / "state" / "backups").is_dir()


def test_teardown_force_proceeds_with_open_letters(v2_root):
    mailbox = Mailbox(v2_root)
    mailbox.send(to="coder", sender="user", message_type="task", subject="unfinished", body="body")
    lines = []
    rc = teardown(v2_root, force=True, log=lines.append, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0
    assert not v2_root.exists()


def test_clear_session_state_only_touches_deleted_ids(tmp_path):
    root = tmp_path / "lane"
    write_team(root, {"a": {"cwd": str(tmp_path), "duty": "x"}, "b": {"cwd": str(tmp_path), "duty": "y"}})
    write_state(root, {"a": {"session_id": "sess-a"}, "b": {"session_id": "sess-b"}})
    clear_session_state(root, ["sess-a"])
    state = json.loads(state_path(root).read_text())
    assert state["sessions"]["a"]["session_id"] == ""
    assert state["sessions"]["b"]["session_id"] == "sess-b"


def test_teardown_kills_lane_processes_before_rm(v2_root):
    ps = "701 devin --process-model=daemon -r sess-live\n702 python3 -m agentpost --root %s notify coder" % v2_root
    runner = FakeRunner(ps_output=ps)
    killer = FakeKiller()
    events = []

    class OrderKiller(FakeKiller):
        def __call__(self, pid, sig):
            events.append(("kill", pid))
            super().__call__(pid, sig)

    class OrderRunner(FakeRunner):
        def __call__(self, command, **kwargs):
            if command[1:2] == ["rm"]:
                events.append(("rm", command[-1]))
            return super().__call__(command, **kwargs)

    killer = OrderKiller()
    runner = OrderRunner(ps_output=ps)
    rc = teardown(v2_root, log=lambda line: None, runner=runner, kill_fn=killer, alive_fn=killer.alive, sleep_fn=no_sleep)
    assert rc == 0
    kill_indexes = [i for i, event in enumerate(events) if event[0] == "kill"]
    rm_indexes = [i for i, event in enumerate(events) if event[0] == "rm"]
    assert kill_indexes and rm_indexes
    assert max(kill_indexes) < min(rm_indexes)


def test_teardown_dry_run_previews_despite_open_letters(v2_root):
    mailbox = Mailbox(v2_root)
    mailbox.send(to="coder", sender="user", message_type="task", subject="unfinished", body="body")
    lines = []
    rc = teardown(v2_root, dry_run=True, log=lines.append, runner=FakeRunner(), kill_fn=FakeKiller(), sleep_fn=no_sleep)
    assert rc == 0
    assert any("would refuse" in line for line in lines)
    assert any("would remove" in line for line in lines)
    assert v2_root.is_dir()


def test_plan_reports_worktree_leftovers(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    wt = tmp_path / "wt-lane"
    wt.mkdir()
    root = tmp_path / "team"
    root.mkdir()
    save_team(root, {
        "version": 2,
        "team": "t",
        "roles": {
            "dev": {
                "cwd": str(wt),
                "worktree": {"repo": str(repo), "branch": "lane/x"},
            },
            "auditor": {"cwd": str(root / "auditor")},  # no spec: not a leftover
        },
    })
    plan = gather_plan(root, runner=FakeRunner())
    assert len(plan.worktrees) == 1
    role, path, repo_path = plan.worktrees[0]
    assert role == "dev" and path == wt and repo_path == str(repo)

    lines = []
    describe_plan(plan, lines.append)
    assert any("worktree left in place" in line and "worktree remove" in line for line in lines)


def test_plan_ignores_missing_or_inside_root_worktrees(tmp_path):
    root = tmp_path / "team"
    root.mkdir()
    inside = root / "wt-inside"
    inside.mkdir(parents=True)
    save_team(root, {
        "version": 2,
        "team": "t",
        "roles": {
            "a": {"cwd": str(tmp_path / "missing-wt"), "worktree": {"repo": "/r", "branch": "b"}},
            "b": {"cwd": str(inside), "worktree": {"repo": "/r", "branch": "b"}},  # inside root: removed with it
        },
    })
    plan = gather_plan(root, runner=FakeRunner())
    assert plan.worktrees == []
