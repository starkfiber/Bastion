import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from bastion import nodechecks
from bastion.core import BastionError, canonical, digest
from bastion.runtime import Runtime
from bastion.store import Store


class NodeCheckTests(unittest.TestCase):
    def setUp(self):
        selected = os.environ.get('BASTION_NODE_TEST_EXECUTABLE')
        if not selected:
            app = Path('/Applications/ChatGPT.app/Contents/Resources/node')
            selected = str(app) if app.is_file() else shutil.which('node')
        if not selected:
            self.skipTest('Node executable not available for optional reviewed Node recipe')
        self.node = Path(selected).resolve(strict=True)
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.runtime = Runtime(Store(self.root))
        (self.root / 'calc.mjs').write_text('export const sum=(a,b)=>a+b;\n')
        self.write_test("assert.equal(sum(2,3),5)")

    def write_test(self, body):
        (self.root / 'test_calc.mjs').write_text("import test from 'node:test';import assert from 'node:assert/strict';import {sum} from './calc.mjs';\ntest('sum',async()=>{" + body + "});\n")

    def manifest(self):
        return {'recipe':'node-test','name':'Reviewed Node calculator','files':['calc.mjs','test_calc.mjs'],
            'testFiles':['test_calc.mjs'],'minTests':1,
            'node':{'path':str(self.node),'sha256':hashlib.sha256(self.node.read_bytes()).hexdigest()},
            'trust':'reviewed-local-code; not-os-sandboxed',
            'budgets':{'wallSeconds':10,'cpuSeconds':5,'outputBytes':65536,'stateBytes':64*1024*1024}}

    def approved(self, manifest=None):
        p=nodechecks.plan(self.runtime,manifest or self.manifest())
        nodechecks.approve(self.runtime,p['check'],p['digest'])
        return p

    def test_success_receipt_reuse_and_fresh_runtime_verification(self):
        p=self.approved(); result=nodechecks.run(self.runtime,p['check'],p['digest'])
        self.assertTrue(result['passed']); self.assertEqual(result['receipt']['tests']['passedTests'],1)
        fresh=Runtime(Store(self.root))
        self.assertEqual(nodechecks.verify(fresh,p['check'])['receiptDigest'],result['receiptDigest'])
        reuse=nodechecks.run(fresh,p['check'],p['digest'])
        self.assertTrue(reuse['reused']); self.assertEqual(reuse['receiptDigest'],result['receiptDigest'])
        self.assertFalse((self.root/'node_modules').exists())

    def test_failure_is_verified_without_claiming_success(self):
        self.write_test('assert.equal(sum(2,3),999)')
        p=self.approved(); result=nodechecks.run(self.runtime,p['check'],p['digest'])
        self.assertFalse(result['passed']); self.assertTrue(result['integrityVerified'])
        self.assertEqual(result['receipt']['tests']['failures'],1)

    def test_skipped_empty_and_todo_tests_cannot_satisfy_minimum(self):
        sources=["import test from 'node:test';test.skip('skip',()=>{});", "import test from 'node:test';test.todo('later');", "import test from 'node:test';"]
        for source in sources:
            with self.subTest(source=source):
                (self.root/'test_calc.mjs').write_text(source)
                p=self.approved(); self.assertFalse(nodechecks.run(self.runtime,p['check'],p['digest'])['passed'])

    def test_unapproved_wrong_digest_stale_source_and_runtime_are_refused(self):
        p=nodechecks.plan(self.runtime,self.manifest())
        with self.assertRaisesRegex(BastionError,'unapproved'): nodechecks.run(self.runtime,p['check'],p['digest'])
        with self.assertRaisesRegex(BastionError,'identity changed'): nodechecks.approve(self.runtime,p['check'],'0'*64)
        nodechecks.approve(self.runtime,p['check'],p['digest'])
        (self.root/'calc.mjs').write_text('changed')
        with self.assertRaisesRegex(BastionError,'source changed'): nodechecks.run(self.runtime,p['check'],p['digest'])
        m=self.manifest();m['node']['sha256']='0'*64
        with self.assertRaisesRegex(BastionError,'SHA-256'):nodechecks.plan(self.runtime,m)

    def test_paths_options_pins_and_budget_types_are_validated(self):
        for field,value in [('recipe','shell'),('files',['../escape.mjs']),('files',['a/.private/x.mjs']),('testFiles',['--eval']),('files',['calc.mjs','calc.mjs']),('trust','sandboxed'),('minTests',True)]:
            m=self.manifest();m[field]=value
            with self.subTest(field=field,value=value),self.assertRaises(BastionError):nodechecks.plan(self.runtime,m)
        m=self.manifest();m['budgets']['wallSeconds']=True
        with self.assertRaises(BastionError):nodechecks.plan(self.runtime,m)
        (self.root/'alias.mjs').symlink_to('test_calc.mjs')
        m=self.manifest();m['files']=['alias.mjs'];m['testFiles']=['alias.mjs']
        with self.assertRaisesRegex(BastionError,'symlink'):nodechecks.plan(self.runtime,m)

    def test_output_and_wall_budgets_produce_failed_receipts(self):
        self.write_test("console.log('x'.repeat(100000))")
        m=self.manifest();m['budgets']['outputBytes']=1024
        p=self.approved(m); result=nodechecks.run(self.runtime,p['check'],p['digest'])
        self.assertFalse(result['passed']); self.assertEqual(result['receipt']['stopReason'],'output budget exhausted')
        self.assertLessEqual(result['receipt']['outputBytes'],1024)
        self.write_test('await new Promise(resolve=>setTimeout(resolve,3000))')
        m=self.manifest();m['budgets']['wallSeconds']=1
        p=self.approved(m); result=nodechecks.run(self.runtime,p['check'],p['digest'])
        self.assertFalse(result['passed'])
        self.assertTrue(result['receipt']['stopReason']=='wall-time budget exhausted' or result['receipt']['exitCode']!=0)

    def test_reduced_environment_drops_node_options_and_credentials(self):
        source="import test from 'node:test';import assert from 'node:assert/strict';test('env',()=>{assert.equal(process.env.NODE_OPTIONS,undefined);assert.equal(process.env.BASTION_TEST_SECRET,undefined);assert.equal(process.env.CI,'1');});"
        (self.root/'test_calc.mjs').write_text(source)
        from unittest.mock import patch
        with patch.dict(os.environ,{'NODE_OPTIONS':'--require /this/must/not/load','BASTION_TEST_SECRET':'not-forwarded'}):
            p=self.approved();self.assertTrue(nodechecks.run(self.runtime,p['check'],p['digest'])['passed'])

    def test_snapshot_mutation_fails_and_does_not_modify_project(self):
        (self.root/'test_calc.mjs').write_text("import test from 'node:test';import fs from 'node:fs';test('mutation',()=>fs.writeFileSync('calc.mjs','mutated'));")
        p=self.approved();result=nodechecks.run(self.runtime,p['check'],p['digest'])
        self.assertFalse(result['passed']);self.assertFalse(result['receipt']['sourceUnchanged'])
        self.assertIn('export const',(self.root/'calc.mjs').read_text())

    def test_tampered_log_and_rewritten_receipt_are_refused(self):
        p=self.approved();result=nodechecks.run(self.runtime,p['check'],p['digest'])
        log=self.runtime.store.root/'checks'/p['check']/'output.log'
        retained=log.read_bytes();log.write_text('tamper')
        with self.assertRaisesRegex(BastionError,'log integrity'):nodechecks.verify(self.runtime,p['check'])
        log.write_bytes(retained)
        receipt=copy.deepcopy(result['receipt']);receipt['outputBytes']+=1
        with self.runtime.store.connect(write=True) as db:
            db.execute('UPDATE checks SET receipt=?,receipt_digest=? WHERE id=?',(canonical(receipt),digest(receipt),p['check']))
        with self.assertRaisesRegex(BastionError,'completion event'):nodechecks.verify(self.runtime,p['check'])

    def test_running_or_existing_artifacts_do_not_retry_code(self):
        p=self.approved()
        with self.runtime.store.execution_lock('check-'+p['check']):
            with self.assertRaisesRegex(BastionError,'active worker'):nodechecks.run(self.runtime,p['check'],p['digest'])
        with self.runtime.store.connect(write=True) as db:db.execute("UPDATE checks SET state='running' WHERE id=?",(p['check'],))
        with self.assertRaisesRegex(BastionError,'reconciliation'):nodechecks.run(self.runtime,p['check'],p['digest'])
        p=self.approved();(self.runtime.store.root/'checks'/p['check']).mkdir(parents=True)
        with self.assertRaisesRegex(BastionError,'artifact directory exists'):nodechecks.run(self.runtime,p['check'],p['digest'])

    def test_unpinned_imports_are_absent_and_package_scripts_are_not_run(self):
        (self.root/'package.json').write_text(json.dumps({'scripts':{'test':'touch unwanted'}}))
        m=self.manifest();m['files'].append('package.json')
        p=self.approved(m);self.assertTrue(nodechecks.run(self.runtime,p['check'],p['digest'])['passed'])
        self.assertFalse((self.root/'unwanted').exists())
        (self.root/'test_calc.mjs').write_text("import './not_pinned.mjs';")
        (self.root/'not_pinned.mjs').write_text("throw new Error('must not copy')")
        p=self.approved();r=nodechecks.run(self.runtime,p['check'],p['digest'])
        self.assertFalse(r['passed'])
        self.assertFalse((self.runtime.store.root/'checks'/p['check']/'snapshot'/'not_pinned.mjs').exists())

    def test_parent_loss_stops_owned_worker_and_preserves_uncertainty(self):
        # The delayed marker is outside the snapshot to observe surviving work.
        marker=self.root/'escaped-marker';ready=self.root/'ready'
        (self.root/'test_calc.mjs').write_text("import test from 'node:test';import fs from 'node:fs';test('owned',async()=>{fs.writeFileSync("+json.dumps(str(ready))+",'ready');await new Promise(r=>setTimeout(r,1800));fs.writeFileSync("+json.dumps(str(marker))+",'late');});")
        p=self.approved()
        script="from bastion.nodechecks import run;from bastion.runtime import Runtime;from bastion.store import Store;import sys;run(Runtime(Store(sys.argv[1])),sys.argv[2],sys.argv[3])"
        child=subprocess.Popen([sys.executable,'-c',script,str(self.root),p['check'],p['digest']],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+5
            while not ready.exists() and child.poll() is None and time.monotonic()<deadline:time.sleep(0.02)
            self.assertTrue(ready.exists(),'fixture never started')
            child.kill();child.wait(timeout=3)
            time.sleep(2)
            self.assertFalse(marker.exists(),'owned Node work survived controller loss')
            self.assertEqual(nodechecks.inspect(self.runtime,p['check'])['state'],'running')
            with self.assertRaisesRegex(BastionError,'reconciliation'):nodechecks.run(self.runtime,p['check'],p['digest'])
        finally:
            if child.poll() is None:child.kill();child.wait()
