"""Pinned direct-SSH transport shared by normal and replacement operations."""
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import tempfile


class AnsibleRunner:
    def __init__(self, root, env, values, ssh, temp):
        self.root, self.env, self.values, self.ssh, self.temp = Path(root), env, values, ssh, Path(temp)
        self.serial = 0

    def extra(self, inventory, known_hosts, additions=None):
        self.serial += 1
        ssh = ["UserKnownHostsFile=" + str(known_hosts) if value.startswith("UserKnownHostsFile=") else value for value in self.ssh]
        # A multiplexed connection skips host verification. A replacement at the
        # same endpoint must use a fresh master when the pinned keys change.
        trust = hashlib.sha256(Path(known_hosts).read_bytes()).hexdigest()[:24]
        values = {**self.values, **(additions or {}), "ansible_ssh_common_args": shlex.join(ssh),
                  "ansible_control_path": "", "ansible_control_path_dir": str(self.temp / trust)}
        file = self.temp / ("vars-" + str(self.serial) + ".json")
        file.write_text(json.dumps(values))
        file.chmod(0o600)
        return ["-i", str(inventory), "-e", "@" + str(file)]

    def inventory(self, inventory, known_hosts):
        result = subprocess.run(["ansible-inventory", *self.extra(inventory, known_hosts), "--list"],
                                env=self.env, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    def play(self, operation, inventory, known_hosts, additions=None, quiet=False):
        return subprocess.run(["ansible-playbook", *self.extra(inventory, known_hosts, additions),
            str(self.root / "ansible/playbooks/offline" / (operation + ".yml"))], env=self.env,
            **({"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if quiet else {})).returncode

    def status(self, inventory, known_hosts):
        hosts = self.inventory(inventory, known_hosts)["pxc"]["hosts"]
        reports = {}
        with tempfile.TemporaryDirectory(prefix="status-", dir=self.temp) as directory:
            rc = self.play("status", inventory, known_hosts, {"pxc_status_output_dir": directory}, quiet=True)
            if rc:
                return {name: {"ssh": "unknown", "probe": "failed"} for name in hosts}
            for name in hosts:
                path = Path(directory) / (name + ".json")
                try:
                    response = json.loads(path.read_text())
                    if not isinstance(response, dict):
                        raise ValueError("Invalid response")
                    if response.get("unreachable"):
                        reports[name] = {"ssh": "unreachable"}
                    elif response.get("rc") == 0:
                        report = json.loads(response["report"])
                        if not isinstance(report, dict) or report.get("schema") != 1 or report.get("ssh") != "reachable":
                            raise ValueError("Invalid report")
                        reports[name] = {**report, "expected_cluster_name": response["expected_cluster_name"]}
                    else:
                        reports[name] = {"ssh": "reachable", "probe": "failed"}
                except (OSError, ValueError, KeyError, TypeError):
                    reports[name] = {"ssh": "unknown", "probe": "failed"}
        return reports
