"""Explicit macOS launchd registration for a pinned, bounded queue worker."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import selectors
import signal
import stat
import subprocess
import sys
import time
import uuid

from . import checks
from .core import BastionError, canonical, digest


LAUNCHCTL = '/bin/launchctl'


def _pins(root):
    values = {}
    total = 0
    for p in sorted(root.glob('*.py')):
        if p.is_symlink() or not p.is_file():
            raise BastionError('scheduler source must be regular files')
        content = p.read_bytes(); total += len(content)
        if len(values) >= 100 or total > 4 * 1024 * 1024:
            raise BastionError('scheduler source pin budget exceeded')
        values[p.name] = hashlib.sha256(content).hexdigest()
    if not {'__init__.py', 'queueing.py', 'scheduling.py'}.issubset(values):
        raise BastionError('scheduler source entry points unavailable')
    return values


def _runner(config):
    return ('''# Generated for one explicitly reviewed Bastion queue schedule.
import hashlib,json,pathlib,sys
config=json.loads(''' + repr(canonical(config)) + ''')
python=pathlib.Path(sys.executable).resolve(strict=True)
if str(python)!=config['python']['path'] or hashlib.sha256(python.read_bytes()).hexdigest()!=config['python']['sha256']:
 raise SystemExit('Bastion scheduler interpreter changed; re-plan required')
root=pathlib.Path(config['moduleRoot'])
if root.resolve(strict=True)!=root or root.is_symlink():
 raise SystemExit('Bastion scheduler module path changed')
actual={}
for p in sorted(root.glob('*.py')):
 if p.is_symlink() or not p.is_file(): raise SystemExit('Bastion scheduler source type changed')
 actual[p.name]=hashlib.sha256(p.read_bytes()).hexdigest()
if actual!=config['modulePins']:
 raise SystemExit('Bastion scheduler source changed; re-plan required')
sys.path.insert(0,str(root.parent))
from bastion.runtime import Runtime
from bastion.store import Store
from bastion.queueing import work
work(Runtime(Store(config['workspace'])),max_jobs=config['specification']['maxJobs'],max_wall_seconds=config['specification']['maxWallSeconds'])
''').encode()


def _plist(config):
    return plistlib.dumps({'Label': config['label'],
        'ProgramArguments': [config['python']['path'], '-I', '-B', config['runnerPath']],
        'WorkingDirectory': config['workspace'], 'StartInterval': config['specification']['intervalSeconds'],
        'RunAtLoad': False, 'KeepAlive': False, 'ProcessType': 'Background', 'Umask': 0o077,
        'StandardOutPath': '/dev/null', 'StandardErrorPath': '/dev/null'}, fmt=plistlib.FMT_XML, sort_keys=True)


def _set(runtime, key, value, event=None):
    with runtime.store.connect(write=True) as db:
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, canonical(value)))
        if event:
            runtime.store.event(db, 'scheduler', event, value)


def _get(runtime, key):
    with runtime.store.connect() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(row['value']) if row else None


def plan(runtime, specification):
    if not isinstance(specification, dict) or set(specification) != {'intervalSeconds', 'maxJobs', 'maxWallSeconds'}:
        raise BastionError('scheduler requires intervalSeconds, maxJobs and maxWallSeconds')
    limits = {'intervalSeconds': (60, 86400), 'maxJobs': (1, 100), 'maxWallSeconds': (1, 3600)}
    if any(type(specification[k]) is not int or not lo <= specification[k] <= hi for k, (lo, hi) in limits.items()):
        raise BastionError('invalid scheduler budgets')
    if specification['maxWallSeconds'] >= specification['intervalSeconds']:
        raise BastionError('scheduler worker wall budget must be smaller than interval')
    module_root = Path(__file__).resolve().parent
    artifact = runtime.store.root / 'scheduler' / uuid.uuid4().hex
    config = {'schema': 'bastion.scheduler.v1', 'specification': dict(specification),
        'workspace': str(runtime.store.workspace), 'python': checks.interpreter(),
        'moduleRoot': str(module_root), 'modulePins': _pins(module_root),
        'domain': 'gui/' + str(os.getuid()),
        'label': 'com.starkfiber.bastion.' + digest(str(runtime.store.workspace))[:16],
        'runnerPath': str(artifact / 'runner.py'), 'plistPath': str(artifact / 'worker.plist')}
    value = {'configuration': config, 'runnerSha256': hashlib.sha256(_runner(config)).hexdigest(),
        'plistSha256': hashlib.sha256(_plist(config)).hexdigest(),
        'authority': 'dispatch previously approved queued jobs only; never approve work',
        'limits': 'macOS logged-in user service; no wake, power-loss, sleep-time execution or hostile-code sandbox guarantee'}
    sha = digest(value)
    _set(runtime, 'scheduler-plan-' + sha, value, 'scheduler-planned')
    return {'digest': sha, 'plan': value, 'state': 'planned', 'installed': False}


def _load(runtime, claimed, current=False):
    if not isinstance(claimed, str) or len(claimed) != 64 or any(c not in '0123456789abcdef' for c in claimed):
        raise BastionError('invalid scheduler plan digest')
    value = _get(runtime, 'scheduler-plan-' + claimed)
    if value is None or digest(value) != claimed:
        raise BastionError('scheduler plan digest mismatch or unknown plan')
    c = value['configuration']
    if c['workspace'] != str(runtime.store.workspace) or c['domain'] != 'gui/' + str(os.getuid()):
        raise BastionError('scheduler project or account changed')
    if current and (c['python'] != checks.interpreter() or _pins(Path(c['moduleRoot'])) != c['modulePins']):
        raise BastionError('scheduler interpreter/source changed; re-plan required')
    if hashlib.sha256(_runner(c)).hexdigest() != value['runnerSha256'] or hashlib.sha256(_plist(c)).hexdigest() != value['plistSha256']:
        raise BastionError('scheduler generated artifact identity mismatch')
    return value


def _private_directory(p, create=False):
    if p.is_symlink():
        raise BastionError('scheduler directory symlink refused')
    if create:
        p.mkdir(mode=0o700, exist_ok=True)
    s = p.stat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise BastionError('scheduler directory must be private and owned')


def _artifacts(runtime, claimed, value):
    c = value['configuration']; parent = runtime.store.root / 'scheduler'
    _private_directory(parent)
    folder = Path(c['runnerPath']).parent
    if folder.parent != parent or not folder.name or len(folder.name) != 32 or any(ch not in '0123456789abcdef' for ch in folder.name):
        raise BastionError('scheduler artifact path mismatch')
    _private_directory(folder)
    expected = {'runner.py': _runner(c), 'worker.plist': _plist(c), 'plan.json': canonical({'digest': claimed, 'plan': value}).encode()}
    for name, content in expected.items():
        p = folder / name
        if p.is_symlink():
            raise BastionError('scheduler artifact symlink refused')
        s = p.stat()
        if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077 or s.st_nlink != 1 or p.read_bytes() != content:
            raise BastionError('scheduler retained artifact identity mismatch')


def _launchctl(arguments):
    if sys.platform != 'darwin':
        raise BastionError('scheduler installation requires macOS launchd')
    child = subprocess.Popen([LAUNCHCTL, *arguments], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    monitor = selectors.DefaultSelector(); monitor.register(child.stdout, selectors.EVENT_READ)
    data = bytearray(); deadline = time.monotonic() + 5
    try:
        while monitor.get_map():
            if time.monotonic() >= deadline:
                raise BastionError('launchctl five-second budget exhausted')
            for key, _ in monitor.select(.05):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    monitor.unregister(key.fileobj); continue
                if len(data) + len(chunk) > 65536:
                    raise BastionError('launchctl output budget exhausted')
                data.extend(chunk)
        child.wait(timeout=max(.001, deadline - time.monotonic()))
        return child.returncode, data.decode(errors='replace')
    except subprocess.TimeoutExpired as exc:
        raise BastionError('launchctl five-second budget exhausted') from exc
    finally:
        try: os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        child.wait(timeout=1)
        monitor.close(); child.stdout.close()


def _target(c):
    return c['domain'] + '/' + c['label']


def _matches(c, output):
    return c['label'] in output and c['runnerPath'] in output and c['python']['path'] in output


def apply(runtime, claimed, install=False):
    if type(install) is not bool:
        raise BastionError('scheduler install must be boolean')
    value = _load(runtime, claimed, current=True); c = value['configuration']
    with runtime.store.execution_lock('scheduler-control'):
        state = _get(runtime, 'scheduler-state-' + claimed)
        if state is None:
            parent = runtime.store.root / 'scheduler'; _private_directory(parent, create=True)
            folder = Path(c['runnerPath']).parent
            if folder.exists() or folder.is_symlink():
                raise BastionError('scheduler refuses an existing unrecorded artifact directory')
            folder.mkdir(mode=0o700)
            for name, content in {'runner.py': _runner(c), 'worker.plist': _plist(c), 'plan.json': canonical({'digest': claimed, 'plan': value}).encode()}.items():
                fd = os.open(str(folder / name), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(content); stream.flush(); os.fsync(stream.fileno())
            state = {'digest': claimed, 'state': 'prepared', 'installed': False, 'plistPath': c['plistPath']}
            _set(runtime, 'scheduler-state-' + claimed, state, 'scheduler-prepared')
        _artifacts(runtime, claimed, value)
        if not install:
            return dict(state, installationRequested=False)
        if sys.platform != 'darwin':
            raise BastionError('scheduler installation requires macOS launchd')
        code, output = _launchctl(['print', _target(c)])
        if code == 0:
            if state['state'] == 'installed' and _matches(c, output):
                return dict(state, reused=True)
            raise BastionError('scheduler label already loaded; exact owned replacement must be uninstalled first')
        code, output = _launchctl(['bootstrap', c['domain'], c['plistPath']])
        if code != 0:
            raise BastionError('launchctl bootstrap failed: ' + output[:1000])
        code, output = _launchctl(['print', _target(c)])
        confirmed = code == 0 and _matches(c, output)
        state = {'digest': claimed, 'state': 'installed' if confirmed else 'installation-unconfirmed',
            'installed': confirmed, 'plistPath': c['plistPath'], 'target': _target(c)}
        _set(runtime, 'scheduler-state-' + claimed, state, 'scheduler-' + state['state'])
        if not confirmed:
            raise BastionError('scheduler bootstrap returned but job identity is unconfirmed; inspect before retrying')
        return state


def inspect(runtime, claimed):
    value = _load(runtime, claimed); c = value['configuration']
    state = _get(runtime, 'scheduler-state-' + claimed)
    if state is not None:
        _artifacts(runtime, claimed, value)
    try:
        _load(runtime, claimed, current=True); current = True
    except BastionError:
        current = False
    result = {'digest': claimed, 'state': state['state'] if state else 'planned', 'plan': value,
        'sourceCurrent': current, 'installed': False, 'observedLoaded': None,
        'scope': value['limits']}
    if sys.platform == 'darwin' and state is not None:
        code, output = _launchctl(['print', _target(c)])
        result['observedLoaded'] = code == 0
        result['installed'] = code == 0 and _matches(c, output)
        result['jobIdentityMatches'] = result['installed']
    return result


def uninstall(runtime, claimed):
    value = _load(runtime, claimed); c = value['configuration']
    with runtime.store.execution_lock('scheduler-control'):
        state = _get(runtime, 'scheduler-state-' + claimed)
        if state is None:
            raise BastionError('scheduler has no retained installation state')
        _artifacts(runtime, claimed, value)
        code, output = _launchctl(['print', _target(c)])
        if code == 0:
            if not _matches(c, output):
                raise BastionError('loaded scheduler identity differs; refusing to remove another job')
            code, output = _launchctl(['bootout', _target(c)])
            if code != 0:
                raise BastionError('launchctl bootout failed: ' + output[:1000])
            code, _ = _launchctl(['print', _target(c)])
            if code == 0:
                raise BastionError('scheduler remains loaded after bootout')
        state = {'digest': claimed, 'state': 'uninstalled', 'installed': False,
            'plistPath': c['plistPath'], 'artifactsPreserved': True,
            'effects': 'future schedule removed; active or completed task effects are not reversed'}
        _set(runtime, 'scheduler-state-' + claimed, state, 'scheduler-uninstalled')
        return state
