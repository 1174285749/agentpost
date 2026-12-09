# STATUS

Status date: 2026-12-09 (v0.3.0)

## What v0.3.0 adds

`agentpost teardown` — one-command lane cleanup, the inverse of `up`. Also in
0.3.0: `doctor` now checks that the `agentpost` command resolves on PATH, and
`doctor --fix` repairs it by writing a shim into a directory already on PATH
(preferring `~/.local/bin`), so `pip install` users never edit shell profiles.

- Preflight report (open letters, current+retired sessions, both watchdog
  flavors, live lane processes) and refusal while open letters remain unless
  `--force`; `--dry-run` previews the full plan regardless.
- Stops the background watchdog, uninstalls the launchd watchdog, terminates
  lane processes (agentpost notifiers/watchers for the root, devin clients
  attached to lane sessions; SIGTERM then SIGKILL for stubborn ones).
- Deletes lane sessions with `devin rm --force`, including sessions retired
  by `reset`; "no session found" is idempotent success. Successfully deleted
  ids are blanked in state files (backups in `state/backups/`); ids whose
  deletion failed stay visible.
- Packs the root into `<parent>/<name>-teardown-<timestamp>.tar.gz` and only
  then removes the directory; archive failure keeps the directory in place.
  `--keep-sessions`, `--keep-dir`, `--no-archive`, `--archive-dir` adjust the
  shape; exit 1 lists exactly what failed.
- Works on v2 (`team.json`) and legacy v0 (`agentbus.json`) roots.

## Verification performed for v0.3.0

- `python3.11 -m pytest`: **115 passed** (23 teardown + 9 shim/PATH tests).
- Python 3.9.6 bytecode compilation of `agentpost/` and `tests/`: passed.
- CLI smoke in `/tmp/td-smoke`: dry-run preview, refusal with open letters
  (exit 2), real run after archiving the letter — session deletion hit the
  idempotent "no session found" path, tarball contained the full root
  including the state backup, directory removed.
- Real PATH repair on the maintainer host: `doctor` flagged the missing
  PATH entry, `doctor --fix` wrote `~/.local/bin/agentpost`, and
  `agentpost --version` then resolved directly.

## Earlier verification

The v0.2.0 feature set (team lifecycle):

Team lifecycle management on top of the v0 mailbox:

- `team.json` is the single user-edited source of truth (roles, duties, working
  directories, sandbox/permission flags). Session ids live in program-maintained
  `state/state.json`; `ROLES.md` and `launchers/<role>.command` are generated.
- `agentpost new` — interactive team questionnaire; writes only team.json.
- `agentpost up` — idempotent convergence: bootstrap-creates missing sessions
  (diffing `devin list` before/after the bootstrap turn), regenerates generated
  files, opens Terminal windows only for roles without one, starts the
  background watchdog. `--dry-run` previews, `--no-windows` skips windows.
- `agentpost down`, `status`, `open <role>`, `say <role>`, `reset <role>`
  (fresh session behind a generated handoff file).
- `agentpost role add|edit|remove|rename` — remove guards open letters behind
  `--reassign-to`; rename moves inbox + session routing.
- `agentpost doctor` — host prerequisite checks with concrete fixes.
- `agentpost watchdog install|uninstall|status` — launchd residency on macOS.
- `agentpost migrate` — converts a v0 `agentpost.json` root, keeping the legacy
  file in `state/backups/`; `up` auto-migrates legacy roots.
- Legacy v0 commands (`init`, `send`, `list`, `read`, `archive`, `wait`,
  `notify`, `watch`) work unchanged on both root formats.

## Verification performed

- `python3.11 -m pytest`: **81 passed**.
- Python 3.9.6 bytecode compilation of `agentpost/` and `tests/`: passed.
- CLI smoke in `/tmp/ab-smoke`: questionnaire-driven `new`, dry-run `up`,
  `say`/`list` roundtrip, `role rename` (inbox moved, letter `to:` rewritten),
  `watchdog status`, `doctor` — all as expected.
- Real Devin validation on the host (outside any agent sandbox):
  - `devin --process-model=daemon -p` bootstrap turn completed with rc=0;
  - the new session appeared in `devin list --format json` for that working
    directory, confirming the diff-based session discovery;
  - `devin list` JSON shape matches `parse_session_listing` assumptions
    (`id` key in a list of objects).
- `doctor` passes on the maintainer host, including Terminal automation.

### Real team smoke

A real `agentpost up --no-windows` against a two-role throwaway team in
`/tmp/ab-smoke` validated the full loop end to end: bootstrap turns created
two real sessions (`hypnotic-rainbow`, `foil-yogurt`), sessions were recorded
in `state/state.json`, launchers were generated, the watchdog spawned, a user
letter was injected into the lead session, and the recipient read the roster,
read the letter, attempted archiving, and — when blocked — honestly reported
the blocker instead of marking the letter done, exactly per protocol.

The smoke also surfaced two real behaviors, now reflected in the docs:

- A sandboxed role whose workspace does not contain the team root can read
  letters but cannot archive them. `up` now prints a warning for this layout,
  and the README recommends placing the team root inside the shared workspace.
- A session keeps its creation-time sandbox/daemon flags even if team.json is
  edited later; changing `sandbox`/`permission_mode`/`process_model` for an
  existing role requires `agentpost reset` to take effect.

Window opening via osascript was exercised only through `doctor`'s permission
check, not by opening real windows in the smoke.

## Earlier v0 verification

The v0 acceptance (filesystem mailbox semantics, output-based delivery
detection, real-session letter roundtrip) is unchanged and still stands; see
git history for the v0.1.0 STATUS text.

## Remaining limitations

- Not yet published to PyPI; install from a checkout for now.
- Terminal windows are macOS-only; other platforms get printed launcher paths.
- Only the Devin adapter is implemented, behind `agentpost/adapters.py`.
- `window_open` is a `ps`-based heuristic; a rare false positive means a
  window is not opened though none exists (recover with `agentpost open`).
- Parallel instances per role and topic-sticky routing are deliberately out
  of scope for v0.2.0.

## Suggested next steps

1. ~~Publish to PyPI~~ — done: 0.2.0 is on PyPI; publish 0.3.0 so `pipx install` includes teardown and the PATH repair.
2. Run one real multi-role team for a few days; tune retry/backoff only if
   `state/notify.log` shows the defaults are wrong.
3. Decide on the parallel-lane design (topic-sticky routing, per-role
   instance counts) as a separate spec.
