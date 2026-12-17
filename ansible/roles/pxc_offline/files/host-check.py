#!/usr/bin/env python3
"""Read-only prerequisites for the SSH user's rootless Podman."""
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys


def main():
    uid = os.getuid()
    name = pwd.getpwuid(uid).pw_name
    if uid == 0:
        raise ValueError("Connect as the rootless service user, without sudo")
    for binary in ["podman", "newuidmap", "newgidmap", "findmnt", "loginctl", "systemctl", "python3", "timeout"]:
        if not shutil.which(binary):
            raise ValueError("Missing preinstalled prerequisite: " + binary)
    for path in [Path("/etc/subuid"), Path("/etc/subgid")]:
        rows = [line.split(":") for line in path.read_text().splitlines() if line and not line.startswith("#")]
        if not any(len(row) == 3 and row[0] in {name, str(uid)} and int(row[2]) >= 65536 for row in rows):
            raise ValueError("Configure a subordinate ID range of at least 65536 for " + name)
    if subprocess.check_output(["loginctl", "show-user", name, "--property=Linger", "--value"], text=True).strip() != "yes":
        raise ValueError("An administrator must run: loginctl enable-linger " + name)
    for path in ["/etc/containers/systemd/pxc.container", "/etc/systemd/system/pxc.service",
                 "/usr/sbin/mysqld", "/usr/bin/mysql"]:
        if Path(path).exists() or Path(path).is_symlink():
            raise ValueError("Existing host-wide PXC/MySQL detected; no automatic migration")
    runtime = sys.argv[1]
    if runtime == "auto":
        runtime = next((item for item in ["runc", "crun"] if shutil.which(item)), "")
    if runtime not in {"runc", "crun"} or not shutil.which(runtime):
        raise ValueError("Install runc or crun before the host is offline")
    print(json.dumps({"runtime": runtime}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        # Messages contain only setup instructions, never token or database credentials.
        sys.exit(str(error))
