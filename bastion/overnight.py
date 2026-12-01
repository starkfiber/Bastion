"""Bounded goal -> fresh Codex call -> immutable acceptance tests.

Generated code runs with host permissions under an explicit goal approval. Copies,
process groups and Codex workspace policy are not a hostile-code sandbox.
"""
import hashlib
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import time
import uuid

from .core import BastionError, canonical, digest, identifier
from .runtime import Runtime
from .store import Store, runtime_digest

TRUST = 'generated-local-code; host-permissions; not-os-sandboxed'
# A separate supervisor survives loss of the controller long enough to stop its group.
SUPERVISOR = r'''import os,sys,time,threading,signal,subprocess
parent=int(sys.argv[1]); wall=float(sys.argv[2]); stop=threading.Event()
if os.getppid()!=parent or os.getpid()!=os.getpgrp(): raise SystemExit(125)
def watch():
 end=time.monotonic()+wall
 while not stop.wait(.05):
  if os.getppid()!=parent or time.monotonic()>=end: os.killpg(os.getpgrp(),signal.SIGKILL)
threading.Thread(target=watch,daemon=True).start()
try:
 with open(sys.argv[3],'rb') as prompt:
  p=subprocess.Popen(sys.argv[4:],stdin=prompt)
  code=p.wait()
finally: stop.set()
raise SystemExit(code)
'''


def _sha(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(65536),b''): value.update(chunk)
    return value.hexdigest()


def _schema(store):
    with store.connect(write=True) as db:
        db.execute('CREATE TABLE IF NOT EXISTS overnight (id TEXT PRIMARY KEY,plan TEXT NOT NULL,digest TEXT NOT NULL,state TEXT NOT NULL,approved TEXT,receipt TEXT,receipt_digest TEXT,error TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS overnight_stops (id TEXT PRIMARY KEY,digest TEXT NOT NULL,reason TEXT NOT NULL)')


def _files(runtime, names):
    if not isinstance(names,list) or not 1<=len(names)<=100 or any(not isinstance(n,str) for n in names) or len(set(names))!=len(names):
        raise BastionError('goal requires 1..100 unique pinned files')
    for name in names:
        if not isinstance(name,str) or not name or name!=Path(name).as_posix() or any(p.startswith('.') for p in Path(name).parts):
            raise BastionError('goal files require normalized visible relative paths')
    pins={name:_sha(runtime.store.project_file(name)) for name in names}
    if sum(runtime.store.project_file(n).stat().st_size for n in names)>4*1024*1024:
        raise BastionError('goal source exceeds 4 MiB')
    return pins


def plan(runtime, manifest):
    _schema(runtime.store)
    fields={'goal','files','editableFiles','acceptance','codex','budgets','trust'}
    if not isinstance(manifest,dict) or set(manifest)!=fields or manifest['trust']!=TRUST:
        raise BastionError('goal requires exact manifest and explicit generated-code trust boundary')
    if not isinstance(manifest['goal'],str) or not manifest['goal'].strip() or len(manifest['goal'])>8000:
        raise BastionError('goal requires 1..8000 characters')
    pins=_files(runtime,manifest['files'])
    editable=manifest['editableFiles']
    if not isinstance(editable,list) or not editable or any(not isinstance(n,str) for n in editable) or len(set(editable))!=len(editable) or not set(editable)<=set(pins):
        raise BastionError('editableFiles must be a unique nonempty subset of pinned files')
    acceptance=manifest['acceptance']
    if not isinstance(acceptance,dict) or acceptance.get('recipe') not in ('python-unittest','node-test') or set(acceptance.get('files',[]))!=set(pins):
        raise BastionError('acceptance must name the exact pinned files and a supported recipe')
    tests=acceptance.get('testFiles') if acceptance['recipe']=='node-test' else [m.replace('.','/')+'.py' for m in acceptance.get('testModules',[])]
    if not tests or not set(tests)<=set(pins)-set(editable):
        raise BastionError('acceptance tests must be immutable pinned files')
    # Validate the reviewed acceptance manifest without creating a job in the real journal.
    from . import tasking
    import tempfile
    with tempfile.TemporaryDirectory(prefix='bastion-goal-validation-') as temporary:
        target=Path(temporary)
        for name in pins:
            p=target/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(runtime.store.project_file(name).read_bytes())
        tasking.plan(Runtime(Store(target)),acceptance)
    codex=manifest['codex']
    if not isinstance(codex,dict) or set(codex)!={'path','sha256'}:
        raise BastionError('codex requires canonical executable path and sha256')
    executable=Path(codex['path'])
    if not executable.is_absolute() or str(executable.resolve())!=str(executable) or not executable.is_file() or not os.access(executable,os.X_OK) or _sha(executable)!=codex['sha256']:
        raise BastionError('Codex executable identity mismatch')
    limits={'maxEpochs':(1,5),'maxWallSeconds':(1,3600),'maxOutputBytes':(1024,1048576),'maxStateBytes':(1048576,1073741824)}
    budgets=manifest['budgets']
    if not isinstance(budgets,dict) or set(budgets)!=set(limits) or any(type(budgets[k]) is not int or not lo<=budgets[k]<=hi for k,(lo,hi) in limits.items()):
        raise BastionError('invalid goal budgets')
    value={'schema':'bastion.overnight.v1','manifest':manifest,'sources':pins,'workspace':str(runtime.store.workspace),
        'runtimeDigest':runtime_digest(),'interpreter':{'path':str(Path(sys.executable).resolve()),'sha256':_sha(Path(sys.executable).resolve())},'native':runtime.native.identity if runtime.native else None,
        'scope':'fresh Codex sessions on disposable copies; generated code with host permissions; no deployment or automatic source promotion; provider session cap only; internal model request count and token/dollar spend unbounded by this driver'}
    identity=uuid.uuid4().hex;claimed=digest(value)
    with runtime.store.connect(write=True) as db:
        db.execute("INSERT INTO overnight(id,plan,digest,state) VALUES(?,?,?,'draft')",(identity,canonical(value),claimed))
        runtime.store.event(db,identity,'overnight-planned',{'digest':claimed})
    return {'goal':identity,'digest':claimed,'state':'draft','plan':value}


def inspect(runtime, identity):
    identifier(identity);_schema(runtime.store)
    with runtime.store.connect() as db: row=db.execute('SELECT * FROM overnight WHERE id=?',(identity,)).fetchone()
    if not row: raise BastionError('goal not found')
    value=json.loads(row['plan'])
    if digest(value)!=row['digest'] or value['workspace']!=str(runtime.store.workspace):
        raise BastionError('goal identity mismatch')
    return {'goal':identity,'digest':row['digest'],'state':row['state'],'approved':row['approved'],'plan':value,
        'receipt':json.loads(row['receipt']) if row['receipt'] else None,'receiptDigest':row['receipt_digest'],'error':row['error']}


def _bound(runtime, identity, claimed, live=True):
    item=inspect(runtime,identity);value=item['plan'];manifest=value['manifest']
    from .native import configured
    configured_native=configured(runtime.store)
    if item['digest']!=claimed or value['runtimeDigest']!=runtime_digest() or value['interpreter']!={'path':str(Path(sys.executable).resolve()),'sha256':_sha(Path(sys.executable).resolve())} or value['native']!=(configured_native.identity if configured_native else None) or value['native']!=(runtime.native.identity if runtime.native else None):
        raise BastionError('goal plan/runtime/native identity mismatch')
    if live and (_files(runtime,manifest['files'])!=value['sources'] or _sha(Path(manifest['codex']['path']))!=manifest['codex']['sha256']):
        raise BastionError('goal source or Codex identity changed')
    return item


def approve(runtime,identity,claimed):
    from .retention import guard
    item=_bound(runtime,identity,claimed)
    guard(runtime,reserve_bytes=item['plan']['manifest']['budgets']['maxStateBytes']+65536)
    with runtime.store.execution_lock('overnight-'+identity):
        item=_bound(runtime,identity,claimed)
        if item['state'] not in ('draft','approved'): raise BastionError('goal cannot be approved; interrupted calls require reconciliation')
        with runtime.store.connect(write=True) as db:
            db.execute("UPDATE overnight SET state='approved',approved=? WHERE id=?",(claimed,identity))
            runtime.store.event(db,identity,'overnight-approved',{'digest':claimed})
    return {'goal':identity,'digest':claimed,'state':'approved'}



def _stop(runtime,identity):
    with runtime.store.connect() as db:
        row=db.execute('SELECT reason FROM overnight_stops WHERE id=?',(identity,)).fetchone()
    return row['reason'] if row else None


def cancel(runtime,identity,claimed,reason):
    item=inspect(runtime,identity)
    if item['digest']!=claimed: raise BastionError('goal cancellation digest mismatch')
    if not isinstance(reason,str) or not reason.strip() or len(reason)>1000: raise BastionError('goal cancellation requires bounded reason')
    with runtime.store.connect(write=True) as db:
        current=db.execute('SELECT state FROM overnight WHERE id=?',(identity,)).fetchone()['state']
        if current in ('passed','failed','uncertain'): return {'goal':identity,'state':current,'terminal':True}
        db.execute('INSERT OR IGNORE INTO overnight_stops VALUES(?,?,?)',(identity,claimed,reason))
        runtime.store.event(db,identity,'overnight-cancel-requested',{'digest':claimed,'reason':reason})
    return {'goal':identity,'state':'cancel-requested','terminal':False}


def _root(runtime,identity):
    parent=runtime.store.root/'overnight'
    if parent.is_symlink() or (parent/identity).is_symlink(): raise BastionError('goal artifact symlink refused')
    parent.mkdir(mode=0o700,exist_ok=True)
    return parent/identity


def _walk(folder, max_entries=10000):
    seen=0
    def visit(directory,depth):
        nonlocal seen
        if depth>32: raise BastionError('goal artifact depth exceeded')
        with os.scandir(directory) as entries:
            for entry in entries:
                seen+=1
                if seen>max_entries: raise BastionError('goal artifact entry budget exceeded')
                info=entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode): yield from visit(Path(entry.path),depth+1)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink==1: yield Path(entry.path),info.st_size
                else: raise BastionError('goal artifacts require regular unlinked files')
    yield from visit(folder,0)


def _state_bytes(folder):
    return sum(size for _,size in _walk(folder))


def _inventory(folder):
    files={};total=0
    for p,size in _walk(folder,2000):
        total+=size
        if size>1024*1024 or total>4*1024*1024 or len(files)>=100: raise BastionError('generated source budget exceeded')
        files[p.relative_to(folder).as_posix()]=_sha(p)
    return files


def _call(runtime,identity,manifest,workspace,prompt_path,log_path,deadline,remaining):
    command=[manifest['codex']['path'],'exec','--ignore-user-config','--skip-git-repo-check','--sandbox','workspace-write','--cd',str(workspace),'--ephemeral','--json','--color','never','-']
    env={k:os.environ[k] for k in ('HOME','PATH','TMPDIR','LANG','CODEX_HOME','OPENAI_API_KEY') if k in os.environ}
    child=subprocess.Popen([sys.executable,'-I','-B','-c',SUPERVISOR,str(os.getpid()),str(max(.01,deadline-time.monotonic())),str(prompt_path)]+command,
        cwd=str(workspace),env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
    monitor=selectors.DefaultSelector();monitor.register(child.stdout,selectors.EVENT_READ)
    used=0;reason=None
    try:
        with log_path.open('xb') as log:
            while monitor.get_map():
                if _stop(runtime,identity): reason='cancellation requested';break
                if time.monotonic()>=deadline: reason='wall budget exhausted';break
                try:
                    if _state_bytes(log_path.parent.parent)>manifest['budgets']['maxStateBytes']:
                        reason='state budget exhausted';break
                except (OSError,BastionError):
                    reason='unsafe or unavailable generated state';break
                for key,_ in monitor.select(.05):
                    chunk=os.read(key.fd,4096)
                    if not chunk: monitor.unregister(key.fileobj);continue
                    kept=chunk[:max(0,remaining-used)];log.write(kept);used+=len(kept)
                    if len(kept)!=len(chunk): reason='output budget exhausted';break
                if reason: break
        if not reason:
            try: child.wait(timeout=max(.01,deadline-time.monotonic()))
            except subprocess.TimeoutExpired: reason='wall budget exhausted'
    finally:
        try: os.killpg(child.pid,signal.SIGKILL)
        except ProcessLookupError: pass
        child.wait();monitor.close();child.stdout.close()
    return {'exitCode':child.returncode,'outputBytes':used,'stopReason':reason,'logSha256':_sha(log_path),'command':command}


def run(runtime,identity,claimed):
    from .retention import guard
    item=_bound(runtime,identity,claimed)
    if item['state'] in ('passed','failed'): return dict(report(runtime,identity),reused=True)
    guard(runtime,reserve_bytes=item['plan']['manifest']['budgets']['maxStateBytes']+65536)
    with runtime.store.execution_lock('overnight-worker'), runtime.store.execution_lock('overnight-'+identity):
        item=_bound(runtime,identity,claimed)
        if item['state'] in ('passed','failed'): return dict(report(runtime,identity),reused=True)
        if item['state']=='running':
            with runtime.store.connect(write=True) as db:
                db.execute("UPDATE overnight SET state='uncertain',error='controller interrupted; no implicit provider retry' WHERE id=?",(identity,))
                runtime.store.event(db,identity,'overnight-uncertain',{'reason':'controller interrupted'})
            raise BastionError('goal interrupted; provider effects uncertain; no implicit retry')
        if item['state']!='approved' or item['approved']!=claimed:
            raise BastionError('goal unapproved or uncertain; no implicit retry')
        value=item['plan'];manifest=value['manifest'];root=_root(runtime,identity)
        if root.exists(): raise BastionError('goal artifacts exist; inspect interrupted evidence')
        root.mkdir(mode=0o700)
        deadline=time.monotonic()+manifest['budgets']['maxWallSeconds'];output=0;epochs=[];previous=None;passed=False;error=None;uncertain=False
        with runtime.store.connect(write=True) as db:
            db.execute("UPDATE overnight SET state='running' WHERE id=?",(identity,))
            runtime.store.event(db,identity,'overnight-started',{'digest':claimed})
        try:
            for index in range(manifest['budgets']['maxEpochs']):
                guard(runtime)
                goal_bytes=_state_bytes(root)
                if goal_bytes>=manifest['budgets']['maxStateBytes']: error='goal state budget exhausted';break
                if _stop(runtime,identity): error='cancellation requested';break
                if time.monotonic()>=deadline or output>=manifest['budgets']['maxOutputBytes']: error='cumulative goal budget exhausted';break
                if _sha(Path(manifest['codex']['path']))!=manifest['codex']['sha256']: raise BastionError('Codex identity changed')
                epoch=root/('epoch-%02d'%(index+1));epoch.mkdir(mode=0o700);workspace=epoch/'workspace';workspace.mkdir(mode=0o700)
                for name,wanted in value['sources'].items():
                    source=(previous/name) if previous else runtime.store.project_file(name)
                    content=source.read_bytes()
                    if not previous and hashlib.sha256(content).hexdigest()!=wanted: raise BastionError('goal source changed during copy')
                    target=workspace/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
                prompt='Implement this bounded goal in the current disposable workspace. Edit ONLY '+canonical(manifest['editableFiles'])+'. Do not change acceptance tests, create extra files, install dependencies, use the network, deploy, publish, or access other projects.\nGOAL:\n'+manifest['goal']+'\nIMMUTABLE ACCEPTANCE:\n'+canonical(manifest['acceptance'])+'\nPREVIOUS RESULT:\n'+canonical(epochs[-1] if epochs else None)+'\nReport the implemented change and unresolved limitations.\n'
                prompt_path=epoch/'prompt.txt';prompt_path.write_text(prompt)
                started={'epoch':index+1,'promptSha256':_sha(prompt_path),'planDigest':claimed,'state':'provider-started'}
                (epoch/'started.json').write_text(canonical(started))
                with runtime.store.connect(write=True) as db: runtime.store.event(db,identity,'overnight-epoch-started',started)
                provider=_call(runtime,identity,manifest,workspace,prompt_path,epoch/'provider.log',deadline,manifest['budgets']['maxOutputBytes']-output)
                output+=provider['outputBytes'];entry={'epoch':index+1,'provider':provider,'acceptance':None};epochs.append(entry)
                if provider['stopReason'] or provider['exitCode']!=0:
                    error=provider['stopReason'] or 'provider failed';uncertain=True;break
                actual=_inventory(workspace)
                if set(actual)!=set(value['sources']) or any(actual[n]!=wanted for n,wanted in value['sources'].items() if n not in manifest['editableFiles']):
                    error='immutable acceptance or file allowlist changed';break
                entry['candidateHashes']=actual
                remaining=int(deadline-time.monotonic())
                if remaining<1: error='wall budget exhausted before acceptance';break
                from . import tasking
                test_runtime=Runtime(Store(workspace))
                if runtime.native:
                    from .native import configure
                    configure(test_runtime.store,runtime.native.identity['path'],runtime.native.identity['sha256']);test_runtime=Runtime(test_runtime.store)
                acceptance=json.loads(canonical(manifest['acceptance']))
                remaining_state=manifest['budgets']['maxStateBytes']-_state_bytes(root)
                if remaining_state<1048576: error='goal state budget exhausted before acceptance';break
                acceptance['budgets']['stateBytes']=min(acceptance['budgets']['stateBytes'],remaining_state)
                acceptance['budgets']['wallSeconds']=min(acceptance['budgets']['wallSeconds'],remaining)
                acceptance['budgets']['outputBytes']=min(acceptance['budgets']['outputBytes'],max(1024,manifest['budgets']['maxOutputBytes']-output))
                if manifest['budgets']['maxOutputBytes']-output<1024: error='output budget exhausted before acceptance';break
                p=tasking.plan(test_runtime,acceptance)
                # Parent exact goal approval authorizes this fixed recipe over generated editable files.
                tasking.approve(test_runtime,p['task'],p['digest']) if hasattr(tasking,'approve') else __import__('bastion.checks',fromlist=['approve']).approve(test_runtime,p['task'],p['digest'])
                result=tasking.run(test_runtime,p['task'],p['digest']);output+=result['receipt']['outputBytes']
                if _state_bytes(root)>manifest['budgets']['maxStateBytes']:
                    error='goal state budget exhausted during acceptance';break
                entry['acceptance']={'task':p['task'],'digest':p['digest'],'receiptDigest':result['receiptDigest'],'passed':result['passed'],'tests':result['receipt']['tests'],'outputBytes':result['receipt']['outputBytes']}
                (epoch/'finished.json').write_text(canonical(entry))
                with runtime.store.connect(write=True) as db: runtime.store.event(db,identity,'overnight-epoch-finished',entry)
                if result['passed']: passed=True;break
                previous=workspace
        except Exception as exc:
            error=str(exc);uncertain=True
        state='uncertain' if uncertain else ('passed' if passed else 'failed')
        # Hash retained evidence, including every QA snapshot/journal, without blessing it as signed proof.
        files={};evidence_complete=True;hashed_bytes=0
        try:
            for p,size in _walk(root):
                hashed_bytes+=size
                if hashed_bytes>manifest['budgets']['maxStateBytes']+manifest['budgets']['maxOutputBytes']+65536:
                    raise BastionError('retained artifact hashing budget exceeded')
                files[p.relative_to(root).as_posix()]=_sha(p)
        except (OSError,BastionError) as exc:
            error=str(exc);state='uncertain';evidence_complete=False
        receipt={'schema':'bastion.overnight-receipt.v1','goal':identity,'planDigest':claimed,'state':state,'passed':passed and state=='passed',
            'evidenceComplete':evidence_complete,'epochs':epochs,'providerSessions':len(epochs),'modelCalls':None,'outputBytes':output,'error':error,'files':files,
            'candidate':str(root/('epoch-%02d'%len(epochs))/'workspace') if epochs else None,'scope':value['scope']}
        with runtime.store.connect(write=True) as db:
            db.execute('UPDATE overnight SET state=?,receipt=?,receipt_digest=?,error=? WHERE id=?',(state,canonical(receipt),digest(receipt),error,identity))
            runtime.store.event(db,identity,'overnight-finished',{'receiptDigest':digest(receipt),'state':state})
        return dict(report(runtime,identity),reused=False)


def report(runtime,identity):
    item=inspect(runtime,identity);receipt=item['receipt']
    if not receipt or digest(receipt)!=item['receiptDigest'] or receipt['planDigest']!=item['digest'] or receipt['goal']!=identity or receipt['state']!=item['state'] or item['approved']!=item['digest']:
        raise BastionError('goal receipt integrity failed or execution incomplete')
    root=_root(runtime,identity)
    if receipt['evidenceComplete']:
        actual_names={p.relative_to(root).as_posix() for p,_ in _walk(root)}
        if actual_names!=set(receipt['files']): raise BastionError('goal evidence closure changed')
    for name,wanted in receipt['files'].items():
        p=root/name
        if p.is_symlink() or not p.is_file() or _sha(p)!=wanted: raise BastionError('goal evidence integrity failed')
    with runtime.store.connect() as db:
        events=db.execute("SELECT payload FROM events WHERE run=? AND kind='overnight-finished'",(identity,)).fetchall()
    if not any(json.loads(e['payload']).get('receiptDigest')==item['receiptDigest'] for e in events): raise BastionError('goal completion event missing')
    runtime.store.verify_events()
    return {'goal':identity,'state':item['state'],'passed':receipt['passed'],'integrityVerified':receipt['evidenceComplete'],'receiptDigest':item['receiptDigest'],'receipt':receipt}
