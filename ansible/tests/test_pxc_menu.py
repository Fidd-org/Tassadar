"""Local CLI regression tests. No network or physical hosts."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "offline"))
import controller
import menu


class MenuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "local/profile.json"
        self.enterContext(patch.object(menu, "PROFILE", self.path))
        self.output = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.enterContext(patch("sys.stderr", new_callable=io.StringIO))

    def select(self, *answers):
        run = Mock()
        with patch("builtins.input", side_effect=[*answers, "0"]):
            menu.interactive(run)
        return [call.args[0] for call in run.call_args_list]

    def test_profile_roundtrip_no_authorizations(self):
        self.select("1", "inventory.yml", "", "", "id.pub", "lab", "да", "7", "2", "y")
        self.assertEqual(menu.profile()["inventory"], Path.cwd() / "inventory.yml")
        self.assertEqual(menu.profile()["cluster_id"], "lab")
        self.assertEqual(set(json.loads(self.path.read_text())),
                         {"inventory", "known_hosts", "public_key", "bundle", "cluster_id"})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.select("1", "", "", "", "-", "", "y")
        self.assertIsNone(menu.profile()["public_key"])

    def test_cancel_does_not_save_or_run(self):
        self.assertEqual(self.select("1", "", "", "", "", "", "", "7", "1", "", "8", "2", "n", "4", "", "6", "n"), [])
        self.assertFalse(self.path.exists())

    def test_node_selection_and_confirmation_are_per_invocation(self):
        self.assertEqual(self.select("7", "9", "8", "3", "y", "8", "3", "", "7", "pxc-1", "да"),
                         [["recover", "--node", "pxc-3", "--allow-sst"],
                          ["stop-node", "--node", "pxc-1", "--allow-stop"]])

    def test_diagnose_without_stop_or_sst_permission(self):
        self.assertEqual(self.select("10"), [["diagnose"]])

    def test_preview_requires_no_confirmation_or_mutating_flags(self):
        self.assertEqual(self.select("11"), [["recover-auto", "--dry-run"]])

    def test_live_menu_never_presupplies_consent(self):
        self.assertEqual(self.select("12"), [["recover-auto"]])

    def test_reject_unsafe_preview_invocations(self):
        with patch.object(sys.stdin, "isatty", return_value=False), self.assertRaises(SystemExit) as result:
            controller.command(["recover-auto"])
        self.assertEqual(result.exception.code, 2)
        for args in (["recover-auto", "--json"], ["recover", "--dry-run"], ["deploy", "--dry-run"],
                     ["recover-auto", "--dry-run", "--node", "pxc-1"],
                     ["recover-auto", "--dry-run", "--allow-sst"],
                     ["recover-auto", "--dry-run", "--allow-stop"]):
            with self.subTest(args=args), self.assertRaises(SystemExit) as result:
                controller.command(args)
            self.assertEqual(result.exception.code, 2)

    def test_close_incident_is_separate_from_recovery(self):
        self.assertEqual(self.select("13"), [["close-incident"]])
        with patch.object(sys.stdin, "isatty", return_value=False), self.assertRaises(SystemExit) as result:
            controller.command(["close-incident"])
        self.assertEqual(result.exception.code, 2)

    def test_menu_commands(self):
        self.assertEqual(self.select("3", "4", "y", "5", "y", "5", "", "6", "y", "9"),
                         [["check"], ["deploy"], ["status", "--with-sql"], ["status"], ["verify"], ["history"]])

    def test_reject_profile_with_extra_fields(self):
        self.path.parent.mkdir()
        self.path.write_text('{"allow_sst":true}')
        with self.assertRaises(ValueError):
            menu.profile()

    def test_noninteractive_no_menu(self):
        with patch.object(sys, "argv", ["controller.py"]), patch.object(sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(SystemExit, "requires a terminal"):
                controller.main()

    def test_history_local_and_flag_override(self):
        with menu.ClusterState(self.root / "state", "test") as state:
            state.event("id", "stopped", "pxc-1")
        controller.command(["history", "--cluster-id", "test", "--state-dir", str(self.root / "state")])
        self.assertIn("pxc-1 stopped", self.output.getvalue())

    def test_explicit_inventory_ignores_profile(self):
        with patch.object(menu, "profile", side_effect=AssertionError), patch.object(menu, "history") as history:
            controller.command(["history", "inventory.yml"])
            self.assertEqual(history.call_args.args[0], "main")

    def test_short_deploy_resolves_profile_before_any_connection(self):
        inv, keys, bundle = [self.root / name for name in ("inv.yml", "hosts", "bundle")]
        inv.touch()
        keys.write_text("# fixture")
        bundle.mkdir()
        self.select("1", str(inv), str(keys), str(bundle), "", "lab", "y")
        import os
        import socket
        with socket.socket(socket.AF_UNIX) as agent:
            agent.bind(str(self.root / "agent"))
            with patch.dict(os.environ, {"SSH_AUTH_SOCK": str(self.root / "agent")}), \
                 patch.object(controller.shutil, "which", return_value="/fixture"), \
                 patch.object(controller.subprocess, "run") as run, \
                 patch.object(controller, "validate_bundle", side_effect=ValueError) as validate:
                with self.assertRaises(SystemExit) as result:
                    controller.command(["deploy"])
                self.assertEqual(result.exception.code, 1)
                validate.assert_called_once_with(bundle)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0], ["ssh-add", "-l"])

    def test_short_commands_still_require_authorization(self):
        for op in ("recover", "stop-node"):
            with self.assertRaises(SystemExit) as error:
                controller.command([op, "--node", "pxc-1"])
            self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
