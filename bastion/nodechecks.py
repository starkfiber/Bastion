"""Pinned, reviewed Node built-in test runs. Host permissions are retained."""
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time
import uuid

from . import checks
from .core import BastionError, canonical, digest
from .missions import storage
from .store import runtime_digest


def _hash(path):
    if path.is_symlink() or not path.is_file():
        raise BastionError("Node evidence must be regular files")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _node(value):
    if not isinstance(value, dict) or set(value) != {"path", "sha256"}:
        raise BastionError("Node requires an explicit path and SHA-256")
    name, wanted = value["path"], value["sha256"]
    if not isinstance(name, str) or not Path(name).is_absolute():
        raise BastionError("Node runtime must be an absolute canonical executable")
    p = Path(name)
    try:
        if str(p.resolve(strict=True)) != name or not p.is_file() or not os.access(p, os.X_OK):
            raise BastionError("Node runtime must be an absolute canonical executable")
        if not isinstance(wanted, str) or not re.fullmatch(r"[0-9a-f]{64}", wanted) or _hash(p) != wanted:
            raise BastionError("Node runtime SHA-256 mismatch")
    except OSError as exc:
        raise BastionError("Node runtime unavailable") from exc
    return dict(value)


def _sources(store, manifest):
    pins = {}
    total = 0
    for name in manifest["files"]:
        source = store.project_file(name)
        content = source.read_bytes()
        total += len(content)
        if total > 16 * 1024 * 1024:
            raise BastionError("Node source exceeds 16 MiB")
        pins[name] = hashlib.sha256(content).hexdigest()
    return pins


def plan(runtime, manifest):
    fields = {"recipe", "name", "files", "testFiles", "minTests", "node", "trust", "budgets"}
    if not isinstance(manifest, dict) or set(manifest) != fields or manifest["recipe"] != "node-test":
        raise BastionError("invalid Node test manifest")
    if manifest["trust"] != "reviewed-local-code; not-os-sandboxed":
        raise BastionError("Node checks require explicit reviewed-code trust")
    if not isinstance(manifest["name"], str) or not 1 <= len(manifest["name"]) <= 200:
        raise BastionError("Node check name required")
    files, tests = manifest["files"], manifest["testFiles"]
    if not isinstance(files, list) or not 1 <= len(files) <= 500 or any(not isinstance(f, str) for f in files) or len(set(files)) != len(files):
        raise BastionError("Node checks require 1..500 unique files")
    if any(not f or Path(f).is_absolute() or f != Path(f).as_posix() or any(p.startswith('.') for p in Path(f).parts) or f.startswith('-') for f in files):
        raise BastionError("Node source requires normalized visible relative paths")
    if not isinstance(tests, list) or not 1 <= len(tests) <= 100 or any(not isinstance(f, str) for f in tests) or len(set(tests)) != len(tests):
        raise BastionError("Node requires 1..100 explicit unique test files")
    if any(f not in files or not f.endswith((".js", ".mjs", ".cjs")) for f in tests):
        raise BastionError("Node test files must be included in pinned source")
    if type(manifest["minTests"]) is not int or not 1 <= manifest["minTests"] <= 10000:
        raise BastionError("Node checks require a positive minimum test count")
    limits = {"wallSeconds": (1, 120), "cpuSeconds": (1, 60), "outputBytes": (1024, 1048576), "stateBytes": (1048576, 1073741824)}
    b = manifest["budgets"]
    if not isinstance(b, dict) or set(b) != set(limits) or any(type(b[k]) is not int or not lo <= b[k] <= hi for k, (lo, hi) in limits.items()):
        raise BastionError("invalid Node check budgets")
    value = {"schema": "bastion.node-check.v1", "manifest": manifest, "sources": _sources(runtime.store, manifest),
        "workspace": str(runtime.store.workspace), "runtimeDigest": runtime_digest(), "interpreter": checks.interpreter(),
        "node": _node(manifest["node"]), "native": runtime.native.identity if runtime.native else None,
        "isolation": "copied pinned files, reduced environment and owned process group; not an OS sandbox"}
    identity, sha = uuid.uuid4().hex, digest(value)
    with runtime.store.connect(write=True) as db:
        db.execute("INSERT INTO checks(id,plan,digest,state) VALUES(?,?,?,'draft')", (identity, canonical(value), sha))
        runtime.store.event(db, identity, "check-planned", {"digest": sha, "recipe": "node-test"})
    return {"check": identity, "digest": sha, "state": "draft", "plan": value}


def inspect(runtime, identity):
    item = checks.inspect(runtime, identity)
    if item["plan"].get("schema") != "bastion.node-check.v1":
        raise BastionError("check is not a Node test recipe")
    return item


def _bound(runtime, identity, claimed, live=True):
    item = inspect(runtime, identity)
    value = item["plan"]
    if item["digest"] != claimed or value["runtimeDigest"] != runtime_digest() or value["interpreter"] != checks.interpreter():
        raise BastionError("Node plan/runtime/interpreter identity changed")
    _node(value["node"])
    if live and _sources(runtime.store, value["manifest"]) != value["sources"]:
        raise BastionError("Node source changed; create a new plan")
    from .native import configured
    configured_node = configured(runtime.store)
    if value["native"] != (configured_node.identity if configured_node else None) or value["native"] != (runtime.native.identity if runtime.native else None):
        raise BastionError("Node check native identity changed")
    return item


def approve(runtime, identity, claimed):
    with runtime.store.execution_lock("check-" + identity):
        item = _bound(runtime, identity, claimed)
        if item["state"] not in ("draft", "approved"):
            raise BastionError("Node check cannot be approved")
        if item["state"] == "draft":
            checks.native_gate(runtime, "draft", "approve")
        with runtime.store.connect(write=True) as db:
            db.execute("UPDATE checks SET state='approved',approved=? WHERE id=?", (claimed, identity))
            runtime.store.event(db, identity, "check-approved", {"digest": claimed})
    return {"check": identity, "digest": claimed, "state": "approved"}


def _tap(content, test_files):
    # Node's TAP reporter appends one terminal summary. This is an observation of
    # reviewed code; code deliberately forging reporter output is outside trust.
    pattern = (rb"(?:^|\n)1\.\.(\d+)\r?\n# tests (\d+)\r?\n# suites (\d+)\r?\n"
        rb"# pass (\d+)\r?\n# fail (\d+)\r?\n# cancelled (\d+)\r?\n# skipped (\d+)\r?\n# todo (\d+)\r?\n"
        rb"# duration_ms [0-9.]+\r?\n?\Z")
    match = re.search(pattern, content)
    if not match:
        return None
    _, tests, suites, passed, failed, cancelled, skipped, todo = map(int, match.groups())
    if tests != passed + failed + cancelled + skipped + todo:
        return None
    # An empty test file is reported as one successful file-level test by Node.
    # Exclude those wrappers; conservative refusal also applies to an actual
    # top-level test deliberately named exactly like a declared test filename.
    wrappers = sum(len(re.findall(rb"^ok [0-9]+ - " + re.escape(name.encode()) + rb"\r?$", content, re.M)) for name in test_files)
    actual_passed = passed - wrappers
    if actual_passed < 0:
        return None
    return {"testsRun": tests, "suites": suites, "passedTests": actual_passed, "fileWrapperPasses": wrappers, "failures": failed,
        "errors": cancelled, "skipped": skipped, "todo": todo,
        "passed": failed == 0 and cancelled == 0 and actual_passed > 0}


def _worker():
    """Supervise Node if its Bastion controller dies; never restart a child."""
    import resource
    import threading
    parent, wall, cpu, executable, *tests = sys.argv[1:]
    parent, wall, cpu = int(parent), int(wall), int(cpu)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    deadline = time.monotonic() + wall
    def watchdog():
        while True:
            if os.getppid() != parent or time.monotonic() >= deadline:
                os.killpg(os.getpgrp(), signal.SIGKILL)
            time.sleep(0.05)
    threading.Thread(target=watchdog, daemon=True).start()
    child = subprocess.Popen([executable, "--test", "--test-reporter=tap", *tests], stdin=subprocess.DEVNULL)
    raise SystemExit(child.wait())


def run(runtime, identity, claimed):
    with runtime.store.execution_lock("check-" + identity):
        item = _bound(runtime, identity, claimed)
        if item["state"] in ("passed", "failed"):
            started = time.monotonic()
            result = verify(runtime, identity)
            with runtime.store.connect(write=True) as db:
                runtime.store.event(db, identity, "check-reused", {"receiptDigest": result["receiptDigest"], "elapsedMs": round((time.monotonic() - started) * 1000, 3)})
            return dict(result, reused=True)
        if item["approved"] != claimed or item["state"] != "approved":
            raise BastionError("Node check is unapproved or needs reconciliation; never retry code implicitly")
        value, manifest = item["plan"], item["plan"]["manifest"]
        budgets = manifest["budgets"]
        if storage(runtime.store) + sum(runtime.store.project_file(n).stat().st_size for n in value["sources"]) >= budgets["stateBytes"]:
            raise BastionError("Node check state budget exhausted")
        root = checks.artifact_root(runtime.store, identity)
        if root.exists():
            raise BastionError("Node check artifact directory exists; inspect interrupted evidence")
        root.mkdir(mode=0o700)
        snapshot = root / "snapshot"
        snapshot.mkdir(mode=0o700)
        for name, wanted in value["sources"].items():
            content = runtime.store.project_file(name).read_bytes()
            if hashlib.sha256(content).hexdigest() != wanted:
                raise BastionError("Node source changed during snapshot")
            target = snapshot / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        (root / "home").mkdir(mode=0o700)
        (root / "tmp").mkdir(mode=0o700)
        (root / "request.json").write_text(canonical({"manifest": manifest, "planDigest": claimed}))
        started_at, started = time.time(), time.monotonic()
        native_before = dict(runtime.native.stats) if runtime.native else None
        checks.native_gate(runtime, "approved", "start")
        with runtime.store.connect(write=True) as db:
            db.execute("UPDATE checks SET state='running' WHERE id=?", (identity,))
            runtime.store.event(db, identity, "check-started", {"digest": claimed, "recipe": "node-test"})
        bootstrap = "import sys;sys.path.insert(0,sys.argv.pop(1));from bastion.nodechecks import _worker;_worker()"
        argv = [sys.executable, "-I", "-B", "-c", bootstrap, str(Path(__file__).resolve().parent.parent),
            str(os.getpid()), str(budgets["wallSeconds"]), str(budgets["cpuSeconds"]), value["node"]["path"],
            *["./" + name for name in manifest["testFiles"]]]
        env = {"PATH": str(Path(value["node"]["path"]).parent) + ":/usr/bin:/bin", "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"), "LANG": "C.UTF-8", "CI": "1"}
        try:
            child = subprocess.Popen(argv, cwd=str(snapshot), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            # Started without a receipt is intentionally not runnable again.
            raise BastionError("Node worker could not start; reconciliation required") from exc
        monitor = selectors.DefaultSelector()
        monitor.register(child.stdout, selectors.EVENT_READ)
        deadline, seen, stop_reason = time.monotonic() + budgets["wallSeconds"], 0, None
        cleanup_error = None
        try:
            with (root / "output.log").open("wb") as log:
                while monitor.get_map():
                    if time.monotonic() >= deadline:
                        stop_reason = "wall-time budget exhausted"; break
                    if storage(runtime.store) > budgets["stateBytes"]:
                        stop_reason = "state budget exhausted"; break
                    for key, _ in monitor.select(0.05):
                        data = os.read(key.fd, 4096)
                        if not data:
                            monitor.unregister(key.fileobj); continue
                        allowed = max(0, budgets["outputBytes"] - seen)
                        log.write(data[:allowed]); seen += min(len(data), allowed)
                        if len(data) > allowed:
                            stop_reason = "output budget exhausted"; break
                    if stop_reason:
                        break
            if stop_reason:
                try: os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                except PermissionError: cleanup_error = "owned process-group cleanup denied"
            child.wait(timeout=max(0.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            stop_reason = "wall-time budget exhausted"
        finally:
            try: os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            except PermissionError: cleanup_error = "owned process-group cleanup denied"
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired as exc:
                raise BastionError("Node cleanup incomplete; reconciliation required") from exc
            finally:
                monitor.close(); child.stdout.close()
        if storage(runtime.store) > budgets["stateBytes"]:
            stop_reason = stop_reason or "state budget exhausted"
        output = (root / "output.log").read_bytes()
        tests = _tap(output, manifest["testFiles"])
        hashes = {name: _hash(snapshot / name) if (snapshot / name).is_file() and not (snapshot / name).is_symlink() else None for name in value["sources"]}
        unchanged = hashes == value["sources"]
        passed = bool(not stop_reason and not cleanup_error and child.returncode == 0 and tests and tests["passed"] and tests["passedTests"] >= manifest["minTests"] and unchanged)
        checks.native_gate(runtime, "running", "finish" if passed else "fail")
        receipt = {"schema": "bastion.node-check-receipt.v1", "check": identity, "planDigest": claimed,
            "passed": passed, "exitCode": child.returncode, "stopReason": stop_reason, "cleanupError": cleanup_error, "tests": tests,
            "sourceUnchanged": unchanged, "outputBytes": seen, "outputSha256": hashlib.sha256(output).hexdigest(),
            "snapshotHashes": hashes, "resultSha256": None,
            "metrics": {"startedAtUnix": started_at, "finishedAtUnix": time.time(), "executionMs": round((time.monotonic() - started) * 1000, 3),
                "native": {k: round(runtime.native.stats[k] - native_before[k], 3) for k in native_before} if runtime.native else None,
                "scope": "snapshot, fixed Node built-in tests and native start/outcome gates; excludes approval and final verification"},
            "scope": "reviewed Node source with host permissions; reduced environment is not a network or OS sandbox"}
        with runtime.store.connect(write=True) as db:
            db.execute("UPDATE checks SET state=?,receipt=?,receipt_digest=? WHERE id=?", ("passed" if passed else "failed", canonical(receipt), digest(receipt), identity))
            runtime.store.event(db, identity, "check-finished", {"receiptDigest": digest(receipt), "passed": passed})
        return verify(runtime, identity)


def verify(runtime, identity):
    item = inspect(runtime, identity)
    result = checks.verify(runtime, identity)
    receipt = result["receipt"]
    if receipt.get("schema") != "bastion.node-check-receipt.v1":
        raise BastionError("Node receipt schema mismatch")
    root = checks.artifact_root(runtime.store, identity)
    if (root / "output.log").is_symlink():
        raise BastionError("Node output symlink refused")
    output = (root / "output.log").read_bytes()
    manifest = item["plan"]["manifest"]
    tests = _tap(output, manifest["testFiles"])
    unchanged = receipt["snapshotHashes"] == item["plan"]["sources"]
    passed = bool(not receipt["stopReason"] and not receipt["cleanupError"] and receipt["exitCode"] == 0 and tests and tests["passed"] and tests["passedTests"] >= manifest["minTests"] and unchanged)
    if tests != receipt["tests"] or len(output) != receipt["outputBytes"] or passed != receipt["passed"] or unchanged != receipt["sourceUnchanged"]:
        raise BastionError("Node retained test outcome mismatch")
    return result
