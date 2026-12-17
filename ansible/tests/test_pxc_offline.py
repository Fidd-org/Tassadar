#!/usr/bin/env python3
"""Local security-boundary fixtures; no SSH, token, packages, VM or PXC is started."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible/offline"))
import bundle
import controller

spec = importlib.util.spec_from_file_location("storage", ROOT / "ansible/roles/pxc_offline/files/storage.py")
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


def encoded(value):
    return json.dumps(value, separators=(",", ":")).encode()


def digest(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


class BundleTests(unittest.TestCase):
    def make_archive(self, directory, user="1001", arch="amd64", mutate=None):
        config = encoded({"os": "linux", "architecture": arch, "config": {"User": user}})
        layer = b"fixture layer bytes"
        manifest = encoded({"schemaVersion": 2, "config": {"digest": digest(config)}, "layers": [{"digest": digest(layer)}]})
        entries = [("oci-layout", encoded({"imageLayoutVersion": "1.0.0"})),
                   ("index.json", encoded({"manifests": [{"digest": digest(manifest)}]})),
                   ("blobs/sha256/" + digest(config).split(":")[1], config),
                   ("blobs/sha256/" + digest(layer).split(":")[1], layer),
                   ("blobs/sha256/" + digest(manifest).split(":")[1], manifest)]
        if mutate:
            entries = mutate(entries)
        path = directory / "pxc.oci.tar"
        with tarfile.open(path, "w") as archive:
            for name, value in entries:
                info = tarfile.TarInfo(name)
                info.size = len(value)
                archive.addfile(info, io.BytesIO(value))
        return path, "docker.io/percona/percona-xtradb-cluster@" + digest(manifest)

    def test_valid_preserved_manifest_and_config(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp))
            value = bundle.inspect_archive(path, image)
            self.assertEqual(value["image"], image)
            self.assertEqual(value["archive_sha256"], bundle.sha256(path))
            self.assertRegex(value["image_id"], r"^sha256:[a-f0-9]{64}$")

    def test_wrong_registry_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp))
            with self.assertRaisesRegex(ValueError, "reviewed image manifest"):
                bundle.inspect_archive(path, image.split("@")[0] + "@sha256:" + "0" * 64)

    def test_modified_layer_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp), mutate=lambda rows: rows[:3] + [(rows[3][0], b"modified")] + rows[4:])
            with self.assertRaisesRegex(ValueError, "checksum"):
                bundle.inspect_archive(path, image)

    def test_missing_layer_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp), mutate=lambda rows: rows[:3] + rows[4:])
            with self.assertRaisesRegex(ValueError, "Missing"):
                bundle.inspect_archive(path, image)

    def test_unexpected_path_rejected_without_extraction(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp), mutate=lambda rows: rows + [("../../outside", b"bad")])
            with self.assertRaisesRegex(ValueError, "Unexpected"):
                bundle.inspect_archive(path, image)
            self.assertFalse((Path(temp) / "outside").exists())

    def test_duplicate_entry_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp), mutate=lambda rows: rows + rows[:1])
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                bundle.inspect_archive(path, image)

    def test_other_architecture_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp), arch="arm64")
            with self.assertRaisesRegex(ValueError, "platform"):
                bundle.inspect_archive(path, image)

    def test_root_image_user_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path, image = self.make_archive(Path(temp), user="0")
            with self.assertRaisesRegex(ValueError, "user"):
                bundle.inspect_archive(path, image)

    def test_sidecar_is_not_a_substitute_for_pinned_content(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            path, image = self.make_archive(directory)
            info = bundle.inspect_archive(path, image)
            (directory / "bundle.json").write_text(json.dumps(info))
            with patch.object(bundle, "pin", return_value=image):
                self.assertEqual(bundle.validate_bundle(directory), info)
                info["image_id"] = "sha256:" + "0" * 64
                (directory / "bundle.json").write_text(json.dumps(info))
                with self.assertRaisesRegex(ValueError, "differs"):
                    bundle.validate_bundle(directory)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "data"
        self.path.mkdir()
        self.fs = {"target": str(self.path.parent), "fstype": "ext4", "uuid": "11111111-2222-3333-4444-555555555555", "options": "rw,relatime", "maj:min": "8:16", "fsroot": "/"}
        self.identity = {"data_path": str(self.path), "filesystem_uuid": self.fs["uuid"]}

    def probe(self, **kwargs):
        def mounted(path):
            return {"maj:min": "8:1"} if path == Path("/") else self.fs
        with patch.object(storage, "findmnt", side_effect=mounted), patch.object(storage.subprocess, "check_output", return_value='{"filesystems": []}'):
            return storage.inspect(str(self.path), **kwargs)

    def test_separate_ext4_child_directory_accepted(self):
        self.assertEqual(self.probe(expected=self.identity)["identity"], self.identity)

    def test_missing_disk_falling_back_to_root_rejected(self):
        self.fs["maj:min"] = "8:1"
        with self.assertRaisesRegex(ValueError, "root filesystem"):
            self.probe()

    def test_wrong_uuid_rejected(self):
        expected = self.identity | {"filesystem_uuid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}
        with self.assertRaisesRegex(ValueError, "changed or disappeared"):
            self.probe(expected=expected)

    def test_readonly_volume_rejected(self):
        self.fs["options"] = "ro,relatime"
        with self.assertRaisesRegex(ValueError, "writable"):
            self.probe()

    def test_bind_subdirectory_rejected(self):
        self.fs["fsroot"] = "/subdirectory"
        with self.assertRaisesRegex(ValueError, "bind"):
            self.probe()

    def test_symlink_path_rejected(self):
        link = self.path.parent / "link"
        link.symlink_to(self.path, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            storage.inspect(str(link))

    def test_nested_mount_rejected(self):
        with patch.object(storage, "findmnt", side_effect=[self.fs, {"maj:min": "8:1"}]), patch.object(storage.subprocess, "check_output", return_value=json.dumps({"filesystems": [{"target": str(self.path / "hidden")}]})):
            with self.assertRaisesRegex(ValueError, "Nested"):
                storage.inspect(str(self.path))

    def test_missing_child_allowed_only_on_verified_parent(self):
        self.path.rmdir()
        self.assertFalse(self.probe()["exists"])
        with self.assertRaisesRegex(ValueError, "owned by the rootless user"):
            self.probe(require_owner=True)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.value = {"pxc": {"hosts": ["pxc-1", "pxc-2", "pxc-3"]}, "_meta": {"hostvars": {
            "pxc-" + str(i): {"ansible_host": "192.0.2." + str(i), "ansible_user": "pxcadmin", "pxc_data_path": "/data/percona"} for i in [1, 2, 3]}}}

    def test_direct_inventory_accepted(self):
        self.assertEqual(len(controller.inventory_hosts(self.value)), 3)

    def test_duplicate_address_rejected(self):
        self.value["_meta"]["hostvars"]["pxc-2"]["ansible_host"] = "192.0.2.1"
        with self.assertRaisesRegex(ValueError, "differ"):
            controller.inventory_hosts(self.value)

    def test_root_user_rejected(self):
        self.value["_meta"]["hostvars"]["pxc-2"]["ansible_user"] = "root"
        with self.assertRaisesRegex(ValueError, "non-root"):
            controller.inventory_hosts(self.value)

    def test_local_connection_rejected(self):
        self.value["_meta"]["hostvars"]["pxc-1"]["ansible_connection"] = "local"
        with self.assertRaisesRegex(ValueError, "direct SSH"):
            controller.inventory_hosts(self.value)

    def test_private_key_file_rejected(self):
        self.value["_meta"]["hostvars"]["pxc-3"]["ansible_ssh_private_key_file"] = "/not/a/key"
        with self.assertRaisesRegex(ValueError, "ssh-agent"):
            controller.inventory_hosts(self.value)

    def test_missing_data_path_rejected(self):
        del self.value["_meta"]["hostvars"]["pxc-3"]["pxc_data_path"]
        with self.assertRaisesRegex(ValueError, "pxc_data_path"):
            controller.inventory_hosts(self.value)


class ControllerReviewTests(unittest.TestCase):
    """Real controller and inventory parsing; playbook execution is intercepted."""

    def invoke(self, operation, answers=(), supplied=None, interactive=True, weak_ssh=False):
        import contextlib
        import os
        import socket
        import subprocess
        from unittest.mock import Mock
        real_run = subprocess.run
        observed = {"playbook_started": False}
        with tempfile.TemporaryDirectory(prefix="pxc-controller-review-") as temp:
            path = Path(temp)
            inventory = path / "inventory.json"
            hosts = {"pxc-" + str(i): {"ansible_host": "192.0.2." + str(i),
                     "ansible_user": "pxcadmin", "pxc_data_path": "/data/percona"} for i in [1, 2, 3]}
            if weak_ssh:
                hosts["pxc-1"].update(ansible_ssh_args="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null",
                                      ansible_control_path="/tmp/old-master", ansible_control_path_dir="/tmp",
                                      ansible_ssh_executable="/nonexistent/inventory-ssh-wrapper")
            inventory.write_text(json.dumps({"all": {"children": {"pxc": {"hosts": hosts}}}}))
            known = path / "known_hosts"
            known.write_text("# Fixture only: no SSH connections are made.\n")
            agent = socket.socket(socket.AF_UNIX)
            self.addCleanup(agent.close)
            agent.bind(str(path / "agent.sock"))
            bundle_dir = path / "bundle"
            bundle_dir.mkdir()
            argv = ["controller.py", operation, str(inventory), "--known-hosts", str(known), "--state-dir", str(path / "state")]
            if operation == "deploy":
                argv += ["--bundle", str(bundle_dir)]
            expected = supplied or (answers[0] if answers else None)

            def run(command, **kwargs):
                if command[:2] == ["ssh-add", "-l"]:
                    return subprocess.CompletedProcess(command, 0)
                if command[0] == "ansible-inventory":
                    result = real_run(command, **kwargs)
                    observed["hostvars"] = json.loads(result.stdout)["_meta"]["hostvars"]["pxc-1"]
                    return result
                if command[0] == "ansible-playbook":
                    observed["playbook_started"] = True
                    observed["password_matches"] = kwargs["env"].get("PXC_ROOT_PASSWORD") == expected
                    return subprocess.CompletedProcess(command, 0)
                raise AssertionError("Unexpected subprocess; no remote execution allowed")

            errors = io.StringIO()
            with patch.dict(os.environ, {"SSH_AUTH_SOCK": str(path / "agent.sock"), "PXC_ROOT_PASSWORD": supplied or ""}), \
                 patch.object(sys, "argv", argv), patch.object(sys, "stdin", Mock(isatty=lambda: interactive)), \
                 patch.object(controller.shutil, "which", side_effect=lambda name: "/fixture/" + name), \
                 patch.object(controller, "validate_bundle", return_value={"archive_sha256": "a" * 64, "image_id": "sha256:" + "b" * 64}), \
                 patch.object(controller.subprocess, "run", side_effect=run), \
                 patch.object(controller.getpass, "getpass", side_effect=list(answers)) as prompt, \
                 contextlib.redirect_stderr(errors):
                with self.assertRaises(SystemExit) as result:
                    controller.main()
                observed.update(rc=result.exception.code, prompts=prompt.call_count, message=errors.getvalue())
            self.assertTrue(all(value not in errors.getvalue() for value in [*answers, supplied] if value),
                            "An error must never echo the supplied password")
        return observed

    def test_interactive_deploy_mismatch_never_starts_playbook(self):
        import secrets
        result = self.invoke("deploy", answers=[secrets.token_hex(16), secrets.token_hex(16)])
        self.assertNotEqual(result["rc"], 0)
        self.assertFalse(result["playbook_started"])
        self.assertEqual(result["prompts"], 2)
        self.assertIn("do not match", result["message"])

    def test_interactive_deploy_matching_confirmation_starts_playbook(self):
        import secrets
        password = secrets.token_hex(16)
        result = self.invoke("deploy", answers=[password, password])
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["prompts"], 2)
        self.assertTrue(result["playbook_started"] and result["password_matches"])

    def test_supplied_deploy_password_never_prompts(self):
        import secrets
        result = self.invoke("deploy", supplied=secrets.token_hex(16), interactive=False)
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["prompts"], 0)
        self.assertTrue(result["password_matches"])

    def test_existing_cluster_verify_prompts_once(self):
        import secrets
        result = self.invoke("verify", answers=[secrets.token_hex(16)])
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["prompts"], 1)
        self.assertTrue(result["password_matches"])

    def test_noninteractive_missing_password_never_starts_playbook(self):
        result = self.invoke("deploy", interactive=False)
        self.assertNotEqual(result["rc"], 0)
        self.assertFalse(result["playbook_started"])
        self.assertEqual(result["prompts"], 0)
        self.assertIn("protected environment", result["message"])

    def test_inventory_cannot_disable_effective_native_ssh_host_trust(self):
        import subprocess
        from ansible.plugins.loader import init_plugin_loader, connection_loader
        from ansible.playbook.play_context import PlayContext
        result = self.invoke("check", weak_ssh=True, interactive=False)
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["prompts"], 0)
        init_plugin_loader()
        context = PlayContext()
        context.remote_addr = "192.0.2.1"
        connection = connection_loader.get("ansible.builtin.ssh", context, None)
        connection.set_options(var_options=result["hostvars"])
        self.assertEqual(connection.get_option("ssh_executable"), "ssh")
        self.assertEqual(connection.get_option("control_path_dir"), result["hostvars"]["ansible_control_path_dir"])
        self.assertNotEqual(connection.get_option("control_path_dir"), "/tmp")
        with tempfile.TemporaryDirectory(prefix="pxc-native-ssh-options-") as temp:
            connection.set_option("control_path_dir", temp)
            command = connection._build_command(connection.get_option("ssh_executable"), "ssh", "192.0.2.1", "true")
            arguments = [value.decode() if isinstance(value, bytes) else value for value in command]
            # -G only parses OpenSSH options: no host, agent or key is contacted.
            effective = subprocess.run([arguments[0], "-G", *arguments[1:]], capture_output=True, text=True, check=True, timeout=10)
        options = dict(line.split(" ", 1) for line in effective.stdout.splitlines())
        self.assertEqual(options["stricthostkeychecking"], "true")
        import shlex
        expected_hosts = next(value.split("=", 1)[1] for value in shlex.split(result["hostvars"]["ansible_ssh_common_args"])
                              if value.startswith("UserKnownHostsFile="))
        self.assertEqual(options["userknownhostsfile"], expected_hosts)
        self.assertEqual(options["globalknownhostsfile"], "/dev/null")
        self.assertIn(options["updatehostkeys"], {"no", "false"})
        self.assertEqual(Path(options["controlpath"]).parent, Path(temp))
        self.assertEqual(options["forwardagent"], "no")
        self.assertEqual(options["passwordauthentication"], "no")

    def test_same_endpoint_with_replaced_host_key_gets_new_control_socket_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            known = path / "known_hosts"
            runner = controller.AnsibleRunner(ROOT, {}, {}, [], path)

            def socket_dir():
                args = runner.extra(path / "inventory.yml", known)
                return Path(json.loads(Path(args[-1][1:]).read_text())["ansible_control_path_dir"])

            known.write_text("# original pins")
            original = socket_dir()
            self.assertEqual(original.parent, path)
            self.assertEqual(socket_dir(), original)
            known.write_text("# replacement pins")
            self.assertNotEqual(socket_dir(), original)


class QuadletTests(unittest.TestCase):
    def test_real_user_generator_preserves_confinement_and_normal_only_autostart(self):
        import os
        import subprocess
        from jinja2 import Environment, StrictUndefined
        generator = Path("/usr/libexec/podman/quadlet")
        if not generator.exists():
            self.skipTest("Install Podman locally to verify real Quadlet generation")
        template = Environment(undefined=StrictUndefined).from_string(
            (ROOT / "ansible/roles/pxc_offline/templates/pxc.container.j2").read_text())
        with tempfile.TemporaryDirectory(prefix="pxc-rootless-units-") as temp:
            path = Path(temp)
            units = path / "units"
            generated = path / "generated"
            units.mkdir()
            generated.mkdir()
            for bootstrap in [True, False]:
                rendered = template.render(pxc_offline_bootstrap=bootstrap,
                    pxc_offline_home="/home/operator/.local/share/tassadar-pxc",
                    pxc_offline_image_id="sha256:" + "a" * 64,
                    pxc_podman_runtime="crun", pxc_data_path="/data/percona")
                (units / ("pxc-bootstrap.container" if bootstrap else "pxc.container")).write_text(rendered)
            env = os.environ.copy()
            env["QUADLET_UNIT_DIRS"] = str(units)
            result = subprocess.run([str(generator), "--user", str(generated)], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            normal = (generated / "pxc.service").read_text()
            bootstrap = (generated / "pxc-bootstrap.service").read_text()
            for value in ["--remote=false", "--userns keep-id:uid=1001,gid=1001", "--read-only", "--cap-drop=all",
                          "--security-opt=no-new-privileges", "--pull never", "/data/percona:/var/lib/mysql:rw"]:
                self.assertIn(value, normal)
                self.assertIn(value, bootstrap)
            self.assertIn("storage-check check", normal)
            self.assertIn("Restart=no", bootstrap)
            self.assertTrue((generated / "default.target.wants/pxc.service").is_symlink())
            self.assertFalse((generated / "default.target.wants/pxc-bootstrap.service").exists())


class PerHostPathTests(unittest.TestCase):
    def test_real_tls_fields_render_donor_and_target_paths(self):
        import yaml
        from jinja2 import Environment, StrictUndefined
        tasks = ROOT / "ansible/roles/pxc_offline/tasks"
        join = yaml.safe_load((tasks / "join.yml").read_text())
        recovery = yaml.safe_load((tasks / "rejoin.yml").read_text())
        cluster = yaml.safe_load((tasks / "cluster.yml").read_text())
        context = {"hostvars": {"pxc-" + str(i): {"pxc_data_path": "/fixture/node" + str(i)} for i in [1, 2, 3]},
                   "pxc_data_path": "/fixture/source-must-not-be-used", "pxc_joiner": "pxc-2",
                   "pxc_recovery_node": "pxc-3", "pxc_offline_selected_donor": "pxc-2", "item": "ca.pem"}
        env = Environment(undefined=StrictUndefined)
        fields = [(join[0]["ansible.builtin.copy"]["dest"], "/fixture/node2/ca.pem"),
                  (next(t for t in recovery if "ansible.builtin.slurp" in t)["ansible.builtin.slurp"]["src"], "/fixture/node2/ca.pem"),
                  (next(t for t in recovery if t["name"] == "Install cluster TLS files on recovery node")["ansible.builtin.copy"]["dest"], "/fixture/node3/ca.pem"),
                  (next(task for task in cluster if task["name"] == "Read PXC TLS file content")["ansible.builtin.slurp"]["src"], "/fixture/node1/ca.pem")]
        for field, expected in fields:
            self.assertEqual(env.from_string(field).render(context), expected)


class SQLTransportTests(unittest.TestCase):
    def test_batch_transport_closes_tty_stdin_and_passes_secret_by_environment_only(self):
        import os
        import pty
        import secrets
        import shlex
        import subprocess
        import yaml
        from jinja2 import Environment, StrictUndefined
        tasks = yaml.safe_load((ROOT / "ansible/roles/pxc_offline/tasks/configure.yml").read_text())
        cli = list(next(t for t in tasks if t["name"] == "Render the password-free SQL transport")["vars"]["pxc_container_cli"])
        self.assertEqual(cli[:4], ["/usr/bin/timeout", "--signal=TERM", "--kill-after=5", "30"])
        with tempfile.TemporaryDirectory(prefix="pxc-sql-transport-") as temp:
            path = Path(temp)
            stub = path / "podman"
            stub.write_text("#!/usr/bin/env python3\nimport os,sys\nassert '--interactive' not in sys.argv\nassert sys.argv[sys.argv.index('--env')+1]=='MYSQL_PWD'\nassert os.environ['MYSQL_PWD'] not in ' '.join(sys.argv)\nassert not sys.stdin.isatty()\nassert '--execute=SELECT 1;' in sys.argv\nprint('transport-ok')\n")
            stub.chmod(0o700)
            cli[4] = str(stub)
            renderer = Environment(undefined=StrictUndefined)
            renderer.filters["quote"] = shlex.quote
            script = path / "mysql"
            script.write_text(renderer.from_string((ROOT / "ansible/roles/pxc_offline/templates/mysql.sh.j2").read_text()).render(pxc_container_cli=cli))
            env = os.environ.copy()
            env["MYSQL_PWD"] = secrets.token_hex(16)
            master, slave = pty.openpty()
            try:
                result = subprocess.run(["bash", str(script), "--user=root", "--execute=SELECT 1;"], env=env, stdin=slave, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "transport-ok")
            finally:
                os.close(master)
                os.close(slave)


if __name__ == "__main__":
    unittest.main(verbosity=2)
