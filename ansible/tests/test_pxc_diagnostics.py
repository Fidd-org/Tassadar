"""Decision tests run without any cluster, SSH agent or database."""
import copy
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from offline.diagnostics import diagnose, recovery_plan
from pxc_diagnostics import diagnose_cluster
from test_pxc_offline_operations import member, UUID
import controller


def snapshot(stopped=None):
    nodes = {}
    for name in ("pxc-1", "pxc-2", "pxc-3"):
        node = member(2 if stopped else 3)
        node.update(schema=1, unit_loaded=True, join_enabled=True, storage_verified=True)
        node["sql"]["wsrep_node_name"] = name
        if name == stopped:
            node["container"] = {"state": "absent"}
            node["sql"] = {"state": "unavailable"}
            node["units"]["pxc.service"] = "failed"
        nodes[name] = node
    return {"schema": 1, "nodes": nodes, "maintenance": None, "last_replacement": None}


class SharedDecisionTests(unittest.TestCase):
    def test_platform_independent_decisions(self):
        # The adapter supplies a validated state, independent of Podman/systemd fields.
        for states, size, decision, reason in [
            (("synced", "synced", "synced"), 3, "healthy", "primary_synced"),
            (("synced", "stopped", "synced"), 2, "candidate", "one_stopped_two_synced"),
            (("synced", "stopped", "synced"), 3, "blocked", "inconsistent_membership"),
            (("stopped", "stopped", "synced"), 1, "blocked", "insufficient_members"),
            (("synced", "ssh_unreachable", "synced"), 2, "blocked", "check_nodes"),
            (("synced", "syncing", "synced"), 3, "wait", "transition_in_progress"),
        ]:
            with self.subTest(states=states, size=size):
                nodes = {}
                for i, state in enumerate(states, 1):
                    nodes[f"pxc-{i}"] = {
                        "observed": state, "expected_cluster_name": "test",
                        "container": {"state": "absent"} if state == "stopped" else
                                     {"state": "running", "image_id": "sha256:" + "a" * 64},
                        "sql": {} if state == "stopped" else
                               {"wsrep_cluster_state_uuid": UUID, "wsrep_cluster_size": str(size)},
                    }
                report = diagnose_cluster(
                    {"schema": 1, "nodes": nodes, "maintenance": None, "last_replacement": None},
                    node_state=lambda name, node: node["observed"],
                )
                self.assertEqual((report["decision"], report["reason"]), (decision, reason))
                self.assertEqual(report["candidate"], "pxc-2" if decision == "candidate" else None)


class DiagnosticsTests(unittest.TestCase):
    def blocked(self, data, **kwargs):
        report = diagnose(data, **kwargs)
        self.assertEqual(report["decision"], "blocked")
        self.assertIsNone(report["candidate"])

    def test_healthy_read_only(self):
        data = snapshot()
        before = copy.deepcopy(data)
        self.assertEqual(diagnose(data, expected_uuid=UUID)["decision"], "healthy")
        self.assertEqual(data, before)

    def test_any_single_stopped_node(self):
        for name in snapshot()["nodes"]:
            with self.subTest(name=name):
                report = diagnose(snapshot(name))
                self.assertEqual(report["decision"], "candidate")
                self.assertEqual(report["candidate"], name)

    def test_ambiguous_stopped_target(self):
        for field in ("unit_loaded", "join_enabled", "storage_verified"):
            data = snapshot("pxc-2")
            data["nodes"]["pxc-2"][field] = False
            self.blocked(data)

    def test_stopped_container_image(self):
        data = snapshot("pxc-2")
        container = data["nodes"]["pxc-2"]["container"]
        container.update(state="stopped", readonly=True, image_id="sha256:" + "a" * 64)
        self.assertEqual(diagnose(data)["candidate"], "pxc-2")
        container["image_id"] = "sha256:" + "b" * 64
        self.blocked(data)

    def test_two_failures(self):
        data = snapshot("pxc-1")
        data["nodes"]["pxc-3"] = snapshot("pxc-3")["nodes"]["pxc-3"]
        self.blocked(data)

    def test_sql_errors_never_mean_stopped(self):
        for state in ("auth_failed", "timeout", "query_failed", "not_requested", "unavailable"):
            data = snapshot()
            data["nodes"]["pxc-3"]["sql"] = {"state": state}
            self.blocked(data)
            self.assertEqual(diagnose(data)["nodes"]["pxc-3"], "sql_" + state)

    def test_unreachable_and_invalid_reports(self):
        for node in (None, {}, {"ssh": "unreachable"}, {"probe": "failed"}, {"ssh": "reachable", "sql": []}):
            data = snapshot("pxc-1")
            data["nodes"]["pxc-1"] = node
            self.blocked(data)
        data = snapshot()
        del data["nodes"]["pxc-3"]
        self.blocked(data)

    def test_wrong_cluster_or_membership(self):
        for key, value in [("wsrep_cluster_state_uuid", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
                           ("wsrep_node_name", "pxc-2"), ("wsrep_cluster_name", "other"),
                           ("wsrep_cluster_size", "3"), ("wsrep_cluster_status", "Non-Primary"),
                           ("wsrep_ready", "OFF"), ("datadir", None)]:
            data = snapshot("pxc-3")
            data["nodes"]["pxc-1"]["sql"][key] = value
            self.blocked(data)
        self.blocked(snapshot(), expected_uuid="different")
        self.blocked(snapshot(), expected_image="different")

    def test_block_during_replacement_or_maintenance(self):
        data = snapshot("pxc-2")
        for phase in ("stopped", "maintenance_expired", "stop_requested", "stop_failed"):
            data["maintenance"] = {"node": "pxc-2", "phase": phase}
            self.blocked(data)
        data["maintenance"] = None
        data["last_replacement"] = {"state": "pending"}
        self.blocked(data)
        del data["maintenance"]
        self.blocked(data)

    def test_runtime_or_storage_drift(self):
        for field, value in [("storage", {"state": "uuid_mismatch"}), ("rootless", False),
                             ("cgroup", "v1"), ("units", {"pxc-bootstrap.service": "active"})]:
            data = snapshot("pxc-2")
            data["nodes"]["pxc-1"][field] = value
            self.blocked(data)

    def test_wait_for_systemd_or_galera(self):
        data = snapshot("pxc-2")
        data["nodes"]["pxc-2"]["units"]["pxc.service"] = "activating"
        self.assertEqual(diagnose(data)["decision"], "wait")
        for state in ("Joining", "Joined", "Donor/Desynced", "Waiting on SST"):
            data = snapshot()
            data["nodes"]["pxc-1"]["sql"]["wsrep_local_state_comment"] = state
            self.assertEqual(diagnose(data)["decision"], "wait")
            self.assertIsNone(diagnose(data)["candidate"])

    def test_plan_pins_survivors_and_warns_about_sst(self):
        for name in snapshot()["nodes"]:
            data = snapshot(name)
            before = copy.deepcopy(data)
            plan = recovery_plan(data)
            self.assertEqual(data, before)
            self.assertEqual(plan["survivors"], sorted(set(data["nodes"]) - {name}))
            self.assertEqual(plan["cluster_uuid"], UUID)
            self.assertTrue(plan["sst_may_overwrite"])
            self.assertFalse(plan["bundle_checked"])
            self.assertLess(plan["steps"].index("recheck_membership"), plan["steps"].index("rejoin_target"))
            with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                controller.menu.print_plan(plan)
            self.assertIn(name, stdout.getvalue())
            self.assertIn("SST", stdout.getvalue())

    def test_no_actions_for_unconfirmed_target(self):
        wait = snapshot("pxc-2")
        wait["nodes"]["pxc-2"]["units"]["pxc.service"] = "activating"
        for data in (snapshot(), wait, {}, dict(snapshot("pxc-1"), last_replacement={"state": "pending"}),
                     dict(snapshot("pxc-3"), maintenance={"node": "pxc-3", "phase": "stopped"})):
            plan = recovery_plan(data)
            self.assertIsNone(plan["candidate"])
            self.assertFalse(plan["sst_may_overwrite"])
            self.assertEqual(plan["steps"], [])

    def test_preview_of_expired_maintenance_preserves_files(self):
        with tempfile.TemporaryDirectory() as tmp, controller.ClusterState(Path(tmp), "main") as state:
            state.begin_maintenance("pxc-1", -1)
            before = {p: p.read_bytes() for p in state.path.iterdir()}
            plan = recovery_plan(dict(snapshot("pxc-1"), maintenance=state.maintenance(persist=False)))
            self.assertEqual(plan["reason"], "maintenance_expired")
            self.assertEqual(plan["steps"], [])
            self.assertEqual(before, {p: p.read_bytes() for p in state.path.iterdir()})

    def test_cli_json_only_observes(self):
        self.check_cli(["diagnose"])

    def test_plan_cli_json_only_observes(self):
        self.check_cli(["recover-auto", "--dry-run"])

    def check_cli(self, command):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as agent:
            path = Path(tmp)
            agent.bind(str(path / "agent"))
            inv = path / "inventory"
            inv.write_text("# local fixture")
            hosts = {f"pxc-{i}": {"ansible_host": f"192.0.2.{i}", "ansible_user": "pxc", "pxc_data_path": "/data"}
                     for i in range(1, 4)}
            inventory = {"pxc": {"hosts": list(hosts)}, "_meta": {"hostvars": hosts}}
            for stopped, code in ((None, 0), ("pxc-2", 3)):
                with (patch.dict(os.environ, {"SSH_AUTH_SOCK": str(path / "agent"), "PXC_ROOT_PASSWORD": "fixture"}),
                      patch.object(controller.shutil, "which", return_value="/fixture"),
                      patch.object(controller.subprocess, "run") as process,
                      patch.object(controller.AnsibleRunner, "inventory", return_value=inventory),
                      patch.object(controller.AnsibleRunner, "status", return_value=snapshot(stopped)["nodes"]),
                      patch.object(controller.AnsibleRunner, "play", side_effect=AssertionError),
                      patch("sys.stdout", new_callable=io.StringIO) as stdout,
                      self.assertRaises(SystemExit) as result):
                    controller.command([*command, str(inv), "--known-hosts", str(inv),
                                        "--state-dir", str(path / "state"), "--json"])
                self.assertEqual(result.exception.code, code)
                if "--dry-run" in command:
                    self.assertTrue(json.loads(stdout.getvalue())["dry_run"])
                self.assertEqual(json.loads(stdout.getvalue())["candidate"], stopped)
                self.assertNotIn("fixture", stdout.getvalue())
                self.assertEqual(process.call_count, 1)


if __name__ == "__main__":
    unittest.main()
