import io
import json
import os
import subprocess

import pytest

from agentpost.adapters import LockInfo, SessionActivity
from agentpost.cli import main
from agentpost.lifecycle import bootstrap_prompt, build_handoff
from agentpost.mailbox import interprocess_lock
from agentpost.rotation import (
    HOOK_CONFIG,
    compactions_path,
    converge_compaction_hooks,
    execute_rotation,
    hook_command,
    notes_path,
    pending_rotations,
    due_dir,
    nudge,
    nudge_command,
    record_compaction,
    request_marker,
    request_rotation,
    summaries_path,
)
from agentpost.team import TeamError, load_team, open_mailbox, record_session, render_roster, save_team, session_id_for


def write_team(root, roles, defaults=None):
    data = {"version": 2, "team": "t", "roles": roles}
    if defaults is not None:
        data["defaults"] = defaults
    save_team(root, data)


@pytest.fixture
def team(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    root = (tmp_path / "team").resolve()
    write_team(root, {"dev": {"cwd": str(work)}, "qa": {"cwd": str(work), "rotate_after_compactions": 0}})
    record_session(root, "dev", "sess-old")
    record_session(root, "qa", "sess-qa")
    open_mailbox(root).ensure_layout()
    return root, work


def payload(session_id, summary="..."):
    return json.dumps({"hook_event_name": "PostCompaction", "summary": summary, "session_id": session_id})


def test_rotate_after_compactions_defaults_and_validation(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"a": {"cwd": "/tmp"}, "b": {"cwd": "/tmp", "rotate_after_compactions": 0}})
    team = load_team(root)
    assert team.role("a").rotate_after_compactions == 2
    assert team.role("b").rotate_after_compactions == 0
    for bad in (-1, True, "3"):
        with pytest.raises(TeamError):
            write_team(root, {"a": {"cwd": "/tmp"}}, defaults={"rotate_after_compactions": bad})


def test_converge_compaction_hooks_appends_once_and_keeps_existing_content(team):
    root, work = team
    config = work / HOOK_CONFIG
    config.parent.mkdir()
    config.write_text(json.dumps({"permissions": {"allow": ["Read(**)"]}, "hooks": {"Stop": [{"hooks": []}]}}))

    actions = converge_compaction_hooks(root, load_team(root), log=lambda line: None)

    assert len(actions) == 1  # dev and qa share a cwd; qa has rotation disabled anyway
    data = json.loads(config.read_text())
    assert data["permissions"] == {"allow": ["Read(**)"]}
    assert data["hooks"]["Stop"] == [{"hooks": []}]
    assert data["hooks"]["PostCompaction"] == [
        {"matcher": "", "hooks": [{"type": "command", "command": hook_command(root)}]}
    ]
    assert data["hooks"]["PostToolUse"] == [
        {"matcher": "", "hooks": [{"type": "command", "command": nudge_command(root)}]}
    ]
    assert not (config.parent / "backups").exists()
    assert [path.name for path in (root / "state" / "backups").iterdir() if "config.local" in path.name]
    assert converge_compaction_hooks(root, load_team(root), log=lambda line: None) == []


def test_converge_compaction_hooks_skips_disabled_roles_and_dry_run(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    root = tmp_path / "team"
    write_team(root, {"a": {"cwd": str(work), "rotate_after_compactions": 0}})
    assert converge_compaction_hooks(root, load_team(root), log=lambda line: None) == []
    write_team(root, {"a": {"cwd": str(work)}})
    assert len(converge_compaction_hooks(root, load_team(root), dry_run=True, log=lambda line: None)) == 1
    assert not (work / HOOK_CONFIG).exists()


def test_record_compaction_ignores_foreign_sessions_and_missing_roots(team, tmp_path):
    root, work = team
    assert record_compaction(root, payload("someone-else"), notify=lambda m, r: None) is None
    assert record_compaction(root, "not json", notify=lambda m, r: None) is None
    assert record_compaction(tmp_path / "gone", payload("sess-old"), notify=lambda m, r: None) is None
    assert not compactions_path(root).exists()


def test_record_compaction_requests_rotation_once_at_threshold(team):
    root, work = team
    notified, rotated = [], []
    notify = lambda mailbox, role: notified.append(role)
    rotate = lambda root, role, require_notes: rotated.append((role, require_notes))

    record_compaction(root, payload("sess-old"), notify=notify, rotate=rotate)
    assert not (due_dir(root) / "dev").exists()
    record_compaction(root, payload("sess-old"), notify=notify, rotate=rotate)

    letters = open_mailbox(root).open_letters("dev")
    assert len(letters) == 1
    assert letters[0].sender == "agentpost"
    body = letters[0].path.read_text()
    assert str(notes_path(root, "dev")) in body
    assert "rotate dev" in body
    assert str(request_marker(root, "dev")) in body
    assert notified == ["dev"]
    due = json.loads((due_dir(root) / "dev").read_text())
    assert due == {"session_id": "sess-old", "count": 2, "letter": letters[0].message_id}

    record_compaction(root, payload("sess-old"), notify=notify, rotate=rotate)
    assert len(open_mailbox(root).open_letters("dev")) == 1
    assert notified == ["dev"]
    assert rotated == []
    assert json.loads(compactions_path(root).read_text())["dev"]["count"] == 3


def test_record_compaction_forces_rotation_once_after_two_more_compactions(team):
    root, work = team
    rotated = []
    rotate = lambda root, role, require_notes: rotated.append((role, require_notes))
    for _ in range(3):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None, rotate=rotate)
    assert rotated == []
    record_compaction(root, payload("sess-old"), notify=lambda m, r: None, rotate=rotate)
    assert rotated == [("dev", False)]
    record_compaction(root, payload("sess-old"), notify=lambda m, r: None, rotate=rotate)
    assert rotated == [("dev", False)]


def test_nudge_reminds_the_due_session_mid_turn_at_most_every_ten_minutes(team):
    root, work = team
    clock = [1000.0]
    now = lambda: clock[0]
    assert nudge(root, payload("sess-old"), now=now) is None  # nothing due yet
    for _ in range(2):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)

    first = nudge(root, payload("sess-old"), now=now)
    assert "must hand off" in first and "rotate dev" in first
    assert nudge(root, payload("sess-qa"), now=now) is None
    assert nudge(root, payload("someone-else"), now=now) is None
    clock[0] += 300
    assert nudge(root, payload("sess-old"), now=now) is None

    request_marker(root, "dev").parent.mkdir(parents=True, exist_ok=True)
    request_marker(root, "dev").write_text("requested\n")
    clock[0] += 301
    queued = nudge(root, payload("sess-old"), now=now)
    assert "queued" in queued and "end the turn" in queued


def test_nudge_hook_only_starts_agentpost_while_a_handoff_is_due(team):
    root, work = team
    command = nudge_command(root)
    hook_input = payload("sess-old")
    quiet = subprocess.run(command, shell=True, input=hook_input, capture_output=True, text=True)
    assert quiet.returncode == 0 and quiet.stdout == ""

    for _ in range(2):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)
    script = command.replace(command.split(" --root ")[0].split("exec ")[-1], "echo")
    fired = subprocess.run(script, shell=True, input=hook_input, capture_output=True, text=True)
    assert fired.returncode == 0
    assert "nudge" in fired.stdout


def test_record_compaction_saves_summaries_per_session(team):
    root, work = team
    record_compaction(root, payload("sess-old", "first summary, history at /h/1.md"), notify=lambda m, r: None)
    record_compaction(root, payload("sess-old", "second summary"), notify=lambda m, r: None)
    text = summaries_path(root, "dev").read_text()
    assert "sess-old" in text
    assert "## Compaction 1" in text and "/h/1.md" in text
    assert "## Compaction 2" in text and "second summary" in text

    handoff = build_handoff(root, "dev").read_text()
    assert str(summaries_path(root, "dev")) in handoff

    record_session(root, "dev", "sess-new", retired="sess-old")
    record_compaction(root, payload("sess-new", "fresh"), notify=lambda m, r: None)
    text = summaries_path(root, "dev").read_text()
    assert "sess-new" in text and "fresh" in text
    assert "first summary" not in text


def test_record_compaction_restarts_count_for_a_new_session_and_honours_disabled(team):
    root, work = team
    for _ in range(2):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)
    record_session(root, "dev", "sess-new", retired="sess-old")
    assert record_compaction(root, payload("sess-new"), notify=lambda m, r: None) is None
    entry = json.loads(compactions_path(root).read_text())["dev"]
    assert entry == {"session_id": "sess-new", "count": 1, "last_at": entry["last_at"]}

    for _ in range(5):
        assert record_compaction(root, payload("sess-qa"), notify=lambda m, r: None) is None
    assert open_mailbox(root).open_letters("qa") == []


def test_cli_hooks_print_only_nudges_and_never_fail(team, monkeypatch, capsys):
    root, work = team
    monkeypatch.setattr("agentpost.rotation.queue_notification", lambda m, r: None)
    for _ in range(2):
        monkeypatch.setattr("sys.stdin", io.StringIO(payload("sess-old")))
        assert main(["--root", str(root), "compacted"]) == 0
    assert capsys.readouterr().out == ""

    monkeypatch.setattr("sys.stdin", io.StringIO(payload("sess-old")))
    assert main(["--root", str(root), "nudge"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "compacted 2 times" in out["hookSpecificOutput"]["additionalContext"]

    monkeypatch.setattr("sys.stdin", io.StringIO(payload("sess-old")))
    monkeypatch.setattr("agentpost.rotation.load_team", lambda r: (_ for _ in ()).throw(RuntimeError("boom")))
    assert main(["--root", str(root), "compacted"]) == 0


class FakeProc:
    pid = 4242


def test_request_rotation_inside_a_sandbox_only_leaves_the_request_for_the_watchdog(team, monkeypatch):
    root, work = team
    monkeypatch.setenv("DEVIN_SANDBOX", "true")
    spawned = []
    assert request_rotation(root, "dev", spawn=lambda *a, **k: spawned.append(a), require_notes=False) is None
    assert spawned == []
    assert pending_rotations(root) == ["dev"]


def test_request_rotation_requires_notes_and_spawns_detached_execute(team, monkeypatch):
    monkeypatch.delenv("DEVIN_SANDBOX", raising=False)
    root, work = team
    spawned = []

    def spawn(command, **kwargs):
        spawned.append((command, kwargs))
        return FakeProc()

    with pytest.raises(TeamError, match="handoff notes"):
        request_rotation(root, "dev", spawn=spawn)
    assert request_rotation(root, "dev", spawn=spawn, require_notes=False) == 4242
    assert request_marker(root, "dev").exists()
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("goal: ship it\n")

    assert request_rotation(root, "dev", spawn=spawn) == 4242
    command, kwargs = spawned[0]
    assert command[-3:] == ["rotate", "dev", "--execute"]
    assert kwargs["start_new_session"] is True


class FakeAdapter:
    def __init__(self, busy_checks):
        self.busy_checks = busy_checks
        self.checks = 0

    def active_lock(self, target):
        self.checks += 1
        return object() if self.checks <= self.busy_checks else None


def fake_reset(calls):
    def reset(root, role, log):
        calls.append(role)
        open_ids = [letter.subject for letter in open_mailbox(root).open_letters(role)]
        assert not any("rotate" in subject for subject in open_ids), "successor must not see the rotation letter"
        record_session(root, role, "sess-new", retired=session_id_for(root, role))
        return "sess-new"

    return reset


def test_execute_rotation_waits_for_idle_session_then_resets_and_reopens_window(team):
    root, work = team
    resets, sleeps, windows, notified, closed = [], [], [], [], []
    request_marker(root, "dev").parent.mkdir(parents=True)
    request_marker(root, "dev").write_text("requested\n")
    open_mailbox(root).send(to="dev", sender="user", message_type="task", subject="pending", body="x")
    for _ in range(2):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)
    rotation_letter = json.loads(compactions_path(root).read_text())["dev"]["letter"]

    rc = execute_rotation(
        root,
        "dev",
        adapter=FakeAdapter(busy_checks=2),
        sleep=sleeps.append,
        log=lambda line: None,
        reset_fn=fake_reset(resets),
        window_open_fn=lambda session: session == "sess-old",
        open_window_fn=windows.append,
        close_windows_fn=lambda r, session: closed.append(session) or [999],
        notify=lambda mailbox, role: notified.append(role),
    )

    assert rc == 0
    assert closed == ["sess-old"]
    assert pending_rotations(root) == []
    assert not (due_dir(root) / "dev").exists()
    still_open = [letter.message_id for letter in open_mailbox(root).open_letters("dev")]
    assert rotation_letter not in still_open
    assert len(still_open) == 2  # the user's pending letter plus the kickoff letter
    assert len(sleeps) == 2
    assert resets == ["dev"]
    assert session_id_for(root, "dev") == "sess-new"
    assert "sess-new" in windows[0].read_text()
    assert notified == ["dev"]


def test_execute_rotation_is_not_blocked_by_a_held_notify_lock(team):
    """Regression: the executor used to wait on the notify lock, which a wedged
    wake holds for the whole turn — the rotation starved exactly while it was
    needed most. Notifications already defer to the rotation marker, so the
    executor must not take that lock at all."""
    root, work = team
    resets = []
    with interprocess_lock(root / "state" / "locks" / "notify-dev.lock"):
        rc = execute_rotation(
            root,
            "dev",
            adapter=FakeAdapter(busy_checks=0),
            sleep=lambda seconds: None,
            log=lambda line: None,
            reset_fn=fake_reset(resets),
            window_open_fn=lambda session: False,
            open_window_fn=lambda launcher: None,
            close_windows_fn=lambda r, session: [],
            notify=lambda mailbox, role: None,
            max_wait=30,
        )
    assert rc == 0
    assert resets == ["dev"]


def test_execute_rotation_wakes_the_successor_with_a_kickoff_letter_even_when_the_mailbox_is_empty(team):
    """Bug: a rotation landing on an empty mailbox used to leave the fresh session asleep forever."""
    root, work = team
    resets, notified = [], []
    open_mailbox(root)  # no letters at all besides none

    rc = execute_rotation(
        root,
        "dev",
        adapter=FakeAdapter(busy_checks=0),
        sleep=lambda seconds: None,
        log=lambda line: None,
        reset_fn=fake_reset(resets),
        window_open_fn=lambda session: False,
        open_window_fn=lambda launcher: None,
        close_windows_fn=lambda r, session: [],
        notify=lambda mailbox, role: notified.append(role),
    )

    assert rc == 0
    assert notified == ["dev"], "the successor must be woken even though the mailbox was empty before"
    letters = open_mailbox(root).open_letters("dev")
    assert len(letters) == 1
    kickoff = letters[0]
    assert kickoff.sender == "agentpost"
    assert "rotate" not in kickoff.subject  # must not be mistaken for a rotation request
    body = kickoff.path.read_text()
    assert str(notes_path(root, "dev")) in body
    assert str(root / "state" / "handoff" / "dev.md") in body
    assert "Archive this letter" in body


def test_execute_rotation_interrupts_a_turn_once_the_rotation_is_long_pending(team):
    """Bug: a session whose turn never ends starves rotation; once the rotation
    has been pending past the interrupt grace the lock holder is terminated."""
    root, work = team
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("goal: finish PR; worktree wt-1\n")
    _age_request_marker(root, "dev", 2 * 3600)
    resets, terminated, sleeps = [], [], []

    class WedgedAdapter:
        def __init__(self):
            self.idle = False

        def active_lock(self, target):
            if self.idle:
                return None

            class Lock:
                pid = 777
                command = "devin --process-model=daemon -r sess-old -p -- notice"
                path = None

            return Lock()

    adapter = WedgedAdapter()

    def terminate(refs):
        terminated.extend(refs)
        adapter.idle = True  # killing the turn releases the session lock
        return ([ref.pid for ref in refs], [])

    rc = execute_rotation(
        root,
        "dev",
        adapter=adapter,
        sleep=sleeps.append,
        log=lambda line: None,
        reset_fn=fake_reset(resets),
        window_open_fn=lambda session: False,
        open_window_fn=lambda launcher: None,
        close_windows_fn=lambda r, session: [],
        notify=lambda mailbox, role: None,
        force_interrupt=30,
        terminate_fn=terminate,
    )

    assert rc == 0
    assert len(terminated) == 1
    assert terminated[0].pid == 777
    assert resets == ["dev"]


def test_execute_rotation_interrupts_a_daemon_turn_by_closing_all_lane_clients(team):
    """Regression: in the daemon model the lock belongs to the long-lived daemon,
    but the turn is released once every client attached to the session disconnects."""
    root, work = team
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("goal: finish PR; worktree wt-1\n")
    _age_request_marker(root, "dev", 2 * 3600)
    resets, terminated, closed = [], [], []

    class DaemonAdapter:
        def __init__(self):
            self.working = True

        def active_lock(self, target):
            return None

        def session_activity(self, target):
            return SessionActivity("working" if self.working else "idle", "daemon status")

    adapter = DaemonAdapter()

    def close_clients(r, session):
        if not adapter.working:
            return []
        closed.append(session)
        adapter.working = False
        return [81296]

    rc = execute_rotation(
        root,
        "dev",
        adapter=adapter,
        sleep=lambda seconds: None,
        log=lambda line: None,
        reset_fn=fake_reset(resets),
        window_open_fn=lambda session: False,
        open_window_fn=lambda launcher: None,
        close_windows_fn=close_clients,
        notify=lambda mailbox, role: None,
        force_interrupt=30,
        terminate_fn=lambda refs: terminated.extend(refs) or ([], []),
    )

    assert rc == 0
    assert closed == ["sess-old"]
    assert terminated == []
    assert resets == ["dev"]


def test_execute_rotation_releases_the_status_connection_when_the_wait_ends(team):
    root, work = team
    resets = []

    class PollingAdapter:
        def __init__(self, states):
            self.states = list(states)
            self.polls = 0
            self.closed = 0

        def active_lock(self, target):
            return None

        def session_activity(self, target):
            self.polls += 1
            return SessionActivity(self.states.pop(0), "daemon status")

        def close(self):
            self.closed += 1

    common = dict(
        sleep=lambda seconds: None,
        log=lambda line: None,
        reset_fn=fake_reset(resets),
        window_open_fn=lambda session: False,
        open_window_fn=lambda launcher: None,
        close_windows_fn=lambda r, session: [],
        notify=lambda mailbox, role: None,
        terminate_fn=lambda refs: ([], []),
    )
    rotated = PollingAdapter(["working", "working", "idle"])
    assert execute_rotation(root, "dev", adapter=rotated, **common) == 0
    assert rotated.polls == 3
    assert rotated.closed >= 1

    abandoned = PollingAdapter(["working"])
    assert execute_rotation(root, "dev", adapter=abandoned, max_wait=0, **common) == 5
    assert abandoned.closed >= 1


def test_execute_rotation_never_kills_a_foreign_desktop_acp_host(team):
    root, work = team
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("goal: finish PR\n")
    _age_request_marker(root, "dev", 2 * 3600)
    resets, terminated = [], []
    lock = LockInfo(
        pid=3501,
        command="/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin acp",
        path=root / "session.lock",
        parent_pid=3400,
        parent_command="/Applications/Devin.app/Contents/MacOS/Devin",
    )

    class DesktopLockedAdapter:
        def active_lock(self, target):
            return lock

        def session_activity(self, target):
            return SessionActivity("external", "session is exclusively held by Devin Desktop", lock)

    rc = execute_rotation(
        root,
        "dev",
        adapter=DesktopLockedAdapter(),
        sleep=lambda seconds: None,
        log=lambda line: None,
        reset_fn=fake_reset(resets),
        window_open_fn=lambda session: False,
        open_window_fn=lambda launcher: None,
        close_windows_fn=lambda r, session: [],
        notify=lambda mailbox, role: None,
        max_wait=0,
        force_interrupt=30,
        terminate_fn=lambda refs: terminated.extend(refs) or ([], []),
    )

    assert rc == 5
    assert terminated == [], "PID 3501 is shared desktop infrastructure, not this turn"
    assert resets == []


def test_execute_rotation_does_not_interrupt_without_notes_unless_forced(team):
    root, work = team
    _age_request_marker(root, "dev", 2 * 3600)
    terminated = []

    class BusyAdapter:
        def active_lock(self, target):
            class Lock:
                pid = 777
                command = "devin -r sess-old -p"
                path = None

            return Lock()

    rc = execute_rotation(
        root,
        "dev",
        adapter=BusyAdapter(),
        sleep=lambda seconds: None,
        log=lambda line: None,
        reset_fn=fake_reset([]),
        window_open_fn=lambda session: False,
        open_window_fn=lambda launcher: None,
        close_windows_fn=lambda r, session: [],
        notify=lambda mailbox, role: None,
        max_wait=45,
        force_interrupt=15,
        terminate_fn=lambda refs: terminated.extend(refs) or ([], []),
    )

    assert rc == 5
    assert terminated == [], "no notes and no forced rotation: the turn must be left alone"


def test_execute_rotation_interrupts_without_notes_once_rotation_was_forced(team):
    root, work = team
    # reach threshold + FORCE_AFTER_EXTRA_COMPACTIONS so the rotation is forced even without notes
    for _ in range(4):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None, rotate=lambda *a, **k: None)
    _age_request_marker(root, "dev", 2 * 3600)
    assert json.loads(compactions_path(root).read_text())["dev"].get("forced_at")
    resets, terminated = [], []

    class WedgedAdapter:
        def __init__(self):
            self.idle = False

        def active_lock(self, target):
            if self.idle:
                return None

            class Lock:
                pid = 777
                command = "devin -r sess-old -p"
                path = None

            return Lock()

    adapter = WedgedAdapter()

    def terminate(refs):
        terminated.extend(refs)
        adapter.idle = True
        return ([ref.pid for ref in refs], [])

    rc = execute_rotation(
        root,
        "dev",
        adapter=adapter,
        sleep=lambda seconds: None,
        log=lambda line: None,
        reset_fn=fake_reset(resets),
        window_open_fn=lambda session: False,
        open_window_fn=lambda launcher: None,
        close_windows_fn=lambda r, session: [],
        notify=lambda mailbox, role: None,
        force_interrupt=15,
        terminate_fn=terminate,
    )

    assert rc == 0
    assert len(terminated) == 1
    assert resets == ["dev"]


def _age_request_marker(root, role, seconds):
    import time as _time

    marker = request_marker(root, role)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("requested\n")
    old = _time.time() - seconds
    os.utime(marker, (old, old))
    return marker


def test_rotation_stop_reason_requires_an_old_enough_request_and_overdue_rotation(team):
    root, work = team
    from agentpost.rotation import rotation_stop_reason

    assert rotation_stop_reason(root, payload("sess-old")) is None  # no request marker: cooperative phase

    for _ in range(2):  # cross the threshold: creates the due marker naming the due session
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("goal: finish PR\n")
    marker = request_marker(root, "dev")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("requested\n")
    # fresh marker: inside the grace period the session gets its chance to end the turn itself
    assert rotation_stop_reason(root, payload("sess-old")) is None

    import time as _time
    old_mtime = _time.time() - 31 * 60
    os.utime(marker, (old_mtime, old_mtime))
    reason = rotation_stop_reason(root, payload("sess-old"))
    assert reason is not None and "rotation" in reason.lower()
    assert rotation_stop_reason(root, payload("sess-qa")) is None
    assert rotation_stop_reason(root, payload("someone-else")) is None

    # once a successor session carries the role, its hooks must not cancel its own bootstrap
    record_session(root, "dev", "sess-new", retired="sess-old")
    assert rotation_stop_reason(root, payload("sess-new")) is None
    assert rotation_stop_reason(root, payload("sess-old")) is None,         "the retired session no longer maps to the role; the due marker still points at it but role_for_session misses"


def test_rotation_stop_reason_needs_notes_unless_rotation_was_forced(team):
    root, work = team
    import time as _time
    from agentpost.rotation import rotation_stop_reason

    _age_request_marker(root, "dev", 31 * 60)
    assert rotation_stop_reason(root, payload("sess-old")) is None, "no notes, not forced: interrupting loses the work"

    for _ in range(4):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None, rotate=lambda *a, **k: None)
    assert json.loads(compactions_path(root).read_text())["dev"].get("forced_at")
    assert rotation_stop_reason(root, payload("sess-old")) is not None


def test_cli_nudge_prints_claude_format_stop_when_rotation_is_overdue(team, monkeypatch, capsys):
    root, work = team
    import time as _time
    monkeypatch.setattr("agentpost.rotation.queue_notification", lambda m, r: None)
    for _ in range(2):  # cross the threshold so the due marker names the session
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("goal: finish PR\n")
    marker = request_marker(root, "dev")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("requested\n")
    old_mtime = _time.time() - 31 * 60
    os.utime(marker, (old_mtime, old_mtime))

    monkeypatch.setattr("sys.stdin", io.StringIO(payload("sess-old")))
    assert main(["--root", str(root), "nudge"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["continue"] is False
    assert "rotation" in out["stopReason"].lower()


def test_handoff_points_to_notes_and_prompts_teach_parallel_work(team):
    root, work = team
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("next: finish PR\n")

    handoff = build_handoff(root, "dev").read_text()
    assert "Notes written by the previous session" in handoff
    assert str(notes) in handoff

    loaded = load_team(root)
    prompt = bootstrap_prompt(root, loaded, loaded.role("dev"))
    assert "background subagents" in prompt
    assert "Keep your handoff notes current in %s" % notes in prompt
    roster = render_roster(loaded)
    assert "## Working style" in roster
    assert "background subagents" in roster
    assert "<your role>-notes.md" in roster


def test_bootstrap_handoff_defers_work_to_letters_instead_of_contradicting_the_ready_reply(team):
    root, work = team
    loaded = load_team(root)
    handoff = root / "state" / "handoff" / "dev.md"
    prompt = bootstrap_prompt(root, loaded, loaded.role("dev"), handoff=handoff)
    assert "AGENTPOST_ROLE_READY dev" in prompt
    assert "when you start working" in prompt.lower()
    assert str(handoff) in prompt
    assert "Before anything else" not in prompt


def test_close_session_windows_ends_only_clients_of_that_session(team):
    root, work = team
    listing = "\n".join(
        [
            "101 devin --process-model=daemon -r sess-old",
            "102 devin --process-model=daemon -r sess-old -p -- [agentpost automatic notification]",
            "103 devin --process-model=daemon -r sess-new",
            "104 vim notes-about-sess-old.md",
        ]
    )
    runner = lambda command, **kwargs: subprocess.CompletedProcess(command, 0, stdout=listing)
    terminate = lambda refs: ([ref.pid for ref in refs], [])
    from agentpost.rotation import close_session_windows

    assert close_session_windows(root, "sess-old", runner=runner, terminate=terminate) == [101, 102]


def test_close_session_windows_catches_print_clients_whose_prompt_mentions_the_root(team):
    """Regression: production wake prompts quote the lane root and the word
    'agentpost', which misclassified the print client as an agentpost process —
    close_session_windows then skipped exactly the client that owns the turn."""
    root, work = team
    prompt = (
        "102 devin --process-model=daemon -r sess-old -p -- [agentpost automatic notification] "
        "letters in `%s/mailbox/to-dev` (for example with `agentpost --root %s archive 0001`)" % (root, root)
    )
    listing = "\n".join(["101 devin --process-model=daemon -r sess-old", prompt])
    runner = lambda command, **kwargs: subprocess.CompletedProcess(command, 0, stdout=listing)
    terminate = lambda refs: ([ref.pid for ref in refs], [])
    from agentpost.rotation import close_session_windows

    assert close_session_windows(root, "sess-old", runner=runner, terminate=terminate) == [101, 102]
