# STATUS

Status date: 2026-12-09 (v0.2.0)

## What v0.2.0 adds

Team lifecycle management on top of the v0 mailbox:

- `team.json` is the single user-edited source of truth (roles, duties, working
  directories, sandbox/permission flags). Session ids live in program-maintained
  `state/state.json`; `ROLES.md` and `launchers/<role>.command` are generated.
- `agentbus new` — interactive team questionnaire; writes only team.json.
- `agentbus up` — idempotent convergence: bootstrap-creates missing sessions
  (diffing `devin list` before/after the bootstrap turn), regenerates generated
  files, opens Terminal windows only for roles without one, starts the
  background watchdog. `--dry-run` previews, `--no-windows` skips windows.
- `agentbus down`, `status`, `open <role>`, `say <role>`, `reset <role>`
  (fresh session behind a generated handoff file).
- `agentbus role add|edit|remove|rename` — remove guards open letters behind
  `--reassign-to`; rename moves inbox + session routing.
- `agentbus doctor` — host prerequisite checks with concrete fixes.
- `agentbus watchdog install|uninstall|status` — launchd residency on macOS.
- `agentbus migrate` — converts a v0 `agentbus.json` root, keeping the legacy
  file in `state/backups/`; `up` auto-migrates legacy roots.
- Legacy v0 commands (`init`, `send`, `list`, `read`, `archive`, `wait`,
  `notify`, `watch`) work unchanged on both root formats.

## Verification performed

- `python3.11 -m pytest`: **81 passed**.
- Python 3.9.6 bytecode compilation of `agentbus/` and `tests/`: passed.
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

A real `agentbus up --no-windows` against a two-role throwaway team in
`/tmp/ab-smoke` was run to validate bootstrap prompting, session recording,
launcher generation, and watchdog spawning end to end. Window opening via
osascript was exercised only through `doctor`'s permission check, not by
opening real windows in the smoke.

## Earlier v0 verification

The v0 acceptance (filesystem mailbox semantics, output-based delivery
detection, real-session letter roundtrip) is unchanged and still stands; see
git history for the v0.1.0 STATUS text.

## Remaining limitations

- Not yet published to PyPI; install from a checkout for now.
- Terminal windows are macOS-only; other platforms get printed launcher paths.
- Only the Devin adapter is implemented, behind `agentbus/adapters.py`.
- `window_open` is a `ps`-based heuristic; a rare false positive means a
  window is not opened though none exists (recover with `agentbus open`).
- Parallel instances per role and topic-sticky routing are deliberately out
  of scope for v0.2.0.

## Suggested next steps

1. Publish 0.2.0 to PyPI so users can `pipx install agentbus`.
2. Run one real multi-role team for a few days; tune retry/backoff only if
   `state/notify.log` shows the defaults are wrong.
3. Decide on the parallel-lane design (topic-sticky routing, per-role
   instance counts) as a separate spec.
