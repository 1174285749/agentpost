"""Team presets: parameterized team templates for `agentpost new --preset`.

A preset is a directory with a preset.json manifest plus template files. The
manifest declares which variables to ask for, which files to scaffold into
the new team root (with {{variable}} substitution), which roles the team has,
and optionally which letters to send once the team is up. agentpost itself
stays generic: everything product- or simulation-specific lives in the preset
directory, never in this package.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .mailbox import validate_role
from .team import ROLE_KEYS, TeamError

InputFn = Callable[[str], str]
OutFn = Callable[[str], None]

PRESET_INDEX = "preset.json"
MANIFEST_KEYS = {"name", "description", "variables", "files", "roles", "letters"}
VARIABLE_KEYS = {"name", "prompt", "default"}
FILE_KEYS = {"source", "target", "template"}
ROLE_PRESET_KEYS = ROLE_KEYS | {"name", "worktree"}
WORKTREE_PRESET_KEYS = {"repo", "branch", "base", "links", "ask"}
LETTER_KEYS = {"to", "from", "type", "subject", "body", "body_file"}


def presets_home() -> Path:
    return Path.home() / ".config" / "agentpost" / "presets"


def resolve_preset(value: str) -> Path:
    """A preset argument is either a directory path or a name in the presets home."""

    candidate = Path(value).expanduser()
    if candidate.is_dir():
        return candidate.resolve()
    named = presets_home() / value
    if named.is_dir():
        return named.resolve()
    raise TeamError(
        "preset %r not found; pass a preset directory path, or install one at %s" % (value, named)
    )


def render(text: str, variables: Dict[str, str]) -> str:
    """{{name}} substitution that leaves single braces (JSON, shell) untouched."""

    for key, value in sorted(variables.items()):
        text = text.replace("{{" + key + "}}", value)
    return text


def leftover_variables(text: str) -> List[str]:
    found: List[str] = []
    rest = text
    while "{{" in rest:
        before, _, rest = rest.partition("{{")
        name, _, rest = rest.partition("}}")
        if name and all(ch.isalnum() or ch == "_" for ch in name):
            found.append(name)
    return found


class Preset:
    def __init__(self, path: Path, manifest: Dict[str, object]):
        self.path = path
        self.manifest = manifest
        self.name = str(manifest.get("name") or path.name)
        self.description = str(manifest.get("description") or "")

    def variables_spec(self) -> List[Dict[str, object]]:
        return list(self.manifest.get("variables") or [])  # type: ignore[arg-type]

    def files_spec(self) -> List[Dict[str, object]]:
        return list(self.manifest.get("files") or [])  # type: ignore[arg-type]

    def roles_spec(self) -> List[Dict[str, object]]:
        return list(self.manifest.get("roles") or [])  # type: ignore[arg-type]

    def letters_spec(self) -> List[Dict[str, object]]:
        return list(self.manifest.get("letters") or [])  # type: ignore[arg-type]


def load_preset(path: Path) -> Preset:
    manifest_path = path / PRESET_INDEX
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TeamError("%s has no %s" % (path, PRESET_INDEX))
    except json.JSONDecodeError as exc:
        raise TeamError("invalid JSON in %s: %s" % (manifest_path, exc))
    if not isinstance(manifest, dict):
        raise TeamError("%s must contain a JSON object" % manifest_path)
    unknown = sorted(set(manifest) - MANIFEST_KEYS)
    if unknown:
        raise TeamError("%s has unknown keys: %s" % (manifest_path, ", ".join(unknown)))
    for key in ("variables", "files", "roles", "letters"):
        value = manifest.get(key)
        if value is not None and not isinstance(value, list):
            raise TeamError("%s: '%s' must be a list" % (manifest_path, key))
    if not manifest.get("roles"):
        raise TeamError("%s: a preset needs at least one role" % manifest_path)
    _validate_manifest(path, manifest)
    return Preset(path, manifest)


def _validate_manifest(path: Path, manifest: Dict[str, object]) -> None:
    for entry in manifest.get("variables") or []:
        if not isinstance(entry, dict) or sorted(set(entry) - VARIABLE_KEYS):
            raise TeamError("preset variable entries must be objects with keys: %s" % ", ".join(sorted(VARIABLE_KEYS)))
        if not entry.get("name"):
            raise TeamError("preset variable entry is missing 'name'")
    for entry in manifest.get("files") or []:
        if not isinstance(entry, dict) or sorted(set(entry) - FILE_KEYS):
            raise TeamError("preset file entries must be objects with keys: %s" % ", ".join(sorted(FILE_KEYS)))
        if not entry.get("source") or not entry.get("target"):
            raise TeamError("preset file entries need both 'source' and 'target'")
    for entry in manifest.get("roles") or []:
        if not isinstance(entry, dict):
            raise TeamError("preset role entries must be objects")
        unknown = sorted(set(entry) - ROLE_PRESET_KEYS)
        if unknown:
            raise TeamError("preset role %r has unknown keys: %s" % (entry.get("name"), ", ".join(unknown)))
        name = entry.get("name")
        if not name:
            raise TeamError("preset role entry is missing 'name'")
        validate_role(str(name))
        if not entry.get("cwd"):
            raise TeamError("preset role %r is missing 'cwd'" % name)
        worktree = entry.get("worktree")
        if worktree is not None:
            if not isinstance(worktree, dict):
                raise TeamError("preset role %r: 'worktree' must be an object" % name)
            unknown_wt = sorted(set(worktree) - WORKTREE_PRESET_KEYS)
            if unknown_wt:
                raise TeamError("preset role %r worktree has unknown keys: %s" % (name, ", ".join(unknown_wt)))
    for entry in manifest.get("letters") or []:
        if not isinstance(entry, dict) or sorted(set(entry) - LETTER_KEYS):
            raise TeamError("preset letter entries must be objects with keys: %s" % ", ".join(sorted(LETTER_KEYS)))
        if not entry.get("to") or not entry.get("subject"):
            raise TeamError("preset letter entries need at least 'to' and 'subject'")
        if entry.get("body") and entry.get("body_file"):
            raise TeamError("preset letter entries take 'body' or 'body_file', not both")


def ask_variables(preset: Preset, input_func: InputFn, out: OutFn) -> Dict[str, str]:
    from .roles import ask  # local import: roles does not depend on preset

    answers: Dict[str, str] = {}
    for entry in preset.variables_spec():
        name = str(entry["name"])
        prompt = str(entry.get("prompt") or name)
        default = str(entry.get("default") or "")
        answer = ask(prompt, default, input_func, out)
        if not answer:
            raise TeamError("preset variable %r needs a value; it has no default" % name)
        answers[name] = answer
    return answers


def scaffold_files(preset: Preset, root: Path, variables: Dict[str, str], out: OutFn) -> List[Path]:
    """Copy/render the preset's files into the new team root. Never overwrites."""

    written: List[Path] = []
    for entry in preset.files_spec():
        source = Path(render(str(entry["source"]), variables)).expanduser()
        if not source.is_absolute():
            source = preset.path / source
        target = root / render(str(entry["target"]), variables)
        if not source.is_file():
            raise TeamError("preset file %s does not exist" % source)
        if target.exists():
            out("keeping existing %s (not overwritten)" % target)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if entry.get("template"):
            text = source.read_text(encoding="utf-8")
            rendered = render(text, variables)
            missing = leftover_variables(rendered)
            if missing:
                raise TeamError(
                    "preset template %s uses unknown variable(s): %s" % (source, ", ".join(sorted(set(missing))))
                )
            target.write_text(rendered, encoding="utf-8")
        else:
            shutil.copy2(str(source), str(target))
        written.append(target)
    return written


def build_roles(
    preset: Preset,
    root: Path,
    variables: Dict[str, str],
    input_func: InputFn,
    out: OutFn,
) -> Dict[str, Dict[str, object]]:
    """Turn preset role entries into team.json role data.

    The only interactive step: roles whose preset worktree spec sets ask=true
    offer the user the worktree question. Declining drops the spec and asks for
    a plain working directory instead.
    """

    from .roles import ask, ask_yes_no  # local import: roles does not depend on preset

    roles: Dict[str, Dict[str, object]] = {}
    for entry in preset.roles_spec():
        name = str(entry["name"])
        data: Dict[str, object] = {}
        for key in ROLE_KEYS:
            if key in ("cwd", "worktree"):
                continue
            if key in entry:
                value = entry[key]
                data[key] = render(value, variables) if isinstance(value, str) else value

        worktree = dict(entry.get("worktree") or {})
        want_worktree = bool(worktree)
        if worktree and worktree.pop("ask", False):
            repo_hint = render(str(worktree.get("repo", "")), variables)
            want_worktree = ask_yes_no(
                "create a git worktree for %s from %s?" % (name, repo_hint), True, input_func, out
            )
        if worktree and want_worktree:
            data["cwd"] = render(str(entry["cwd"]), variables)
            spec: Dict[str, object] = {}
            for key in ("repo", "branch", "base"):
                if worktree.get(key):
                    spec[key] = render(str(worktree[key]), variables)
            if worktree.get("links"):
                spec["links"] = [render(str(item), variables) for item in worktree["links"]]
            data["worktree"] = spec
        elif worktree and not want_worktree:
            default_cwd = render(str(worktree.get("repo", "")), variables) or str(root)
            data["cwd"] = str(Path(ask("working directory for %s" % name, default_cwd, input_func, out)).expanduser())
        else:
            data["cwd"] = render(str(entry["cwd"]), variables)
        roles[name] = data
    return roles


def render_letters(preset: Preset, root: Path, variables: Dict[str, str]) -> List[Dict[str, str]]:
    letters: List[Dict[str, str]] = []
    for entry in preset.letters_spec():
        letter = {
            "to": render(str(entry["to"]), variables),
            "sender": render(str(entry.get("from") or "user"), variables),
            "type": render(str(entry.get("type") or "task"), variables),
            "subject": render(str(entry["subject"]), variables),
        }
        if entry.get("body_file"):
            body_path = preset.path / str(entry["body_file"])
            if not body_path.is_file():
                raise TeamError("preset letter body_file %s does not exist" % body_path)
            letter["body"] = render(body_path.read_text(encoding="utf-8"), variables)
        else:
            letter["body"] = render(str(entry.get("body") or ""), variables)
        letters.append(letter)
    return letters
