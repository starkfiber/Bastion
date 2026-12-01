"""Prepare reciprocal WhatIF QA as an explicitly approved Bastion Node task."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from bastion import tasking
from bastion.runtime import Runtime
from bastion.store import Store


def prepare(whatif, node, destination):
    whatif=Path(whatif).resolve(strict=True); node=Path(node).resolve(strict=True)
    destination=Path(destination).resolve()
    if destination.exists(): raise ValueError('new workspace required; existing evidence preserved')
    destination.mkdir(mode=0o700,parents=True)
    for name in ('src/harness.mjs','src/core.mjs','src/analysis.mjs','test/harness.test.mjs'):
        source=whatif/name
        if source.is_symlink() or not source.is_file(): raise ValueError('regular reviewed WhatIF inputs required')
        target=destination/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,target)
    fixture=destination/'fixtures/bastion/bastion';fixture.mkdir(parents=True)
    for source in sorted((ROOT/'bastion').glob('*.py')):
        if source.is_symlink(): raise ValueError('regular Bastion source required')
        shutil.copyfile(source,fixture/source.name)
    (destination/'test/reciprocal.test.mjs').write_text("import path from 'node:path';\nprocess.env.WHATIF_BASTION_SOURCE=path.resolve('fixtures/bastion');\nawait import('./harness.test.mjs');\n")
    files=sorted(p.relative_to(destination).as_posix() for p in destination.rglob('*') if p.is_file())
    spec={'recipe':'node-test','name':'Bastion supervises WhatIF harness controls against pinned Bastion',
        'files':files,'testFiles':['test/reciprocal.test.mjs'],'minTests':31,
        'node':{'path':str(node),'sha256':hashlib.sha256(node.read_bytes()).hexdigest()},
        'trust':'reviewed-local-code; not-os-sandboxed',
        'budgets':{'wallSeconds':120,'cpuSeconds':60,'outputBytes':524288,'stateBytes':268435456}}
    (destination/'task.json').write_text(json.dumps(spec,indent=2)+'\n')
    result=tasking.plan(Runtime(Store(destination)),spec)
    return {'workspace':str(destination),'task':result['task'],'digest':result['digest'],
        'state':'draft','sourcePins':result['plan']['sources'],'approvalRequired':True}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--whatif-source',required=True);parser.add_argument('--node',required=True);parser.add_argument('--workspace',required=True)
    args=parser.parse_args();print(json.dumps(prepare(args.whatif_source,args.node,args.workspace)))
