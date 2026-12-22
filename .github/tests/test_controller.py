"""Run the workflow scripts against temporary keys and a local tofu output stub."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = self.temp / "tassadar-ansible"
        self.env = {"PATH": f"{self.temp}:{os.environ['PATH']}", "HOME": str(self.temp),
                    "RUNNER_TEMP": str(self.temp), "ANSIBLE_NOCOLOR": "1"}
        self.key = self.temp / "test-key"
        self.generate(self.key)
        self.outputs = {
            "bastion_public_ip": "192.0.2.10", "bastion_ssh_port": 797,
            "bastion_private_ip": "10.0.0.10", "flowerca_private_ip": "10.0.0.20",
            "pxc_private_ips": {f"pxc-{i}": f"10.0.0.{i}" for i in range(1, 4)},
            "monitoring_private_ips": {"prometheus-1": "10.0.0.30", "grafana-1": "10.0.0.31"},
        }
        tofu = self.temp / "tofu"
        tofu.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
if len(sys.argv) != 5 or sys.argv[2:4] != ["output", "-json"]:
    sys.exit(1)
print(json.dumps(json.loads(Path(__file__).with_name("outputs.json").read_text())[sys.argv[4]]))
""")
        tofu.chmod(0o700)

    def generate(self, path):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path], check=True)

    def script(self, name, error=None, **extra):
        result = subprocess.run(["bash", ROOT / ".github/scripts" / (name + ".sh")],
                                env=self.env | extra, cwd=ROOT / "ansible", timeout=60,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if self.key.read_text().splitlines()[1] in result.stdout:
            self.fail("Private key appeared in script output")
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(error in result.stdout, f"{name} did not report the expected rejection: {error}")
        elif result.returncode:
            self.fail(f"{name} exited with {result.returncode}")

    def prepare(self, error=None, public=None):
        self.script("prepare-ansible-ssh", error, ANSIBLE_SSH_PRIVATE_KEY=self.key.read_text(),
                    INFRA_SSH_PUBLIC_KEY=public or self.key.with_suffix(".pub").read_text())

    def test_key_mismatch_cleans_up(self):
        self.generate(self.temp / "other")
        self.prepare("does not match", (self.temp / "other.pub").read_text())
        self.assertFalse(self.runtime.exists())

    def test_reject_reuse(self):
        self.runtime.mkdir()
        self.prepare("must not already exist")
        self.assertEqual(list(self.runtime.iterdir()), [])

    def inventory(self, error=None):
        self.prepare()
        (self.temp / "outputs.json").write_text(json.dumps(self.outputs))
        self.script("prepare-ansible-inventory", error)
        if error:
            for filename in ("inventory.yml", "ssh_config"):
                self.assertFalse((self.runtime / filename).exists())

    def test_render_and_cleanup(self):
        self.inventory()
        self.assertEqual(self.runtime.stat().st_mode & 0o777, 0o700)
        for filename in ("identity", "known_hosts", "inventory.yml", "ssh_config"):
            self.assertEqual((self.runtime / filename).stat().st_mode & 0o777, 0o600)
        inv = yaml.safe_load((self.runtime / "inventory.yml").read_text())["all"]
        config = self.runtime / "ssh_config"
        self.assertEqual(inv["vars"]["ansible_ssh_common_args"], f"-F {config}")
        hosts = inv["children"]["pxc"]["hosts"]
        self.assertEqual({k: v["ansible_host"] for k, v in hosts.items()}, self.outputs["pxc_private_ips"])
        for host in ["tassadar-bastion", *self.outputs["pxc_private_ips"].values(),
                     self.outputs["flowerca_private_ip"], *self.outputs["monitoring_private_ips"].values()]:
            # OpenSSH expands configuration only. No session is opened.
            info = subprocess.check_output(["ssh", "-G", "-F", config, host],
                                           stderr=subprocess.DEVNULL, text=True)
            opts = dict(line.split(" ", 1) for line in info.splitlines())
            self.assertEqual(opts["stricthostkeychecking"], "accept-new")
            self.assertIn(opts["forwardagent"], ("false", "no"))
            self.assertEqual(opts["identityfile"], str(self.runtime / "identity"))
            self.assertEqual(opts["userknownhostsfile"], str(self.runtime / "known_hosts"))
            self.assertEqual(opts["user"], "ansible")
            if host == "tassadar-bastion":
                self.assertEqual(opts["hostname"], self.outputs["bastion_public_ip"])
                self.assertEqual(opts["port"], "797")
            else:
                self.assertEqual(opts["proxyjump"], "tassadar-bastion")
                self.assertEqual(opts["port"], "22")
        self.script("cleanup-ansible-ssh")
        self.assertFalse(self.runtime.exists())

    def test_missing_node(self):
        del self.outputs["pxc_private_ips"]["pxc-2"]
        self.inventory("Expected exactly pxc-1")

    def test_duplicate_address(self):
        self.outputs["pxc_private_ips"]["pxc-2"] = "10.0.0.1"
        self.inventory("distinct addresses")

    def test_invalid_bastion(self):
        self.outputs["bastion_public_ip"] = "192.0.2.999"
        self.inventory("valid IPv4 address")

    def test_invalid_port(self):
        self.outputs["bastion_ssh_port"] = 53
        self.inventory("Apply the infrastructure with a valid bastion_ssh_port")


if __name__ == "__main__":
    unittest.main(verbosity=2)
