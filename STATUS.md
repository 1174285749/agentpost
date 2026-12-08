# STATUS

Status date: 2026-12-08

## Acceptance conclusion

**PASS.** The v0 scope is complete, including formal local installation and a
real Devin-session end-to-end smoke of write-letter -> wake-up injection ->
recipient processing -> archive.

## Complete

- v0 Python package and `agentbus` CLI: `init`, `send`, `list`, `read`, `archive`, `wait`, `notify`, and `watch`.
- Filesystem mailbox convention, globally unique numeric letter ids, frontmatter parsing, archival, per-role routing configuration, atomic writes, and interprocess locking.
- Devin wake-up adapter behind a small adapter interface, including output-based false-success detection, transient retry, daemon fallback when no process model is configured, and Devin session-lock awareness.
- Nested Devin command environments are isolated from inherited `DEVIN_*` session variables so an agent invoking agentbus does not accidentally impose its own sandbox/model settings on wake-up commands.
- Asynchronous send-time notification plus an idempotent watchdog suitable for one-shot `launchd` execution or continuous operation.
- External-integration documentation in `README.md`, including recipient-session creation/location, role-prompt requirements, sandbox write-scope constraints, user-install `PATH` notes, and host-side watchdog placement.
- MIT license and maintainer notes in `AGENTS.md`.
- Private GitHub repository created and `main` pushed: https://github.com/1174285749/agentbus

## Verification performed

- `python3.11 -m pytest`: **23 passed in 0.46s**.
- Python 3.9.6 bytecode compilation of `agentbus/` and `tests/`: passed with `PYTHONPYCACHEPREFIX` redirected to a writable temporary directory.
- Formal user-site installation with Python 3.11: passed. Installed package is `agentbus 0.1.0`; executable is `/Users/jerome/Library/Python/3.11/bin/agentbus`; both that executable and `python3.11 -m agentbus` report `agentbus 0.1.0` outside the repository.
- Repository scan for reference-specific project terms: clean.
- Echo-stub filesystem smoke in a temporary directory:
  - initialized a test mailbox;
  - sent a letter;
  - asynchronous notification reached the stub;
  - `watch --once` saw the still-open letter and queued a second notification;
  - after `archive 0001`, a further watchdog scan queued no additional notification.

### Real Devin-session smoke

A self-contained smoke was run outside the outer agent sandbox in
`/tmp/agentbus-real-smoke.aGnnev` with an isolated temporary `HOME` and a
throwaway recipient session:

- recipient session: `aerial-whale`
- process model: daemon
- role: `worker`
- letter: `0001`
- token: `agentbus-real-smoke-1796744868-30793`

Observed chain:

1. The recipient initialization turn replied `AGENTBUS_RECIPIENT_READY` before any letter existed.
2. `agentbus send` wrote the letter and queued the wake-up.
3. The recipient session history contains the injected `[agentbus automatic notification]` prompt as a user message.
4. The recipient inspected `mailbox/to-worker`, read the `status: open` letter containing the unique token, wrote `PROCESSED agentbus-real-smoke-1796744868-30793` to the proof file, and successfully ran `agentbus ... archive 0001`.
5. The archived letter has `status: done`, and `agentbus list --status all` reports it as done.
6. The smoke script printed `REAL SMOKE PASSED`.

One harness artifact is recorded honestly: the smoke script stopped the
throwaway daemon immediately after validating the proof file, before the
recipient print response had fully finalized. `state/notify.log` therefore
contains a later `Operation canceled by user` line. Session history shows the
interruption happened **after** the recipient had already read the letter,
written the proof, and archived it; it is a test-cleanup artifact, not a
delivery or mailbox failure.

## Operational constraints discovered

- A nested Devin CLI cannot complete TLS verification inside the current outer macOS agent sandbox because access to the system trust service `com.apple.trustd.agent` is denied (`OSStatus -26276`). That is an outer-sandbox boundary, not an agentbus delivery failure. Real wake-up validation therefore has to run on the host or in an unsandboxed context.
- For the same reason, production watchdogs should be launchd/host processes rather than commands run inside a sandboxed recipient session.
- Lock inspection that depends on process inspection may degrade inside restrictive agent sandboxes, but works in the intended host/launchd deployment.

## Remaining limitations

- No acceptance blocker remains.
- Only the Devin adapter is implemented, intentionally. Other harness adapters are future work behind the existing interface.
- The Devin adapter currently waits for the recipient print turn to finish. If the recipient or daemon is externally interrupted after doing the work but before finalizing the response, the notifier can conservatively record failure; the watchdog/backstop design tolerates this by retrying only while open mail remains.

## Suggested next steps

1. Use `README.md` to create production recipient sessions and one real mailbox root.
2. Configure a one-shot host-side launchd watchdog with `StartInterval` around 120 seconds.
3. Inspect `state/notify.log` during the first live multi-session runs and tune retry counts/delays only if observed transport behavior requires it.
