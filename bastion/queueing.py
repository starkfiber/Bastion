"""Bounded durable dispatch for already approved local jobs.

Kernel locks prove ownership. An elapsed lease never authorizes retrying code.
"""
import json
import math
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import threading
import time

from .core import BastionError, canonical, digest, identifier
from .store import runtime_digest


TERMINAL = ('complete', 'failed', 'cancelled', 'uncertain', 'expired')


def _ensure(runtime):
    with runtime.store.connect(write=True) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS worker_queue(
          id TEXT PRIMARY KEY, specification TEXT NOT NULL, digest TEXT NOT NULL,
          state TEXT NOT NULL, created REAL NOT NULL, started REAL, finished REAL,
          owner TEXT, lease_until REAL, result TEXT, error TEXT)''')


def _row(runtime, identity):
    identifier(identity)
    _ensure(runtime)
    with runtime.store.connect() as db:
        row = db.execute('SELECT * FROM worker_queue WHERE id=?', (identity,)).fetchone()
    if not row:
        raise BastionError('queue entry not found')
    value = json.loads(row['specification'])
    if digest(value) != row['digest'] or value['workspace'] != str(runtime.store.workspace):
        raise BastionError('queue specification identity mismatch')
    return row, value


def _view(row, value):
    return {'queue': row['id'], 'digest': row['digest'], 'state': row['state'],
            'specification': value, 'createdAtUnix': row['created'],
            'startedAtUnix': row['started'], 'finishedAtUnix': row['finished'],
            'leaseUntilUnix': row['lease_until'],
            'result': json.loads(row['result']) if row['result'] else None,
            'error': row['error']}


def _target(runtime, kind, identity, claimed, live=False):
    if kind == 'check':
        from . import tasking
        return tasking.bound(runtime, identity, claimed, live=live)
    if kind == 'mission':
        from . import missions
        return missions.bound(runtime, identity, claimed)
    if kind == 'overnight':
        from . import overnight
        return overnight._bound(runtime, identity, claimed, live=live)
    raise BastionError('queue supports approved mission, check or overnight references')


def enqueue(runtime, kind, identity, claimed, not_before=None, deadline=None):
    """Persist a reference; never approve its contents or reset a previous attempt."""
    from .retention import guard
    guard(runtime)
    identifier(identity)
    item = _target(runtime, kind, identity, claimed, live=True)
    approved = item.get('approved') == claimed
    allowed = ('approved', 'passed') if kind in ('check', 'overnight') else ('approved', 'complete')
    if not approved or item['state'] not in allowed:
        raise BastionError('queue requires an already approved ready or completed job')
    entry = digest({'workspace': str(runtime.store.workspace), 'kind': kind,
                    'target': identity, 'planDigest': claimed})
    _ensure(runtime)
    # Re-enqueue is idempotent even after restart; it cannot change the schedule.
    with runtime.store.connect() as db:
        old = db.execute('SELECT id FROM worker_queue WHERE id=?', (entry,)).fetchone()
    if old:
        row, value = _row(runtime, entry)
        if ((not_before is not None and not_before != value['notBefore']) or
                (deadline is not None and deadline != value['deadline'])):
            raise BastionError('queue schedule already retained; cannot replace it')
        return dict(_view(row, value), reused=True)
    now = time.time()
    target_plan = item['plan']
    lower = target_plan['notBefore'] if kind == 'mission' else 0
    upper = target_plan['deadline'] if kind == 'mission' else now + 86400
    start = lower if not_before is None else not_before
    end = upper if deadline is None else deadline
    for value in (start, end):
        if type(value) not in (int, float) or not math.isfinite(value):
            raise BastionError('queue times must be finite Unix seconds')
    if not lower <= start < end <= upper or not now < end <= now + 86400:
        raise BastionError('queue schedule must narrow the approved deadline within 24 hours')
    value = {'schema': 'bastion.queue-entry.v1', 'kind': kind, 'target': identity,
             'planDigest': claimed, 'workspace': str(runtime.store.workspace),
             'runtimeDigest': runtime_digest(), 'notBefore': start, 'deadline': end,
             'recovery': 'no implicit retry after a claimed dispatch; adopt verified receipts only'}
    sha = digest(value)
    with runtime.store.connect(write=True) as db:
        # Check again inside the write transaction to make simultaneous enqueues atomic.
        old = db.execute('SELECT * FROM worker_queue WHERE id=?', (entry,)).fetchone()
        if old:
            prior = json.loads(old['specification'])
            if digest(prior) != old['digest']:
                raise BastionError('queue specification identity mismatch')
            if ((not_before is not None and not_before != prior['notBefore']) or
                    (deadline is not None and deadline != prior['deadline'])):
                raise BastionError('queue schedule already retained; cannot replace it')
            return dict(_view(old, prior), reused=True)
        if db.execute('SELECT COUNT(*) FROM worker_queue').fetchone()[0] >= 1000:
            raise BastionError('queue retention limit reached; preserve and rotate the project')
        db.execute("INSERT INTO worker_queue(id,specification,digest,state,created) VALUES(?,?,?,'pending',?)",
                   (entry, canonical(value), sha, now))
        runtime.store.event(db, entry, 'queue-enqueued', {'digest': sha, 'kind': kind, 'target': identity})
    row, value = _row(runtime, entry)
    return dict(_view(row, value), reused=False)


def status(runtime, identity=None, limit=50):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise BastionError('queue status limit must be 1..100')
    _ensure(runtime)
    if identity is not None:
        row, value = _row(runtime, identity)
        return _view(row, value)
    with runtime.store.connect() as db:
        counts = {r['state']: r['n'] for r in db.execute('SELECT state,COUNT(*) AS n FROM worker_queue GROUP BY state')}
        entries = [r['id'] for r in db.execute('SELECT id FROM worker_queue ORDER BY created,id LIMIT ?', (limit,))]
    return {'schema': 'bastion.queue-status.v1', 'stateCounts': counts,
            'entries': [status(runtime, identity) for identity in entries],
            'hasMore': sum(counts.values()) > len(entries),
            'scope': 'local approved jobs; lease expiry does not authorize execution'}


def _finish(runtime, identity, state, result=None, error=None):
    with runtime.store.connect(write=True) as db:
        row = db.execute('SELECT state FROM worker_queue WHERE id=?', (identity,)).fetchone()
        if row['state'] in ('cancel-requested', 'cancelled'):
            state = 'cancelled'
            error = 'operator cancellation; inspect retained target evidence for effects'
        db.execute('UPDATE worker_queue SET state=?,finished=?,result=?,error=?,owner=NULL,lease_until=NULL WHERE id=?',
                   (state, time.time(), canonical(result) if result is not None else None, error, identity))
        runtime.store.event(db, identity, 'queue-' + state, {'result': result, 'error': error, 'implicitRetry': False})


def _observed(runtime, value):
    """Only receipt verification can turn a completed target into queue success."""
    if value['kind'] == 'check':
        from . import tasking
        item = tasking.inspect(runtime, value['target'])
        if item['state'] in ('passed', 'failed'):
            receipt = tasking.verify(runtime, value['target'])
            return ('complete' if receipt['passed'] else 'failed'), {
                'receiptDigest': receipt['receiptDigest'], 'passed': receipt['passed']}
    elif value['kind'] == 'overnight':
        from . import overnight
        item = overnight.inspect(runtime, value['target'])
        if item['state'] in ('passed', 'failed'):
            receipt = overnight.report(runtime, value['target'])
            return ('complete' if receipt['passed'] else 'failed'), {
                'receiptDigest': receipt['receiptDigest'], 'passed': receipt['passed'],
                'candidate': receipt['receipt']['candidate']}
    else:
        from . import missions
        item = missions.inspect(runtime, value['target'])
        if item['state'] == 'complete':
            # missions.work complete path verifies each retained job, without rerunning it.
            verified = missions.work(runtime, value['target'], value['planDigest'])
            return 'complete', {'mission': value['target'], 'receipts': [r['receipt'] for r in verified['jobs']]}
        if item['state'] == 'cancelled':
            return 'cancelled', {'mission': value['target'], 'externalEffectsReversed': False}
    return None


def cancel(runtime, identity, claimed, reason):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise BastionError('queue cancellation requires a bounded operator reason')
    row, value = _row(runtime, identity)
    if row['digest'] != claimed:
        raise BastionError('queue cancellation digest mismatch')
    with runtime.store.connect(write=True) as db:
        current = db.execute('SELECT state FROM worker_queue WHERE id=?', (identity,)).fetchone()['state']
        state = current if current in TERMINAL else 'cancelled' if current == 'pending' else 'cancel-requested'
        if current not in TERMINAL:
            db.execute('UPDATE worker_queue SET state=?,error=?,finished=? WHERE id=?',
                       (state, reason, time.time() if state == 'cancelled' else None, identity))
            runtime.store.event(db, identity, 'queue-' + state, {'reason': reason, 'implicitRetry': False})
    if state == 'cancel-requested' and value['kind'] == 'mission':
        from . import missions
        target = missions.inspect(runtime, value['target'])
        if target['state'] not in ('complete', 'cancelled'):
            missions.cancel(runtime, value['target'], value['planDigest'], reason)
    if state == 'cancel-requested' and value['kind'] == 'overnight':
        from . import overnight
        target = overnight.inspect(runtime, value['target'])
        if target['state'] not in ('passed', 'failed', 'cancelled', 'uncertain'):
            overnight.cancel(runtime, value['target'], value['planDigest'], reason)
    return status(runtime, identity)


def reconcile(runtime, identity, claimed):
    """Adopt an already verified receipt; never reset uncertain jobs to pending."""
    with runtime.store.execution_lock('queue-worker'):
        row, value = _row(runtime, identity)
        if claimed != row['digest']:
            raise BastionError('queue reconciliation digest mismatch')
        if row['state'] not in ('running', 'uncertain'):
            raise BastionError('queue reconciliation requires an uncertain dispatch')
        observed = _observed(runtime, value)
        if not observed:
            raise BastionError('no verified outcome; approve a replacement job instead of retrying code')
        _finish(runtime, identity, observed[0], observed[1])
    return status(runtime, identity)


def _supervise(runtime, identity, value, deadline):
    seconds = max(.001, deadline - time.monotonic())
    command = [sys.executable, '-m', 'bastion.queueing', '--child', str(runtime.store.workspace),
               value['kind'], value['target'], value['planDigest'], str(os.getpid()), str(seconds)]
    child = subprocess.Popen(command, cwd=str(Path(__file__).resolve().parents[1]),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, start_new_session=True)
    monitor = selectors.DefaultSelector()
    monitor.register(child.stderr, selectors.EVENT_READ)
    captured = bytearray()
    stopped = None
    try:
        while monitor.get_map() or child.poll() is None:
            with runtime.store.connect() as db:
                state = db.execute('SELECT state FROM worker_queue WHERE id=?', (identity,)).fetchone()['state']
            if state == 'cancel-requested':
                stopped = 'operator cancellation'
                break
            if time.monotonic() >= deadline:
                stopped = 'worker wall-time or queue deadline exhausted'
                break
            for key, _ in monitor.select(.05):
                data = os.read(key.fd, 4096)
                if not data:
                    monitor.unregister(key.fileobj)
                captured.extend(data[:max(0, 4096 - len(captured))])
        if stopped:
            return stopped
        if child.wait(timeout=max(.001, deadline - time.monotonic())):
            return 'target worker failed: ' + captured.decode(errors='replace')[:2000]
        return None
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
        monitor.close()
        child.stderr.close()


def work(runtime, max_jobs=10, max_wall_seconds=60, stop_on_failure=True):
    if type(max_jobs) is not int or not 1 <= max_jobs <= 100:
        raise BastionError('queue max_jobs must be 1..100')
    if type(max_wall_seconds) is not int or not 1 <= max_wall_seconds <= 86400:
        raise BastionError('queue max_wall_seconds must be 1..86400')
    if type(stop_on_failure) is not bool:
        raise BastionError('queue stop_on_failure must be boolean')
    _ensure(runtime)
    results = []
    deadline = time.monotonic() + max_wall_seconds
    owner = '%s-%s' % (os.getpid(), time.time_ns())
    # Kernel lock, not wall-clock expiry, excludes all concurrent dispatchers.
    with runtime.store.execution_lock('queue-worker'):
        with runtime.store.connect() as db:
            interrupted = [r['id'] for r in db.execute("SELECT id FROM worker_queue WHERE state IN ('running','cancel-requested')")]
        for identity in interrupted[:max_jobs]:
            if time.monotonic() >= deadline:
                break
            row, value = _row(runtime, identity)
            try:
                observed = _observed(runtime, value)
            except (BastionError, OSError, ValueError):
                observed = None
            _finish(runtime, identity, observed[0] if observed else 'uncertain',
                    observed[1] if observed else None,
                    None if observed else 'previous dispatch ended without verified outcome; no implicit retry')
        while len(results) < max_jobs and time.monotonic() < deadline:
            now = time.time()
            with runtime.store.connect(write=True) as db:
                candidates = db.execute("SELECT id,specification FROM worker_queue WHERE state='pending' ORDER BY created,id LIMIT 1000").fetchall()
                selected = next((r for r in candidates if json.loads(r['specification'])['notBefore'] <= now), None)
                if not selected:
                    break
                identity = selected['id']
            row, value = _row(runtime, identity)
            if value['runtimeDigest'] != runtime_digest():
                _finish(runtime, identity, 'uncertain', error='runtime changed; create a newly reviewed replacement')
            elif now >= value['deadline']:
                _finish(runtime, identity, 'expired', error='queue deadline elapsed before dispatch')
            else:
                from .retention import guard
                target = _target(runtime, value['kind'], value['target'], value['planDigest'], live=True)
                if value['kind'] == 'mission':
                    reserve = target['plan']['budgets']['maxStateBytes'] + target['plan']['budgets']['maxOutputBytes']
                elif value['kind'] == 'overnight':
                    manifest = target['plan']['manifest']
                    reserve = manifest['budgets'].get('maxStateBytes', manifest['acceptance']['budgets']['stateBytes']) + manifest['budgets']['maxOutputBytes']
                else:
                    reserve = target['plan']['manifest']['budgets']['stateBytes'] + target['plan']['manifest']['budgets']['outputBytes']
                # Admission failure leaves this unclaimed reference pending and its evidence intact.
                guard(runtime, reserve_bytes=reserve + 8192)
                # Cancellation can race the read above: claim only a still-pending row.
                with runtime.store.connect(write=True) as db:
                    claimed = db.execute("UPDATE worker_queue SET state='running',started=?,owner=?,lease_until=? WHERE id=? AND state='pending'",
                                         (now, owner, min(value['deadline'], now + max_wall_seconds), identity)).rowcount
                    if not claimed:
                        continue
                    runtime.store.event(db, identity, 'queue-claimed', {'owner': owner, 'implicitRetry': False})
                error = None
                try:
                    from .retention import guard
                    guard(runtime)
                    _target(runtime, value['kind'], value['target'], value['planDigest'], live=True)
                    observed = _observed(runtime, value)
                    if observed is None:
                        error = _supervise(runtime, identity, value,
                                           min(deadline, time.monotonic() + max(0, value['deadline'] - time.time())))
                        observed = _observed(runtime, value)
                    if error:
                        _finish(runtime, identity, observed[0] if observed and error.startswith('target worker failed:') else 'uncertain',
                                observed[1] if observed else None, error)
                    elif observed:
                        _finish(runtime, identity, observed[0], observed[1])
                    else:
                        _finish(runtime, identity, 'uncertain', error='no verified outcome; no implicit retry')
                except (BastionError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                    _finish(runtime, identity, 'uncertain', error=str(exc)[:2000])
            item = status(runtime, identity)
            results.append(item)
            if stop_on_failure and item['state'] != 'complete':
                break
    return {'schema': 'bastion.queue-work.v1', 'processed': len(results), 'results': results,
            'stopReason': 'wall-time budget exhausted' if time.monotonic() >= deadline else
                          'job budget reached' if len(results) >= max_jobs else
                          'non-success' if results and stop_on_failure and results[-1]['state'] != 'complete' else 'no due work',
            'scope': 'bounded local dispatcher; start via operator scheduler; no provider planning or OS sandbox'}


def _child_main():
    if len(sys.argv) != 8 or sys.argv[1] != '--child':
        raise SystemExit('queue child requires owned dispatch arguments')
    workspace, kind, identity, claimed, parent, seconds = sys.argv[2:]
    parent, seconds = int(parent), float(seconds)
    if os.getpgrp() != os.getpid() or os.getppid() != parent or not 0 < seconds <= 86400:
        raise SystemExit('queue child requires managed process group and live parent')
    stop = threading.Event()
    deadline = time.monotonic() + seconds
    def watch():
        while not stop.wait(.05):
            if os.getppid() != parent or time.monotonic() >= deadline:
                os.killpg(os.getpgrp(), signal.SIGKILL)
    threading.Thread(target=watch, daemon=True).start()
    try:
        from .runtime import Runtime
        from .store import Store
        runtime = Runtime(Store(workspace))
        if kind == 'mission':
            from . import missions
            missions.work(runtime, identity, claimed)
        elif kind == 'check':
            from . import tasking
            tasking.run(runtime, identity, claimed)
        elif kind == 'overnight':
            from . import overnight
            overnight.run(runtime, identity, claimed)
        else:
            raise BastionError('unsupported queue child kind')
    except (BastionError, OSError, ValueError) as exc:
        print(canonical({'error': str(exc)[:1000]}), file=sys.stderr)
        return 1
    finally:
        stop.set()
    return 0


if __name__ == '__main__':
    sys.exit(_child_main())
