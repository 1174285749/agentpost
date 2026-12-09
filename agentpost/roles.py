"""Interactive team bootstrap (`new`) and role maintenance.

These commands only edit team.json (plus mailbox moves for rename/remove);
applying the result is always `agentpost up`. All prompts go through
injectable input/output functions so tests can drive them.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .mailbox import load_letter, replace_metadata_value, validate_role, atomic_write_text
from .team import (
    TEAM_VERSION,
    TeamError,
    load_state,
    load_team,
    open_mailbox,
    save_state,
    save_team,
    team_config_path,
    write_roster,
)

InputFn = Callable[[str], str]
OutFn = Callable[[str], None]


def ask(question: str, default: str = "", input_func: InputFn = input, out: OutFn = print) -> str:
    suffix = " [%s]" % default if default else ""
    try:
        answer = input_func("%s%s: " % (question, suffix))
    except EOFError:
        answer = ""
    answer = answer.strip()
    return answer or default


def ask_yes_no(question: str, default: bool = True, input_func: InputFn = input, out: OutFn = print) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            answer = input_func("%s [%s]: " % (question, hint)).strip().lower()
        except EOFError:
            return default
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        out("please answer y or n")


def prompt_role(
    root: Path,
    input_func: InputFn = input,
    out: OutFn = print,
    existing: Optional[Dict[str, object]] = None,
    name: Optional[str] = None,
) -> Optional[Dict[str, object]]:
    """Questionnaire for one role. Returns the role data dict, or None if aborted."""

    existing = existing or {}
    if name is None:
        name = ask("role name (letters, digits, '-' or '_')", str(existing.get("name", "")), input_func, out)
        if not name:
            return None
    try:
        validate_role(name)
    except Exception as exc:
        raise TeamError(str(exc))

    cwd_default = str(existing.get("cwd", "") or root)
    cwd = ask("working directory for %s" % name, cwd_default, input_func, out)
    cwd = str(Path(cwd).expanduser())

    duty: Dict[str, object] = {}
    current_duty = str(existing.get("duty", "") or "")
    current_duty_file = str(existing.get("duty_file", "") or "")
    hint = current_duty or ("@" + current_duty_file if current_duty_file else "")
    answer = ask(
        "duty of %s (one or two sentences; or @path/to/file.md for a longer text)" % name,
        hint,
        input_func,
        out,
    )
    if answer.startswith("@"):
        duty["duty_file"] = answer[1:]
    elif answer:
        duty["duty"] = answer

    sandbox_default = bool(existing.get("sandbox", True))
    sandbox = ask_yes_no("run %s with a sandbox?" % name, sandbox_default, input_func, out)

    data: Dict[str, object] = {"cwd": cwd}
    data.update(duty)
    data["sandbox"] = sandbox
    # carry over advanced fields when editing
    for key in ("harness", "permission_mode", "process_model", "respect_workspace_trust", "devin_executable", "model"):
        if key in existing:
            data[key] = existing[key]
    return {"name": name, "data": data}


def team_data_with_roles(root: Path, team_name: str, roles: Dict[str, Dict[str, object]]) -> Dict[str, object]:
    return {
        "version": TEAM_VERSION,
        "team": team_name,
        "defaults": {"sandbox": True},
        "roles": {name: roles[name] for name in sorted(roles)},
    }


def new_team(
    root: Path,
    input_func: InputFn = input,
    out: OutFn = print,
    offer_start: bool = True,
    up_fn: Optional[Callable[..., object]] = None,
) -> Path:
    """Questionnaire that writes team.json, then offers to start the team right away."""

    root = Path(root).expanduser().resolve()
    config = team_config_path(root)
    if config.exists():
        raise TeamError("%s already exists; edit it or use 'agentpost role ...'" % config)
    if (root / "agentbus.json").exists():
        raise TeamError(
            "%s already has a legacy agentbus.json; run 'agentpost migrate' instead of 'new'" % root
        )
    root.mkdir(parents=True, exist_ok=True)

    team_name = ask("team name", root.name, input_func, out)
    roles: Dict[str, Dict[str, object]] = {}
    out("")
    out("Add the roles one by one. A role is one persistent agent session with a duty.")
    while True:
        result = prompt_role(root, input_func, out)
        if result is None:
            if not roles:
                raise TeamError("a team needs at least one role")
            break
        name = result["name"]
        if name in roles:
            out("role %r already exists in this team; skipping duplicate" % name)
            continue
        roles[name] = result["data"]
        out("added role %r" % name)
        if not ask_yes_no("add another role?", False, input_func, out):
            break

    if not roles:
        raise TeamError("a team needs at least one role")
    data = team_data_with_roles(root, team_name, roles)
    save_team(root, data)
    out("")
    out("wrote %s" % config)

    if not offer_start:
        out("next step: agentpost --root %s up" % root)
        return config
    start = ask_yes_no(
        "start the team now? (creates the sessions, opens windows, starts the watchdog)",
        True,
        input_func,
        out,
    )
    if not start:
        out("next step: agentpost --root %s up" % root)
        return config
    if up_fn is None:
        from .lifecycle import up as up_fn  # late import: roles must not depend on lifecycle at module load
    try:
        up_fn(root)
    except Exception as exc:
        out("")
        out("startup failed: %s" % exc)
        out("team.json is written; fix the problem, then run: agentpost --root %s up" % root)
    return config


def _load_editable(root: Path):
    root = Path(root).expanduser().resolve()
    config = team_config_path(root)
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TeamError("missing %s; run 'agentpost new' first" % config)
    except json.JSONDecodeError as exc:
        raise TeamError("invalid JSON in %s: %s" % (config, exc))
    if not isinstance(data.get("roles"), dict):
        raise TeamError("%s has no object 'roles' field" % config)
    return root, data


def add_role(root: Path, input_func: InputFn = input, out: OutFn = print) -> str:
    root, data = _load_editable(root)
    result = prompt_role(root, input_func, out)
    if result is None:
        raise TeamError("role name must not be empty")
    name = result["name"]
    if name in data["roles"]:
        raise TeamError("role %r already exists; use 'agentpost role edit %s'" % (name, name))
    data["roles"][name] = result["data"]
    save_team(root, data)
    out("added role %r to team.json" % name)
    return name


def edit_role(root: Path, name: str, input_func: InputFn = input, out: OutFn = print) -> None:
    root, data = _load_editable(root)
    if name not in data["roles"]:
        raise TeamError("no role %r in team.json" % name)
    existing = dict(data["roles"][name])
    existing["name"] = name
    out("editing role %r; press enter to keep the value in brackets" % name)
    result = prompt_role(root, input_func, out, existing=existing, name=name)
    assert result is not None
    data["roles"][name] = result["data"]
    save_team(root, data)
    out("updated role %r in team.json" % name)


def remove_role(root: Path, name: str, reassign_to: Optional[str] = None, out: OutFn = print) -> None:
    root, data = _load_editable(root)
    if name not in data["roles"]:
        raise TeamError("no role %r in team.json" % name)
    mailbox = open_mailbox(root)
    open_letters = mailbox.open_letters(name)
    if open_letters and not reassign_to:
        ids = ", ".join(letter.message_id for letter in open_letters)
        raise TeamError(
            "role %r still has %d open letter(s): %s\n"
            "archive them first, or rerun with --reassign-to <role> to hand them over" % (name, len(open_letters), ids)
        )
    if reassign_to:
        validate_role(reassign_to)
        if reassign_to not in data["roles"]:
            raise TeamError("reassign target %r is not a role in team.json" % reassign_to)
        if reassign_to == name:
            raise TeamError("cannot reassign letters to the role being removed")
        target_box = mailbox.box_dir(reassign_to)
        target_box.mkdir(parents=True, exist_ok=True)
        for letter in open_letters:
            text = letter.path.read_text(encoding="utf-8")
            updated = replace_metadata_value(text, "to", reassign_to)
            atomic_write_text(letter.path, updated)
            os.replace(str(letter.path), str(target_box / letter.path.name))
        out("reassigned %d open letter(s) from %r to %r" % (len(open_letters), name, reassign_to))

    del data["roles"][name]
    save_team(root, data)

    state = load_state(root)
    sessions = state.get("sessions", {})
    if isinstance(sessions, dict) and name in sessions:
        entry = sessions.pop(name)
        retired = state.setdefault("retired_sessions", {})
        if isinstance(retired, dict):
            retired[name] = entry
        save_state(root, state)
        out("removed routing for %r; its session is recorded as retired, not deleted" % name)
    out("removed role %r from team.json; run 'agentpost up' to apply" % name)


def rename_role(root: Path, old: str, new: str, out: OutFn = print) -> None:
    root, data = _load_editable(root)
    validate_role(new)
    if old not in data["roles"]:
        raise TeamError("no role %r in team.json" % old)
    if new in data["roles"]:
        raise TeamError("role %r already exists" % new)

    mailbox = open_mailbox(root)
    old_box = mailbox.box_dir(old)
    new_box = mailbox.box_dir(new)
    if new_box.exists() and any(new_box.iterdir()):
        raise TeamError("inbox %s already exists and is not empty" % new_box)
    if old_box.is_dir():
        new_box.parent.mkdir(parents=True, exist_ok=True)
        if new_box.exists():
            new_box.rmdir()
        os.replace(str(old_box), str(new_box))
        for letter in mailbox.letters_in_box(new):
            text = letter.path.read_text(encoding="utf-8")
            updated = replace_metadata_value(text, "to", new)
            atomic_write_text(letter.path, updated)

    roles = data["roles"]
    rebuilt: Dict[str, object] = {}
    for key, value in roles.items():
        rebuilt[new if key == old else key] = value
    data["roles"] = rebuilt
    save_team(root, data)

    state = load_state(root)
    sessions = state.get("sessions", {})
    if isinstance(sessions, dict) and old in sessions:
        sessions[new] = sessions.pop(old)
        save_state(root, state)
    out("renamed role %r to %r; run 'agentpost up' to apply" % (old, new))
