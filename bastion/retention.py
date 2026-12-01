"""Project storage ceilings. Refuse new work before discarding unique evidence."""
import json
import os
import shutil
import stat

from .core import BastionError, digest


DEFAULT_POLICY = {"maxStateBytes": 1024 ** 3, "minFreeBytes": 512 * 1024 ** 2}
_ACTIVE = "storage-policy"
_DRAFT = "storage-policy-plan"
_MAX_ENTRIES = 100000


def _validate(spec):
    if not isinstance(spec, dict) or set(spec) != {"maxStateBytes", "minFreeBytes"}:
        raise BastionError("storage policy requires maxStateBytes and minFreeBytes")
    for key, minimum in (("maxStateBytes", 1024 ** 2), ("minFreeBytes", 0)):
        if type(spec[key]) is not int or not minimum <= spec[key] <= 1024 ** 4:
            raise BastionError("invalid storage policy " + key)
    return dict(spec)


def _identity(runtime, db):
    row = db.execute("SELECT value FROM settings WHERE key='journal-id'").fetchone()
    if not row:
        raise BastionError("storage policy journal identity missing")
    return {"workspace": str(runtime.store.workspace), "journal": json.loads(row["value"])}


def _active(runtime, db):
    row = db.execute("SELECT value FROM settings WHERE key=?", (_ACTIVE,)).fetchone()
    if not row:
        return {"policy": dict(DEFAULT_POLICY), "digest": None, "source": "default"}
    try:
        value = json.loads(row["value"])
        if value["schema"] != "bastion.storage-policy.v1" or value["identity"] != _identity(runtime, db):
            raise BastionError("storage policy identity mismatch")
        policy = _validate(value["policy"])
        if value["digest"] != digest({"identity": value["identity"], "policy": policy}):
            raise BastionError("storage policy integrity mismatch")
    except (KeyError, TypeError, ValueError) as exc:
        raise BastionError("invalid retained storage policy") from exc
    return {"policy": policy, "digest": value["digest"], "source": "operator"}


def plan(runtime, spec):
    """Retain an exact replacement policy. Planning changes no active limit."""
    policy = _validate(spec)
    with runtime.store.connect(write=True) as db:
        active = _active(runtime, db)
        value = {"schema": "bastion.storage-policy-plan.v1", "identity": _identity(runtime, db),
                 "previousDigest": active["digest"], "policy": policy}
        claimed = digest(value)
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (_DRAFT, json.dumps(value)))
        runtime.store.event(db, "storage", "storage-policy-planned", {"digest": claimed})
    return {"digest": claimed, "plan": value, "effects": "operator application changes future work admission; no deletion"}


def apply(runtime, claimed):
    """Operator-only application of a previously reviewed exact policy digest."""
    with runtime.store.connect(write=True) as db:
        row = db.execute("SELECT value FROM settings WHERE key=?", (_DRAFT,)).fetchone()
        if not row:
            raise BastionError("storage policy plan missing")
        try:
            value = json.loads(row["value"])
            if value["schema"] != "bastion.storage-policy-plan.v1" or digest(value) != claimed:
                raise BastionError("storage policy plan digest mismatch")
            if value["identity"] != _identity(runtime, db):
                raise BastionError("storage policy plan identity mismatch")
            policy = _validate(value["policy"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BastionError("invalid storage policy plan") from exc
        desired = digest({"identity": value["identity"], "policy": policy})
        active = _active(runtime, db)
        if active["digest"] == desired:
            return {"digest": desired, "policy": policy, "reused": True}
        if active["digest"] != value["previousDigest"]:
            raise BastionError("storage policy changed; review a new plan")
        saved = {"schema": "bastion.storage-policy.v1", "identity": value["identity"],
                 "policy": policy, "digest": desired}
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (_ACTIVE, json.dumps(saved)))
        runtime.store.event(db, "storage", "storage-policy-applied", {"planDigest": claimed, "digest": desired})
    return {"digest": desired, "policy": policy, "reused": False}


def _measure(root):
    """Stream directory entries; never read log/file bodies or follow links."""
    files = total = seen = 0

    def walk(directory, depth):
        nonlocal files, total, seen
        if depth > 64:
            raise BastionError("storage nesting exceeds measurement limit")
        with os.scandir(directory) as entries:
            for entry in entries:
                seen += 1
                if seen > _MAX_ENTRIES:
                    raise BastionError("state entry count exceeds measurement limit")
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    # A concurrently disappearing cache file is not a free-space claim.
                    raise BastionError("state changed during storage measurement; retry status")
                if stat.S_ISDIR(info.st_mode):
                    walk(entry.path, depth + 1)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    files += 1
                    total += info.st_size
                else:
                    raise BastionError("state storage requires regular unlinked files and directories")

    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode):
        raise BastionError("state storage directory identity changed")
    walk(root, 0)
    return files, total


def status(runtime):
    with runtime.store.connect() as db:
        active = _active(runtime, db)
    files, used = _measure(runtime.store.root)
    free = shutil.disk_usage(runtime.store.root).free
    policy = active["policy"]
    return {"schema": "bastion.storage-status.v1", "stateBytes": used, "stateFiles": files,
            "freeBytes": free, "policy": policy, "policyDigest": active["digest"],
            "policySource": active["source"], "admissionAllowed": used < policy["maxStateBytes"] and free >= policy["minFreeBytes"],
            "scope": "logical state-file bytes and current filesystem free space; concurrent writers can change both; no data removed",
            "compactionImplemented": False}


def guard(runtime, reserve_bytes=0):
    """Require headroom for an owned worker's complete declared state budget."""
    if type(reserve_bytes) is not int or reserve_bytes < 0:
        raise BastionError("storage reservation must be nonnegative integer bytes")
    value = status(runtime)
    if value["stateBytes"] + reserve_bytes >= value["policy"]["maxStateBytes"]:
        raise BastionError("state storage ceiling reached; unique evidence preserved; new work refused")
    if value["freeBytes"] - reserve_bytes < value["policy"]["minFreeBytes"]:
        raise BastionError("filesystem free-space floor reached; unique evidence preserved; new work refused")
    return dict(value, reservedBytes=reserve_bytes)
