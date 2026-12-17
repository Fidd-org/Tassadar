#!/usr/bin/env python3
"""Observe rootless PXC; no install, start, stop, mount or database writes."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def run(argv, env=None):
    try:
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=35)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "")
    except OSError:
        return subprocess.CompletedProcess(argv, 127, "", "")


def protected(path):
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022
    except OSError:
        return False


def observe(data_path, execute=run, expected_uuid=""):
    uid = os.getuid()
    if uid == 0:
        return {"schema": 1, "ssh": "reachable", "rootless": False, "probe": "nonroot_user_required"}
    home = Path.home() / ".local/share/tassadar-pxc"
    env = os.environ.copy()
    env.update(XDG_RUNTIME_DIR="/run/user/" + str(uid), DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/" + str(uid) + "/bus")
    result = {"schema": 1, "ssh": "reachable", "uid": uid, "rootless": False,
              "container": {"state": "unknown"}, "storage": {"state": "invalid"},
              "sql": {"state": "not_requested"}, "units": {}}
    info = execute(["/usr/bin/podman", "--remote=false", "info", "--format", "json"], env)
    if info.returncode == 0:
        try:
            value = json.loads(info.stdout)
            result.update(rootless=bool(value["host"]["security"]["rootless"]) and uid != 0,
                          cgroup=value["host"]["cgroupVersion"], podman_version=value["version"]["Version"])
        except (ValueError, KeyError, TypeError):
            pass
    for name in ["pxc.service", "pxc-bootstrap.service"]:
        probe = execute(["systemctl", "--user", "is-active", name], env)
        state = probe.stdout.strip()
        result["units"][name] = state if state in {"active", "inactive", "failed", "activating", "deactivating"} else "unknown"
    loaded = execute(["systemctl", "--user", "show", "pxc.service", "--property=LoadState", "--value"], env)
    result["unit_loaded"] = loaded.returncode == 0 and loaded.stdout.strip() == "loaded"
    exists = execute(["/usr/bin/podman", "--remote=false", "container", "exists", "tassadar-pxc"], env)
    if exists.returncode == 1:
        result["container"] = {"state": "absent"}
    elif exists.returncode == 0:
        inspect = execute(["/usr/bin/podman", "--remote=false", "inspect", "tassadar-pxc"], env)
        if inspect.returncode == 0:
            try:
                value = json.loads(inspect.stdout)[0]
                result["container"] = {"state": "running" if value["State"]["Running"] else "stopped",
                    "readonly": bool(value["HostConfig"]["ReadonlyRootfs"]),
                    "image_id": "sha256:" + value["Image"].removeprefix("sha256:")}
            except (ValueError, KeyError, TypeError, IndexError):
                pass
    path = Path(data_path)
    if re.fullmatch(r"/[A-Za-z0-9_./-]+", data_path) and path.is_dir() and path.resolve() == path:
        mount = execute(["findmnt", "--json", "--target", data_path, "--output", "UUID,FSTYPE,OPTIONS,MAJ:MIN,FSROOT"], env)
        root = execute(["findmnt", "--json", "--target", "/", "--output", "MAJ:MIN"], env)
        try:
            fs = json.loads(mount.stdout)["filesystems"][0]
            rootfs = json.loads(root.stdout)["filesystems"][0]
            filesystem_uuid = fs.get("uuid") or ""
            valid = (fs["fstype"] == "ext4" and fs["fsroot"] == "/" and fs["maj:min"] != rootfs["maj:min"]
                     and "rw" in fs["options"].split(",") and bool(re.fullmatch(r"[a-fA-F0-9-]{36}", filesystem_uuid)))
            owned = (path.stat().st_uid, path.stat().st_gid) == (uid, os.getgid())
            result["storage"] = {"state": "separate_disk" if valid and owned else "invalid",
                                  "filesystem_uuid": filesystem_uuid, "data_path": data_path, "owned": owned}
        except (ValueError, KeyError, TypeError, IndexError):
            pass
    storage = result["storage"]
    if expected_uuid and storage.get("filesystem_uuid", "").lower() != expected_uuid.lower():
        storage["state"] = "uuid_mismatch"
    result["join_enabled"] = protected(home / "cluster-ready")
    result["storage_verified"] = False
    identity = home / "storage.json"
    if protected(identity):
        try:
            saved = json.loads(identity.read_text())
            if saved != {"data_path": data_path, "filesystem_uuid": storage.get("filesystem_uuid")}:
                storage["state"] = "identity_mismatch"
            else:
                result["storage_verified"] = storage["state"] == "separate_disk"
        except (OSError, ValueError):
            storage["state"] = "identity_invalid"
    if os.environ.get("PXC_ROOT_PASSWORD"):
        result["sql"] = {"state": "unavailable"}
        if result["container"]["state"] == "running" and protected(home / "mysql"):
            env["MYSQL_PWD"] = os.environ["PXC_ROOT_PASSWORD"]
            query = ("SHOW GLOBAL STATUS WHERE Variable_name IN ('wsrep_cluster_size','wsrep_cluster_status',"
                     "'wsrep_local_state_comment','wsrep_connected','wsrep_ready','wsrep_cluster_state_uuid');"
                     "SHOW GLOBAL VARIABLES WHERE Variable_name IN ('wsrep_cluster_name','wsrep_node_name','datadir');")
            sql = execute([str(home / "mysql"), "--user=root", "--batch", "--skip-column-names", "--execute=" + query], env)
            if sql.returncode == 0:
                values = dict(line.split("\t", 1) for line in sql.stdout.splitlines() if "\t" in line)
                allowed = {"wsrep_cluster_size", "wsrep_cluster_status", "wsrep_local_state_comment", "wsrep_connected",
                           "wsrep_ready", "wsrep_cluster_state_uuid", "wsrep_cluster_name", "wsrep_node_name", "datadir"}
                result["sql"] = {"state": "ok", **{key: values[key] for key in allowed if key in values}}
            elif "1045" in sql.stderr or "Access denied" in sql.stderr:
                result["sql"] = {"state": "auth_failed"}
            else:
                result["sql"] = {"state": "timeout" if sql.returncode == 124 else "query_failed"}
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(observe(sys.argv[1], expected_uuid=sys.argv[2] if len(sys.argv) > 2 else "")))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        print(json.dumps({"schema": 1, "ssh": "reachable", "probe": "failed"}))
        sys.exit(1)
