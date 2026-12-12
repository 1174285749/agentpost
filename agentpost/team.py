"""Team configuration (team.json) and run state (state/state.json) for agentpost v2.

team.json is the single user-edited source of truth: which roles exist, what
each role is for, and where it works. state/state.json is program-maintained:
which Devin session currently plays each role. Everything else (ROLES.md,
launcher scripts) is generated and must not be hand-edited.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Dict, List, Optional, Union

from .mailbox import (
    AgentpostError,
    Mailbox,
    MailboxError,
    atomic_write_text,
    clean_scalar,
    validate_role,
    ROLE_RE,
)

TEAM_CONFIG_NAME = "team.json"
STATE_FILE = "state.json"
ROLES_FILE = "ROLES.md"
LAUNCHERS_DIR = "launchers"
STATE_VERSION = 2
TEAM_VERSION = 2

ROLE_KEYS = {
    "cwd",
    "duty",
    "duty_file",
    "harness",
    "sandbox",
    "permission_mode",
    "process_model",
    "respect_workspace_trust",
    "devin_executable",
    "model",
    "worktree",
    "rotate_after_compactions",
}
WORKTREE_KEYS = {"repo", "branch", "base", "links"}
DEFAULTS_KEYS = ROLE_KEYS - {"cwd", "duty", "duty_file", "worktree"}  # worktree specs are inherently per-role
BOOL_KEYS = {"sandbox", "respect_workspace_trust"}
DEFAULT_ROTATE_AFTER_COMPACTIONS = 2


class TeamError(AgentpostError):
    """Raised for team configuration or state errors."""


def team_config_path(root: Union[Path, str]) -> Path:
    return Path(root) / TEAM_CONFIG_NAME


def state_path(root: Union[Path, str]) -> Path:
    return Path(root) / "state" / STATE_FILE


def is_team_root(path: Union[Path, str]) -> bool:
    return team_config_path(path).exists()


def find_root(start: Union[Path, str]) -> Optional[Path]:
    """Nearest directory at or above `start` that is an agentpost root (v2 or v0)."""

    current = Path(start).expanduser().resolve()
    for candidate in (current,) + tuple(current.parents):
        if (candidate / TEAM_CONFIG_NAME).exists() or (candidate / "agentbus.json").exists():
            return candidate
    return None


def backup_file(path: Path, backup_dir: Path) -> Optional[Path]:
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backup_dir / ("%s.%s.bak" % (path.name, stamp))
    counter = 1
    while target.exists():
        target = backup_dir / ("%s.%s.%d.bak" % (path.name, stamp, counter))
        counter += 1
    shutil.copy2(str(path), str(target))
    return target


def _validate_worktree_spec(role: str, spec: object) -> Dict[str, object]:
    """Validate a role's declarative git worktree spec; returns {} when absent.

    The cwd is the worktree path; the spec only says how to create it when it
    is missing: which repo to fork it from, on which branch, based on which
    ref, and which relative paths to symlink back into the source repo
    (virtualenvs, node_modules, and other heavy ignored directories).
    """

    if spec in (None, ""):
        return {}
    if not isinstance(spec, dict):
        raise TeamError("role %r: 'worktree' must be an object" % role)
    unknown = sorted(set(spec) - WORKTREE_KEYS)
    if unknown:
        raise TeamError("role %r: 'worktree' has unknown keys: %s" % (role, ", ".join(unknown)))
    repo = clean_scalar(spec.get("repo", ""))
    if not repo:
        raise TeamError("role %r: 'worktree.repo' is required when 'worktree' is present" % role)
    branch = clean_scalar(spec.get("branch", ""))
    if not branch:
        raise TeamError("role %r: 'worktree.branch' is required when 'worktree' is present" % role)
    links = spec.get("links", [])
    if not isinstance(links, list) or any(not isinstance(item, str) or not item for item in links):
        raise TeamError("role %r: 'worktree.links' must be a list of relative paths" % role)
    for item in links:
        if os.path.isabs(item) or item.startswith("~") or ".." in Path(item).parts:
            raise TeamError("role %r: 'worktree.links' entries must be relative paths inside the repo: %r" % (role, item))
    return {
        "repo": repo,
        "branch": branch,
        "base": clean_scalar(spec.get("base", "")),
        "links": list(links),
    }


class RoleConfig:
    def __init__(self, name: str, data: Dict[str, object], defaults: Dict[str, object]):
        self.name = validate_role(name)
        unknown = sorted(set(data) - ROLE_KEYS)
        if unknown:
            raise TeamError("role %r has unknown keys: %s" % (name, ", ".join(unknown)))
        merged = dict(defaults)
        merged.update(data)
        self.cwd = clean_scalar(merged.get("cwd", ""))
        if not self.cwd:
            raise TeamError("role %r is missing required key 'cwd'" % name)
        self.duty = str(merged.get("duty", "") or "")
        self.duty_file = clean_scalar(merged.get("duty_file", ""))
        if self.duty and self.duty_file:
            raise TeamError("role %r has both 'duty' and 'duty_file'; use only one" % name)
        self.harness = clean_scalar(merged.get("harness", "")) or "devin"
        self.sandbox = bool(merged.get("sandbox", True))
        self.permission_mode = clean_scalar(merged.get("permission_mode", ""))
        self.process_model = clean_scalar(merged.get("process_model", "")) or "daemon"
        self.respect_workspace_trust = bool(merged.get("respect_workspace_trust", False))
        self.devin_executable = clean_scalar(merged.get("devin_executable", ""))
        self.model = clean_scalar(merged.get("model", ""))
        self.worktree = _validate_worktree_spec(name, merged.get("worktree"))
        rotate = merged.get("rotate_after_compactions", DEFAULT_ROTATE_AFTER_COMPACTIONS)
        if isinstance(rotate, bool) or not isinstance(rotate, int) or rotate < 0:
            raise TeamError("role %r: 'rotate_after_compactions' must be a non-negative integer (0 disables)" % name)
        self.rotate_after_compactions = rotate
        self.raw = dict(data)

    def cwd_path(self) -> Path:
        return Path(self.cwd).expanduser()

    def duty_text(self, root: Path) -> str:
        if self.duty_file:
            path = Path(self.duty_file).expanduser()
            if not path.is_absolute():
                path = Path(root) / self.duty_file
            try:
                return path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise TeamError("role %r duty_file %s cannot be read: %s" % (self.name, path, exc))
        return self.duty.strip()

    def as_dict(self) -> Dict[str, object]:
        return dict(self.raw)


class Team:
    def __init__(self, root: Union[Path, str], name: str, defaults: Dict[str, object], roles: Dict[str, RoleConfig]):
        self.root = Path(root)
        self.name = name
        self.defaults = dict(defaults)
        self.roles = roles

    def role(self, name: str) -> RoleConfig:
        validate_role(name)
        if name not in self.roles:
            raise TeamError(
                "role %r is not in team.json; add it with 'agentpost role add' or edit %s"
                % (name, team_config_path(self.root))
            )
        return self.roles[name]

    def role_names(self) -> List[str]:
        return sorted(self.roles)


def _validate_defaults(defaults: object) -> Dict[str, object]:
    if defaults is None:
        return {}
    if not isinstance(defaults, dict):
        raise TeamError("team.json 'defaults' must be an object")
    unknown = sorted(set(defaults) - DEFAULTS_KEYS)
    if unknown:
        raise TeamError("team.json 'defaults' has unknown keys: %s" % ", ".join(unknown))
    return dict(defaults)


def parse_team_data(root: Union[Path, str], data: object) -> Team:
    if not isinstance(data, dict):
        raise TeamError("team.json must contain a JSON object")
    version = data.get("version")
    if version != TEAM_VERSION:
        raise TeamError("team.json 'version' must be %d, got %r" % (TEAM_VERSION, version))
    defaults = _validate_defaults(data.get("defaults"))
    for key in BOOL_KEYS:
        if key in defaults and not isinstance(defaults[key], bool):
            raise TeamError("team.json defaults.%s must be true or false" % key)
    raw_roles = data.get("roles")
    if not isinstance(raw_roles, dict) or not raw_roles:
        raise TeamError("team.json 'roles' must be a non-empty object")
    roles: Dict[str, RoleConfig] = {}
    for name, role_data in raw_roles.items():
        if not ROLE_RE.fullmatch(name or ""):
            raise TeamError("invalid role name %r in team.json" % (name,))
        if not isinstance(role_data, dict):
            raise TeamError("team.json role %r must be an object" % name)
        for key in BOOL_KEYS:
            if key in role_data and not isinstance(role_data[key], bool):
                raise TeamError("team.json role %r: %s must be true or false" % (name, key))
        roles[name] = RoleConfig(name, role_data, defaults)
    name = clean_scalar(data.get("team", "")) or Path(root).name
    return Team(root, name, defaults, roles)


def load_team(root: Union[Path, str]) -> Team:
    path = team_config_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise TeamError("missing %s; run 'agentpost new' or 'agentpost migrate' first" % path) from exc
    except json.JSONDecodeError as exc:
        raise TeamError("invalid JSON in %s: %s" % (path, exc)) from exc
    return parse_team_data(root, data)


def save_team(root: Union[Path, str], data: Dict[str, object]) -> None:
    root = Path(root)
    path = team_config_path(root)
    parse_team_data(root, data)  # never write a config we would refuse to read
    if path.exists():
        backup_file(path, root / "state" / "backups")
    root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def load_state(root: Union[Path, str]) -> Dict[str, object]:
    path = state_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": STATE_VERSION, "sessions": {}}
    except json.JSONDecodeError as exc:
        raise TeamError("invalid JSON in %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise TeamError("%s must contain a JSON object" % path)
    sessions = data.setdefault("sessions", {})
    if not isinstance(sessions, dict):
        raise TeamError("%s has a non-object 'sessions' field" % path)
    return data


def save_state(root: Union[Path, str], state: Dict[str, object]) -> None:
    path = state_path(root)
    atomic_write_text(path, json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def session_id_for(root: Union[Path, str], role: str) -> str:
    state = load_state(root)
    entry = state.get("sessions", {}).get(role)
    if not isinstance(entry, dict):
        return ""
    return clean_scalar(entry.get("session_id", ""))


def record_session(root: Union[Path, str], role: str, session_id: str, retired: Optional[str] = None) -> None:
    state = load_state(root)
    sessions = state.setdefault("sessions", {})
    entry = sessions.get(role)
    if not isinstance(entry, dict):
        entry = {}
    previous = entry.setdefault("previous", [])
    if retired and retired != session_id:
        previous.append({"session_id": retired, "retired_at": time.strftime("%F %T")})
    entry["session_id"] = session_id
    entry["created_at"] = entry.get("created_at") or time.strftime("%F %T")
    entry["updated_at"] = time.strftime("%F %T")
    sessions[role] = entry
    save_state(root, state)


class TeamMailbox(Mailbox):
    """A mailbox whose routing comes from team.json + state/state.json (v2)."""

    def load_team(self) -> Team:
        return load_team(self.root)

    def configured_roles(self) -> List[str]:
        try:
            return self.load_team().role_names()
        except TeamError:
            return []

    def target_for(self, role: str) -> Dict[str, object]:
        validate_role(role)
        team = self.load_team()
        cfg = team.role(role)
        session_id = session_id_for(self.root, role)
        if not session_id:
            raise MailboxError(
                "role %r has no session yet; run 'agentpost --root %s up' first" % (role, self.root)
            )
        target: Dict[str, object] = {
            "adapter": cfg.harness,
            "cwd": str(cfg.cwd_path()),
            "session_id": session_id,
            "sandbox": cfg.sandbox,
            "respect_workspace_trust": cfg.respect_workspace_trust,
        }
        if cfg.process_model:
            target["process_model"] = cfg.process_model
        if cfg.devin_executable:
            target["devin_executable"] = cfg.devin_executable
        return target


def open_mailbox(root: Union[Path, str]) -> Mailbox:
    """Open the right mailbox flavor for a root: v2 team or legacy v0."""

    if is_team_root(root):
        return TeamMailbox(root)
    return Mailbox(root)


def render_roster(team: Team) -> str:
    lines = [
        "# Team roster: %s" % team.name,
        "",
        "<!-- Generated by agentpost from team.json. Do not edit by hand;",
        "     edit team.json (or use 'agentpost role ...') and run 'agentpost up'. -->",
        "",
        "Read this file at the start of every wake-up: duties may have changed.",
        "",
    ]
    from .lifecycle import working_style

    style = working_style(str(Path(team.root) / "state" / "handoff" / "<your role>-notes.md"))
    lines.append("## " + style[0].rstrip(":"))
    lines.append("")
    lines.extend(style[1:])
    for name in team.role_names():
        cfg = team.roles[name]
        duty = cfg.duty_text(team.root) or "(no duty configured yet; ask the user or check your workspace notes)"
        lines.append("## %s" % name)
        lines.append("")
        lines.append("- works in: `%s`" % cfg.cwd_path())
        lines.append("- write letters to this role with: `--to %s`" % name)
        lines.append("")
        lines.append(duty)
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def write_roster(team: Team) -> Path:
    path = Path(team.root) / ROLES_FILE
    atomic_write_text(path, render_roster(team))
    return path


def migrate_v0(root: Union[Path, str]) -> Dict[str, object]:
    """Convert a legacy agentbus.json root into team.json + state/state.json.

    The legacy file is moved into state/backups so there is never ambiguity
    about which config wins. Letters, archive, and logs are untouched.
    """

    root = Path(root)
    legacy_path = root / "agentbus.json"
    if is_team_root(root):
        raise TeamError("%s already has team.json; nothing to migrate" % root)
    if not legacy_path.exists():
        raise TeamError("no agentbus.json in %s; nothing to migrate" % root)
    legacy = Mailbox(root).load_config()
    roles = legacy.get("roles", {})
    if not isinstance(roles, dict):
        raise TeamError("agentbus.json has a non-object 'roles' field")

    team_data: Dict[str, object] = {"version": TEAM_VERSION, "team": root.name, "roles": {}}
    sessions: Dict[str, object] = {}
    skipped: List[str] = []
    team_roles = team_data["roles"]
    assert isinstance(team_roles, dict)
    for name in sorted(roles):
        target = roles[name]
        if not isinstance(target, dict):
            skipped.append(name)
            continue
        entry: Dict[str, object] = {}
        cwd = clean_scalar(target.get("cwd", ""))
        entry["cwd"] = cwd or str(root)
        for key in ("sandbox", "process_model", "respect_workspace_trust", "devin_executable"):
            if key in target:
                entry[key] = target[key]
        if target.get("adapter") not in (None, "", "devin"):
            entry["harness"] = target["adapter"]
        team_roles[name] = entry
        session_id = clean_scalar(target.get("session_id", ""))
        if session_id and not session_id.startswith("replace-with"):
            sessions[name] = {"session_id": session_id, "migrated_at": time.strftime("%F %T")}

    if not team_roles:
        raise TeamError("agentbus.json has no usable roles; nothing to migrate")

    state = load_state(root)
    state_sessions = state.setdefault("sessions", {})
    assert isinstance(state_sessions, dict)
    for name, entry in sessions.items():
        state_sessions.setdefault(name, entry)
    save_state(root, state)
    save_team(root, team_data)

    backup_dir = root / "state" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    archived = backup_dir / "agentpost-v0.json"
    counter = 1
    while archived.exists():
        archived = backup_dir / ("agentpost-v0.%d.json" % counter)
        counter += 1
    os.replace(str(legacy_path), str(archived))
    return {
        "roles": sorted(team_roles),
        "sessions": sorted(sessions),
        "skipped": skipped,
        "legacy_config": str(archived),
    }
