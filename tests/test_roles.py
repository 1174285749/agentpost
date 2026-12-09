import json

import pytest

from agentpost.roles import add_role, edit_role, new_team, remove_role, rename_role
from agentpost.team import TeamError, load_state, load_team, open_mailbox, save_team, session_id_for
from agentpost.lifecycle import say
from agentpost.team import record_session


def feed(answers):
    """An input() replacement that pops scripted answers."""

    remaining = list(answers)

    def input_func(prompt):
        if not remaining:
            raise EOFError("no more scripted answers")
        return remaining.pop(0)

    return input_func


def collect_output():
    lines = []
    return lines, lines.append


def write_team(root, roles):
    save_team(root, {"version": 2, "team": "t", "roles": roles})


def test_new_team_questionnaire_writes_config(tmp_path):
    root = tmp_path / "myteam"
    work = tmp_path / "proj"
    work.mkdir()
    (root / "duties").mkdir(parents=True)
    (root / "duties" / "coder.md").write_text("implement things")
    lines, out = collect_output()
    answers = feed(
        [
            "myteam",  # team name
            "planner",  # role 1 name
            str(work),  # cwd
            "break down work",  # duty
            "y",  # sandbox
            "y",  # add another role?
            "coder",
            str(work),
            "@duties/coder.md",
            "n",  # no sandbox
            "n",  # no more roles
            "n",  # do not start the team now
        ]
    )

    config = new_team(root, input_func=answers, out=out)

    data = json.loads(config.read_text())
    assert data["team"] == "myteam"
    assert sorted(data["roles"]) == ["coder", "planner"]
    assert data["roles"]["planner"]["duty"] == "break down work"
    assert data["roles"]["planner"]["sandbox"] is True
    assert data["roles"]["coder"]["duty_file"] == "duties/coder.md"
    assert data["roles"]["coder"]["sandbox"] is False
    assert any("up" in line for line in lines)


def test_new_team_refuses_existing_configs(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"a": {"cwd": "/tmp"}})
    with pytest.raises(TeamError):
        new_team(root, input_func=feed([]), out=lambda line: None)

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "agentbus.json").write_text(json.dumps({"version": 1, "roles": {"x": {}}}))
    with pytest.raises(TeamError) as err:
        new_team(legacy, input_func=feed([]), out=lambda line: None)
    assert "migrate" in str(err.value)


def test_new_team_requires_at_least_one_role(tmp_path):
    with pytest.raises(TeamError):
        new_team(tmp_path / "team", input_func=feed(["name", ""]), out=lambda line: None)


def test_add_and_edit_role(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"planner": {"cwd": "/tmp", "duty": "old duty"}})
    lines, out = collect_output()

    add_role(root, input_func=feed(["coder", "/tmp", "implement", "y"]), out=out)
    team = load_team(root)
    assert "coder" in team.roles

    with pytest.raises(TeamError):
        add_role(root, input_func=feed(["coder", "/tmp", "x", "y"]), out=out)

    # edit: blank answers keep existing values
    edit_role(root, "planner", input_func=feed(["", "sharper duty", ""]), out=out)
    assert load_team(root).role("planner").duty == "sharper duty"
    assert load_team(root).role("planner").cwd == "/tmp"


def test_edit_preserves_duty_file(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"coder": {"cwd": "/tmp", "duty_file": "duties/coder.md"}})
    (root / "duties").mkdir(parents=True)
    (root / "duties" / "coder.md").write_text("implement things")
    lines, out = collect_output()
    # pressing enter on the duty question keeps the @file reference
    edit_role(root, "coder", input_func=feed(["", "", ""]), out=out)
    assert load_team(root).role("coder").duty_file == "duties/coder.md"


def test_remove_role_guards_open_letters_and_reassigns(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    write_team(root, {"coder": {"cwd": str(work)}, "planner": {"cwd": str(work)}})
    record_session(root, "coder", "sess-1")
    mailbox = open_mailbox(root)
    mailbox.ensure_layout()
    say(root, "coder", "unfinished business", notify=False)

    with pytest.raises(TeamError) as err:
        remove_role(root, "coder", out=lambda line: None)
    assert "open letter" in str(err.value)

    lines, out = collect_output()
    remove_role(root, "coder", reassign_to="planner", out=out)

    team = load_team(root)
    assert "coder" not in team.roles
    moved = mailbox.open_letters("planner")
    assert len(moved) == 1
    assert moved[0].to == "planner"
    assert moved[0].subject == "unfinished business"
    assert session_id_for(root, "coder") == ""
    state = load_state(root)
    assert state["retired_sessions"]["coder"]["session_id"] == "sess-1"


def test_remove_role_without_open_letters(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"coder": {"cwd": "/tmp"}, "planner": {"cwd": "/tmp"}})
    remove_role(root, "coder", out=lambda line: None)
    assert "coder" not in load_team(root).roles


def test_rename_role_moves_inbox_and_keeps_session(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    write_team(root, {"coder": {"cwd": str(work)}})
    record_session(root, "coder", "sess-1")
    mailbox = open_mailbox(root)
    mailbox.ensure_layout()
    say(root, "coder", "follow me", notify=False)

    rename_role(root, "coder", "dev", out=lambda line: None)

    team = load_team(root)
    assert "dev" in team.roles and "coder" not in team.roles
    assert session_id_for(root, "dev") == "sess-1"
    letters = mailbox.open_letters("dev")
    assert len(letters) == 1
    assert letters[0].to == "dev"
    assert not (root / "mailbox" / "to-coder").exists()


def test_rename_role_refuses_collisions(tmp_path):
    root = tmp_path / "team"
    write_team(root, {"coder": {"cwd": "/tmp"}, "dev": {"cwd": "/tmp"}})
    with pytest.raises(TeamError):
        rename_role(root, "coder", "dev", out=lambda line: None)
    with pytest.raises(TeamError):
        rename_role(root, "ghost", "dev2", out=lambda line: None)


def test_new_team_start_now_runs_up(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "proj"
    work.mkdir()
    calls = []

    def fake_up(r, **kwargs):
        calls.append(r)

    answers = feed(["team", "solo", str(work), "do things", "y", "n", "y"])
    config = new_team(root, input_func=answers, out=lambda line: None, up_fn=fake_up)
    assert calls == [root]
    assert config.exists()


def test_new_team_decline_start_skips_up(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "proj"
    work.mkdir()
    calls = []
    answers = feed(["team", "solo", str(work), "do things", "y", "n", "n"])
    lines, out = collect_output()
    new_team(root, input_func=answers, out=out, up_fn=lambda r, **kw: calls.append(r))
    assert calls == []
    assert any("up" in line for line in lines)


def test_new_team_up_failure_keeps_config(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "proj"
    work.mkdir()

    def broken_up(r, **kwargs):
        raise RuntimeError("no devin here")

    answers = feed(["team", "solo", str(work), "do things", "y", "n", "y"])
    lines, out = collect_output()
    config = new_team(root, input_func=answers, out=out, up_fn=broken_up)
    assert config.exists()  # team.json survives a failed first start
    assert any("startup failed" in line for line in lines)


def test_prompt_role_offers_to_create_missing_cwd(tmp_path):
    root = tmp_path / "team"
    missing = tmp_path / "not-there-yet"
    lines, out = collect_output()
    # cwd answer, then "y" to create it, duty inline, sandbox, no more roles, no start
    answers = feed(["team", "solo", str(missing), "y", "do things", "y", "n", "n"])
    new_team(root, input_func=answers, out=out, up_fn=lambda r, **kw: None)
    assert missing.is_dir()
    assert any("created" in line for line in lines)


def test_prompt_role_decline_create_cwd_warns_but_continues(tmp_path):
    root = tmp_path / "team"
    missing = tmp_path / "not-there-yet"
    lines, out = collect_output()
    answers = feed(["team", "solo", str(missing), "n", "do things", "y", "n", "n"])
    new_team(root, input_func=answers, out=out, up_fn=lambda r, **kw: None)
    assert not missing.is_dir()
    assert any("must exist before" in line for line in lines)


def test_prompt_role_cwd_no_question_when_dir_exists(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "proj"
    work.mkdir()
    # if the existence question fired, answers would misalign and the duty would land wrong
    answers = feed(["team", "solo", str(work), "do things", "y", "n", "n"])
    config = new_team(root, input_func=answers, out=lambda line: None)
    data = json.loads(config.read_text())
    assert data["roles"]["solo"]["duty"] == "do things"


def test_prompt_role_missing_duty_file_warns_and_retypes(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "proj"
    work.mkdir()
    (root / "duties").mkdir(parents=True)
    (root / "duties" / "coder.md").write_text("real duty")
    lines, out = collect_output()
    answers = feed([
        "team", "solo", str(work),
        "@duties/typo.md",   # first answer: file missing
        "n",                 # do not keep -> retype
        "@duties/coder.md",  # second answer: exists
        "y", "n", "n",
    ])
    config = new_team(root, input_func=answers, out=out)
    data = json.loads(config.read_text())
    assert data["roles"]["solo"]["duty_file"] == "duties/coder.md"
    assert any("does not exist" in line for line in lines)


def test_prompt_role_missing_duty_file_keep_anyway(tmp_path):
    root = tmp_path / "team"
    work = tmp_path / "proj"
    work.mkdir()
    answers = feed([
        "team", "solo", str(work),
        "@duties/not-yet.md",  # missing, but user will write it later
        "y",                   # keep anyway
        "y", "n", "n",
    ])
    config = new_team(root, input_func=answers, out=lambda line: None)
    data = json.loads(config.read_text())
    assert data["roles"]["solo"]["duty_file"] == "duties/not-yet.md"
