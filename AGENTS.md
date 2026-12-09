# agentpost maintainer notes

- Runtime code must stay Python 3.9-compatible and standard-library only.
- Verify changes with `pytest` from the repository root.
- The Devin adapter is the only production wake-up adapter in v0. Keep harness-specific behavior behind the `WakeAdapter` interface in `agentpost/adapters.py`.
- Do not weaken output-based delivery detection: Devin can print busy/transport failure text while exiting 0.
- Keep notification and watchdog operations idempotent. Lock files under `state/locks/` may remain on disk; correctness comes from `flock`, not file absence.
- `docs/founding-brief.md` and `open-agentpost.command` are local untracked files, not project documentation.
- Commit directly to `main` in small steps unless the user asks for another workflow.
