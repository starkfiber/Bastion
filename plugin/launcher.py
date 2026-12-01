"""Launch the versioned product payload in one explicitly scoped project."""
import os
from pathlib import Path
import runpy
import sys

root = Path(__file__).resolve().parent
workspace = Path(os.environ.get('BASTION_WORKSPACE', os.getcwd())).expanduser()
if not workspace.is_absolute():
    raise SystemExit('BASTION_WORKSPACE must be absolute')
workspace = workspace.resolve(strict=True)
if workspace == root or root in workspace.parents:
    raise SystemExit('Select a project workspace outside the installed plugin payload')
sys.path.insert(0, str(root / 'python'))
sys.argv = ['bastion', '--workspace', str(workspace), 'mcp']
runpy.run_module('bastion', run_name='__main__')
