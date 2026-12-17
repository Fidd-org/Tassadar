#!/usr/bin/env python3
"""Local OFF-01 fault tests; no physical hosts, hardware or PXC is started."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ansible/offline"))
import local_state
from local_state import ClusterState
import replacement
import controller

spec = importlib.util.spec_from_file_location("node_status", ROOT / "ansible/roles/pxc_offline/files/status.py")
node_status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(node_status)
spec = importlib.util.spec_from_file_location("join", ROOT / "ansible/roles/pxc_offline/files/wait-for-join.py")
join = importlib.util.module_from_spec(spec)
spec.loader.exec_module(join)
UUID = "11111111-2222-3333-4444-555555555555"
FS = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def member(size=2):
    return {"ssh": "reachable", "rootless": True, "cgroup": "v2", "storage": {"state": "separate_disk"}, "container": {"state": "running", "readonly": True, "image_id": "sha256:" + "a" * 64},
            "units": {"pxc.service": "active", "pxc-bootstrap.service": "inactive"},
            "expected_cluster_name": "test-cluster",
            "sql": {"state": "ok", "wsrep_cluster_name": "test-cluster", "datadir": "/var/lib/mysql/",
                    "wsrep_cluster_size": str(size), "wsrep_cluster_status": "Primary",
                    "wsrep_local_state_comment": "Synced", "wsrep_connected": "ON", "wsrep_ready": "ON",
                    "wsrep_cluster_state_uuid": UUID}}


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inv, self.keys = self.root / "inventory", self.root / "known_hosts"
        self.inv.write_bytes(b"old inventory")
        self.keys.write_bytes(b"old keys")
        self.hashes = [local_state.digest(path.read_bytes()) for path in (self.inv, self.keys)]

    def test_same_cluster_lock_blocks_another_process_regardless_of_inventory_copy(self):
        with ClusterState(self.root / "state", "cluster"):
            code = "import sys;sys.path.insert(0,sys.argv[1]);from local_state import ClusterState\ntry:\n with ClusterState(sys.argv[2],'cluster'):sys.exit(9)\nexcept BlockingIOError:sys.exit(0)"
            result = subprocess.run([sys.executable, "-c", code, str(ROOT / "ansible/offline"), str(self.root / "state")])
            self.assertEqual(result.returncode, 0)

    def test_distinct_clusters_do_not_block_each_other(self):
        with ClusterState(self.root / "state", "one"), ClusterState(self.root / "state", "two"):
            pass

    def test_pair_commit_survives_interruption_after_first_replace(self):
        with ClusterState(self.root / "state", "cluster") as state:
            state.stage_configuration(self.inv, self.keys, b"new inventory", b"new keys", self.hashes)
            real = local_state.atomic_write
            def interrupted(path, data, expected=None):
                if Path(path) == self.keys:
                    raise KeyboardInterrupt()
                return real(path, data, expected)
            with patch.object(local_state, "atomic_write", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                state.commit_configuration()
            self.assertEqual(self.inv.read_bytes(), b"new inventory")
            self.assertEqual(self.keys.read_bytes(), b"old keys")
        with ClusterState(self.root / "state", "cluster") as state:
            state.commit_configuration()
            self.assertEqual(self.keys.read_bytes(), b"new keys")
            self.assertIsNone(state.read("configuration.json"))

    def test_external_edit_is_not_overwritten(self):
        with ClusterState(self.root / "state", "cluster") as state:
            state.stage_configuration(self.inv, self.keys, b"new inventory", b"new keys", self.hashes)
            self.inv.write_bytes(b"operator edit")
            with self.assertRaisesRegex(ValueError, "changed externally"):
                state.commit_configuration()
            self.assertEqual(self.inv.read_bytes(), b"operator edit")
            self.assertEqual(self.keys.read_bytes(), b"old keys")

    def test_symlink_configuration_is_rejected(self):
        link = self.root / "link"
        link.symlink_to(self.inv)
        with ClusterState(self.root / "state", "cluster") as state, self.assertRaisesRegex(ValueError, "symlinks"):
            state.stage_configuration(link, self.keys, b"new", b"new", self.hashes)

    def test_edit_between_two_renames_survives_commit_and_resume(self):
        with ClusterState(self.root / "state", "cluster") as state:
            state.stage_configuration(self.inv, self.keys, b"new inventory", b"new keys", self.hashes)
            real = os.replace
            def edit(source, dest):
                real(source, dest)
                if dest == self.inv:
                    self.keys.write_bytes(b"edited mid-commit")
            with patch.object(os, "replace", side_effect=edit), self.assertRaisesRegex(ValueError, "changed externally"):
                state.commit_configuration()
            with self.assertRaisesRegex(ValueError, "changed externally"):
                state.commit_configuration()
            self.assertEqual(self.keys.read_bytes(), b"edited mid-commit")

    def test_interrupted_maintenance_survives_expiry_and_failed_recovery(self):
        args = SimpleNamespace(node="pxc-3", operation="stop-node", maintenance_timeout=60)
        runner = FakeRunner()
        def operate():
            return controller.operate(args, state, runner, self.inv, self.keys, self.root, state.maintenance())
        with ClusterState(self.root / "state", "cluster") as state, patch.object(local_state.time, "time", return_value=100):
            def interrupt(*unused):
                self.assertEqual(state.maintenance()["phase"], "stop_requested")
                raise KeyboardInterrupt()
            with patch.object(runner, "play", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                operate()
        with ClusterState(self.root / "state", "cluster") as state, patch.object(local_state.time, "time", return_value=161):
            self.assertEqual(state.maintenance()["phase"], "maintenance_expired")
            self.assertEqual(runner.calls, [])
            args.operation = "recover"
            runner.fail_recover = True
            self.assertNotEqual(operate(), 0)
            self.assertEqual(state.maintenance()["node"], "pxc-3")
            runner.fail_recover = False
            self.assertEqual(operate(), 0)
            self.assertIsNone(state.maintenance())


class DeadlineTests(unittest.TestCase):
    def test_slow_sql_and_poll_sleep_share_one_budget(self):
        clock = [0]
        commands = []
        def execute(argv, timeout, **kwargs):
            commands.append(argv)
            if argv[0] == "systemctl":
                return subprocess.CompletedProcess(argv, 0, "active", "")
            clock[0] += min(timeout, 30)
            if timeout < 30:
                raise subprocess.TimeoutExpired(argv, timeout)
            return subprocess.CompletedProcess(argv, 1, "", "not ready")
        with patch.object(join.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(join.time, "sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)), \
             patch.object(join.subprocess, "run", side_effect=execute):
            self.assertEqual(join.wait(5, 45, 10, UUID), 125)
        self.assertEqual(clock[0], 45)
        self.assertFalse(any("stop" in command or "restart" in command for command in commands))

    def test_start_deadline_clamps_poll_interval(self):
        clock = [0]
        with patch.object(join.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(join.time, "sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)), \
             patch.object(join.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "activating", "")):
            self.assertEqual(join.wait(5, 60, 10, UUID), 124)
        self.assertEqual(clock[0], 5)

    def test_join_waits_for_synced_before_accepting_original_history(self):
        active = subprocess.CompletedProcess([], 0, "active", "")
        statuses = [active, active]
        for phase, identity in [("Joining", FS), ("Synced", UUID)]:
            sql = member(3)["sql"] | {"wsrep_local_state_comment": phase, "wsrep_cluster_state_uuid": identity}
            output = "\n".join(key + "\t" + value for key, value in sql.items() if key.startswith("wsrep_") and key != "wsrep_cluster_name")
            statuses.append(subprocess.CompletedProcess([], 0, output, ""))
        with patch.object(join.time, "sleep") as sleep, patch.object(join.subprocess, "run", side_effect=statuses):
            self.assertEqual(join.wait(5, 60, 10, UUID), 0)
            sleep.assert_called_once_with(10)


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.data = self.home / "data"
        self.data.mkdir()
        managed = self.home / ".local/share/tassadar-pxc"
        managed.mkdir(parents=True)
        (managed / "mysql").write_text("fixture, never executed")
        (managed / "mysql").chmod(0o500)
        self.sql_rc, self.sql_error = 0, ""
        self.commands = []

    def execute(self, argv, env):
        self.commands.append(argv)
        if argv[0] == "findmnt":
            fs = {"maj:min": "8:1"} if argv[argv.index("--target") + 1] == "/" else {
                "uuid": FS, "fstype": "ext4", "options": "rw", "maj:min": "8:16", "fsroot": "/"}
            output = json.dumps({"filesystems": [fs]})
        elif "info" in argv:
            output = json.dumps({"host": {"security": {"rootless": True}, "cgroupVersion": "v2"}, "version": {"Version": "5.4.2"}})
        elif "inspect" in argv:
            output = json.dumps([{"State": {"Running": True}, "HostConfig": {"ReadonlyRootfs": True}, "Image": "a" * 64, "Config": {"Env": ["MUST_NOT_LEAK"]}}])
        elif "is-active" in argv:
            output = "active" if argv[-1] == "pxc.service" else "inactive"
        elif argv[0].endswith("/mysql"):
            self.assertTrue(argv[-1].startswith("--execute=SHOW GLOBAL STATUS"))
            self.assertNotRegex(argv[-1], r"(?i)\b(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP)\b")
            return subprocess.CompletedProcess(argv, self.sql_rc, "wsrep_cluster_size\t3\nwsrep_cluster_state_uuid\t" + UUID, self.sql_error)
        else:
            output = ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    def observe(self, password="", expected=""):
        with patch.object(Path, "home", return_value=self.home), patch.dict(os.environ, {"PXC_ROOT_PASSWORD": password}):
            return node_status.observe(str(self.data), self.execute, expected_uuid=expected)

    def test_status_without_password_never_queries_sql_or_changes_services(self):
        report = self.observe()
        self.assertEqual(report["sql"]["state"], "not_requested")
        self.assertEqual(report["storage"]["state"], "separate_disk")
        self.assertFalse(any(argv[0].endswith("/mysql") for argv in self.commands))
        self.assertFalse(any(action in argv for argv in self.commands for action in ["start", "stop", "mount", "load", "run"]))
        self.assertNotIn("MUST_NOT_LEAK", json.dumps(report))

    def test_probe_supplies_diagnostic_evidence(self):
        managed = self.home / ".local/share/tassadar-pxc"
        (managed / "storage.json").write_text(json.dumps({"data_path": str(self.data), "filesystem_uuid": FS}))
        (managed / "cluster-ready").write_text("join only")
        original = self.execute

        def response(argv, env):
            result = original(argv, env)
            if "--property=LoadState" in argv:
                result.stdout = "loaded"
            if argv[0].endswith("/mysql"):
                self.assertIn("wsrep_node_name", argv[-1])
                result.stdout += "\nwsrep_node_name\tpxc-1\n"
            return result

        with patch.object(self, "execute", side_effect=response):
            report = self.observe(password="fixture-runtime-only")
        self.assertTrue(report["unit_loaded"])
        self.assertTrue(report["join_enabled"])
        self.assertTrue(report["storage_verified"])
        self.assertEqual(report["sql"]["wsrep_node_name"], "pxc-1")
        self.assertNotIn("fixture-runtime-only", json.dumps(report))

    def test_auth_failure_is_not_reported_as_ssh_failure_or_empty_node(self):
        self.sql_rc, self.sql_error = 1, "ERROR 1045 Access denied SHOULD_NOT_LEAK"
        report = self.observe(password="fixture-runtime-only")
        self.assertEqual(report["ssh"], "reachable")
        self.assertEqual(report["sql"]["state"], "auth_failed")
        self.assertEqual(report["container"]["state"], "running")
        self.assertNotIn("SHOULD_NOT_LEAK", json.dumps(report))

    def test_non_auth_sql_failure_is_distinct(self):
        self.sql_rc, self.sql_error = 1, "connection refused"
        self.assertEqual(self.observe(password="fixture-runtime-only")["sql"]["state"], "query_failed")

    def test_sql_timeout_is_distinct(self):
        self.sql_rc = 124
        self.assertEqual(self.observe(password="fixture-runtime-only")["sql"]["state"], "timeout")

    def test_missing_filesystem_uuid_is_invalid_without_crashing(self):
        original = self.execute
        def no_uuid(argv, env):
            response = original(argv, env)
            if argv[0] == "findmnt" and argv[argv.index("--target") + 1] != "/":
                value = json.loads(response.stdout)
                value["filesystems"][0]["uuid"] = None
                response.stdout = json.dumps(value)
            return response
        with patch.object(self, "execute", side_effect=no_uuid):
            report = self.observe()
        self.assertEqual(report["storage"]["state"], "invalid")
        self.assertEqual(report["storage"]["filesystem_uuid"], "")

    def test_root_connection_does_not_probe_rootful_podman(self):
        with patch.object(node_status.os, "getuid", return_value=0):
            report = self.observe()
        self.assertEqual(report["probe"], "nonroot_user_required")
        self.assertEqual(self.commands, [])

    def test_expected_filesystem_mismatch_is_visible(self):
        self.assertEqual(self.observe(expected=UUID)["storage"]["state"], "uuid_mismatch")


class NativeStatusTests(unittest.TestCase):
    def test_native_ansible_preserves_unreachable_node_report(self):
        with tempfile.TemporaryDirectory(prefix="pxc-status-native-") as temp:
            path = Path(temp)
            reports = path / "reports"
            reports.mkdir()
            inventory = {"all": {"children": {"pxc": {"hosts": {"pxc-1": {
                "ansible_host": "127.0.0.1", "ansible_port": 1, "ansible_user": "fixture", "pxc_data_path": "/fixture",
                "ansible_ssh_executable": "ssh", "ansible_ssh_args": "-o ControlMaster=no -o ConnectTimeout=1 -o ConnectionAttempts=1",
                "ansible_ssh_extra_args": "", "ansible_ssh_common_args": "-F /dev/null -o IdentityAgent=none -o IdentityFile=none -o BatchMode=yes"}}}}}}
            file = path / "inventory.json"
            file.write_text(json.dumps(inventory))
            env = os.environ.copy()
            env.update(PXC_ROOT_PASSWORD="", ANSIBLE_CONFIG=str(ROOT / "ansible/ansible.cfg"))
            result = subprocess.run(["ansible-playbook", "-i", str(file), str(ROOT / "ansible/playbooks/offline/status.yml"),
                                     "-e", "pxc_status_output_dir=" + str(reports)], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, "Native status play should retain unreachable hosts for reporting")
            report = json.loads((reports / "pxc-1.json").read_text())
            self.assertTrue(report["unreachable"])
            self.assertEqual(report["report"], "")


class ReplicationTests(unittest.TestCase):
    """Run the shared role locally, with MySQL metadata fixtures and real SQLite DML."""

    def verify(self, mode):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            client = path / "mysql"
            client.write_text(r"""#!/usr/bin/env python3
import os, sqlite3, sys
from pathlib import Path
sql = sys.argv[-1].removeprefix('--execute=')
mode = os.environ['PROBE_FIXTURE']
if sql.startswith('SHOW GLOBAL VARIABLES') or sql.startswith('SHOW STATUS'):
    if sql.startswith('SHOW GLOBAL VARIABLES'):
        print('wsrep_cluster_name\ttest-cluster\ndatadir\t/var/lib/mysql/')
    print('wsrep_cluster_size\t3\nwsrep_cluster_status\tPrimary\nwsrep_local_state_comment\tSynced\nwsrep_connected\tON\nwsrep_ready\tON\nwsrep_cluster_state_uuid\t11111111-2222-3333-4444-555555555555')
elif sql.startswith('CREATE DATABASE'):
    print('aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')
elif 'information_schema' in sql:
    print(('foreign' if mode == 'foreign' else 'tassadar:replication:v1') + '\tInnoDB')
    print('run_id\tchar(36)\tascii_bin\tNO\t1\nnode_name\tchar(5)\tascii_bin\tNO\t1\nPRIMARY\trun_id\t1\nPRIMARY\tnode_name\t1\n0\n0')
else:
    with Path(__file__).with_name('queries').open('a') as log:
        print(sql, file=log)
    if mode == 'partial' and sql.startswith('INSERT') and 'pxc-2' in sql:
        sys.exit(1)
    with sqlite3.connect(':memory:') as db:
        db.execute('ATTACH DATABASE ? AS tassadar_health', [str(Path(__file__).with_name('db'))])
        for row in db.execute(sql):
            print(row[0])
""")
            client.chmod(0o700)
            db = sqlite3.connect(path / "db")
            self.addCleanup(db.close)
            db.execute("CREATE TABLE replication_probe (run_id TEXT, node_name TEXT, PRIMARY KEY(run_id, node_name))")
            db.execute("INSERT INTO replication_probe VALUES ('other-run', 'pxc-1')")
            db.commit()
            play = path / "verify.yml"
            play.write_text(json.dumps([{"hosts": "pxc", "gather_facts": False, "connection": "local",
                "vars_files": [str(ROOT / "ansible/roles/pxc_offline/defaults/main.yml")] if mode == "success" else [],
                "vars": {"pxc_mysql_client": str(client), "pxc_root_user": "root", "pxc_root_password": "fixture",
                         "pxc_cluster_name": "test-cluster", "pxc_expected_cluster_uuid": UUID}, "roles": ["pxc_verify"]}]))
            result = subprocess.run(["ansible-playbook", "-i", "offline/inventory.example.yml", "-e", "ansible_connection=local", str(play)],
                                    cwd=ROOT / "ansible", env=dict(os.environ, PROBE_FIXTURE=mode, ANSIBLE_CONFIG=str(ROOT / "ansible/ansible.cfg")),
                                    text=True, capture_output=True, timeout=50)
            self.assertEqual(db.execute("SELECT * FROM replication_probe").fetchall(), [("other-run", "pxc-1")])
            queries = path / "queries"
            return result, queries.read_text() if queries.exists() else ""

    def test_verify_isolates_each_run_and_cleans_up_partial_writes(self):
        for mode in ("success", "partial", "foreign"):
            with self.subTest(mode=mode):
                result, queries = self.verify(mode)
                self.assertEqual(result.returncode == 0, mode == "success", result.stdout[-1500:])
                if mode == "foreign":
                    self.assertIn("Unexpected tassadar_health", result.stdout)
                    self.assertFalse(queries)
                else:
                    self.assertEqual(queries.count("INSERT INTO"), 3)
                    self.assertEqual(queries.count("DELETE FROM"), 1)
                    self.assertEqual(queries.count("SELECT node_name"), 3 if mode == "success" else 0)


class FakeRunner:
    """Model only remote outcomes; real replacement/state/key editing stays in use."""
    def __init__(self):
        self.values = {"pxc_offline_image_id": "sha256:" + "a" * 64}
        self.joined = False
        self.fail_recover = False
        self.join_before_failure = False
        self.bad_uuid = False
        self.calls = []

    def inventory(self, inventory, keys):
        document = json.loads(inventory.read_text())
        group = document["all"]["children"]["pxc"]
        return {"_meta": {"hostvars": {name: {**group.get("vars", {}), **host} for name, host in group["hosts"].items()}}}

    def status(self, inventory, keys):
        new = self.inventory(inventory, keys)["_meta"]["hostvars"]["pxc-3"]["ansible_host"] == "192.0.2.23"
        if new and self.joined:
            return {name: member(3) for name in ["pxc-1", "pxc-2", "pxc-3"]}
        return {"pxc-1": member(), "pxc-2": member(), "pxc-3": {
            "ssh": "reachable" if new else "unreachable", "container": {"state": "absent"},
            "storage": {"state": "separate_disk", "filesystem_uuid": UUID if self.bad_uuid else FS}}}

    def play(self, operation, inventory, keys):
        self.calls.append(operation)
        if operation == "recover":
            self.joined = not self.fail_recover or self.join_before_failure
            return 2 if self.fail_recover else 0
        return 0


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inv, self.keys, self.specfile = self.root / "inventory.json", self.root / "known_hosts", self.root / "replacement.json"
        self.inv.write_text(json.dumps({"all": {"children": {"pxc": {"vars": {"ansible_user": "pxcadmin", "pxc_data_path": "/data/percona"},
            "hosts": {"pxc-" + str(i): {"ansible_host": "192.0.2." + str(i)} for i in [1, 2, 3]}}}}}))
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.root / "key")], check=True, stdout=subprocess.DEVNULL)
        self.public = (self.root / "key.pub").read_text().strip()
        self.keys.write_text("192.0.2.3 " + self.public + "\n192.0.2.1 " + self.public + "\n")
        self.spec = {"ansible_host": "192.0.2.23", "ansible_port": 22, "pxc_data_path": "/data/percona-new", "pxc_data_uuid": FS, "ssh_host_key": self.public}
        self.specfile.write_text(json.dumps(self.spec))
        self.runner = FakeRunner()

    def invoke(self, resume=False, isolated=True):
        with ClusterState(self.root / "state", "cluster") as state:
            return replacement.replace(state, self.runner, self.inv, self.keys, "pxc-3", self.specfile, isolated, resume, self.root)

    def test_isolation_is_required_before_any_configuration_change(self):
        before = self.inv.read_bytes()
        with self.assertRaisesRegex(replacement.ReplacementError, "isolation"):
            self.invoke(isolated=False)
        self.assertEqual(self.inv.read_bytes(), before)
        self.assertEqual(self.runner.calls, [])

    def test_uuid_mismatch_refuses_recovery_and_preserves_original_files(self):
        self.runner.bad_uuid = True
        before = self.inv.read_bytes(), self.keys.read_bytes()
        with self.assertRaisesRegex(replacement.ReplacementError, "specified"):
            self.invoke()
        self.assertEqual((self.inv.read_bytes(), self.keys.read_bytes()), before)
        self.assertNotIn("recover", self.runner.calls)

    def test_replace_updates_both_files_then_recovers_and_verifies(self):
        result = self.invoke()
        self.assertEqual(result["state"], "complete")
        self.assertIn(b"192.0.2.23", self.inv.read_bytes())
        self.assertIn("192.0.2.23 ", self.keys.read_text())
        self.assertNotIn("192.0.2.3 ", self.keys.read_text())
        self.assertEqual(self.runner.calls, ["check", "recover", "persist-peers", "verify"])

    def test_resume_after_recovery_failure_keeps_configuration_and_retries_selected_target(self):
        self.runner.fail_recover = True
        with self.assertRaisesRegex(replacement.ReplacementError, "Recovery incomplete"):
            self.invoke()
        self.assertIn("192.0.2.23", self.inv.read_text())
        self.runner.fail_recover = False
        self.assertEqual(self.invoke(resume=True)["state"], "complete")
        self.assertEqual(self.runner.calls.count("recover"), 2)

    def test_resume_after_join_does_not_repeat_sst_but_finalizes_peers_and_verifies(self):
        self.runner.fail_recover = self.runner.join_before_failure = True
        with self.assertRaises(replacement.ReplacementError):
            self.invoke()
        self.assertEqual(self.invoke(resume=True)["state"], "complete")
        self.assertEqual(self.runner.calls.count("recover"), 1)
        self.assertEqual(self.runner.calls[-2:], ["persist-peers", "verify"])

    def test_foreign_inventory_fields_are_not_silently_removed(self):
        document = json.loads(self.inv.read_text())
        document["all"]["children"]["other"] = {}
        self.inv.write_text(json.dumps(document))
        with self.assertRaisesRegex(replacement.ReplacementError, "standalone"):
            self.invoke()
        self.assertIn('"other"', self.inv.read_text())
        self.assertNotIn("recover", self.runner.calls)

    def test_configuration_interruption_can_resume_before_first_recovery(self):
        real = local_state.atomic_write
        def interrupted(path, data, expected=None):
            if Path(path) == self.keys:
                raise KeyboardInterrupt()
            return real(path, data, expected)
        with patch.object(local_state, "atomic_write", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.invoke()
        self.assertNotIn("recover", self.runner.calls)
        self.assertEqual(self.invoke(resume=True)["state"], "complete")
        self.assertEqual(self.runner.calls.count("recover"), 1)

    def test_external_edit_during_candidate_check_prevents_staging(self):
        for path in (self.inv, self.keys):
            with self.subTest(path=path):
                original = path.read_bytes()
                def edit(*args):
                    path.write_bytes(original + b"\n")
                    return 0
                with patch.object(self.runner, "play", side_effect=edit), self.assertRaisesRegex(replacement.ReplacementError, "externally"):
                    self.invoke()
                self.assertEqual(path.read_bytes(), original + b"\n")
                self.assertFalse((self.root / "state/cluster/replacement.json").exists())
                path.write_bytes(original)

    def test_final_history_change_after_successful_verify_keeps_pending(self):
        original = self.runner.status
        def changed(*args):
            reports = original(*args)
            if "verify" in self.runner.calls:
                for report in reports.values():
                    report["sql"]["wsrep_cluster_state_uuid"] = FS
            return reports
        self.runner.status = changed
        with self.assertRaisesRegex(replacement.ReplacementError, "original cluster"):
            self.invoke()
        record = json.loads((self.root / "state/cluster/replacement.json").read_text())
        self.assertEqual((record["state"], record["phase"]), ("pending", "verification_failed"))
        self.runner.status = original
        self.assertEqual(self.invoke(resume=True)["state"], "complete")
        self.assertEqual(self.runner.calls.count("recover"), 1)

    def test_replacement_rejects_wrong_datadir_or_cluster_name(self):
        for field in ["datadir", "wsrep_cluster_name"]:
            report = member()
            report["sql"][field] = "unexpected"
            self.assertFalse(replacement.healthy(report, 2))

    def test_survivor_image_drift_blocks_replacement(self):
        original = self.runner.status
        def drift(*args):
            reports = original(*args)
            reports["pxc-1"]["container"]["image_id"] = "sha256:" + "b" * 64
            return reports
        self.runner.status = drift
        with self.assertRaisesRegex(replacement.ReplacementError, "two authenticated"):
            self.invoke()
        self.assertEqual(self.runner.calls, [])

    def test_running_prepared_target_is_not_overwritten(self):
        original = self.runner.status
        def running(inventory, keys):
            reports = original(inventory, keys)
            if inventory != self.inv:
                reports["pxc-3"]["container"]["state"] = "running"
            return reports
        self.runner.status = running
        before = self.inv.read_bytes()
        with self.assertRaisesRegex(replacement.ReplacementError, "must be stopped"):
            self.invoke()
        self.assertEqual(self.inv.read_bytes(), before)
        self.assertNotIn("recover", self.runner.calls)

    def test_private_host_key_descriptor_is_rejected(self):
        self.spec["ssh_host_key"] = "-----BEGIN OPENSSH PRIVATE KEY-----"
        self.specfile.write_text(json.dumps(self.spec))
        with self.assertRaisesRegex(replacement.ReplacementError, "public host key"):
            self.invoke()
        self.assertEqual(self.runner.calls, [])

    def test_resume_rejects_changed_cluster_history(self):
        self.runner.fail_recover = self.runner.join_before_failure = True
        with self.assertRaises(replacement.ReplacementError):
            self.invoke()
        count = len(self.runner.calls)
        original = self.runner.status
        def foreign(*args):
            reports = original(*args)
            for report in reports.values():
                report["sql"]["wsrep_cluster_state_uuid"] = FS
            return reports
        self.runner.status = foreign
        with self.assertRaisesRegex(replacement.ReplacementError, "two authenticated"):
            self.invoke(resume=True)
        self.assertEqual(len(self.runner.calls), count)

    def test_survivor_uuid_disagreement_blocks_replacement(self):
        original = self.runner.status
        def split(*args):
            reports = original(*args)
            reports["pxc-2"]["sql"]["wsrep_cluster_state_uuid"] = FS
            return reports
        self.runner.status = split
        with self.assertRaisesRegex(replacement.ReplacementError, "identities differ"):
            self.invoke()
        self.assertEqual(self.runner.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
