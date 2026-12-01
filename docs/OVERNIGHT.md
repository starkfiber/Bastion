# Bounded goal implementation

`overnight` connects a real Codex CLI invocation to immutable acceptance tests.
An operator approves an exact source/goal/executable manifest. Every epoch uses a
fresh Codex session and a disposable source copy. A failed acceptance gate may
feed one further fresh session, within the approved epoch, output, state and wall limits.
Passing creates a receipt and retained candidate; it does not overwrite the
original source or deploy anything.

The generated implementation is executed with host permissions. Approving this
manifest authorizes the fixed acceptance recipe over newly generated editable
source; it does not mean that source was individually reviewed. Codex receives
`--sandbox workspace-write`, `--ignore-user-config`, `--ephemeral` and no approval
bypass. Actual OS isolation depends on the selected CLI and host. This driver is
not a hostile-code sandbox. Inference calls can incur provider usage; wall,
output and session counts do not bound the CLI’s internal model-request count,
tokens or dollar spend. Receipts report providerSessions; modelCalls remains
unknown.

The manifest fields are:

```json
{
  "goal": "Implement add(a,b), preserving the reviewed test contract",
  "files": ["app.py", "test_app.py"],
  "editableFiles": ["app.py"],
  "acceptance": {
    "recipe": "python-unittest",
    "name": "Addition acceptance",
    "files": ["app.py", "test_app.py"],
    "testModules": ["test_app"],
    "minTests": 1,
    "trust": "reviewed-local-code; not-os-sandboxed",
    "budgets": {
      "wallSeconds": 30,
      "cpuSeconds": 10,
      "outputBytes": 65536,
      "stateBytes": 67108864
    }
  },
  "codex": {"path": "/absolute/canonical/codex", "sha256": "EXACT_EXECUTABLE_SHA256"},
  "budgets": {"maxEpochs": 2, "maxWallSeconds": 300, "maxOutputBytes": 262144, "maxStateBytes": 67108864},
  "trust": "generated-local-code; host-permissions; not-os-sandboxed"
}
```

`node-test` acceptance is also routed through the reviewed Node recipe. All
acceptance files must match the pinned file set; test modules/files must be
immutable. Only predeclared editable files may change. No new output source files
are accepted. To build a new application, provide initial placeholder source
files and reviewed acceptance tests. The fixed driver does not install packages.

Use `overnight plan MANIFEST`, inspect the goal/digest and disclosed effects,
then `overnight approve ID DIGEST` and `overnight run ID DIGEST` in that project.
`overnight report ID` verifies retained evidence. Original inputs are checked
again before execution. The candidate lives inside the project's private
`.bastion/overnight/ID/epoch-NN/workspace`; preserve the enclosing evidence when
reviewing or promoting it.

Cancellation records a durable stop request without acquiring the running goal's
execution lock. Active provider supervision polls it and stops the owned process
group. The resulting provider attempt remains uncertain and cannot be retried
implicitly. Cancellation before a provider starts produces a known failed
no-call outcome. Tests that are already running finish under their own bounded
supervisor; the stop is checked before the next epoch. Cancellation does not
reverse external effects. Process groups cannot contain deliberately escaped
host processes.

The parent-loss supervisor kills its group if the controlling process vanishes.
A later `run` finding a running goal records uncertainty and refuses a new call.
There is no silent provider retry after interruption. Creating a new goal is an
explicit new approval, not automatic reconciliation. Completed verified results
can be reused. Queue workers can dispatch an already approved goal with the same
exact digest.

Evidence includes each retained prompt, provider output, fixed command,
acceptance receipt reference, source hashes and epoch checkpoint. Output counts
include provider output and acceptance logs. The explicit goal state budget covers retained copies, provider logs and QA
state. It is reserved against the project ceiling before approval/start and
polled during provider execution; this is detection and refusal, not a filesystem
quota. Project storage admission limits apply before approval, execution and each
epoch. Unique evidence is retained on failure. Fixture-provider unit tests prove
controller behavior; only an actual provider run qualifies live inference.
