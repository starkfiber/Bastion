import copy
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bastion import scheduling
from bastion.core import BastionError
from bastion.runtime import Runtime
from bastion.store import Store


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.runtime=Runtime(Store(self.root))

    def planned(self):
        return scheduling.plan(self.runtime,{'intervalSeconds':300,'maxJobs':2,'maxWallSeconds':120})

    def prepared(self):
        p=self.planned();scheduling.apply(self.runtime,p['digest']);return p

    def signature(self,p):
        c=p['plan']['configuration']
        return c['label']+' '+c['python']['path']+' '+c['runnerPath']

    def test_plan_is_pinned_bounded_and_does_not_install_or_approve(self):
        with patch.object(scheduling,'_launchctl') as launch:
            p=self.planned();c=p['plan']['configuration'];plist=plistlib.loads(scheduling._plist(c))
            self.assertFalse(p['installed']);self.assertFalse(Path(c['runnerPath']).exists());launch.assert_not_called()
        self.assertEqual(plist['ProgramArguments'],[c['python']['path'],'-I','-B',c['runnerPath']])
        self.assertFalse(plist['KeepAlive']);self.assertFalse(plist['RunAtLoad'])
        self.assertEqual(plist['StandardOutPath'],'/dev/null');self.assertEqual(plist['StandardErrorPath'],'/dev/null')
        self.assertIn('queueing.py',c['modulePins']);self.assertEqual(plist['StartInterval'],300)
        with self.runtime.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM checks WHERE approved IS NOT NULL').fetchone()[0],0)
        for spec in [{'intervalSeconds':60,'maxJobs':1,'maxWallSeconds':60}, {'intervalSeconds':True,'maxJobs':1,'maxWallSeconds':1}, {'intervalSeconds':300,'maxJobs':0,'maxWallSeconds':2}]:
            with self.assertRaises(BastionError):scheduling.plan(self.runtime,spec)

    def test_prepare_preserves_private_exact_artifacts_and_refuses_unknown_existing_path(self):
        with patch.object(scheduling,'_launchctl') as launch:
            p=self.prepared();c=p['plan']['configuration'];self.assertEqual(scheduling.apply(self.runtime,p['digest'])['state'],'prepared');launch.assert_not_called()
        self.assertEqual(Path(c['runnerPath']).stat().st_mode&0o777,0o600)
        self.assertEqual(Path(c['plistPath']).read_bytes(),scheduling._plist(c))
        p=self.planned();Path(p['plan']['configuration']['runnerPath']).parent.mkdir()
        with self.assertRaisesRegex(BastionError,'existing unrecorded'):scheduling.apply(self.runtime,p['digest'])
        with self.assertRaisesRegex(BastionError,'digest'):scheduling.apply(self.runtime,'0'*64)

    def test_install_requires_successful_bootstrap_and_matching_print_confirmation(self):
        p=self.planned();c=p['plan']['configuration'];target=c['domain']+'/'+c['label']
        with patch.object(scheduling.sys,'platform','darwin'),patch.object(scheduling,'_launchctl',side_effect=[(113,'not found'),(0,''),(0,self.signature(p))]) as launch:
            result=scheduling.apply(self.runtime,p['digest'],install=True)
        self.assertTrue(result['installed']);self.assertEqual(result['state'],'installed')
        self.assertEqual([x.args[0] for x in launch.call_args_list],[['print',target],['bootstrap',c['domain'],c['plistPath']],['print',target]])
        with patch.object(scheduling.sys,'platform','darwin'),patch.object(scheduling,'_launchctl',return_value=(0,self.signature(p))):
            self.assertTrue(scheduling.inspect(self.runtime,p['digest'])['installed'])
            self.assertTrue(scheduling.apply(self.runtime,p['digest'],install=True)['reused'])

    def test_missing_confirmation_and_bootstrap_failure_do_not_claim_installed(self):
        p=self.planned()
        with patch.object(scheduling.sys,'platform','darwin'),patch.object(scheduling,'_launchctl',side_effect=[(113,'missing'),(0,''),(0,'different job')]):
            with self.assertRaisesRegex(BastionError,'unconfirmed'):scheduling.apply(self.runtime,p['digest'],install=True)
        state=scheduling._get(self.runtime,'scheduler-state-'+p['digest'])
        self.assertFalse(state['installed']);self.assertEqual(state['state'],'installation-unconfirmed')
        p=self.planned()
        with patch.object(scheduling.sys,'platform','darwin'),patch.object(scheduling,'_launchctl',side_effect=[(113,'missing'),(5,'denied')]):
            with self.assertRaisesRegex(BastionError,'bootstrap failed'):scheduling.apply(self.runtime,p['digest'],install=True)
        self.assertFalse(scheduling._get(self.runtime,'scheduler-state-'+p['digest'])['installed'])

    def test_preexisting_foreign_job_or_tampered_artifacts_are_refused(self):
        p=self.prepared()
        with patch.object(scheduling.sys,'platform','darwin'),patch.object(scheduling,'_launchctl',return_value=(0,'foreign job')) as launch:
            with self.assertRaisesRegex(BastionError,'already loaded'):scheduling.apply(self.runtime,p['digest'],install=True)
            self.assertEqual(launch.call_count,1)
        Path(p['plan']['configuration']['runnerPath']).write_text('tampered')
        with self.assertRaisesRegex(BastionError,'artifact identity'):scheduling.inspect(self.runtime,p['digest'])

    def test_changed_source_platform_and_symlink_refusals(self):
        p=self.prepared();changed=dict(p['plan']['configuration']['modulePins']);changed['queueing.py']='0'*64
        with patch.object(scheduling,'_pins',return_value=changed):
            with self.assertRaisesRegex(BastionError,'source changed'):scheduling.apply(self.runtime,p['digest'])
            with patch.object(scheduling.sys,'platform','linux'):
                self.assertFalse(scheduling.inspect(self.runtime,p['digest'])['sourceCurrent'])
        with patch.object(scheduling.sys,'platform','linux'):
            with self.assertRaisesRegex(BastionError,'requires macOS'):scheduling.apply(self.runtime,p['digest'],install=True)
        runner=Path(p['plan']['configuration']['runnerPath']);runner.unlink();runner.symlink_to('/dev/null')
        with self.assertRaisesRegex(BastionError,'symlink'):scheduling.apply(self.runtime,p['digest'])

    def test_uninstall_targets_only_owned_job_and_retains_evidence(self):
        p=self.prepared();c=p['plan']['configuration'];target=c['domain']+'/'+c['label']
        with patch.object(scheduling,'_launchctl',side_effect=[(0,self.signature(p)),(0,''),(113,'missing')]) as launch:
            result=scheduling.uninstall(self.runtime,p['digest'])
        self.assertEqual([x.args[0] for x in launch.call_args_list],[['print',target],['bootout',target],['print',target]])
        self.assertFalse(result['installed']);self.assertTrue(Path(c['runnerPath']).exists())
        with patch.object(scheduling,'_launchctl',return_value=(0,'someone else')) as launch:
            with self.assertRaisesRegex(BastionError,'another job'):scheduling.uninstall(self.runtime,p['digest'])
            self.assertEqual(launch.call_count,1)

    def test_pinned_runner_executes_empty_queue_and_refuses_changed_pin(self):
        p=self.prepared();c=p['plan']['configuration']
        child=subprocess.run([c['python']['path'],'-I','-B',c['runnerPath']],stdin=subprocess.DEVNULL,capture_output=True,timeout=5)
        self.assertEqual(child.returncode,0,child.stderr.decode())
        with self.runtime.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM worker_queue').fetchone()[0],0)
        altered=copy.deepcopy(c);altered['modulePins']['queueing.py']='0'*64
        script=self.root/'refused.py';script.write_bytes(scheduling._runner(altered))
        child=subprocess.run([c['python']['path'],'-I','-B',str(script)],capture_output=True,timeout=5)
        self.assertNotEqual(child.returncode,0);self.assertIn(b'source changed',child.stderr)

    def test_launchctl_wrapper_caps_actual_local_child_output_and_time(self):
        # Only Python fixtures are run; this test never calls launchd.
        with patch.object(scheduling.sys,'platform','darwin'),patch.object(scheduling,'LAUNCHCTL',sys.executable):
            code,text=scheduling._launchctl(['-c','print("small")'])
            self.assertEqual(code,0);self.assertEqual(text.strip(),'small')
            with self.assertRaisesRegex(BastionError,'output budget'):
                scheduling._launchctl(['-c','print("x"*70000)'])
