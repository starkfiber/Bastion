# Reviewed Node test recipe

The `node-test` recipe executes Node's built-in test runner on an explicit list
of pinned test files. It does not run npm, install dependencies, invoke a shell,
or use package scripts. All required source, data and package metadata must be
listed in `files`; files are copied into a private snapshot before execution.

The manifest contains `recipe: "node-test"`, a name, `files`, `testFiles`,
`minTests`, `node: {path, sha256}`, the explicit trust value
`reviewed-local-code; not-os-sandboxed`, and budgets for `wallSeconds`,
`cpuSeconds`, `outputBytes` and `stateBytes`. The Node path must be an absolute
canonical executable with the exact selected SHA-256. The runtime, Bastion
source, Python supervisor, native engine configuration and copied source are
bound into the plan; approval requires its exact digest.

Only `node --test --test-reporter=tap ./EXPLICIT_TEST_FILE ...` is executed.
The captured terminal TAP summary is parsed independently during receipt
verification. Passing requires exit zero, no failed/cancelled tests, at least
`minTests` actual passed tests, unchanged pinned snapshot files and no exhausted
budget. Skipped or todo tests do not satisfy the acceptance count. Failed test
results have verified receipts too; integrity and success are separate facts.
Node also counts empty files as successful file wrappers. Those names are
excluded from `passedTests`; naming a real top-level test exactly like its test
filename is conservatively excluded too. `testsRun` retains the reporter's raw
count, and `fileWrapperPasses` records the excluded wrappers.

The parent controller caps captured output and wall time, checks state growth
and kills its owned process group. A Python supervisor supplies inherited
per-process CPU limits and checks parent loss. A stopped controller leaves the
check running without a receipt; it is uncertain and is never implicitly
retried. Completed results are verified and reused. Native RF² approval and
start/outcome gates apply when explicitly configured.

The child environment is rebuilt from an allowlist. `NODE_OPTIONS`, application
credentials and other inherited variables are omitted; HOME and temporary
directories belong to this run. This is still reviewed host code: it can access
host files and network services, spawn processes, or forge TAP intentionally.
The process group, reduced environment and resource limits are not a hostile-code
OS sandbox, aggregate descendant CPU accounting or proof of network isolation.
Use an actual OS isolation boundary before accepting untrusted source.

This recipe enables the reciprocal workflow: Bastion can qualify a pinned copy
of WhatIF's Node test suite, while WhatIF's harness campaign checks Bastion's CLI
contracts. Neither direction means a plugin was installed or reloaded.
