# macOS queue scheduler

Bastion can register one explicitly reviewed launchd agent per project. The
agent starts a bounded queue worker at the selected interval. It dispatches only
references already approved and enqueued in that project; it does not approve
plans, invent work, call a planner, or publish artifacts.

Plan with `{intervalSeconds, maxJobs, maxWallSeconds}`. Intervals are 60–86400
seconds; each invocation handles at most 1–100 jobs and 1–3600 seconds, with its
wall budget strictly smaller than the interval. The queue's kernel lock also
excludes concurrent dispatchers. A used queue claim is never implicitly retried.

`plan` records the exact digest, canonical Python executable and SHA-256, every
Bastion Python module hash, project path, label and generated artifact hashes.
`apply(digest, install=False)` prepares exclusive private artifacts beneath
`.bastion/scheduler/<id>/`; it neither invokes launchd nor starts a worker.
`apply(digest, install=True)` verifies the same artifacts and current pins,
calls `/bin/launchctl bootstrap gui/<uid> <exact-plist>`, and records installation
only after `launchctl print` confirms the exact label, Python and runner path.
An existing different job is refused. No file is written to `~/Library`.

The generated runner uses isolated Python flags, verifies its interpreter and
the complete module set before importing Bastion, then calls the queue worker
with the reviewed limits. Source or interpreter updates require a new schedule
plan. RunAtLoad and KeepAlive are disabled; stdout and stderr go to `/dev/null`
to prevent unbounded scheduler logs. Queue state and receipts provide the
durable execution record; an early pin refusal creates no task outcome.

`inspect(digest)` verifies retained artifacts, reports current source identity
and queries the live job separately from the recorded installation state.
`uninstall(digest)` removes only the matching owned launchd label, verifies its
absence and preserves the plan, runner, plist and event records. Removing the
schedule does not reverse active or completed task effects.

This is a logged-in macOS user agent, not a system daemon or power manager. It
does not run while the Mac is asleep, wake the computer, promise execution at
an exact clock time, survive loss of the project/runtime path, or establish
physical power-loss durability. Launchd coalesces missed intervals. Login and
launchd registration lifetime follow macOS; persistent automatic registration
after logout or reboot is not supplied by storing a plist inside the project.
Reinstall explicitly after login if the agent is absent. Host code still has
host permissions. Command supervision is bounded to five seconds and 64 KiB
for each launchctl call; it is not an OS sandbox.
