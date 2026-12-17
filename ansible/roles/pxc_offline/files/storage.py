#!/usr/bin/env python3
"""Read-only mount checks; never mount, format or recursively change ownership."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

RECORD = Path.home() / ".local/share/tassadar-pxc/storage.json"


def findmnt(path):
    value = subprocess.check_output(["findmnt", "--json", "--target", str(path),
        "--output", "TARGET,FSTYPE,UUID,OPTIONS,MAJ:MIN,FSROOT"], text=True)
    filesystems = json.loads(value)["filesystems"]
    if len(filesystems) != 1:
        raise ValueError("Ambiguous data filesystem")
    return filesystems[0]


def record(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Storage identity must be a protected user-owned regular file")
    return json.loads(path.read_text())


def inspect(data_path, expected=None, require_owner=False):
    path = Path(data_path)
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", data_path) or path == Path("/"):
        raise ValueError("Invalid data path")
    if str(path) != data_path or path.resolve() != path:
        raise ValueError("Data path must be canonical, without symlink ancestors")
    exists = path.exists()
    if exists and not path.is_dir():
        raise ValueError("Data path is not a directory")
    probe = path if exists else path.parent
    if not probe.is_dir():
        raise ValueError("Mount the data disk and create its parent directory first")
    if not os.access(probe, os.W_OK | os.X_OK):
        raise ValueError("The service user cannot write the data directory or its parent")
    mount = findmnt(probe)
    if mount["fstype"] != "ext4" or mount["fsroot"] != "/":
        raise ValueError("Expected the full ext4 data filesystem, not a bind subdirectory")
    uuid = mount.get("uuid") or ""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid) or "rw" not in mount["options"].split(","):
        raise ValueError("Data filesystem must have a UUID and be writable")
    if mount["maj:min"] == findmnt(Path("/"))["maj:min"]:
        raise ValueError("Refusing data on the operating system root filesystem")
    targets = json.loads(subprocess.check_output(["findmnt", "--json", "--list",
        "--output", "TARGET"], text=True))["filesystems"]
    if any(Path(item["target"]) != path and Path(item["target"]).is_relative_to(path) for item in targets):
        raise ValueError("Nested mounts could hide data")
    identity = {"data_path": data_path, "filesystem_uuid": uuid}
    if expected is not None and identity != expected:
        raise ValueError("Data filesystem changed or disappeared; refusing startup")
    if require_owner and (not exists or (path.stat().st_uid, path.stat().st_gid) != (os.getuid(), os.getgid())):
        raise ValueError("Expected the data directory owned by the rootless user")
    return {"identity": identity, "exists": exists}


def main():
    try:
        if os.geteuid() == 0:
            raise ValueError("Rootless user required")
        if len(sys.argv) not in [3, 4] or sys.argv[1] not in {"inspect", "check"}:
            raise ValueError("Use inspect DATA_PATH or check IDENTITY_FILE")
        if sys.argv[1] == "check":
            expected = record(Path(sys.argv[2]))
            result = inspect(expected["data_path"], expected, require_owner=True)
        else:
            identity_path = Path(sys.argv[3]) if len(sys.argv) == 4 else RECORD
            expected = record(identity_path) if identity_path.exists() or identity_path.is_symlink() else None
            result = inspect(sys.argv[2], expected)
        print(json.dumps(result))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        sys.exit("Offline data storage is invalid, changed, missing, read-only or on the root filesystem; inspect the mounted disk.")


if __name__ == "__main__":
    main()
