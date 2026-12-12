import io
import json
import subprocess

import pytest

from agentpost.cli import main
from agentpost.lifecycle import WORKING_STYLE, bootstrap_prompt, build_handoff
from agentpost.mailbox import interprocess_lock
from agentpost.rotation import (
    HOOK_CONFIG,
    compactions_path,
    converge_compaction_hooks,
    execute_rotation,
    hook_command,
    notes_path,
    record_compaction,
    request_rotation,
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


def payload(session_id):
    return json.dumps({"hook_event_name": "PostCompaction", "summary": "...", "session_id": session_id})


def test_rotate_after_compactions_defaults_and_validation(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"a": {"cwd": "/tmp"}, "b": {"cwd": "/tmp", "rotate_after_compactions": 0}})
    team = load_team(root)
    assert team.role("a").rotate_after_compactions == 3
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
    assert list((config.parent / "backups").iterdir())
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
    notified = []
    notify = lambda mailbox, role: notified.append(role)

    assert record_compaction(root, payload("sess-old"), notify=notify) is None
    assert record_compaction(root, payload("sess-old"), notify=notify) is None
    context = record_compaction(root, payload("sess-old"), notify=notify)

    letters = open_mailbox(root).open_letters("dev")
    assert len(letters) == 1
    assert letters[0].sender == "agentpost"
    body = letters[0].path.read_text()
    assert str(notes_path(root, "dev")) in body
    assert "rotate dev" in body
    assert letters[0].message_id in context
    assert notified == ["dev"]

    assert record_compaction(root, payload("sess-old"), notify=notify) is not None
    assert len(open_mailbox(root).open_letters("dev")) == 1
    assert notified == ["dev"]
    assert json.loads(compactions_path(root).read_text())["dev"]["count"] == 4


def test_record_compaction_restarts_count_for_a_new_session_and_honours_disabled(team):
    root, work = team
    for _ in range(3):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)
    record_session(root, "dev", "sess-new", retired="sess-old")
    assert record_compaction(root, payload("sess-new"), notify=lambda m, r: None) is None
    entry = json.loads(compactions_path(root).read_text())["dev"]
    assert entry == {"session_id": "sess-new", "count": 1, "last_at": entry["last_at"]}

    for _ in range(5):
        assert record_compaction(root, payload("sess-qa"), notify=lambda m, r: None) is None
    assert open_mailbox(root).open_letters("qa") == []


def test_cli_compacted_prints_hook_output_and_never_fails(team, monkeypatch, capsys):
    root, work = team
    for _ in range(2):
        record_compaction(root, payload("sess-old"), notify=lambda m, r: None)
    monkeypatch.setattr("agentpost.rotation.queue_notification", lambda m, r: None)
    monkeypatch.setattr("sys.stdin", io.StringIO(payload("sess-old")))

    assert main(["--root", str(root), "compacted"]) == 0

    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostCompaction"
    assert "compacted 3 times" in out["hookSpecificOutput"]["additionalContext"]

    monkeypatch.setattr("sys.stdin", io.StringIO(payload("sess-old")))
    monkeypatch.setattr("agentpost.rotation.load_team", lambda r: (_ for _ in ()).throw(RuntimeError("boom")))
    assert main(["--root", str(root), "compacted"]) == 0


class FakeProc:
    pid = 4242


def test_request_rotation_requires_notes_and_spawns_detached_execute(team):
    root, work = team
    spawned = []

    def spawn(command, **kwargs):
        spawned.append((command, kwargs))
        return FakeProc()

    with pytest.raises(TeamError, match="handoff notes"):
        request_rotation(root, "dev", spawn=spawn)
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
        record_session(root, role, "sess-new", retired=session_id_for(root, role))
        return "sess-new"

    return reset


def test_execute_rotation_waits_for_idle_session_then_resets_and_reopens_window(team):
    root, work = team
    resets, sleeps, windows, notified, closed = [], [], [], [], []
    open_mailbox(root).send(to="dev", sender="user", message_type="task", subject="pending", body="x")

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
    assert len(sleeps) == 2
    assert resets == ["dev"]
    assert session_id_for(root, "dev") == "sess-new"
    assert "sess-new" in windows[0].read_text()
    assert notified == ["dev"]


def test_execute_rotation_yields_to_running_notifier_and_gives_up_after_max_wait(team):
    root, work = team
    resets, sleeps = [], []
    with interprocess_lock(root / "state" / "locks" / "notify-dev.lock"):
        rc = execute_rotation(
            root,
            "dev",
            adapter=FakeAdapter(busy_checks=0),
            sleep=sleeps.append,
            log=lambda line: None,
            reset_fn=fake_reset(resets),
            window_open_fn=lambda session: False,
            open_window_fn=lambda launcher: None,
            close_windows_fn=lambda r, session: [],
            notify=lambda mailbox, role: None,
            max_wait=30,
        )
    assert rc == 5
    assert resets == []
    assert len(sleeps) == 2


def test_handoff_points_to_notes_and_prompts_teach_parallel_work(team):
    root, work = team
    notes = notes_path(root, "dev")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("next: finish PR\n")

    handoff = build_handoff(root, "dev").read_text()
    assert "Notes written by the previous session" in handoff
    assert str(notes) in handoff

    loaded = load_team(root)
    assert "background subagents" in bootstrap_prompt(root, loaded, loaded.role("dev"))
    roster = render_roster(loaded)
    assert "## Working style" in roster
    assert WORKING_STYLE[1] in roster


def test_close_session_windows_ends_only_interactive_clients_of_that_session(team):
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

    assert close_session_windows(root, "sess-old", runner=runner, terminate=terminate) == [101]
