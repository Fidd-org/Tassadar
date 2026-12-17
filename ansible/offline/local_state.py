"""One-controller cluster lock and crash-recoverable local configuration updates."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid


def digest(value):
    return hashlib.sha256(value).hexdigest()


def owned_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Expected an owned regular file without group/other write permission")


def atomic_write(path, data, expected=None):
    path = Path(path)
    if path.exists() or path.is_symlink():
        owned_file(path)
    fd, name = tempfile.mkstemp(prefix=".pxc-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None:
            owned_file(path)
            if digest(path.read_bytes()) != expected:
                raise ValueError("Configuration changed externally; inspect the saved transaction")
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


class ClusterState:
    def __init__(self, base, cluster_id):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", cluster_id):
            raise ValueError("Use a simple stable cluster ID")
        base = Path(base).absolute()
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        if base.is_symlink() or base.resolve() != base:
            raise ValueError("State directory cannot contain symlinks")
        info = base.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("State base must be private and user-owned")
        self.path = base / cluster_id
        self.path.mkdir(mode=0o700, exist_ok=True)
        info = self.path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Cluster state directory must be private and user-owned")
        self.lock = None

    def __enter__(self):
        file = self.path / "operation.lock"
        fd = os.open(file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, "a")
        try:
            owned_file(file)
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.lock.close()
            raise
        return self

    def __exit__(self, *args):
        self.lock.close()

    def read(self, name):
        path = self.path / name
        if not path.exists():
            return None
        owned_file(path)
        value = json.loads(path.read_text())
        if value is not None and not isinstance(value, dict):
            raise ValueError("Invalid local state record")
        return value

    def write(self, name, value):
        if name not in {"replacement.json", "configuration.json", "maintenance.json", "incidents.json"}:
            raise ValueError("Unknown local record")
        atomic_write(self.path / name, json.dumps(value, indent=2).encode())

    def event(self, operation, phase, node):
        import datetime
        path = self.path / "events.jsonl"
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as stream:
            owned_file(path)
            stream.write(json.dumps({"operation": operation, "phase": phase, "node": node,
                "time": datetime.datetime.now(datetime.timezone.utc).isoformat()}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def maintenance(self, *, persist=True):
        record = self.read("maintenance.json")
        if record and record["until"] <= time.time() and record["phase"] != "maintenance_expired":
            record["phase"] = "maintenance_expired"
            if persist:
                self.write("maintenance.json", record)
                self.event(record["id"], record["phase"], record["node"])
        return record

    def begin_maintenance(self, node, ttl):
        current = self.maintenance()
        if current and current["node"] != node:
            raise ValueError("Another node is under maintenance")
        record = {"id": str(uuid.uuid4()), "node": node, "phase": "stop_requested", "until": int(time.time()) + ttl}
        self.write("maintenance.json", record)
        self.event(record["id"], record["phase"], node)

    def finish_maintenance_step(self, node, phase):
        record = self.read("maintenance.json")
        if not record or record["node"] != node:
            raise ValueError("No matching maintenance request")
        record["phase"] = phase
        self.write("maintenance.json", None if phase == "recovered" else record)
        self.event(record["id"], phase, node)

    def stage_configuration(self, inventory, known_hosts, new_inventory, new_known_hosts, before_hashes):
        if self.read("configuration.json"):
            raise ValueError("An unfinished configuration transaction exists")
        files = []
        for label, path, data in [("inventory", inventory, new_inventory), ("known-hosts", known_hosts, new_known_hosts)]:
            path = Path(path).absolute()
            if path.resolve() != path:
                raise ValueError("Managed configuration paths cannot contain symlinks")
            owned_file(path)
            old = path.read_bytes()
            if digest(old) != before_hashes[len(files)]:
                raise ValueError("Configuration changed externally before staging")
            atomic_write(self.path / (label + ".before"), old)
            atomic_write(self.path / (label + ".after"), data)
            files.append({"path": str(path), "label": label, "before": digest(old), "after": digest(data)})
        self.write("configuration.json", {"files": files})

    def commit_configuration(self):
        record = self.read("configuration.json")
        if not record:
            return
        # First validate BOTH files; never overwrite an operator's concurrent edit.
        for file in record["files"]:
            path = Path(file["path"])
            owned_file(path)
            if digest(path.read_bytes()) not in {file["before"], file["after"]}:
                raise ValueError("Configuration changed externally; inspect the saved transaction")
            after = self.path / (file["label"] + ".after")
            owned_file(after)
            if digest(after.read_bytes()) != file["after"]:
                raise ValueError("Staged configuration changed")
        for file in record["files"]:
            path = Path(file["path"])
            if digest(path.read_bytes()) != file["after"]:
                atomic_write(path, (self.path / (file["label"] + ".after")).read_bytes(), file["before"])
        # Mark completion atomically. Saved before/after remain for operator diagnosis.
        self.write("configuration.json", None)
