"""Interactive recovery with a temporary local journal and simulated remote responses."""
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_pxc_diagnostics import snapshot, UUID
import controller

ORIGINAL_RUN = subprocess.run
DISK = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def reports(target="pxc-2"):
    nodes = snapshot(target)["nodes"]
    nodes["pxc-2"]["storage"]["filesystem_uuid"] = DISK
    return nodes


class AutoTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.inv = self.root / "inventory"
        self.keys = self.root / "known_hosts"
        self.inv.write_text("# temporary inventory")
        self.keys.write_text("# temporary host keys")
        agent = self.enterContext(socket.socket(socket.AF_UNIX))
        agent.bind(str(self.root / "agent"))
        self.enterContext(patch.dict(os.environ, {"SSH_AUTH_SOCK": str(self.root / "agent"), "PXC_ROOT_PASSWORD": "fixture"}))
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.enterContext(patch.object(controller.shutil, "which", return_value="/fixture"))
        self.enterContext(patch.object(controller.subprocess, "run"))
        self.enterContext(patch.object(controller, "validate_bundle", return_value={
            "archive_sha256": "b" * 64, "image_id": "sha256:" + "a" * 64}))
        hosts = {f"pxc-{i}": {"ansible_host": f"192.0.2.{i}", "ansible_user": "pxc", "pxc_data_path": "/data"}
                 for i in range(1, 4)}
        self.enterContext(patch.object(controller.AnsibleRunner, "inventory", return_value={
            "pxc": {"hosts": list(hosts)}, "_meta": {"hostvars": hosts}}))
        self.status = self.enterContext(patch.object(controller.AnsibleRunner, "status"))
        self.play = self.enterContext(patch.object(controller.AnsibleRunner, "play", return_value=0))
        self.reply = self.enterContext(patch("builtins.input", return_value="y"))
        self.events = self.root / "state/main/events.jsonl"

    def run_auto(self, *statuses):
        self.status.side_effect = statuses
        with self.assertRaises(SystemExit) as result:
            controller.command(["recover-auto", str(self.inv), "--known-hosts", str(self.keys),
                                "--bundle", str(self.root), "--state-dir", str(self.root / "state")])
        return result.exception.code

    def phases(self):
        return [json.loads(line)["phase"] for line in self.events.read_text().splitlines()]

    def test_success_one_playbook_and_pinned_identity(self):
        self.assertEqual(self.run_auto(reports(), reports(), reports(None)), 0)
        self.reply.assert_called_once()
        self.play.assert_called_once()
        op, _, _, extra = self.play.call_args.args
        self.assertEqual(op, "recover")
        self.assertEqual(extra["pxc_recovery_node"], "pxc-2")
        self.assertIs(extra["pxc_recovery_allow_sst"], True)
        self.assertEqual(extra["pxc_expected_cluster_uuid"], UUID)
        self.assertEqual(extra["pxc_auto_target_uuid"], DISK)
        self.assertEqual(self.phases(), ["auto_started", "auto_completed"])
        self.assertNotIn("fixture", self.events.read_text())

    def incident(self):
        return json.loads((self.events.parent / "incidents.json").read_text())

    def local(self, args):
        with self.assertRaises(SystemExit) as result:
            controller.command([*args, str(self.inv), "--known-hosts", str(self.keys),
                                "--state-dir", str(self.root / "state")])
        return result.exception.code

    def test_status_groups_matching_details_and_aligns_three_nodes(self):
        self.status.return_value = reports(None)
        self.assertEqual(self.local(["status", "--with-sql"]), 0)
        text = sys.stdout.getvalue()
        self.assertEqual(text.count(UUID), 1)
        self.assertEqual(text.count("/var/lib/mysql/"), 1)
        rows = [line for line in text.splitlines() if "Synced" in line]
        self.assertEqual([row.split()[0] for row in rows], ["pxc-1", "pxc-2", "pxc-3"])
        self.assertEqual(len({row.index("Synced") for row in rows}), 1)

    def test_status_labels_inconsistent_identity_and_partial_results(self):
        nodes = reports(None)
        nodes["pxc-2"]["sql"]["wsrep_cluster_state_uuid"] = DISK
        nodes["pxc-3"] = {"ssh": "unreachable"}
        self.status.return_value = nodes
        self.assertEqual(self.local(["status", "--with-sql"]), 0)
        text = sys.stdout.getvalue()
        self.assertIn("UUID · pxc-1  " + UUID, text)
        self.assertIn("UUID · pxc-2  " + DISK, text)
        self.assertIn("нет связи", text)

    def test_status_without_sql_omits_empty_galera_columns(self):
        self.status.return_value = {"pxc-1": {"ssh": "reachable", "sql": {"state": "not_requested"}}}
        with patch.dict(os.environ, {"PXC_ROOT_PASSWORD": ""}):
            self.assertEqual(self.local(["status"]), 0)
        text = sys.stdout.getvalue()
        self.assertIn("не проверялись", text)
        self.assertNotIn("Синхронизация", text)
        self.assertNotIn("unknown", text)

    def test_requested_sql_cannot_silently_disappear_from_status(self):
        nodes = reports(None)
        nodes["pxc-2"]["sql"] = {"state": "not_requested"}
        self.status.return_value = nodes
        self.assertEqual(self.local(["status", "--with-sql", "--json"]), 1)
        self.assertIn("pxc-2", sys.stderr.getvalue())
        self.assertEqual(json.loads(sys.stdout.getvalue())["nodes"]["pxc-2"]["sql"]["state"], "not_requested")

    def test_failed_attempt_persisted_before_play_and_blocked_after_restart(self):
        def fail(*args):
            self.assertEqual(self.incident()["last_result"], "auto_started")
            self.assertEqual(self.incident()["attempt_count"], 1)
            return 2
        self.play.side_effect = fail
        self.assertEqual(self.run_auto(reports(), reports()), 1)
        self.assertEqual(self.run_auto(reports()), 3)
        self.assertEqual(self.run_auto(reports("pxc-1")), 3)
        self.assertEqual(self.run_auto(reports(None)), 3)
        self.assertEqual(self.incident()["last_result"], "auto_failed")
        self.reply.assert_called_once()
        self.play.assert_called_once()
        self.assertEqual(self.status.call_count, 5)

    def test_unfinished_record_blocks_even_without_journal(self):
        with controller.ClusterState(self.root / "state", "main") as state:
            with patch.object(state, "event", side_effect=OSError), self.assertRaises(OSError):
                controller.incidents.begin(state, "pxc-2", UUID, DISK)
        self.assertFalse(self.events.exists())
        self.assertEqual(self.run_auto(reports()), 3)
        self.assertEqual(self.incident()["blocked_reason"], "outcome_unknown")
        self.play.assert_not_called()
        self.reply.assert_not_called()

    def test_timeout_does_not_allow_new_attempt(self):
        def timeout(op, inv, hosts, extra):
            Path(extra["pxc_timeout_report"]).write_text("sync")
            return 1
        self.play.side_effect = timeout
        self.assertEqual(self.run_auto(reports(), reports()), 1)
        self.assertEqual(self.incident()["last_result"], "auto_timed_out")
        self.assertEqual(self.run_auto(reports()), 3)
        self.play.assert_called_once()

    def test_dry_run_does_not_advance_observations(self):
        self.play.return_value = 1
        self.run_auto(reports(), reports())
        before = self.incident()
        self.status.side_effect = [reports()]
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(self.local(["recover-auto", "--dry-run", "--json"]), 3)
        plan = json.loads(stdout.getvalue())
        self.assertEqual(plan["reason"], "incident_open")
        self.assertFalse(plan["steps"])
        self.assertIsNone(plan["candidate"])
        self.assertEqual(self.incident(), before)
        self.assertNotIn("fixture", stdout.getvalue())

    def test_operator_closure_requires_exact_id_and_fresh_consent(self):
        self.play.return_value = 1
        self.run_auto(reports(), reports())
        first = self.incident()["id"]
        self.reply.return_value = "y"
        self.assertEqual(self.local(["close-incident"]), 3)
        self.assertEqual(self.incident()["state"], "open")
        self.reply.return_value = first
        self.assertEqual(self.local(["close-incident"]), 0)
        self.assertEqual(self.incident()["resolution"], "operator_closed")
        self.assertEqual(self.play.call_count, 1)
        self.reply.return_value = "y"
        self.assertEqual(self.run_auto(reports(), reports()), 1)
        self.assertNotEqual(first, self.incident()["id"])
        self.assertEqual(self.reply.call_count, 4)

    def test_success_needs_stability_and_unhealthy_sample_resets_window(self):
        with patch("incidents.time.time", return_value=1000) as clock:
            self.assertEqual(self.run_auto(reports(), reports(), reports(None)), 0)
            clock.return_value = 1299
            self.assertEqual(self.run_auto(reports(None)), 3)
            self.assertEqual(self.run_auto(reports()), 3)
            self.assertIsNone(self.incident()["healthy_since"])
            clock.return_value = 1400
            self.status.side_effect = [reports(None)]
            self.assertEqual(self.local(["diagnose"]), 0)
            self.assertEqual(self.incident()["healthy_since"], 1400)
            clock.return_value = 1700
            self.assertEqual(self.run_auto(reports(None)), 0)
        self.assertEqual(self.incident()["resolution"], "stable_health")
        self.assertEqual(self.phases()[-1], "stable_health")
        self.play.assert_called_once()

    def test_changed_history_cannot_rearm(self):
        self.run_auto(reports(), reports(), reports(None))
        changed = reports(None)
        for node in changed.values():
            node["sql"]["wsrep_cluster_state_uuid"] = DISK
        with patch("incidents.time.time", return_value=self.incident()["healthy_since"] + 600):
            self.assertEqual(self.run_auto(changed), 3)
        self.assertIsNone(self.incident()["healthy_since"])

    def test_invalid_incident_record_cannot_be_ignored(self):
        with controller.ClusterState(self.root / "state", "main") as state:
            state.write("incidents.json", {})
        self.assertEqual(self.run_auto(reports()), 1)
        self.play.assert_not_called()

    def test_record_survives_abrupt_controller_exit(self):
        script = """
import os, sys
from pathlib import Path
import incidents
from local_state import ClusterState
with ClusterState(Path(sys.argv[1]), "main") as state:
    incidents.begin(state, "pxc-2", sys.argv[2], sys.argv[3])
    os._exit(17)
"""
        with patch.object(controller.subprocess, "run", ORIGINAL_RUN):
            result = ORIGINAL_RUN([sys.executable, "-c", script, str(self.root / "state"), UUID, DISK],
                                  cwd=Path(controller.__file__).parent, env={"PATH": os.environ["PATH"]})
        self.assertEqual(result.returncode, 17)
        self.assertEqual(self.run_auto(reports()), 3)
        self.assertEqual(self.phases(), ["auto_started"])
        self.play.assert_not_called()
        self.reply.assert_not_called()

    def test_declined(self):
        self.reply.return_value = ""
        self.assertEqual(self.run_auto(reports()), 3)
        self.play.assert_not_called()
        self.assertFalse(self.events.exists())

    def test_rejoined_during_prompt(self):
        self.assertEqual(self.run_auto(reports(), reports(None)), 0)
        self.play.assert_not_called()

    def test_changed_target(self):
        self.assertEqual(self.run_auto(reports(), reports("pxc-1")), 3)
        self.play.assert_not_called()

    def test_changed_uuid(self):
        changed = reports()
        for name in ("pxc-1", "pxc-3"):
            changed[name]["sql"]["wsrep_cluster_state_uuid"] = DISK
        self.assertEqual(self.run_auto(reports(), changed), 3)
        self.play.assert_not_called()

    def test_changed_storage(self):
        changed = reports()
        changed["pxc-2"]["storage"]["filesystem_uuid"] = UUID
        self.assertEqual(self.run_auto(reports(), changed), 3)
        self.play.assert_not_called()

    def test_changed_trust(self):
        def changed(prompt):
            self.keys.write_text("# changed")
            return "yes"
        self.reply.side_effect = changed
        self.assertEqual(self.run_auto(reports()), 3)
        self.play.assert_not_called()
        self.status.assert_called_once()

    def test_maintenance(self):
        with controller.ClusterState(self.root / "state", "main") as state:
            state.begin_maintenance("pxc-2", 60)
        self.assertEqual(self.run_auto(reports()), 3)
        self.play.assert_not_called()
        self.reply.assert_not_called()

        text = sys.stdout.getvalue()
        self.assertIn("пункты 11 и 12", text)
        self.assertIn("Для возврата pxc-2 выберите пункт 8", text)

    def test_status_maintenance_deadline_is_local_and_human_readable(self):
        with controller.ClusterState(self.root / "state", "main") as state:
            state.begin_maintenance("pxc-2", 60)
            state.finish_maintenance_step("pxc-2", "stopped")
            deadline = state.maintenance()["until"]
        self.status.return_value = reports()
        self.assertEqual(self.local(["status"]), 0)
        text = sys.stdout.getvalue()
        self.assertIn("pxc-2 · плановая остановка", text)
        self.assertIn(time.strftime("%d.%m.%Y %H:%M:%S %z", time.localtime(deadline)), text)
        self.assertNotIn(str(deadline), text)

    def test_transition_observation_only(self):
        data = reports()
        data["pxc-2"]["units"]["pxc.service"] = "activating"
        with patch("auto_recovery.time.sleep") as sleep:
            self.assertEqual(self.run_auto(data, reports(None)), 0)
            sleep.assert_called_once()
        self.play.assert_not_called()
        self.reply.assert_not_called()

    def test_failure_no_retry(self):
        self.play.return_value = 2
        self.assertEqual(self.run_auto(reports(), reports()), 1)
        self.play.assert_called_once()
        self.assertEqual(self.phases(), ["auto_started", "auto_failed"])

    def test_interruption_is_recorded(self):
        self.play.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_auto(reports(), reports())
        self.assertEqual(self.phases(), ["auto_started", "auto_interrupted"])
        self.assertEqual(self.run_auto(reports()), 3)
        self.play.assert_called_once()

    def test_final_health_required(self):
        self.assertEqual(self.run_auto(reports(), reports(), reports()), 3)
        self.assertEqual(self.phases()[-1], "auto_verification_failed")


if __name__ == "__main__":
    unittest.main()
