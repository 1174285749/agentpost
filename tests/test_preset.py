import json

import pytest

from agentpost.preset import (
    load_preset,
    render,
    render_letters,
    leftover_variables,
    resolve_preset,
    scaffold_files,
    build_roles,
)
from agentpost.roles import new_team
from agentpost.team import TeamError, save_team


def feed(answers):
    remaining = list(answers)

    def input_func(prompt):
        if not remaining:
            raise EOFError("no more scripted answers")
        return remaining.pop(0)

    return input_func


def collect_output():
    lines = []
    return lines, lines.append


def make_preset(path, manifest, files=None):
    path.mkdir(parents=True)
    (path / "preset.json").write_text(json.dumps(manifest, ensure_ascii=False))
    for relative, content in (files or {}).items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return path


def minimal_manifest(**overrides):
    manifest = {
        "name": "toy",
        "roles": [{"name": "worker", "cwd": "{{root}}/worker", "sandbox": True, "duty_file": "duties/worker.md"}],
        "files": [{"source": "duties/worker.md", "target": "duties/worker.md", "template": True}],
    }
    manifest.update(overrides)
    return manifest


def test_render_substitutes_only_double_braces():
    assert render("a {{x}} b", {"x": "1"}) == "a 1 b"
    assert render('{"json": true} {{x}}', {"x": "1"}) == '{"json": true} 1'
    assert render("{{missing}}", {}) == "{{missing}}"
    assert leftover_variables("{{a}} and {{b}} and {c}") == ["a", "b"]


def test_resolve_preset_path_and_name(tmp_path, monkeypatch, tmp_path_factory):
    preset_dir = make_preset(tmp_path / "mypreset", minimal_manifest())
    assert resolve_preset(str(preset_dir)) == preset_dir.resolve()
    with pytest.raises(TeamError) as err:
        resolve_preset("no-such-preset-anywhere")
    assert "not found" in str(err.value)


def test_manifest_validation(tmp_path):
    with pytest.raises(TeamError) as err:
        make_preset(tmp_path / "p1", {"name": "x", "roles": []})
        load_preset(tmp_path / "p1")
    assert "at least one role" in str(err.value)

    make_preset(tmp_path / "p2", {"roles": [{"name": "a", "cwd": "/x"}], "surprise": 1})
    with pytest.raises(TeamError) as err:
        load_preset(tmp_path / "p2")
    assert "unknown keys" in str(err.value)

    make_preset(tmp_path / "p3", {"roles": [{"name": "a", "cwd": "/x", "hack": 1}]})
    with pytest.raises(TeamError) as err:
        load_preset(tmp_path / "p3")
    assert "unknown keys" in str(err.value)

    make_preset(tmp_path / "p4", {"files": [{"source": "x"}], "roles": [{"name": "a", "cwd": "/x"}]})
    with pytest.raises(TeamError) as err:
        load_preset(tmp_path / "p4")
    assert "source" in str(err.value) and "target" in str(err.value)


def test_scaffold_templates_and_copy(tmp_path):
    preset_dir = make_preset(
        tmp_path / "p",
        minimal_manifest(),
        files={
            "duties/worker.md": "you work on {{project}} in {{lane}}",
            "data/index.txt": "verbatim {{project}} copy",
        },
    )
    preset = load_preset(preset_dir)
    preset.manifest["files"].append({"source": "data/index.txt", "target": "client/index.txt"})
    root = tmp_path / "team"
    root.mkdir()
    variables = {"root": str(root), "lane": "team", "project": "bolangte_2024"}

    written = scaffold_files(preset, root, variables, lambda line: None)

    rendered = root / "duties" / "worker.md"
    assert rendered.read_text() == "you work on bolangte_2024 in team"
    verbatim = root / "client" / "index.txt"
    assert verbatim.read_text() == "verbatim {{project}} copy"  # no template flag: untouched
    assert len(written) == 2


def test_scaffold_unknown_variable_raises(tmp_path):
    preset_dir = make_preset(
        tmp_path / "p",
        minimal_manifest(),
        files={"duties/worker.md": "uses {{nosuchvar}}"},
    )
    preset = load_preset(preset_dir)
    root = tmp_path / "team"
    root.mkdir()
    with pytest.raises(TeamError) as err:
        scaffold_files(preset, root, {"root": str(root), "lane": "x"}, lambda line: None)
    assert "nosuchvar" in str(err.value)


def test_scaffold_never_overwrites(tmp_path):
    preset_dir = make_preset(
        tmp_path / "p",
        minimal_manifest(),
        files={"duties/worker.md": "new content"},
    )
    preset = load_preset(preset_dir)
    root = tmp_path / "team"
    (root / "duties").mkdir(parents=True)
    (root / "duties" / "worker.md").write_text("user edited")
    logs = []
    written = scaffold_files(preset, root, {"root": str(root), "lane": "x"}, logs.append)
    assert written == []
    assert (root / "duties" / "worker.md").read_text() == "user edited"
    assert any("not overwritten" in line for line in logs)


def test_build_roles_worktree_accepted(tmp_path):
    manifest = minimal_manifest()
    manifest["roles"] = [{
        "name": "dev",
        "cwd": "~/myProject/wt-{{lane}}",
        "sandbox": False,
        "duty_file": "duties/dev.md",
        "worktree": {
            "ask": True,
            "repo": "~/myProject/AuditCore",
            "branch": "lane/{{lane}}",
            "base": "origin/master",
            "links": [".venv_audit", "frontend/node_modules"],
        },
    }]
    preset_dir = make_preset(tmp_path / "p", manifest)
    preset = load_preset(preset_dir)
    root = tmp_path / "team"
    variables = {"root": str(root), "lane": "d1-loop"}

    roles = build_roles(preset, root, variables, feed(["y"]), lambda line: None)

    dev = roles["dev"]
    assert dev["cwd"] == "~/myProject/wt-d1-loop"
    spec = dev["worktree"]
    assert spec == {
        "repo": "~/myProject/AuditCore",
        "branch": "lane/d1-loop",
        "base": "origin/master",
        "links": [".venv_audit", "frontend/node_modules"],
    }
    assert "ask" not in spec


def test_build_roles_worktree_declined_falls_back_to_asked_cwd(tmp_path):
    manifest = minimal_manifest()
    manifest["roles"] = [{
        "name": "dev",
        "cwd": "~/myProject/wt-{{lane}}",
        "worktree": {"ask": True, "repo": "~/repo", "branch": "lane/{{lane}}"},
    }]
    preset_dir = make_preset(tmp_path / "p", manifest)
    preset = load_preset(preset_dir)
    root = tmp_path / "team"
    variables = {"root": str(root), "lane": "x"}

    # decline the worktree, then answer the cwd prompt with a custom path
    roles = build_roles(preset, root, variables, feed(["n", "/plain/dir"]), lambda line: None)

    assert roles["dev"]["cwd"] == "/plain/dir"
    assert "worktree" not in roles["dev"]


def test_render_letters_with_body_file(tmp_path):
    manifest = minimal_manifest()
    manifest["letters"] = [{
        "to": "dev",
        "type": "task",
        "subject": "{{template_code}} baseline",
        "body_file": "letters/baseline.md",
    }]
    preset_dir = make_preset(
        tmp_path / "p",
        manifest,
        files={"letters/baseline.md": "generate {{template_code}} for {{project_id}}"},
    )
    preset = load_preset(preset_dir)
    letters = render_letters(preset, tmp_path / "team", {"template_code": "D1", "project_id": "bolangte_2024"})
    assert letters[0]["subject"] == "D1 baseline"
    assert letters[0]["body"] == "generate D1 for bolangte_2024"
    assert letters[0]["sender"] == "user"


def test_new_team_with_preset_end_to_end(tmp_path):
    manifest = minimal_manifest(
        variables=[{"name": "project", "prompt": "project id", "default": "bolangte_2024"}],
    )
    manifest["letters"] = [{"to": "worker", "type": "task", "subject": "go {{project}}", "body": "do it"}]
    preset_dir = make_preset(
        tmp_path / "p",
        manifest,
        files={"duties/worker.md": "work on {{project}}"},
    )
    preset = load_preset(preset_dir)
    root = tmp_path / "team"

    ups = []
    sent = []
    lines, out = collect_output()
    # answers: variable, team name, start? yes
    answers = feed(["", "team", "y"])
    new_team(
        root,
        input_func=answers,
        out=out,
        preset=preset,
        up_fn=lambda r, **kw: ups.append(r),
        send_letters_fn=lambda r, letters, o: sent.extend(letters),
    )

    data = json.loads((root / "team.json").read_text())
    assert data["roles"]["worker"]["cwd"] == str(root / "worker")
    assert data["roles"]["worker"]["duty_file"] == "duties/worker.md"
    assert (root / "duties" / "worker.md").read_text() == "work on bolangte_2024"
    assert ups == [root]
    assert len(sent) == 1 and sent[0]["subject"] == "go bolangte_2024"


def test_new_team_preset_decline_start_prints_letter_instructions(tmp_path):
    manifest = minimal_manifest()
    manifest["letters"] = [{"to": "worker", "type": "task", "subject": "go", "body": "body text"}]
    preset_dir = make_preset(
        tmp_path / "p",
        manifest,
        files={"duties/worker.md": "duty"},
    )
    preset = load_preset(preset_dir)
    root = tmp_path / "team"
    lines, out = collect_output()
    answers = feed(["team", "n"])  # team name, decline start
    new_team(root, input_func=answers, out=out, preset=preset)

    assert any("opening letter" in line for line in lines)
    assert any("--body-file" in line for line in lines)
    rendered = root / "letters" / "opening-1-to-worker.md"
    assert rendered.read_text() == "body text"


def test_new_team_preset_variable_without_default_requires_value(tmp_path):
    manifest = minimal_manifest(variables=[{"name": "code", "prompt": "template code"}])
    preset_dir = make_preset(
        tmp_path / "p",
        manifest,
        files={"duties/worker.md": "duty"},
    )
    preset = load_preset(preset_dir)
    answers = feed([""])  # empty answer, EOF after
    with pytest.raises(TeamError) as err:
        new_team(tmp_path / "team", input_func=answers, out=lambda line: None, preset=preset)
    assert "code" in str(err.value)
