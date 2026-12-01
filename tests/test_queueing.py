import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bastion import checks, missions, queueing
from bastion.core import BastionError
from bastion.runtime import Runtime
from bastion.store import Store


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = Runtime(Store(self.root))

    def check(self, name='test_probe', body='self.assertEqual(1+2,3)', approve=True):
        (self.root / (name + '.py')).write_text('import unittest,time\nclass Tests(unittest.TestCase):\n def test_probe(self): ' + body + '\n')
        plan = checks.plan(self.runtime, {'name': name, 'files': [name + '.py'], 'testModules': [name],
             'minTests': 1, 'trust': 'reviewed-local-code; not-os-sandboxed',
             'budgets': {'wallSeconds': 20, 'cpuSeconds': 5, 'outputBytes': 65536, 'stateBytes': 64*1024*1024}})
        if approve:
            checks.approve(self.runtime, plan['check'], plan['digest'])
        return plan

    def enqueued(self, **kw):
        plan = self.check(**kw)
        return plan, queueing.enqueue(self.runtime, 'check', plan['check'], plan['digest'])

    def mission(self, not_before=0):
        run = self.runtime.plan({'schema': 'bastion.workflow.v1', 'title': 'queue workflow',
            'nodes': [{'id': 'sum', 'capability': 'math.sum_u32', 'params': {'values': [1,2,3]}}]})
        plan = missions.plan(self.runtime, {'goal': 'queue fixture', 'jobs': [{'kind': 'workflow','run': run['run'],'digest': run['digest']}],
            'notBefore': not_before, 'deadline': time.time()+90,
            'budgets': {'maxJobs':1,'maxAttempts':1,'maxWallSeconds':30,'maxOutputBytes':65536,'maxStateBytes':64*1024*1024}})
        missions.approve(self.runtime, plan['mission'], plan['digest'])
        return plan

    def test_restart_dispatch_and_deduplication_reuses_verified_receipt(self):
        plan, entry = self.enqueued()
        reopened = Runtime(Store(self.root))
        same = queueing.enqueue(reopened, 'check', plan['check'], plan['digest'])
        self.assertEqual(same['queue'], entry['queue'])
        self.assertTrue(same['reused'])
        result = queueing.work(reopened)
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['results'][0]['state'], 'complete', result)
        receipt = checks.verify(reopened, plan['check'])['receiptDigest']
        self.assertEqual(result['results'][0]['result']['receiptDigest'], receipt)
        self.assertEqual(queueing.work(Runtime(Store(self.root)))['processed'], 0)
        self.assertEqual(queueing.enqueue(reopened, 'check', plan['check'], plan['digest'])['state'], 'complete')
        with reopened.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE run=? AND kind='check-started'", (plan['check'],)).fetchone()[0], 1)

    def test_unapproved_wrong_digest_and_schedule_widening_refused(self):
        plan = self.check(approve=False)
        with self.assertRaisesRegex(BastionError, 'already approved'):
            queueing.enqueue(self.runtime, 'check', plan['check'], plan['digest'])
        with self.assertRaises(BastionError):
            queueing.enqueue(self.runtime, 'check', plan['check'], '0'*64)
        mission = self.mission(time.time()+10)
        with self.assertRaisesRegex(BastionError, 'narrow'):
            queueing.enqueue(self.runtime, 'mission', mission['mission'], mission['digest'], not_before=0)
        for invalid in (True, float('nan'), float('inf')):
            with self.assertRaises(BastionError):
                queueing.enqueue(self.runtime, 'mission', mission['mission'], mission['digest'], deadline=invalid)

    def test_future_mission_waits_without_sleep_and_runs_when_due(self):
        mission = self.mission(time.time()+1)
        entry = queueing.enqueue(self.runtime, 'mission', mission['mission'], mission['digest'])
        self.assertEqual(queueing.work(self.runtime)['processed'], 0)
        time.sleep(1.05)
        result = queueing.work(Runtime(Store(self.root)))
        self.assertEqual(result['results'][0]['state'], 'complete', result)
        self.assertEqual(missions.inspect(self.runtime, mission['mission'])['state'], 'complete')
        self.assertEqual(queueing.status(self.runtime, entry['queue'])['state'], 'complete')

    def test_stale_claim_is_uncertain_even_after_lease_expiry_and_never_reruns(self):
        plan, entry = self.enqueued()
        with self.runtime.store.connect(write=True) as db:
            db.execute("UPDATE worker_queue SET state='running',owner='lost',lease_until=? WHERE id=?", (time.time()-100, entry['queue']))
        result = queueing.work(Runtime(Store(self.root)))
        self.assertEqual(result['processed'], 0)
        self.assertEqual(queueing.status(self.runtime, entry['queue'])['state'], 'uncertain')
        self.assertEqual(checks.inspect(self.runtime, plan['check'])['state'], 'approved')
        with self.assertRaisesRegex(BastionError, 'no verified outcome'):
            queueing.reconcile(self.runtime, entry['queue'], entry['digest'])
        self.assertEqual(queueing.work(self.runtime)['processed'], 0)

    def test_stale_claim_adopts_existing_receipt_without_execution(self):
        plan, entry = self.enqueued()
        done = checks.run(self.runtime, plan['check'], plan['digest'])
        with self.runtime.store.connect(write=True) as db:
            db.execute("UPDATE worker_queue SET state='running' WHERE id=?", (entry['queue'],))
        queueing.work(Runtime(Store(self.root)))
        observed = queueing.status(self.runtime, entry['queue'])
        self.assertEqual(observed['state'], 'complete')
        self.assertEqual(observed['result']['receiptDigest'], done['receiptDigest'])

    def test_active_worker_exclusion_and_pending_cancel(self):
        plan, entry = self.enqueued()
        with self.runtime.store.execution_lock('queue-worker'):
            with self.assertRaisesRegex(BastionError, 'active worker'):
                queueing.work(self.runtime)
        with self.assertRaisesRegex(BastionError, 'digest'):
            queueing.cancel(self.runtime, entry['queue'], '0'*64, 'stop')
        self.assertEqual(queueing.cancel(self.runtime, entry['queue'], entry['digest'], 'stop')['state'], 'cancelled')
        self.assertEqual(queueing.work(self.runtime)['processed'], 0)
        self.assertEqual(checks.inspect(self.runtime, plan['check'])['state'], 'approved')
        self.assertEqual(queueing.cancel(self.runtime, entry['queue'], entry['digest'], 'again')['state'], 'cancelled')

    def test_failure_stops_tail_and_bounds_dispatch_count(self):
        failed, first = self.enqueued(body='self.fail("owned failure")')
        tail, second = self.enqueued(name='test_tail')
        result = queueing.work(self.runtime)
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['results'][0]['state'], 'failed')
        self.assertEqual(queueing.status(self.runtime, second['queue'])['state'], 'pending')
        result = queueing.work(self.runtime, max_jobs=1)
        self.assertEqual(result['processed'], 1)
        self.assertEqual(result['results'][0]['state'], 'complete', result)
        self.assertEqual(result['stopReason'], 'job budget reached')

    def test_wall_budget_preserves_uncertain_code_and_refuses_retry(self):
        plan, entry = self.enqueued(body='time.sleep(10)')
        started = time.monotonic()
        result = queueing.work(self.runtime, max_wall_seconds=1)
        self.assertLess(time.monotonic()-started, 4)
        self.assertEqual(result['results'][0]['state'], 'uncertain')
        self.assertIsNone(checks.inspect(self.runtime, plan['check'])['receipt'])
        self.assertEqual(queueing.work(self.runtime)['processed'], 0)
        self.assertEqual(queueing.status(self.runtime, entry['queue'])['state'], 'uncertain')

    def _worker(self):
        code = "from bastion.runtime import Runtime;from bastion.store import Store;from bastion.queueing import work;import sys;work(Runtime(Store(sys.argv[1])),max_wall_seconds=20)"
        return subprocess.Popen([sys.executable, '-c', code, str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _wait_running(self, plan, child):
        end = time.monotonic()+5
        while checks.inspect(self.runtime, plan['check'])['state'] != 'running':
            if child.poll() is not None:
                output, error = child.communicate()
                self.fail('worker ended before execution: '+error.decode())
            if time.monotonic() > end:
                self.fail('owned check did not start')
            time.sleep(.02)

    def _wait_check_lock(self, identity):
        end = time.monotonic()+3
        while True:
            try:
                with self.runtime.store.execution_lock('check-'+identity):
                    return
            except BastionError:
                if time.monotonic() > end:
                    raise
                time.sleep(.02)

    def test_real_controller_loss_retains_uncertainty_and_reaps_owned_workers(self):
        plan, entry = self.enqueued(body='time.sleep(10)')
        child = self._worker()
        try:
            self._wait_running(plan, child)
            child.kill()
            child.communicate(timeout=3)
            self._wait_check_lock(plan['check'])
            observed = queueing.work(Runtime(Store(self.root)))
            self.assertEqual(observed['processed'], 0)
            self.assertEqual(queueing.status(self.runtime, entry['queue'])['state'], 'uncertain')
            self.assertIsNone(checks.inspect(self.runtime, plan['check'])['receipt'])
            self.assertEqual(queueing.work(self.runtime)['processed'], 0)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

    def test_active_cancel_reaps_check_and_preserves_unknown_effects(self):
        plan, entry = self.enqueued(body='time.sleep(10)')
        child = self._worker()
        try:
            self._wait_running(plan, child)
            queueing.cancel(self.runtime, entry['queue'], entry['digest'], 'stop owned fixture')
            output, error = child.communicate(timeout=4)
            self.assertEqual(child.returncode, 0, error.decode())
            self._wait_check_lock(plan['check'])
            self.assertEqual(queueing.status(self.runtime, entry['queue'])['state'], 'cancelled')
            self.assertIsNone(checks.inspect(self.runtime, plan['check'])['receipt'])
            self.assertEqual(queueing.work(self.runtime)['processed'], 0)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

    def test_invalid_budgets_tampering_and_expired_pending(self):
        for kw in ({'max_jobs': True}, {'max_jobs': 0}, {'max_wall_seconds': 0}, {'stop_on_failure':1}):
            with self.assertRaises(BastionError):
                queueing.work(self.runtime, **kw)
        plan = self.check()
        end = time.time()+.05
        entry = queueing.enqueue(self.runtime, 'check', plan['check'], plan['digest'], deadline=end)
        time.sleep(.06)
        self.assertEqual(queueing.work(self.runtime)['results'][0]['state'], 'expired')
        self.assertEqual(checks.inspect(self.runtime, plan['check'])['state'], 'approved')
        with self.runtime.store.connect(write=True) as db:
            db.execute("UPDATE worker_queue SET specification='{}' WHERE id=?", (entry['queue'],))
        with self.assertRaisesRegex(BastionError, 'identity'):
            queueing.status(self.runtime, entry['queue'])

    def test_reviewed_fake_provider_goal_executes_through_persistent_queue(self):
        from bastion import overnight
        root = self.root.resolve()
        (root/'app.py').write_text('def add(a,b): return 0\n')
        (root/'test_app.py').write_text('import unittest\nfrom app import add\nclass Tests(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2,3),5)\n')
        provider = root/'fake-codex'
        provider.write_text('#!'+sys.executable+"\nfrom pathlib import Path\nPath('app.py').write_text('def add(a,b): return a+b\\n')\nprint('owned fake provider; no live model')\n")
        provider.chmod(0o700)
        manifest = {'goal':'Implement addition on an owned fixture', 'files':['app.py','test_app.py'], 'editableFiles':['app.py'],
            'acceptance':{'recipe':'python-unittest','name':'Immutable addition acceptance','files':['app.py','test_app.py'],
                'testModules':['test_app'],'minTests':1,'trust':'reviewed-local-code; not-os-sandboxed',
                'budgets':{'wallSeconds':10,'cpuSeconds':5,'outputBytes':65536,'stateBytes':64*1024*1024}},
            'codex':{'path':str(provider),'sha256':hashlib.sha256(provider.read_bytes()).hexdigest()},
            'budgets':{'maxEpochs':1,'maxWallSeconds':20,'maxOutputBytes':131072,'maxStateBytes':128*1024*1024},'trust':overnight.TRUST}
        goal = overnight.plan(self.runtime, manifest)
        with self.assertRaisesRegex(BastionError, 'already approved'):
            queueing.enqueue(self.runtime,'overnight',goal['goal'],goal['digest'])
        overnight.approve(self.runtime, goal['goal'], goal['digest'])
        entry = queueing.enqueue(self.runtime, 'overnight', goal['goal'], goal['digest'])
        result = queueing.work(Runtime(Store(self.root)), max_jobs=1, max_wall_seconds=25)
        self.assertEqual(result['results'][0]['state'], 'complete', result)
        report = overnight.report(self.runtime, goal['goal'])
        self.assertTrue(report['passed'])
        self.assertEqual(result['results'][0]['result']['receiptDigest'], report['receiptDigest'])
        self.assertEqual((root/'app.py').read_text(), 'def add(a,b): return 0\n')
        self.assertIn('return a+b',(Path(report['receipt']['candidate'])/'app.py').read_text())
        self.assertEqual(queueing.work(self.runtime)['processed'],0)
        self.assertEqual(queueing.status(self.runtime,entry['queue'])['state'],'complete')

    def test_storage_reservation_refuses_before_claim_and_preserves_pending(self):
        from bastion import retention
        plan, entry = self.enqueued()
        policy = retention.plan(self.runtime, {'maxStateBytes':1024*1024,'minFreeBytes':0})
        retention.apply(self.runtime, policy['digest'])
        with self.assertRaisesRegex(BastionError,'ceiling'):
            queueing.work(self.runtime)
        self.assertEqual(queueing.status(self.runtime,entry['queue'])['state'],'pending')
        self.assertEqual(checks.inspect(self.runtime,plan['check'])['state'],'approved')
        with self.runtime.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE run=? AND kind='queue-claimed'",(entry['queue'],)).fetchone()[0],0)

    def test_queue_cannot_replace_schedule_and_status_is_bounded(self):
        plan, entry = self.enqueued()
        with self.assertRaisesRegex(BastionError, 'schedule already retained'):
            queueing.enqueue(self.runtime, 'check', plan['check'], plan['digest'], not_before=time.time()+10)
        self.assertEqual(queueing.status(self.runtime, limit=1)['stateCounts'], {'pending':1})
        for limit in (True, 0, 101):
            with self.assertRaises(BastionError):
                queueing.status(self.runtime, limit=limit)
