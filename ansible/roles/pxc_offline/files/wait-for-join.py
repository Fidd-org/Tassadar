#!/usr/bin/env python3
"""Observe one systemd start. A deadline stops polling, never the service or SST."""
from pathlib import Path
import subprocess
import sys
import time


def probe(command, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return subprocess.run(command, capture_output=True, text=True, timeout=remaining)


def wait(start_timeout, sync_timeout, interval, identity):
    if min(start_timeout, sync_timeout, interval) <= 0:
        return 1
    deadline = time.monotonic() + start_timeout
    expired = 124
    try:
        if probe(["systemctl", "--user", "start", "--no-block", "pxc.service"], deadline).returncode:
            return 1
        while time.monotonic() < deadline:
            unit = probe(["systemctl", "--user", "is-active", "pxc.service"], deadline)
            if unit.returncode == 0 and unit.stdout.strip() == "active":
                break
            time.sleep(max(0, min(interval, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            return expired

        expired = 125
        deadline = time.monotonic() + sync_timeout
        client = str(Path.home() / ".local/share/tassadar-pxc/mysql")
        expected = {"wsrep_cluster_size": "3", "wsrep_cluster_status": "Primary",
                    "wsrep_local_state_comment": "Synced", "wsrep_connected": "ON",
                    "wsrep_ready": "ON", "wsrep_cluster_state_uuid": identity}
        query = "SHOW GLOBAL STATUS WHERE Variable_name IN ('" + "','".join(expected) + "');"
        while time.monotonic() < deadline:
            result = probe([client, "--user=root", "--batch", "--skip-column-names", "--execute=" + query], deadline)
            if time.monotonic() >= deadline:
                return expired
            if result.returncode == 0:
                values = dict(line.split("\t", 1) for line in result.stdout.splitlines() if "\t" in line)
                if values == expected:
                    return 0
                if (values.get("wsrep_local_state_comment") == "Synced" and
                        values.get("wsrep_cluster_status") == "Primary" and values.get("wsrep_cluster_state_uuid") != identity):
                    return 1
            elif "1045" in result.stderr or "Access denied" in result.stderr:
                return 1
            time.sleep(max(0, min(interval, deadline - time.monotonic())))
        return expired
    except subprocess.TimeoutExpired:
        return expired


if __name__ == "__main__":
    sys.exit(wait(*map(int, sys.argv[1:4]), sys.argv[4]))
