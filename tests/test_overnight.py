import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from bastion import overnight
from bastion.core import BastionError
from bastion.runtime import Runtime
from bastion.store import Store


class OvernightTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.runtime=Runtime(Store(self.root))
        (self.root/'app.py').write_text('def add(a,b): return 0\n')
        (self.root/'test_app.py').write_text('import unittest\nfrom app import add\nclass Tests(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2,3),5)\n')

    def provider(self,code):
        p=self.root/'fake-codex';p.write_text('#!'+sys.executable+'\n'+code+'\n');p.chmod(0o700)
        return {'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}

    def spec(self,code="from pathlib import Path\nPath('app.py').write_text('def add(a,b): return a+b\\n')\nprint('fixture provider: no model call')"):
        return {'goal':'Implement addition','files':['app.py','test_app.py'],'editableFiles':['app.py'],
            'acceptance':{'recipe':'python-unittest','name':'Addition acceptance','files':['app.py','test_app.py'],'testModules':['test_app'],'minTests':1,
                'trust':'reviewed-local-code; not-os-sandboxed','budgets':{'wallSeconds':10,'cpuSeconds':5,'outputBytes':65536,'stateBytes':64*1024*1024}},
            'codex':self.provider(code),'budgets':{'maxEpochs':2,'maxWallSeconds':20,'maxOutputBytes':131072,'maxStateBytes':64*1024*1024},'trust':overnight.TRUST}

    def execute(self,spec):
        p=overnight.plan(self.runtime,spec);overnight.approve(self.runtime,p['goal'],p['digest'])
        return p,overnight.run(self.runtime,p['goal'],p['digest'])

    def test_real_process_copy_edit_acceptance_and_reuse(self):
        p,result=self.execute(self.spec())
        self.assertTrue(result['passed'],result)
        self.assertEqual(result['receipt']['providerSessions'],1)
        self.assertEqual((self.root/'app.py').read_text(),'def add(a,b): return 0\n')
        candidate=Path(result['receipt']['candidate']);self.assertIn('return a+b',(candidate/'app.py').read_text())
        self.assertTrue(overnight.run(self.runtime,p['goal'],p['digest'])['reused'])
        self.assertTrue(overnight.report(self.runtime,p['goal'])['integrityVerified'])
        command=result['receipt']['epochs'][0]['provider']['command']
        self.assertIn('workspace-write',command);self.assertIn('--ignore-user-config',command)
        self.assertFalse(any('bypass' in x for x in command))

    def test_approval_and_changed_source_refused_before_provider(self):
        spec=self.spec();p=overnight.plan(self.runtime,spec)
        with self.assertRaisesRegex(BastionError,'unapproved'): overnight.run(self.runtime,p['goal'],p['digest'])
        with self.assertRaisesRegex(BastionError,'identity mismatch'): overnight.approve(self.runtime,p['goal'],'0'*64)
        (self.root/'app.py').write_text('changed')
        with self.assertRaisesRegex(BastionError,'identity changed'): overnight.approve(self.runtime,p['goal'],p['digest'])

    def test_immutable_test_or_extra_file_changes_fail(self):
        for code in ("from pathlib import Path\nPath('test_app.py').write_text('')", "from pathlib import Path\nPath('extra.py').write_text('unexpected')"):
            with self.subTest(code=code):
                p,result=self.execute(self.spec(code))
                self.assertFalse(result['passed']);self.assertEqual(result['state'],'failed')
                self.assertIn('immutable acceptance',result['receipt']['error'])
                self.assertIsNone(result['receipt']['epochs'][0]['acceptance'])

    def test_failed_acceptance_repairs_in_next_fresh_epoch(self):
        code="from pathlib import Path\np=Path('app.py')\nif 'return 0' in p.read_text(): p.write_text('def add(a,b): return 1\\n')\nelse: p.write_text('def add(a,b): return a+b\\n')"
        _,result=self.execute(self.spec(code))
        self.assertTrue(result['passed'],result)
        self.assertEqual(result['receipt']['providerSessions'],2)
        self.assertFalse(result['receipt']['epochs'][0]['acceptance']['passed'])
        self.assertTrue(result['receipt']['epochs'][1]['acceptance']['passed'])

    def test_timeout_is_uncertain_and_never_retried(self):
        spec=self.spec('import time\ntime.sleep(10)');spec['budgets']['maxWallSeconds']=1
        p,result=self.execute(spec)
        self.assertFalse(result['passed']);self.assertEqual(result['state'],'uncertain')
        with self.assertRaisesRegex(BastionError,'uncertain'): overnight.run(self.runtime,p['goal'],p['digest'])
        self.assertEqual(overnight.inspect(self.runtime,p['goal'])['receipt']['providerSessions'],1)

    def test_output_budget_and_tampered_retained_evidence(self):
        spec=self.spec("print('x'*100000)");spec['budgets']['maxOutputBytes']=1024
        p,result=self.execute(spec)
        self.assertEqual(result['state'],'uncertain');self.assertLessEqual(result['receipt']['outputBytes'],1024)
        root=Path(result['receipt']['candidate']).parent
        (root/'provider.log').write_text('tampered')
        with self.assertRaisesRegex(BastionError,'evidence integrity'): overnight.report(self.runtime,p['goal'])

    def test_interrupted_running_state_is_not_reissued(self):
        p=overnight.plan(self.runtime,self.spec());overnight.approve(self.runtime,p['goal'],p['digest'])
        with self.runtime.store.connect(write=True) as db: db.execute("UPDATE overnight SET state='running' WHERE id=?",(p['goal'],))
        with self.assertRaisesRegex(BastionError,'no implicit retry'): overnight.run(self.runtime,p['goal'],p['digest'])
        self.assertEqual(overnight.inspect(self.runtime,p['goal'])['state'],'uncertain')

    def test_test_files_cannot_be_editable_and_provider_is_pinned(self):
        spec=self.spec();spec['editableFiles'].append('test_app.py')
        with self.assertRaisesRegex(BastionError,'immutable'): overnight.plan(self.runtime,spec)
        spec=self.spec();spec['codex']['sha256']='0'*64
        with self.assertRaisesRegex(BastionError,'executable identity'): overnight.plan(self.runtime,spec)

    def test_project_headroom_refuses_before_provider_and_preserves_source(self):
        from bastion import retention
        spec=self.spec("from pathlib import Path\nPath('app.py').write_text('def add(a,b): return a+b\\n#'+'x'*900000+'\\n')")
        p=overnight.plan(self.runtime,spec)
        policy=retention.plan(self.runtime,{'maxStateBytes':1048576,'minFreeBytes':0});retention.apply(self.runtime,policy['digest'])
        with self.assertRaisesRegex(BastionError,'ceiling'): overnight.approve(self.runtime,p['goal'],p['digest'])
        self.assertEqual(overnight.inspect(self.runtime,p['goal'])['state'],'draft')
        self.assertFalse((self.root/'.bastion/overnight'/p['goal']).exists())

    def test_active_cancel_stops_owned_provider_without_retry(self):
        import threading
        import time
        spec=self.spec("import time\nprint('owned slow fixture',flush=True)\ntime.sleep(10)")
        p=overnight.plan(self.runtime,spec);overnight.approve(self.runtime,p['goal'],p['digest'])
        outcome={}
        def work():
            try: outcome['result']=overnight.run(self.runtime,p['goal'],p['digest'])
            except BaseException as exc: outcome['exception']=exc
        worker=threading.Thread(target=work);worker.start()
        log=self.root/'.bastion/overnight'/p['goal']/'epoch-01/provider.log'
        end=time.monotonic()+3
        while not log.exists() and time.monotonic()<end: time.sleep(.01)
        self.assertTrue(log.exists())
        self.assertEqual(overnight.cancel(self.runtime,p['goal'],p['digest'],'stop owned fixture')['state'],'cancel-requested')
        worker.join(5);self.assertFalse(worker.is_alive())
        self.assertNotIn('exception',outcome,outcome)
        self.assertEqual(outcome['result']['state'],'uncertain')
        self.assertIn('cancellation',outcome['result']['receipt']['error'])
        with self.assertRaisesRegex(BastionError,'uncertain'): overnight.run(self.runtime,p['goal'],p['digest'])

    def test_bounded_walk_refuses_directory_flood(self):
        root=self.root/'many';root.mkdir()
        for i in range(20): (root/str(i)).mkdir()
        with self.assertRaisesRegex(BastionError,'entry budget'): list(overnight._walk(root,max_entries=10))
