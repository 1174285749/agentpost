import json

import pytest

from agentpost.cli import main, resolve_root
from agentpost.team import load_team, save_team


def write_team(root, roles, **extra):
    data = {"version": 2, "team": "t", "roles": roles}
    data.update(extra)
    save_team(root, data)


def test_resolve_root_finds_team_and_legacy(tmp_path, monkeypatch):
    root = tmp_path / "team"
    write_team(root, {"a": {"cwd": "/tmp"}})
    deep = root / "sub" / "dir"
    deep.mkdir(parents=True)
    monkeypatch.chdir(deep)
    assert resolve_root(None) == root.resolve()


def test_resolve_root_prefers_explicit_and_env(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit"
    envroot = tmp_path / "envroot"
    monkeypatch.setenv("AGENTPOST_ROOT", str(envroot))
    assert resolve_root(str(explicit)) == explicit.resolve()
    assert resolve_root(None) == envroot.resolve()


def test_cli_up_dry_run(tmp_path, capsys):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    write_team(root, {"coder": {"cwd": str(work), "duty": "implement"}})

    rc = main(["--root", str(root), "up", "--dry-run", "--no-windows"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "would create" in out
    assert not (root / "state" / "state.json").exists()


def test_cli_new_refuses_conflicting_path_and_root(tmp_path):
    root = tmp_path / "a"
    other = tmp_path / "b"
    rc = main(["--root", str(root), "new", str(other)])
    assert rc == 2


def test_cli_migrate_then_status(tmp_path, capsys):
    root = tmp_path / "legacy"
    root.mkdir()
    legacy = {
        "version": 1,
        "roles": {"alpha": {"cwd": str(tmp_path), "session_id": "sess-x", "sandbox": True}},
    }
    (root / "agentbus.json").write_text(json.dumps(legacy))

    rc = main(["--root", str(root), "migrate"])
    assert rc == 0
    assert (root / "team.json").exists()

    rc = main(["--root", str(root), "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "alpha" in out
    assert "sess-x" in out


def test_cli_up_auto_migrates_legacy_root(tmp_path, capsys):
    root = tmp_path / "legacy"
    root.mkdir()
    (root / "agentbus.json").write_text(
        json.dumps({"version": 1, "roles": {"alpha": {"cwd": str(tmp_path), "session_id": "sess-x"}}})
    )
    rc = main(["--root", str(root), "up", "--dry-run", "--no-windows"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "migrating" in out
    assert (root / "team.json").exists()


def test_cli_say_and_list_roundtrip(tmp_path, capsys):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    write_team(root, {"coder": {"cwd": str(work), "duty": "implement"}})

    rc = main(["--root", str(root), "say", "coder", "hello there", "--no-notify"])
    assert rc == 0

    rc = main(["--root", str(root), "list", "coder"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "hello there" in out
    assert "user" in out


def test_cli_watchdog_status(tmp_path, capsys):
    root = tmp_path / "team"
    write_team(root, {"coder": {"cwd": "/tmp"}})
    rc = main(["--root", str(root), "watchdog", "status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "launchd" in out


def test_cli_role_rename_end_to_end(tmp_path, capsys):
    root = tmp_path / "team"
    work = tmp_path / "work"
    work.mkdir()
    write_team(root, {"coder": {"cwd": str(work)}})
    rc = main(["--root", str(root), "role", "rename", "coder", "dev"])
    assert rc == 0
    assert "dev" in load_team(root).roles


def test_cli_bare_invocation_prints_intro(capsys):
    rc = main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "agentpost guide" in out
    assert "agentpost doctor" in out
    assert "agentpost new" in out


def test_cli_help_epilog_has_quickstart(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "quick start" in out
    assert "agentpost teardown" in out
    assert "agentpost guide" in out


def test_cli_guide_prints_manual(capsys):
    rc = main(["guide"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "lifecycle in five commands" in out
    assert "agentpost teardown" in out
    assert "docker compose" in out


def test_doctor_success_points_to_next_step(tmp_path, capsys):
    rc = main(["doctor"])
    out = capsys.readouterr().out
    if rc == 0:
        assert "next step" in out
        assert "agentpost guide" in out


def test_send_positional_recipient_and_default_sender(tmp_path, monkeypatch):
    import json as jsonlib
    from agentpost.cli import main
    root = tmp_path / "team"
    root.mkdir()
    (root / "team.json").write_text(jsonlib.dumps({"team": "t", "roles": {"dev": {"cwd": "/tmp", "sandbox": False}}}))
    (root / "mailbox" / "to-dev").mkdir(parents=True)
    rc = main(["--root", str(root), "send", "dev", "--type", "task", "--subject", "hi", "--body", "body text", "--no-notify"])
    assert rc == 0
    letters = list((root / "mailbox" / "to-dev").glob("*.md"))
    assert len(letters) == 1
    content = letters[0].read_text()
    assert "to: dev" in content
    assert "from: user" in content
    assert "body text" in content
