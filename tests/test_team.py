import json

import pytest

from agentpost.mailbox import Mailbox, MailboxError
from agentpost.team import (
    TeamError,
    TeamMailbox,
    find_root,
    load_state,
    load_team,
    migrate_v0,
    open_mailbox,
    record_session,
    render_roster,
    save_team,
    session_id_for,
    write_roster,
)


def write_team(root, roles, defaults=None, team="t"):
    data = {"version": 2, "team": team, "roles": roles}
    if defaults is not None:
        data["defaults"] = defaults
    save_team(root, data)
    return data


def test_save_and_load_team_roundtrip(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    write_team(
        root,
        {
            "planner": {"cwd": str(work), "duty": "plan things"},
            "coder": {"cwd": str(work), "duty_file": "duties/coder.md", "sandbox": False},
        },
        defaults={"sandbox": True},
    )

    team = load_team(root)

    assert team.name == "t"
    assert team.role_names() == ["coder", "planner"]
    assert team.role("planner").duty == "plan things"
    assert team.role("planner").sandbox is True
    assert team.role("coder").sandbox is False
    assert team.role("coder").respect_workspace_trust is False
    assert team.role("coder").process_model == "", "unset: agentpost-owned sessions default to the shared daemon"


def test_duty_file_is_read_relative_to_root(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    (root / "duties").mkdir(parents=True)
    (root / "duties" / "coder.md").write_text("implement tasks\n", encoding="utf-8")
    write_team(root, {"coder": {"cwd": str(work), "duty_file": "duties/coder.md"}})

    assert load_team(root).role("coder").duty_text(root) == "implement tasks"


def test_duty_and_duty_file_are_mutually_exclusive(tmp_path):
    with pytest.raises(TeamError):
        write_team(
            tmp_path,
            {"coder": {"cwd": "/tmp", "duty": "x", "duty_file": "y.md"}},
        )


def test_unknown_keys_and_bad_types_are_rejected(tmp_path):
    with pytest.raises(TeamError):
        write_team(tmp_path, {"coder": {"cwd": "/tmp", "duties": "typo key"}})
    with pytest.raises(TeamError):
        write_team(tmp_path, {"coder": {"cwd": "/tmp", "sandbox": "yes"}})
    with pytest.raises(TeamError):
        write_team(tmp_path, {"coder": {"duty": "missing cwd"}})
    with pytest.raises(TeamError):
        write_team(tmp_path, {}, defaults={"cwd": "not allowed in defaults"})


def test_invalid_version_rejected(tmp_path):
    root = tmp_path / "team"
    root.mkdir()
    (root / "team.json").write_text(json.dumps({"version": 1, "roles": {"a": {"cwd": "/tmp"}}}))
    with pytest.raises(TeamError):
        load_team(root)


def test_save_team_backs_up_existing_config(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"a": {"cwd": "/tmp"}})
    write_team(root, {"a": {"cwd": "/tmp"}, "b": {"cwd": "/tmp"}})

    backups = list((root / "state" / "backups").glob("team.json.*.bak"))
    assert len(backups) == 1
    assert '"a"' in backups[0].read_text()


def test_record_and_read_session(tmp_path):
    root = tmp_path / "team"
    record_session(root, "coder", "sess-1")
    assert session_id_for(root, "coder") == "sess-1"

    record_session(root, "coder", "sess-2", retired="sess-1")
    state = load_state(root)
    assert state["sessions"]["coder"]["session_id"] == "sess-2"
    assert state["sessions"]["coder"]["previous"][0]["session_id"] == "sess-1"


def test_team_mailbox_routing_and_roles(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    write_team(root, {"coder": {"cwd": str(work), "duty": "x", "sandbox": False}})
    record_session(root, "coder", "sess-9")

    mailbox = open_mailbox(root)
    assert isinstance(mailbox, TeamMailbox)
    assert mailbox.configured_roles() == ["coder"]
    target = mailbox.target_for("coder")
    assert target["session_id"] == "sess-9"
    assert target["cwd"] == str(work)
    assert target["sandbox"] is False
    assert not target.get("process_model"), "unset config stays unset so the wake adapter picks the daemon default"


def test_team_mailbox_without_session_errors_honestly(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"coder": {"cwd": "/tmp"}})
    mailbox = open_mailbox(root)
    with pytest.raises(MailboxError) as err:
        mailbox.target_for("coder")
    assert "agentpost" in str(err.value) and "up" in str(err.value)


def test_open_mailbox_falls_back_to_v0(tmp_path):
    mailbox = Mailbox(tmp_path / "legacy")
    mailbox.init(["alpha"])
    opened = open_mailbox(tmp_path / "legacy")
    assert type(opened) is Mailbox


def test_find_root_detects_team_and_legacy(tmp_path):
    deep = tmp_path / "team" / "a" / "b"
    deep.mkdir(parents=True)
    write_team(tmp_path / "team", {"x": {"cwd": "/tmp"}})
    assert find_root(deep) == (tmp_path / "team").resolve()

    legacy = tmp_path / "legacy"
    Mailbox(legacy).init(["alpha"])
    nested = legacy / "sub"
    nested.mkdir()
    assert find_root(nested) == legacy.resolve()
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir()
    assert find_root(nowhere) is None


def test_render_roster_lists_all_roles_and_duties(tmp_path):
    root = tmp_path / "team"
    write_team(
        root,
        {
            "planner": {"cwd": "/tmp", "duty": "break down work"},
            "coder": {"cwd": "/tmp", "duty": "implement"},
        },
    )
    team = load_team(root)
    text = render_roster(team)
    assert "## planner" in text and "## coder" in text
    assert "break down work" in text
    assert "Do not edit by hand" in text
    path = write_roster(team)
    assert path.name == "ROLES.md"


def test_migrate_v0_moves_routing_and_sessions(tmp_path):
    root = tmp_path / "legacy"
    mailbox = Mailbox(root)
    mailbox.init(["alpha", "beta"])
    config = json.loads(mailbox.config_path.read_text())
    config["roles"]["alpha"].update(
        {"cwd": "/work/alpha", "session_id": "sess-a", "sandbox": True, "process_model": "daemon"}
    )
    config["roles"]["beta"].update({"cwd": "/work/beta", "session_id": "replace-with-session-id"})
    mailbox.config_path.write_text(json.dumps(config))

    report = migrate_v0(root)

    assert report["roles"] == ["alpha", "beta"]
    assert report["sessions"] == ["alpha"]
    assert not (root / "agentbus.json").exists()
    team = load_team(root)
    assert team.role("alpha").cwd == "/work/alpha"
    assert team.role("alpha").sandbox is True
    assert session_id_for(root, "alpha") == "sess-a"
    assert session_id_for(root, "beta") == ""
    migrated = open_mailbox(root)
    assert isinstance(migrated, TeamMailbox)


def test_migrate_v0_refuses_when_nothing_or_already_migrated(tmp_path):
    with pytest.raises(TeamError):
        migrate_v0(tmp_path / "empty")
    root = tmp_path / "team"
    write_team(root, {"a": {"cwd": "/tmp"}})
    with pytest.raises(TeamError):
        migrate_v0(root)
