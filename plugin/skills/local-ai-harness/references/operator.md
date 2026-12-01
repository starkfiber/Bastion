# Product operator setup

The product plugin launches its packaged Python modules through `launcher.py` and exposes the `bastion_` MCP catalog. Python standard-library execution requires Python 3.9+. `BASTION_WORKSPACE` selects an absolute existing project directory; otherwise the host process working directory is used. No home-wide journal is selected automatically. Confirm the resolved workspace before approving any work.

From an approved product checkout, use `python3 tools/install_plugin.py stage --marketplace /absolute/new-marketplace`, review the returned manifest digest, then `python3 tools/install_plugin.py install --marketplace /absolute/new-marketplace --digest DIGEST --codex /absolute/codex --home /absolute/CODEX_HOME`. Registration uses the supported Codex CLI. Keep the staged marketplace while it remains configured. Reconnect the host after installation and inspect the advertised version and tools; existing MCP processes retain their old attachment.

Use the packaged operator with `PYTHONPATH=/absolute/plugin/python python3 -m bastion --workspace /absolute/project ...`. Plans bind their source, workspace, interpreter and optional native identity. Inspect the current CLI help for supported task, queue and worker controls. A worker should run only authorized bounded work with a deadline and retained evidence. This package alone does not create an OS service.

To configure the separate, reviewed RF² executable, run `native-configure /absolute/rf2-harness EXACT_SHA256` for the selected project, then inspect the resulting identity. Product installation bundles no native executable and does not authorize compilation, arbitrary commands, external publication or network use. The existing 0.3.2 ARM64 engine can be selected explicitly after its byte identity is verified.

Reviewed Python and Node tests run with host permissions. Bounded snapshots and process groups are not hostile-code isolation. A generic overnight MVP is qualified only by an executed application-specific acceptance test and the actual deployed worker/planner configuration. Report missing runtime, provider, isolation or scheduling capabilities as missing.
