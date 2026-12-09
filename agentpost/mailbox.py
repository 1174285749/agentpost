"""Filesystem mailbox primitives for agentpost."""
from __future__ import annotations

import errno
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, Iterator, List, Tuple, Union

try:  # POSIX is the v0 target (macOS/Linux, including launchd hosts).
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback is best-effort.
    fcntl = None  # type: ignore[assignment]

CONFIG_NAME = "agentbus.json"
MAILBOX_DIR = "mailbox"
ARCHIVE_DIR = "archive"
STATE_DIR = "state"
ROLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
ID_PREFIX_RE = re.compile(r"^(\d+)")
PLAIN_SCALAR_RE = re.compile(r"^[\w][\w .()/@+-]*$")


class AgentpostError(Exception):
    """Base exception for user-facing agentpost errors."""


class MailboxError(AgentpostError):
    """Raised for mailbox format, routing, or storage errors."""


class LockUnavailable(AgentpostError):
    """Raised when a non-blocking interprocess lock is already held."""


@dataclass(frozen=True)
class Letter:
    path: Path
    metadata: Dict[str, str]
    body: str

    @property
    def message_id(self) -> str:
        return self.metadata.get("id", "")

    @property
    def sender(self) -> str:
        return self.metadata.get("from", "")

    @property
    def message_type(self) -> str:
        return self.metadata.get("type", "")

    @property
    def status(self) -> str:
        return self.metadata.get("status", "").lower()

    @property
    def to(self) -> str:
        return self.metadata.get("to", "")

    @property
    def subject(self) -> str:
        return self.metadata.get("subject", "")

    @property
    def date(self) -> str:
        return self.metadata.get("date", "")

    def as_dict(self) -> Dict[str, str]:
        return {
            "id": self.message_id,
            "to": self.to,
            "from": self.sender,
            "type": self.message_type,
            "status": self.status,
            "date": self.date,
            "subject": self.subject,
            "path": str(self.path),
        }


def validate_role(role: str) -> str:
    if not ROLE_RE.fullmatch(role or ""):
        raise MailboxError(
            "invalid role name %r; use 1-64 letters, digits, '-' or '_', starting with a letter or digit" % role
        )
    return role


def clean_scalar(value: object) -> str:
    return " ".join(str(value).splitlines()).strip()


def slugify(subject: str, limit: int = 40) -> str:
    slug = "".join(ch if ch.isalnum() else "-" for ch in clean_scalar(subject))
    slug = "-".join(part for part in slug.split("-") if part)
    return slug[:limit].strip("-") or "message"


def normalize_message_id(value: str) -> str:
    raw = clean_scalar(value)
    if not raw:
        raise MailboxError("message id is empty")
    first = raw.split()[0]
    if first.endswith(".md"):
        first = first[:-3]
    match = ID_PREFIX_RE.match(first)
    if match:
        return str(int(match.group(1))).zfill(4)
    raise MailboxError("invalid message id %r; use the numeric id or filename stem" % value)


@contextmanager
def interprocess_lock(path: Path, blocking: bool = True) -> Iterator[object]:
    """Hold a small advisory lock file.

    Lock files are allowed to remain on disk after a process exits; the lock is
    the flock state, not the presence of the file. On non-POSIX platforms this
    degrades to a no-op rather than making the mailbox unusable.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        locked = False
        if fcntl is not None:
            flags = fcntl.LOCK_EX
            if not blocking:
                flags |= fcntl.LOCK_NB
            try:
                fcntl.flock(handle.fileno(), flags)
                locked = True
            except OSError as exc:
                if not blocking and exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise LockUnavailable("lock is held by another process: %s" % path) from exc
                raise
        try:
            yield handle
        finally:
            if locked:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def parse_scalar(value: str) -> str:
    scalar = value.strip()
    if len(scalar) >= 2 and scalar.startswith('"') and scalar.endswith('"'):
        try:
            decoded = json.loads(scalar)
        except json.JSONDecodeError:
            return scalar
        if isinstance(decoded, str):
            return decoded
    return scalar


def format_scalar(value: object) -> str:
    scalar = clean_scalar(value)
    if PLAIN_SCALAR_RE.fullmatch(scalar):
        return scalar
    return json.dumps(scalar, ensure_ascii=False)


def parse_metadata_lines(lines: List[str]) -> Dict[str, str]:
    metadata: Dict[str, str] = {}
    for line in lines:
        match = KEY_RE.match(line.rstrip("\r\n"))
        if not match:
            continue
        key, value = match.groups()
        metadata[key.lower()] = parse_scalar(value)
    return metadata


def split_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """Split simple one-line YAML-style frontmatter from a markdown letter.

    New letters use conventional `---` fences. The reader also accepts the
    legacy unfenced form used by early file-mailbox deployments: contiguous
    `key: value` lines at the start of the file followed by a blank line.
    """

    lines = text.splitlines(keepends=True)
    if not lines:
        return {}, ""

    if lines[0].strip() == "---":
        header: List[str] = []
        for index in range(1, len(lines)):
            if lines[index].strip() in ("---", "..."):
                return parse_metadata_lines(header), "".join(lines[index + 1 :]).lstrip("\r\n")
            header.append(lines[index])
        return {}, text

    header = []
    index = 0
    while index < len(lines) and KEY_RE.match(lines[index].rstrip("\r\n")):
        header.append(lines[index])
        index += 1
    if not header:
        return {}, text
    if index < len(lines) and not lines[index].strip():
        index += 1
    return parse_metadata_lines(header), "".join(lines[index:])


def load_letter(path: Path) -> Letter:
    text = path.read_text(encoding="utf-8")
    metadata, body = split_frontmatter(text)
    return Letter(path=path, metadata=metadata, body=body)


def render_letter(metadata: Dict[str, str], body: str) -> str:
    lines = ["---"]
    for key, value in metadata.items():
        lines.append("%s: %s" % (key, format_scalar(value)))
    lines.extend(["---", "", body.rstrip("\n")])
    return "\n".join(lines).rstrip("\n") + "\n"


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(str(temporary), str(path))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def replace_metadata_value(text: str, key: str, value: str) -> str:
    """Replace or insert a one-line metadata field while preserving the body."""

    lines = text.splitlines(keepends=True)
    if not lines:
        raise MailboxError("cannot update metadata in an empty letter")

    if lines[0].strip() == "---":
        start = 1
        end = len(lines)
        insert_at = len(lines)
        for index in range(1, len(lines)):
            if lines[index].strip() in ("---", "..."):
                end = index
                insert_at = index
                break
    else:
        start = 0
        end = 0
        while end < len(lines) and KEY_RE.match(lines[end].rstrip("\r\n")):
            end += 1
        insert_at = end
        if end == 0:
            raise MailboxError("letter has no frontmatter metadata")

    wanted = key.lower()
    replacement = "%s: %s" % (key, clean_scalar(value))
    for index in range(start, end):
        match = KEY_RE.match(lines[index].rstrip("\r\n"))
        if match and match.group(1).lower() == wanted:
            newline = "\n" if lines[index].endswith("\n") else ""
            lines[index] = replacement + newline
            return "".join(lines)

    if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
        lines[insert_at - 1] += "\n"
    lines.insert(insert_at, replacement + "\n")
    return "".join(lines)


class Mailbox:
    """A rooted filesystem mailbox.

    Layout:
      <root>/agentbus.json
      <root>/mailbox/to-<role>/*.md   open or being-processed letters
      <root>/mailbox/archive/*.md     completed letters
      <root>/state/                   locks and notification log
    """

    def __init__(self, root: Union[Path, str]):
        self.root = Path(root).expanduser().resolve()

    @property
    def mailbox_dir(self) -> Path:
        return self.root / MAILBOX_DIR

    @property
    def archive_dir(self) -> Path:
        return self.mailbox_dir / ARCHIVE_DIR

    @property
    def state_dir(self) -> Path:
        return self.root / STATE_DIR

    @property
    def config_path(self) -> Path:
        return self.root / CONFIG_NAME

    def box_dir(self, role: str) -> Path:
        return self.mailbox_dir / ("to-" + validate_role(role))

    def ensure_layout(self) -> None:
        self.mailbox_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "locks").mkdir(parents=True, exist_ok=True)

    def default_target(self) -> Dict[str, object]:
        return {
            "adapter": "devin",
            "cwd": str(self.root),
            "session_id": "replace-with-session-id",
            "sandbox": False,
            "process_model": "daemon",
            "respect_workspace_trust": False,
        }

    def init(self, roles: List[str]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.ensure_layout()
        normalized = sorted({validate_role(role) for role in roles})
        for role in normalized:
            self.box_dir(role).mkdir(parents=True, exist_ok=True)

        if self.config_path.exists():
            config = self.load_config()
        else:
            config = {"version": 1, "roles": {}}
        config.setdefault("version", 1)
        config_roles = config.setdefault("roles", {})
        if not isinstance(config_roles, dict):
            raise MailboxError("%s has a non-object 'roles' field" % self.config_path)
        for role in normalized:
            config_roles.setdefault(role, self.default_target())
        atomic_write_text(self.config_path, json.dumps(config, indent=2, sort_keys=True) + "\n")

    def load_config(self) -> Dict[str, object]:
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise MailboxError("missing config %s; run 'agentpost init' first" % self.config_path) from exc
        except json.JSONDecodeError as exc:
            raise MailboxError("invalid JSON in %s: %s" % (self.config_path, exc)) from exc
        if not isinstance(config, dict):
            raise MailboxError("%s must contain a JSON object" % self.config_path)
        return config

    def target_for(self, role: str) -> Dict[str, object]:
        validate_role(role)
        config = self.load_config()
        roles = config.get("roles", {})
        if not isinstance(roles, dict):
            raise MailboxError("%s has a non-object 'roles' field" % self.config_path)
        target = roles.get(role)
        if not isinstance(target, dict):
            raise MailboxError("role %r is not configured in %s" % (role, self.config_path))
        result = dict(target)
        for key in ("cwd", "session_id"):
            value = clean_scalar(result.get(key, ""))
            if not value or value.startswith("replace-with"):
                raise MailboxError("config role %r has missing or placeholder %r in %s" % (role, key, self.config_path))
            result[key] = value
        return result

    def configured_roles(self) -> List[str]:
        try:
            config = self.load_config()
        except MailboxError:
            return []
        roles = config.get("roles", {})
        if not isinstance(roles, dict):
            return []
        return sorted(role for role in roles if ROLE_RE.fullmatch(role))

    def discover_roles(self) -> List[str]:
        roles = set(self.configured_roles())
        if self.mailbox_dir.exists():
            for path in self.mailbox_dir.iterdir():
                if path.is_dir() and path.name.startswith("to-"):
                    role = path.name[3:]
                    if ROLE_RE.fullmatch(role):
                        roles.add(role)
        return sorted(roles)

    def require_role(self, role: str) -> str:
        validate_role(role)
        if role not in self.discover_roles():
            raise MailboxError(
                "unknown role %r; initialize it with 'agentpost init --role %s' or create %s"
                % (role, role, self.box_dir(role))
            )
        return role

    def letters_in_box(self, role: str) -> List[Letter]:
        directory = self.box_dir(role)
        if not directory.exists():
            return []
        letters: List[Letter] = []
        for path in sorted(directory.glob("*.md")):
            try:
                letters.append(load_letter(path))
            except (OSError, UnicodeDecodeError):
                continue
        return letters

    def open_letters(self, role: str) -> List[Letter]:
        return [letter for letter in self.letters_in_box(role) if letter.status == "open"]

    def archived_letters(self) -> List[Letter]:
        if not self.archive_dir.exists():
            return []
        letters: List[Letter] = []
        for path in sorted(self.archive_dir.glob("*.md")):
            try:
                letters.append(load_letter(path))
            except (OSError, UnicodeDecodeError):
                continue
        return letters

    def all_letters(self) -> List[Letter]:
        letters: List[Letter] = []
        for role in self.discover_roles():
            letters.extend(self.letters_in_box(role))
        letters.extend(self.archived_letters())
        return letters

    def _numeric_ids(self) -> List[int]:
        values: List[int] = []
        candidates: List[Path] = []
        if self.mailbox_dir.exists():
            for directory in self.mailbox_dir.iterdir():
                if directory.is_dir() and (directory.name == ARCHIVE_DIR or directory.name.startswith("to-")):
                    candidates.extend(directory.glob("*.md"))
        for path in candidates:
            match = ID_PREFIX_RE.match(path.name)
            if match:
                values.append(int(match.group(1)))
                continue
            try:
                letter_id = load_letter(path).message_id
            except (OSError, UnicodeDecodeError):
                continue
            if letter_id.isdigit():
                values.append(int(letter_id))
        return values

    def send(
        self,
        to: str,
        sender: str,
        message_type: str,
        subject: str,
        body: str,
        in_reply_to: str = "",
    ) -> Letter:
        validate_role(to)
        sender = clean_scalar(sender)
        message_type = clean_scalar(message_type)
        subject = clean_scalar(subject)
        if not sender:
            raise MailboxError("sender must not be empty")
        if not message_type:
            raise MailboxError("message type must not be empty")
        if not subject:
            raise MailboxError("subject must not be empty")
        if in_reply_to:
            in_reply_to = normalize_message_id(in_reply_to)

        self.ensure_layout()
        self.require_role(to)
        box = self.box_dir(to)
        box.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_dir / "locks" / "send.lock"
        with interprocess_lock(lock_path, blocking=True):
            numeric_id = max(self._numeric_ids() or [0]) + 1
            message_id = str(numeric_id).zfill(4)
            filename = "%s-%s.md" % (message_id, slugify(subject))
            path = box / filename
            metadata = {
                "id": message_id,
                "to": to,
                "from": sender,
                "type": message_type,
                "status": "open",
                "date": date.today().isoformat(),
                "subject": subject,
            }
            if in_reply_to:
                metadata["in-reply-to"] = in_reply_to
            atomic_write_text(path, render_letter(metadata, body))
        return load_letter(path)

    def _matches(self, letter: Letter, normalized_id: str) -> bool:
        if letter.message_id == normalized_id:
            return True
        match = ID_PREFIX_RE.match(letter.path.name)
        return bool(match and str(int(match.group(1))).zfill(4) == normalized_id)

    def find_letter(self, message_id: str) -> Letter:
        normalized = normalize_message_id(message_id)
        matches = [letter for letter in self.all_letters() if self._matches(letter, normalized)]
        if not matches:
            raise MailboxError("message %s not found" % normalized)
        unique = {str(letter.path): letter for letter in matches}
        if len(unique) > 1:
            raise MailboxError("message id %s is ambiguous: %s" % (normalized, ", ".join(sorted(unique))))
        return next(iter(unique.values()))

    def archive(self, message_id: str) -> Letter:
        lock_path = self.state_dir / "locks" / "send.lock"
        with interprocess_lock(lock_path, blocking=True):
            letter = self.find_letter(message_id)
            try:
                original = letter.path.read_text(encoding="utf-8")
                updated = replace_metadata_value(original, "status", "done")
            except OSError as exc:
                raise MailboxError("cannot read %s: %s" % (letter.path, exc)) from exc

            self.archive_dir.mkdir(parents=True, exist_ok=True)
            if letter.path.parent.resolve() == self.archive_dir.resolve():
                atomic_write_text(letter.path, updated)
                return load_letter(letter.path)

            target = self.archive_dir / letter.path.name
            if target.exists():
                raise MailboxError("archive target already exists: %s" % target)
            atomic_write_text(letter.path, updated)
            try:
                os.replace(str(letter.path), str(target))
            except OSError as exc:
                raise MailboxError("cannot move %s to %s: %s" % (letter.path, target, exc)) from exc
            return load_letter(target)

    def has_open(self, role: str) -> bool:
        return bool(self.open_letters(role))
