"""Meaningful product packaging and workspace-bound MCP launch checks."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('bastion_install_plugin', SOURCE / 'tools/install_plugin.py')
installer = importlib.util.module_from_spec(spec); spec.loader.exec_module(installer)


class PluginInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / 'source'; self.source.mkdir()
        shutil.copytree(SOURCE / 'plugin', self.source / 'plugin')
        shutil.copytree(SOURCE / 'bastion', self.source / 'bastion', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copyfile(SOURCE / 'LICENSE', self.source / 'LICENSE')
        version = json.loads((self.source / 'plugin/.codex-plugin/plugin.json').read_text())['version']
        (self.source / 'bastion/__init__.py').write_text('__version__ = ' + json.dumps(version) + '\n')
        self.old = installer.ROOT; installer.ROOT = self.source
        self.market = self.root / 'market'

    def tearDown(self):
        installer.ROOT = self.old; self.tmp.cleanup()

    def test_exact_payload_mcp_workspace_and_exclusive_stage(self):
        result = installer.stage(str(self.market))
        self.assertFalse(result['installed'])
        plan = json.loads((self.market / 'install-plan.json').read_text())
        self.assertEqual(result['digest'], installer.sha(installer.encode(plan)))
        self.assertEqual(plan['files'], installer.inventory(Path(plan['payload'])))
        self.assertFalse(any('.bastion' in name or '__pycache__' in name for name in plan['files']))
        workspace = self.root / 'project'; workspace.mkdir()
        mcp = json.loads((Path(plan['payload']) / '.codex-plugin/mcp.json').read_text())['mcpServers']['rf2_harness']
        requests = [dict(jsonrpc='2.0', id=1, method='initialize', params={}),
                    dict(jsonrpc='2.0', id=2, method='tools/list')]
        result = subprocess.run([mcp['command'], *mcp['args']], cwd=str(workspace),
            env=dict(os.environ, BASTION_WORKSPACE=str(workspace)),
            input=''.join(json.dumps(r)+'\n' for r in requests), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(responses[0]['result']['serverInfo']['version'], plan['version'])
        names = {tool['name'] for tool in responses[1]['result']['tools']}
        self.assertIn('bastion_progress', names)
        self.assertIn('bastion_plan', names)
        self.assertTrue((workspace / '.bastion').is_dir())
        self.assertFalse((Path(plan['payload']) / '.bastion').exists())
        with self.assertRaisesRegex(ValueError, 'new marketplace'):
            installer.stage(str(self.market))

    def test_changed_payload_and_wrong_digest_refused_before_cli(self):
        result = installer.stage(str(self.market))
        profile = self.root / 'profile'; profile.mkdir()
        # Any executable is sufficient: these refusals must happen before it runs.
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            installer.install(str(self.market), '0'*64, str(Path(sys.executable).resolve()), str(profile))
        self.assertFalse((self.market / 'install-start.json').exists())
        plan = json.loads((self.market / 'install-plan.json').read_text())
        (Path(plan['payload']) / 'launcher.py').write_text('raise SystemExit(0)\n')
        with self.assertRaisesRegex(ValueError, 'payload changed'):
            installer.install(str(self.market), result['digest'], str(Path(sys.executable).resolve()), str(profile))
        self.assertFalse((self.market / 'install-start.json').exists())

    def test_launcher_refuses_payload_as_workspace(self):
        installer.stage(str(self.market))
        plan = json.loads((self.market / 'install-plan.json').read_text())
        payload = Path(plan['payload'])
        result = subprocess.run([sys.executable, '-I', '-B', str(payload / 'launcher.py')],
            cwd=str(payload), env=dict(os.environ, BASTION_WORKSPACE=str(payload)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('outside the installed plugin payload', result.stderr)
        self.assertFalse((payload / '.bastion').exists())

    def test_marketplace_read_ignores_unrelated_broken_sources(self):
        profile = self.root / 'profile'; profile.mkdir()
        (profile / 'config.toml').write_text('[marketplaces.unrelated]\nsource = "/missing/unrelated"\n'
            '[marketplaces.rf2-harness-local]\nsource_type = "local"\nsource = ' +
            json.dumps(str(self.root / 'old-market')) + '\n[plugins.other]\nenabled = true\n')
        self.assertEqual(installer.previous_marketplace(profile),
            [{'name': 'rf2-harness-local', 'root': str(self.root / 'old-market')}])
        (profile / 'config.toml').write_text('[marketplaces.rf2-harness-local]\n'
            'source_type = "git"\nsource = "https://example.invalid/repo"\n')
        with self.assertRaisesRegex(ValueError, 'reviewed local source'):
            installer.previous_marketplace(profile)


if __name__ == '__main__':
    unittest.main()
