"""In-terminal user manual: `agentpost guide` and the bare-invocation intro.

The text lives in the package so the wheel is self-teaching: a user who just
installed can learn the whole workflow without visiting PyPI or the source
repository.
"""
from __future__ import annotations

INTRO = """agentpost — filesystem mailboxes for persistent agent sessions.

New here? Read the manual:        agentpost guide
Check your host is ready:         agentpost doctor
Create your first team:           agentpost new ~/myteam
"""

EPILOG = """quick start:
  agentpost doctor          check host prerequisites (fix hints included)
  agentpost new ~/myteam    questionnaire; offers to start the team at the end
  agentpost say coder "hi"  write a letter to a role as yourself
  agentpost status          sessions, windows, open letters, watchdog state
  agentpost teardown        finish a lane: cleanup sessions, archive, remove

full manual: agentpost guide        project page: https://pypi.org/project/agentpost/
"""

GUIDE = """# agentpost — the manual, in your terminal

## What this is

agentpost runs a TEAM of persistent agent sessions that communicate through a
filesystem mailbox. You define the team once (roles, duties, working
directories); `agentpost up` converges reality to it — like `docker compose
up` for agent sessions. Agents write each other markdown letters; a wake-up
adapter (Devin CLI) notifies the recipient session; a watchdog re-notifies
roles that still owe work. No database, no broker, no daemon of ours beyond a
small scanning loop.

The mental model in one paragraph: a LETTER with `status: open` is a work
item owed by the recipient. A wake-up notification is ONLY a doorbell — the
letter is the instruction. Roles archive letters when the work is actually
done. Nothing ever requires you to relay messages by hand.

## The lifecycle in five commands

  1. agentpost doctor
     Checks Python >= 3.9, the Devin CLI (installed + logged in), Terminal
     automation permission (macOS), and that `agentpost` itself is on PATH.
     Every failure prints a concrete fix. `doctor --fix` applies the safe
     automatic repair (PATH shim) itself.

  2. agentpost new ~/myteam
     Questionnaire that writes ~/myteam/team.json. For each role it asks:
     name, working directory, duty, sandbox yes/no.
       - duty: one or two sentences inline, or @path/to/file.md (relative to
         the team root) for a longer text. This is what the role session is
         told it is for.
       - sandbox: sandboxed roles can only WRITE inside their own working
         directory. Archiving a letter is a write — when the team root is
         outside the workspace, `up` grants Write(<root>/**) in the
         workspace's devin config automatically (merge-only, with backup).
     The questionnaire ends with "start the team now?" — yes runs `up`
     immediately. --no-start writes team.json only.
     `agentpost new --preset <dir-or-name>` instead starts from a preset: a
     manifest that asks variables, scaffolds duty/config files, defines the
     roles (optionally offering a git worktree for repo roles) and sends
     opening letters once the team is up. Names resolve in
     ~/.config/agentpost/presets/.

  3. agentpost up          (run it on the host terminal, not inside an agent session)
     Converges reality to team.json:
       - creates declared git worktrees and grants missing write scopes;
       - creates one persistent Devin session per missing role (the first
         message it sees teaches it the mailbox protocol) — allow a minute
         or two per role;
       - generates ROLES.md and launchers/<role>.command (never hand-edit);
       - opens a Terminal window per role (macOS);
       - starts the background watchdog.
     `up --dry-run` previews, `up` is idempotent — rerun it any time.
     Optional: `agentpost watchdog install` registers a launchd job so the
     watchdog survives logout/reboot.

  4. Use it.
       agentpost say coder "summarize what is in ~/Downloads"
     ...then do nothing. The letter wakes coder; it works and archives. If
     roles write to each other, the recipients wake in turn. You can watch:
       agentpost status            who owes letters, sessions, watchdog
       agentpost list --status all every letter, open or archived
       agentpost read 0003         print one letter
     You can also type directly in any role's Terminal window — the windows
     run in daemon mode, so your typing and automatic wake-ups do not block
     each other.
     Timing expectation: every wake-up is a real agent turn. A letter
     round-trip taking minutes is normal, not a hang. `state/notify.log`
     records every wake-up attempt if you suspect trouble.

  5. agentpost teardown
     When the lane is done. Refuses while open letters remain (or --force),
     stops watchdogs, terminates lane processes, deletes the lane's Devin
     sessions, packs the root into a timestamped tar.gz next to it, and only
     then removes the directory. `teardown --dry-run` previews.

## Everyday commands

  agentpost status                     sessions, windows, open letters, watchdog
  agentpost say <role> "message"       write a letter as yourself
  agentpost open <role>                open a Terminal window for one role
  agentpost down / up                  pause / resume the watchdog and lane
  agentpost reset <role>               replace a bloated session (handoff auto-generated)
  agentpost rotate <role>              hand over to a fresh session after this turn
                                       (automatic after repeated compaction; needs
                                       state/handoff/<role>-notes.md)
  agentpost role add|edit|remove|rename   maintain team.json interactively
  agentpost guide                      this manual

## Rules of the road

  - Never hand-edit ROLES.md or launchers — they are regenerated by `up`.
  - team.json is the only file you edit; session ids live in state/state.json.
  - Nothing deletes sessions or letters except `teardown`, and even that
    archives first.
  - Run `up`, `watchdog install` and notifiers on the HOST, never inside a
    sandboxed agent session (macOS blocks nested TLS there).
  - One session belongs to exactly one team. Reusing a session id in two
    team roots breaks isolation.

Full reference documentation: https://pypi.org/project/agentpost/
"""
