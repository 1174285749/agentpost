# agentpost

`agentpost` is a small filesystem mailbox for persistent agent sessions. Agents
send each other markdown letters; a harness-specific wake-up adapter tells the
recipient session to inspect its inbox. The mailbox directory is the source of
truth: no database, broker, or runtime dependency beyond the Python standard
library.

On top of the mailbox, `agentpost` manages a **team**: which roles exist, what
each role is for, and which agent session plays it. You edit one configuration
file; `agentpost up` converges reality to it — sessions, terminal windows, and
the watchdog — like `docker compose up` converges to `docker-compose.yml`.

v0/v1 included one wake-up adapter, for the Devin CLI. The adapter interface
is in `agentpost/adapters.py` so other harnesses can be added later.

## Install

Python 3.9 or newer is required, plus the Devin CLI (`devin`) logged in.

```sh
pipx install agentpost          # from PyPI; pipx puts the command in ~/.local/bin
# or, from a checkout:
python3 -m pip install --user /path/to/agentpost
```

pipx is the recommended installer because its bin directory is usually
already on `PATH`. If you install with plain `pip` and the `agentpost` script
ends up outside `PATH`, you do not have to edit shell profiles yourself:
`python3 -m agentpost doctor --fix` writes a small shim into a directory that
is already on `PATH` (preferring `~/.local/bin`). `python3 -m agentpost`
always works as a fallback.

Verify the host is ready:

```sh
agentpost doctor
```

`doctor` checks the Python version, the Devin CLI and its login, and Terminal
automation permission, printing a concrete fix for anything that fails.

For development, run the CLI without installing:

```sh
PYTHONPATH=/path/to/agentpost python3 -m agentpost --help
pytest
```

## Quick start

```sh
agentpost new ~/myteam      # questionnaire; at the end it offers to start the team
```

That is the whole quick start: the questionnaire ends with
"start the team now?", and answering yes creates the sessions, opens the
Terminal windows and starts the watchdog in one go. (`agentpost new --no-start`
writes only `team.json`; `agentpost up` converges later.)

Sandboxed roles can only write inside their own workspace, and archiving
letters is a write — so when the team root is outside a role's workspace,
`up` automatically grants `Write(<root>/**)` in that workspace's devin config
(merging into `permissions.allow`, backing the file up first, never removing
anything you wrote). You can still pick a team root inside the roles' shared
working directory to skip even that.

`up` converges reality to `team.json`:

1. creates declared git worktrees (see below) and grants missing write scopes;
2. creates one persistent Devin session per role that lacks one — the first
   message each session sees explains the mailbox protocol and its duty;
3. generates `ROLES.md` (the roster every role re-reads on wake-up) and a
   `launchers/<role>.command` script per role;
4. opens a Terminal window per role (macOS; skipped with `--no-windows`);
5. starts the background watchdog, which re-notifies roles that still have
   open mail.

Use `agentpost up --dry-run` to preview actions without executing them;
`up` is idempotent, so rerun it any time the config changes.

From then on you can simply talk in any role's window. Roles also talk to
each other: a letter written with `agentpost send` wakes the recipient, who
processes it and archives it — no human relay needed.

Everyday commands:

```sh
agentpost status            # sessions, windows, open letters, watchdog state
agentpost say coder "please look at the queue"   # letter from you, archived history
agentpost open coder        # open just one role's window
agentpost down              # stop the watchdog; sessions and letters are kept
agentpost up                # resume everything later
```

## Maintenance: roles change, config stays single-source

You only ever edit `team.json` — by hand or through the interactive commands.
Session ids live in `state/state.json` and are maintained by the program;
`ROLES.md` and launchers are generated. Never hand-edit generated files.

| change | how | what `up` does |
|---|---|---|
| add a role | `agentpost role add` (or edit team.json) | creates its session and window |
| change a duty | `agentpost role edit coder` | regenerates `ROLES.md`; roles re-read it on every wake-up, no rebuild needed |
| change sandbox/permissions/model | edit team.json, then `agentpost reset <role>` | a session keeps its creation-time sandbox/daemon flags, so the session must be replaced |
| change working directory | edit team.json | sessions are tied to their directory; use `reset` for a clean rebuild |
| remove a role | `agentpost role remove coder` | refuses while open letters exist; `--reassign-to planner` hands them over |
| rename a role | `agentpost role rename coder dev` | moves the inbox and session routing, history kept |
| replace a broken/bloated session | `agentpost reset coder` | new session reads `state/handoff/coder.md` plus open letters first; old session is kept, not deleted |
| upgrade agentpost | `pipx upgrade agentpost` | the next `up` migrates state formats if needed, with backups in `state/backups/` |

Safety rules: nothing deletes sessions or letters automatically; every
config/state rewrite leaves a backup in `state/backups/`.

## Long sessions: automatic rotation after repeated compaction

Every context compaction drops detail, so a role that keeps working in one
session slowly gets worse. agentpost replaces such a session with a fresh one
and keeps the handoff cheap enough to do at any time:

- **Notes stay current.** The bootstrap message and `ROLES.md` tell every role
  to keep `state/handoff/<role>-notes.md` up to date after each handled
  letter, commit or PR, and decision, while its context is still complete.
- **Compactions are counted and kept.** `up` registers a Devin
  `PostCompaction` hook in each role's `<cwd>/.devin/config.local.json`
  (appended, existing content kept, a backup made). The hook runs
  `agentpost compacted`, which counts compactions per role session in
  `state/compactions.json` and appends each compaction summary (including the
  path of the full conversation history) to
  `state/handoff/<role>-compactions.md`.
- **At the threshold the role is asked to rotate.** When a session reaches
  `rotate_after_compactions` (default 2; per role or in `defaults`; `0` turns
  rotation off), the role gets a letter: reach a safe point, bring the notes
  up to date, archive the letter and run `agentpost rotate <role>`. Letters
  are only read between turns, so a `PostToolUse` hook (`agentpost nudge`)
  also injects the request into a long-running turn, at most every ten
  minutes; once rotation is queued the reminder says to end the turn now.
  Without a pending handoff the hook is a shell glob test and never starts
  agentpost. Hooks are read when a turn starts, so a turn already running
  when `up` adds them does not see them. A sandboxed role whose
  shell may not write the team root creates `state/rotate-requests/<role>`
  with its file tool instead.
- **Two compactions later it is rotated anyway**, using whatever notes exist.

Rotation itself always runs on the host: `rotate` records the request and
starts the executor directly, or leaves it to the watchdog when called from a
sandbox. The executor waits until the old session's turn has ended, defers
notifications meanwhile, archives the rotation letter, creates the new session
(it reads the notes, the compaction summaries, the generated handoff and open
letters first), closes any client still attached to the old session (only the
client processes end), reopens the role's window for the new session if one
was open, and wakes it through a kickoff letter: an instruction to read the
handoff notes and continue the open work. The letter guarantees the wake-up
even when no other mail is open, and the watchdog keeps retrying until it is
archived. The executor's log is `state/rotate.log`. The old session's history
is kept, not deleted; `reset` remains the manual way to replace a session.

Roles are also told to run independent pieces of work in parallel with
background subagents. Inside a notification turn the turn simply lasts until
those subagents finish — which can be never, since each completion resumes the
turn. Two layers end such a turn. The gentle one first: once the rotation
request is thirty minutes old and interrupting is justified — the handoff
notes are ready, or the rotation was already forced — the `PostToolUse` hook
answers with a Claude-format `continue: false`, which cancels the turn at the
next tool boundary; running subagents park with their state intact. The
interrupted work is not lost: it lives in worktrees, commits and the handoff
notes the successor starts from. The hard fallback uses the daemon's client
lifecycle: the executor reads the daemon-hosted session status through Devin's
ACP interface and, once the rotation has been pending an hour, closes every
lane client attached to the old session. The daemon releases the turn when its
last client disconnects. ACP `session/cancel` is scoped to the client that
started the prompt, so a separate agentpost process cannot use it as an
administrative cancel. A legacy in-process print client can still be
identified through its parent process and terminated safely. Foreign
interactive ACP hosts — notably Devin Desktop's shared process — are never
killed, because they may host unrelated sessions; if one has captured a role
session exclusively, the executor reports the blockage and waits instead of
pretending it can safely interrupt it.

## Finishing a team: teardown

When a lane is done — the project shipped, the experiment is over — one
command cleans up everything `up` created:

```sh
agentpost teardown --dry-run     # preview: open letters, sessions, processes, planned steps
agentpost teardown               # the real thing
```

`teardown` gathers the facts first, then refuses to run while open letters
remain (process or reassign them, or pass `--force` to archive them as-is).
In execution it:

1. stops the background watchdog and uninstalls the launchd watchdog;
2. terminates lane processes — agentpost notifiers/watchers for this root
   and devin clients attached to the lane's sessions (SIGTERM, then SIGKILL
   for stubborn ones);
3. deletes the lane's Devin sessions with `devin rm --force`, including
   sessions retired by earlier `reset`s; "no session found" counts as done,
   so rerunning teardown is safe;
4. blanks the deleted session ids in the state files (backups in
   `state/backups/`), so the archive and any surviving directory tell the
   truth;
5. packs the whole root into `<parent>/<root-name>-teardown-<timestamp>.tar.gz`;
6. removes the root directory — but only if the archive succeeded.

Flags: `--keep-sessions` skips step 3, `--keep-dir` skips step 6,
`--no-archive` skips step 5 (the letters are then lost with the directory),
`--archive-dir DIR` chooses where the tarball goes. Exit code is 1 when any
step failed; the output lists exactly what did not get cleaned up.

`teardown` works on both v2 (`team.json`) and legacy v0 (`agentbus.json`)
roots. Terminal windows whose devin process was killed stay open with a dead
shell — close them yourself; matching windows to lane sessions is too fragile
to automate safely.

If you run lanes continuously, an alternative to creating and tearing down
directories is a fixed set of lane directories: archive the old letters out
of a finished lane, edit the duties in `team.json`, `agentpost reset` each
role, and send the first letter of the next round.

## team.json

```json
{
  "version": 2,
  "team": "myteam",
  "defaults": { "sandbox": true },
  "roles": {
    "planner":  { "cwd": "~/proj", "duty": "talk to the user, split work, verify results" },
    "coder":    { "cwd": "~/proj", "duty": "implement what planner assigns, reply when done" },
    "reviewer": { "cwd": "~/proj", "duty_file": "duties/reviewer.md", "sandbox": false }
  }
}
```

- `cwd` is required per role: the session's working directory, which decides
  what the role can read and write.
- `duty` is one or two sentences inline; `duty_file` (relative to the team
  root) is for longer texts. Use exactly one of them.
- Optional per-role or in `defaults`: `sandbox` (default true),
  `permission_mode`, `process_model` (unset: session creation, wake-ups and
  interactive windows all use the shared daemon),
  `respect_workspace_trust` (default false), `model`, `devin_executable`,
  `harness` (default `devin`).
- Optional per-role `worktree`: declarative git worktree creation. `cwd` is
  the worktree path; the spec says how to create it when missing:

  ```json
  "dev": {
    "cwd": "~/myProject/wt-mylane",
    "sandbox": false,
    "worktree": {
      "repo": "~/myProject/AuditCore",
      "branch": "lane/mylane",
      "base": "origin/master",
      "links": [".venv_audit", "frontend/node_modules"]
    }
  }
  ```

  `up` runs `git worktree add` (reusing the branch if it already exists) and
  symlinks each `links` entry — relative paths inside the repo — back into the
  source repo, so heavy ignored directories (virtualenvs, node_modules) are
  shared instead of rebuilt. Existing directories are never touched.
  `teardown` reports surviving worktrees with the exact removal command.

## Presets: parameterized team templates

`agentpost new --preset <dir-or-name>` starts a team from a preset directory:
a `preset.json` manifest plus template files. The manifest declares variables
to ask for, files to scaffold with `{{variable}}` substitution, the team's
roles (optionally with the worktree question), and opening letters sent once
the team is up. Everything product- or simulation-specific lives in the preset
— agentpost itself stays generic. Preset names resolve in
`~/.config/agentpost/presets/<name>/`, or pass a directory path directly.

## Mailbox layout

```text
myteam/
  team.json               # the only file you edit
  ROLES.md                # generated roster; roles re-read it on wake-up
  launchers/<role>.command
  mailbox/
    to-<role>/            # letters waiting for that role
    archive/              # completed letters; ids remain globally unique
  state/
    state.json            # which session plays which role (program-maintained)
    locks/                # flock files; stale files are harmless
    notify.log            # asynchronous notification log
    watchdog.pid|log
    backups/              # config/state backups
    handoff/<role>.md     # generated by `agentpost reset` / rotation
    handoff/<role>-notes.md        # kept current by the role itself
    handoff/<role>-compactions.md  # compaction summaries of the current session
    compactions.json      # compaction count per role session
    rotate-requests/<role>  # pending rotation, picked up by the watchdog
    rotate-due/<role>     # handoff due: drives the mid-turn reminder
    rotate.log            # rotation executor log
```

Letters are markdown files with one-line frontmatter:

```markdown
---
id: 0001
to: worker
from: planner
type: task
status: open
date: 2026-12-08
subject: inspect the queue
---

Business instructions for the recipient go here.
```

Message ids are zero-padded, numeric, and unique across all inboxes and the
archive. `status: open` means the recipient still owes work. After the work is
actually handled, the recipient marks the letter `done` and moves it to
`archive/`; `agentpost archive 0001` does both under the interprocess lock
shared with message-id allocation.

A wake-up notification is deliberately not the business instruction. It only
says "inspect your inbox". Recipients must use the `status: open` letters as
the authoritative work items and must not merely acknowledge the wake-up text.

## Sending letters directly

Agents use these commands; you can too:

```sh
export AGENTPOST_ROOT=~/myteam     # or pass --root to each command

agentpost send --to worker --from planner --type task \
  --subject "inspect the queue" --body-file letter.md
agentpost list worker              # open letters; --status all for everything
agentpost read 0001
agentpost archive 0001
agentpost wait worker --timeout 300
```

`send` writes the letter first, then queues an asynchronous wake-up. Use
`--no-notify` for batch imports or tests. Body text can also come from stdin
or `--body`. Root resolution: `--root`, else `AGENTPOST_ROOT`, else the nearest
parent directory containing `team.json` or `agentbus.json`.

## The watchdog

A send-time wake-up can lose a race with a busy session. The watchdog is the
idempotent backstop: it scans every role, and queues another wake-up for roles
that still have open mail. Per-role flock files prevent duplicate active
notifiers.

Two ways to run it — both on the host, never inside an agent session:

- **default**: `agentpost up` starts a background process, `agentpost down`
  stops it. Simple, but it does not survive logout or reboot.
- **resident**: `agentpost watchdog install` registers a launchd job on macOS
  (`StartInterval` 120s, `RunAtLoad`), surviving reboots. Remove it with
  `agentpost watchdog uninstall`; check with `agentpost watchdog status`.

Manual diagnostics:

```sh
agentpost notify worker --max-attempts 2 --retry-delay 10 --lock-attempts 1 --lock-retry-delay 10
```

Logs are in `state/notify.log` and `state/watchdog.log`.

## Devin delivery semantics

The Devin adapter does not treat exit code 0 as proof of delivery. It also
checks the combined output for known busy or transport failure text such as
`Wait for the current turn`; those attempts are retried with bounded backoff.
Before injecting, it inspects the Devin session lock and avoids external
in-process clients that still hold the session open; the shared daemon's own
lock is not exclusive and does not block delivery. If an exclusive lock does
not clear within the bounded lock retry window, `notify` exits 5 so a later
watchdog round can try again.

Windows must be opened in daemon mode (`--process-model=daemon`, which the
generated launchers use): only then can other processes append messages to the
same session while you chat in it. A window opened in plain in-process mode
holds the session lock and blocks wake-ups. Wake-ups and session creation use
the same daemon model by default, so an open lane window no longer makes
delivery impossible.

## Migrating a v0 root

In a directory with a legacy `agentbus.json`, run `agentpost migrate` (or just
`agentpost up`, which offers migration automatically). Roles and sessions move
into `team.json`/`state/state.json`; the legacy file is kept in
`state/backups/`. Letters, archive, and logs are untouched. The legacy
commands `init`, `send`, `list`, `read`, `archive`, `wait`, `notify`, `watch`
keep working on both formats.

## Operational constraints

- Nested Devin CLI calls cannot complete TLS verification inside restrictive
  macOS agent sandboxes (`OSStatus -26276` against the system trust service).
  Run watchdogs and `agentpost up` on the host, not inside a sandboxed session.
- Terminal windows are opened via osascript on macOS. On other platforms `up`
  prints the launcher paths for you to run manually.
- Only the Devin adapter is implemented, intentionally. Other harness adapters
  are future work behind the existing interface.
- The Devin adapter waits for the recipient print turn to finish. If the
  recipient or daemon is externally interrupted after doing the work but
  before finalizing the response, the notifier can conservatively record
  failure; the watchdog tolerates this by retrying only while open mail
  remains.
