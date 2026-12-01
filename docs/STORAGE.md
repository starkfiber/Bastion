# Storage admission controls

Bastion preserves unique journals, source snapshots and receipts when storage is tight. New queue and overnight work uses a storage admission check instead of deleting that evidence to make room.

The default project ceiling is 1 GiB of logical `.bastion` file bytes and a 512 MiB filesystem free-space floor. `retention.status(runtime)` streams directory entries without loading evidence bodies. It refuses symlinks, hard-linked files, special files, excessive nesting and excessive file counts. The measurement includes database/WAL, logs and snapshots. It describes current usage; it is not an atomic filesystem snapshot.

`retention.plan(runtime, {"maxStateBytes": ..., "minFreeBytes": ...})` records a replacement policy without activating it. An operator reviews the returned plan and calls `retention.apply(runtime, planDigest)`. Policy drafts bind the project path, journal identity and previous active policy. Wrong digests, copied foreign plans and stale replacement plans are refused. Reapplying the same policy is idempotent. An operator may choose a larger ceiling or a different free-space floor within the supported range.

Workers call `retention.guard(runtime, reserve_bytes)` before new work. The reservation represents the owned operation's declared additional state bound; admission requires that bound to fit under the project ceiling while keeping the free-space floor. Task execution must also enforce its own output, wall-time and state budgets. A preflight measurement is not a kernel disk quota: concurrent programs can consume disk afterward. Multiple independent worker classes can pass preflight at the same time; callers must serialize or account for shared reservations if they need a global hard reservation guarantee.

This release does not compact journals, forget records or promise infinite retained history. At the ceiling it stops accepting new work and explains the limit. It does not install a periodic deletion job, delete unique evidence, copy private evidence to public GitHub, or claim that a cache prune preserves every possible external artifact. The existing disposable-cache pruning flow remains distinct from unique task evidence.

No archive/restore claim is made by these APIs. A safe portable archive needs a consistent database backup, immutable artifact closure, exclusive destination, independent hash verification and a restore test. Copying a live SQLite database file alone is insufficient. Those requirements are retained as a separate qualification gate rather than exposing an unqualified archive command.
