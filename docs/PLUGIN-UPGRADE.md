# Product plugin upgrade

## Why this upgrade is required

The previously attached `local-ai-harness@rf2-harness-local` integration 0.3.2 exposed four `harness_` tools for numeric jobs. Its local operator also supported two pinned RF² builds and durable recovery. It did not install the broader Python product's `bastion_` catalog. These were separate packages and journals; their version numbers did not form a single release sequence.

The product candidate now includes a package template under `plugin/` and a reviewed staging/installation operator at `tools/install_plugin.py`. It preserves the same discoverable plugin identity and display name while replacing the newly connected server's catalog with the packaged product. The installer does not bundle a native executable, import old numeric jobs or migrate unrelated journals.

## Stage and inspect

```sh
python3 tools/install_plugin.py stage --marketplace /absolute/retained/product-marketplace
```

The destination must be new. Staging copies only product Python modules, the explicit plugin template and its license. Private journals, research snapshots, tests, credentials and project evidence are excluded. The resulting `install-plan.json` pins every payload file, interpreter path and marketplace descriptor. The CLI prints the exact plan digest. Product and plugin versions must match.

The staged marketplace must remain available while registered. Its MCP descriptor uses an absolute versioned launcher path because the observed host did not expand plugin-root placeholders. The installation verifies the cached payload against the staged file manifest.

## Install through Codex

Use a supported Codex CLI executable, an existing selected profile and the reviewed digest:

```sh
python3 tools/install_plugin.py install \
  --marketplace /absolute/retained/product-marketplace \
  --digest EXACT_PLAN_DIGEST \
  --codex /absolute/codex \
  --home /absolute/CODEX_HOME \
  --replace-marketplace
```

`--replace-marketplace` explicitly authorizes replacing only the existing `rf2-harness-local` marketplace source. The operator reads that one configuration table and leaves unrelated marketplace registrations opaque. It uses supported `plugin marketplace remove`, `plugin marketplace add` and `plugin add` commands; it does not rewrite global configuration directly. Without this flag, a different registered source is refused before installation begins.

The supported installer may remove previous cache versions. Before installation, the operator retains their exact code under the project-owned stage. Afterwards it restores absent old code without overwriting modified files or changing previous journals. This preserves existing server processes' original module paths. New connections use the new product package; existing connections still require refresh. Installation has a once-only durable marker. On interruption or failure inspect the retained start/reply files; do not silently rerun an uncertain installation.

## Select and verify a project

`BASTION_WORKSPACE` selects an absolute existing project directory. Otherwise the launch process working directory is used. The plugin refuses to create its project journal inside its own payload. A project journal is never silently redirected to a home-wide shared workspace.

Reconnect the plugin, inspect `initialize` and `tools/list`, then verify a project-local bounded fixture and receipt before routing real work. Installation success alone does not establish that a current chat has refreshed its `@` attachment, a worker is running, a model is configured or an overnight task completed.

Reviewed code executes with host permissions. Product process groups, snapshots, budgets and receipt checks are not hostile-code OS isolation. Configure a separate native executable only through `native-configure` with an explicit absolute path and exact hash; native configuration grants no plan approval.

## Observed installer qualification

Four focused tests verify a real staged MCP launch in an owned project, source/digest refusal before invoking Codex, payload-directory workspace refusal, and selected marketplace parsing despite unrelated missing sources.

A fresh isolated profile successfully installed the candidate through the actual bundled Codex CLI and verified all payload hashes. A separate isolated profile installed integration 0.3.2, switched the selected marketplace through the supported commands, installed the product candidate and retained all 21 old payload files byte-for-byte. The first upgrade attempt is preserved: Codex rejected adding the same marketplace name from a different source; explicit selected-source replacement corrected the procedure. These observations qualify installer mechanics only. The final product revision, canonical profile attachment and full application task suite need their own exact-version receipts.
