# agentpost maintainer notes

- Runtime code must stay Python 3.9-compatible and standard-library only.
- Verify changes with `pytest` from the repository root.
- The Devin adapter is the only production wake-up adapter in v0. Keep harness-specific behavior behind the `WakeAdapter` interface in `agentpost/adapters.py`.
- Do not weaken output-based delivery detection: Devin can print busy/transport failure text while exiting 0.
- Keep notification and watchdog operations idempotent. Lock files under `state/locks/` may remain on disk; correctness comes from `flock`, not file absence.
- `docs/founding-brief.md` and `open-agentpost.command` are local untracked files, not project documentation.
- Commit directly to `main` in small steps unless the user asks for another workflow.
- Version lives only in `agentpost/__init__.py` (`__version__`); pyproject reads it dynamically. Never write the version into pyproject.toml by hand.
- Installing on this machine: python3.11 can `pip install --user .` directly, but the CLT python3.9's pip (21.x) cannot parse modern pyproject metadata and produces a broken `UNKNOWN-0.0.0` install. Build the wheel first (`python3.11 -m pip wheel -w dist .`) and install the wheel file with `/usr/bin/python3 -m pip install --user dist/agentpost-<v>-py3-none-any.whl`.
- Do not install a new agentpost version on this machine while any team/simulation lane is running. Validate from source or in an isolated environment; install only after the lane is finished or the user explicitly approves. If emergency behavior is needed mid-lane, prefer lane-local configuration or explicitly scoped process repair over changing the machine-wide command.
