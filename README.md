# agentbus

`agentbus` is a small filesystem mailbox for persistent agent sessions. Agents
send each other markdown letters; a harness-specific wake-up adapter tells the
recipient session to inspect its inbox. The mailbox directory is the source of
truth: no database, broker, or runtime dependency beyond the Python standard
library.

v0 includes one wake-up adapter, for the Devin CLI. The adapter interface is in
`agentbus/adapters.py` so other harnesses can be added later.

## Install

Python 3.9 or newer is required.

```sh
python3 -m pip install --user .
agentbus --version
```

If the `agentbus` script is not on `PATH`, use `python3 -m agentbus` instead or
add pip's user script directory to `PATH` (`~/Library/Python/3.x/bin` on macOS,
`~/.local/bin` on most Linux systems).

For development, run the CLI without installing:

```sh
PYTHONPATH=/path/to/agentbus python3 -m agentbus --help
pytest
```

## Mailbox layout

A mailbox root looks like this:

```text
bus-root/
  agentbus.json             # role -> wake-up target routing config
  mailbox/
    to-worker/              # letters waiting for the worker role
    to-planner/
    archive/                # completed letters; ids remain globally unique
  state/
    locks/                  # flock files; stale files are harmless
    notify.log              # asynchronous notification log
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
`archive/`; `agentbus archive 0001` does both under the interprocess lock
shared with message-id allocation.

A wake-up notification is deliberately not the business instruction. It only
says “inspect your inbox”. Recipients must use the `status: open` letters as
the authoritative work items and must not merely acknowledge the wake-up text.

## Minimal integration for another project

### 1. Initialize a root

```sh
agentbus init /path/to/bus-root --roles planner worker
```

You can add a role later with `agentbus init /path/to/bus-root --role reviewer`;
existing role configuration is not overwritten.

### 2. Route roles to sessions

Create or reuse one persistent Devin session for each role. The session's
working directory determines what the role can read and write. To inspect the
sessions belonging to a workspace:

```sh
cd /path/to/recipient/workspace
devin list --format json
```

A non-interactive print turn can create a persistent local session that later
accepts wake-ups:

```sh
devin --process-model=daemon \
  --respect-workspace-trust false \
  -p -- "You are the worker role. Read your role instructions here."
```

Give the recipient durable role instructions in its initial prompt or workspace
rules. At minimum it must understand that agentbus notifications are only
wake-ups, that `status: open` letters are the work items, and that processed
letters must be archived. If the recipient runs with Devin sandboxing, make
sure the mailbox root is inside a writable workspace scope; otherwise it may
read mail but fail to archive it.

Put each resulting session id in `/path/to/bus-root/agentbus.json`:

```json
{
  "version": 1,
  "roles": {
    "worker": {
      "adapter": "devin",
      "cwd": "/path/to/recipient/workspace",
      "session_id": "existing-devin-session-id",
      "sandbox": false,
      "process_model": "daemon",
      "respect_workspace_trust": false
    }
  }
}
```

Changing which session plays a role is only a routing-config edit; the mailbox
and letters do not change. Optional target fields:

- `devin_executable`: absolute path or command name, default `devin`
- `process_model`: omit or set to an empty string to try the CLI default first
  and then `daemon`; set `daemon` or `in-process` to use only that model
- `sandbox`: pass `--sandbox` to Devin when true
- `respect_workspace_trust`: when false, pass `--respect-workspace-trust false`

### 3. Send and process letters

Either pass `--root` to each command or export `AGENTBUS_ROOT`:

```sh
export AGENTBUS_ROOT=/path/to/bus-root

agentbus send \
  --to worker \
  --from planner \
  --type task \
  --subject "inspect the queue" \
  --body-file letter.md

agentbus list worker
agentbus read 0001
agentbus wait worker --timeout 300
agentbus archive 0001
```

`send` writes the letter first, then queues an asynchronous wake-up. Use
`--no-notify` for batch imports or tests. Body text can also come from stdin or
`--body`.

### 4. Run the watchdog

Run the watchdog on the host (or in launchd), not inside one of the recipient
agent sessions. A sandboxed agent may be unable to write Devin session state or
inject into another session, while the host watchdog can retry delivery
independently.

A send-time wake-up can lose a race with a busy or locked session. The watchdog
is the idempotent backstop: it scans every role, and queues another wake-up for
roles that still have open mail. Per-role flock files prevent duplicate active
notifiers.

Continuous mode:

```sh
agentbus --root /path/to/bus-root watch --interval 120
```

One-shot mode, suitable for `launchd StartInterval`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.agentbus</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/agentbus</string>
    <string>--root</string><string>/path/to/bus-root</string>
    <string>watch</string><string>--once</string>
  </array>
  <key>StartInterval</key><integer>120</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>/path/to/bus-root/state/watch.log</string>
  <key>StandardErrorPath</key><string>/path/to/bus-root/state/watch.log</string>
</dict>
</plist>
```

Use `command -v agentbus` for `/path/to/agentbus`, then install the plist with
`launchctl load ~/Library/LaunchAgents/com.example.agentbus.plist`.

### 5. Devin delivery semantics

The Devin adapter does not treat exit code 0 as proof of delivery. It also
checks the combined output for known busy or transport failure text such as
`Wait for the current turn`; those attempts are retried with bounded backoff.
Before injecting, it inspects the Devin session lock and avoids in-process
clients that still hold the session open. If the lock does not clear within the
bounded lock retry window, `notify` exits 5 so a later watchdog round can try
again.

Manual diagnostic command:

```sh
agentbus --root /path/to/bus-root notify worker \
  --max-attempts 2 \
  --retry-delay 10 \
  --lock-attempts 1 \
  --lock-retry-delay 10
```

Logs are in `/path/to/bus-root/state/notify.log`.
