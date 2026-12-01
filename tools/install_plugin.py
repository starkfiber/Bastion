#!/usr/bin/env python3
"""Stage and install the reviewed product plugin through Codex's supported CLI.

No journal migration or native binary import. Installation is once-only per stage:
if interrupted, inspect the retained receipts instead of silently retrying it.
"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = 'local-ai-harness@rf2-harness-local'


def require(ok, message):
    if not ok:
        raise ValueError(message)


def encode(value):
    return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def exact(value):
    path = Path(value).expanduser()
    require(path.is_absolute() and path == path.resolve(), 'absolute canonical path required')
    return path


def inventory(root):
    result = {}
    require(root.is_dir() and not root.is_symlink(), 'regular payload directory required')
    for item in sorted(root.rglob('*')):
        require(not item.is_symlink(), 'payload symlink refused')
        if item.is_file():
            result[item.relative_to(root).as_posix()] = sha(item.read_bytes())
        else:
            require(item.is_dir(), 'nonregular payload object refused')
    return result


def exclusive_json(path, value):
    with path.open('xb') as stream:
        os.chmod(path, 0o600)
        stream.write(encode(value)); stream.flush(); os.fsync(stream.fileno())


def previous_marketplace(profile):
    """Read only the selected marketplace table; unrelated registrations stay opaque."""
    config = profile / 'config.toml'
    if not config.exists():
        return []
    require(config.is_file() and not config.is_symlink() and config.stat().st_size <= 1048576,
            'unsupported profile configuration')
    selected, found, values = False, False, {}
    headers = ('[marketplaces.rf2-harness-local]', '[marketplaces."rf2-harness-local"]')
    for raw in config.read_text().splitlines():
        line = raw.strip()
        if line.startswith('['):
            selected = line in headers
            if selected:
                require(not found, 'duplicate marketplace configuration'); found = True
            continue
        if selected and line and not line.startswith('#'):
            require('=' in line, 'unsupported marketplace configuration')
            key, value = map(str.strip, line.split('=', 1))
            require(key in ('source_type', 'source') and key not in values,
                    'unsupported selected marketplace configuration')
            values[key] = json.loads(value)
    if not found:
        return []
    require(set(values) == {'source_type', 'source'} and values['source_type'] == 'local',
            'selected marketplace must use a reviewed local source')
    return [{'name': 'rf2-harness-local', 'root': str(exact(values['source']))}]


def stage(marketplace):
    market = exact(marketplace)
    require(not market.exists(), 'new marketplace directory required; existing contents preserved')
    template = ROOT / 'plugin'
    inventory(template)
    manifest = json.loads((template / '.codex-plugin/plugin.json').read_text())
    version = manifest['version']
    require(re.fullmatch(r'\d+\.\d+\.\d+(?:-rc\.\d+)?', version), 'invalid plugin version')
    require(manifest['name'] == 'local-ai-harness', 'unexpected plugin name')
    tree = ast.parse((ROOT / 'bastion/__init__.py').read_text())
    versions = [ast.literal_eval(item.value) for item in tree.body if isinstance(item, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == '__version__' for target in item.targets)]
    require(versions == [version],
            'plugin and product versions differ')
    market.mkdir(mode=0o700)
    payload = market / 'plugins' / ('bastion-' + version)
    payload.parent.mkdir(); shutil.copytree(template, payload)
    python = payload / 'python' / 'bastion'; python.mkdir(parents=True)
    for source in sorted((ROOT / 'bastion').glob('*.py')):
        require(source.is_file() and not source.is_symlink(), 'regular Python source required')
        shutil.copyfile(source, python / source.name)
    require((python / '__main__.py').is_file(), 'product entry point missing')
    shutil.copyfile(ROOT / 'LICENSE', payload / 'LICENSE')
    # Absolute final paths are intentionally generated during staging: the
    # tested host does not expand plugin-root placeholders in MCP launchers.
    mcp = {'mcpServers': {'rf2_harness': {'command': str(Path(sys.executable).resolve()),
            'args': ['-I', '-B', str(payload / 'launcher.py')]}}}
    (payload / '.codex-plugin/mcp.json').write_bytes(encode(mcp))
    descriptor = {'name': 'rf2-harness-local', 'interface': {'displayName': 'RF² Harness Local'},
        'plugins': [{'name': 'local-ai-harness', 'source': {'source': 'local',
        'path': './plugins/' + payload.name}, 'policy': {'installation': 'AVAILABLE',
        'authentication': 'ON_INSTALL'}, 'category': 'Developer Tools'}]}
    (market / '.agents/plugins').mkdir(parents=True)
    (market / '.agents/plugins/marketplace.json').write_bytes(encode(descriptor))
    files = inventory(payload)
    plan = {'schema': 'bastion.plugin-install.v1', 'plugin': PLUGIN, 'version': version,
        'marketplace': str(market), 'payload': str(payload), 'files': files,
        'descriptorSha256': sha(encode(descriptor)), 'python': str(Path(sys.executable).resolve()),
        'nativeBundled': False, 'journalMigration': False, 'refreshRequired': True}
    exclusive_json(market / 'install-plan.json', plan)
    return {'staged': True, 'version': version, 'marketplace': str(market),
        'digest': sha(encode(plan)), 'files': len(files), 'installed': False}


def cli(codex, args, profile):
    env = dict(os.environ, CODEX_HOME=str(profile), PYTHONDONTWRITEBYTECODE='1')
    child = subprocess.Popen([str(codex), *args, '--json'], cwd=str(profile), env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    monitor = selectors.DefaultSelector()
    monitor.register(child.stdout, selectors.EVENT_READ); monitor.register(child.stderr, selectors.EVENT_READ)
    output, error, size = bytearray(), bytearray(), 0
    deadline = time.monotonic() + 45
    try:
        while monitor.get_map():
            require(time.monotonic() < deadline, 'Codex command timed out; inspect uncertain install')
            for key, _ in monitor.select(.05):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    monitor.unregister(key.fileobj); continue
                size += len(chunk)
                require(size <= 1048576, 'CLI response exceeded review limit')
                (output if key.fileobj is child.stdout else error).extend(chunk)
        child.wait(timeout=max(.01, deadline-time.monotonic()))
    finally:
        try: os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        child.wait(); monitor.close(); child.stdout.close(); child.stderr.close()
    completed = subprocess.CompletedProcess([str(codex), *args], child.returncode, bytes(output), bytes(error))
    return completed, {'command': args, 'exitCode': completed.returncode,
        'stdout': completed.stdout.decode(errors='replace'), 'stderr': completed.stderr.decode(errors='replace')}


def install(marketplace, digest, codex, home, replace_marketplace=False):
    market, codex, profile = map(exact, (marketplace, codex, home))
    require(codex.is_file() and os.access(codex, os.X_OK), 'executable Codex CLI required')
    require(profile.is_dir() and not profile.is_symlink(), 'existing profile directory required')
    plan = json.loads((market / 'install-plan.json').read_text())
    require(sha(encode(plan)) == digest, 'install plan digest mismatch')
    require(plan['marketplace'] == str(market), 'marketplace identity changed')
    require(inventory(Path(plan['payload'])) == plan['files'], 'staged payload changed')
    require(sha((market / '.agents/plugins/marketplace.json').read_bytes()) == plan['descriptorSha256'],
            'marketplace descriptor changed')
    prior = previous_marketplace(profile)
    different = bool(prior and prior[0].get('root') != str(market))
    require(not different or replace_marketplace,
            'existing marketplace has another source; explicit --replace-marketplace required')
    retained = market / 'previous-code'
    old_parent = profile / 'plugins/cache/rf2-harness-local/local-ai-harness'
    # The supported installer may remove earlier cache versions. Save their
    # exact code beforehand; never import their journals or other profile data.
    previous = {}
    if old_parent.exists():
        require(not old_parent.is_symlink(), 'previous plugin cache symlink refused')
        retained.mkdir(mode=0o700)
        for previous_root in sorted(old_parent.iterdir()):
            require(previous_root.is_dir() and not previous_root.is_symlink(), 'unexpected old plugin payload')
            previous[previous_root.name] = inventory(previous_root)
            shutil.copytree(previous_root, retained / previous_root.name)
    exclusive_json(market / 'install-start.json', {'digest': digest, 'profile': str(profile),
        'codex': str(codex), 'codexSha256': sha(codex.read_bytes()), 'previousCode': previous,
        'previousMarketplace': prior, 'replaceMarketplace': different})
    replies = []
    failure = None
    try:
        commands = ([['plugin', 'marketplace', 'remove', 'rf2-harness-local']] if different else [])
        commands += [['plugin', 'marketplace', 'add', str(market)], ['plugin', 'add', PLUGIN]]
        for args in commands:
            completed, reply = cli(codex, args, profile); replies.append(reply)
            require(completed.returncode == 0, 'Codex command failed; inspect retained CLI reply')
        value = json.loads(completed.stdout)
        target = profile / 'plugins/cache/rf2-harness-local/local-ai-harness' / plan['version']
        require(value.get('installedPath') == str(target), 'unexpected installed path')
        require(inventory(target) == plan['files'], 'installed payload differs from reviewed stage')
    except BaseException as error:
        failure = error
    finally:
        # Preserve code for already connected old MCP processes, without
        # changing marketplace/configuration metadata or overwriting bytes.
        for version, pins in previous.items():
            target = old_parent / version
            if target.exists():
                actual = inventory(target)
                require(all(name in pins and pins[name] == value for name, value in actual.items()),
                        'old code changed; refusing automatic overwrite')
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = Path(tempfile.mkdtemp(prefix='.bastion-preserve-', dir=str(target.parent)))
                try:
                    shutil.copytree(retained / version, temporary, dirs_exist_ok=True)
                    require(inventory(temporary) == pins, 'old code staging verification failed')
                    os.rename(temporary, target)
                finally:
                    if temporary.exists(): shutil.rmtree(temporary)
            for name in pins:
                destination = target / name
                if not destination.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    descriptor, temporary_name = tempfile.mkstemp(prefix='.bastion-preserve-', dir=str(destination.parent))
                    temporary = Path(temporary_name)
                    try:
                        with os.fdopen(descriptor, 'wb') as stream:
                            stream.write((retained / version / name).read_bytes())
                            os.fchmod(stream.fileno(), (retained / version / name).stat().st_mode & 0o777)
                            stream.flush(); os.fsync(stream.fileno())
                        require(sha(temporary.read_bytes()) == pins[name], 'old code file staging failed')
                        os.link(temporary, destination)
                    finally:
                        temporary.unlink(missing_ok=True)
            require(inventory(target) == pins, 'old code preservation incomplete')
        exclusive_json(market / 'install-reply.json', {'replies': replies,
            'oldCodePreserved': list(previous), 'error': str(failure) if failure else None})
    if failure:
        raise failure
    receipt = {'schema': 'bastion.plugin-install-receipt.v1', 'plugin': PLUGIN,
        'version': plan['version'], 'digest': digest, 'installedPath': str(target),
        'profile': str(profile), 'filesVerified': len(plan['files']),
        'oldCodePreserved': list(previous), 'refreshRequired': True,
        'nativeBundled': False, 'journalMigration': False,
        'previousMarketplace': prior, 'marketplaceReplaced': different}
    # target above may refer to preserved legacy code: use explicit new path.
    receipt['installedPath'] = str(profile / 'plugins/cache/rf2-harness-local/local-ai-harness' / plan['version'])
    exclusive_json(market / 'install-receipt.json', receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('stage', 'install'))
    parser.add_argument('--marketplace', required=True)
    parser.add_argument('--digest'); parser.add_argument('--codex'); parser.add_argument('--home')
    parser.add_argument('--replace-marketplace', action='store_true',
        help='Authorize replacing only the existing rf2-harness-local source through the supported CLI')
    args = parser.parse_args()
    try:
        result = stage(args.marketplace) if args.action == 'stage' else install(args.marketplace, args.digest, args.codex, args.home, args.replace_marketplace)
        print(json.dumps(result))
        return 0
    except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({'error': str(error)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
