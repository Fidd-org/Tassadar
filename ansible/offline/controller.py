#!/usr/bin/env python3
"""Run standalone rootless PXC playbooks over direct, agent-authenticated SSH."""
import argparse
import menu
import incidents
import fcntl
import getpass
import ipaddress
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
import subprocess
import tempfile

from auto_recovery import recover_auto
from diagnostics import diagnose, recovery_plan
from bundle import validate_bundle
from local_state import ClusterState
from runner import AnsibleRunner
from replacement import ReplacementError, replace

ROOT = Path(__file__).resolve().parents[2]


class OperatorError(ValueError):
    """Only fixed, nonsecret operator-facing setup instructions."""


def seconds(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("Expected a positive number of seconds")
    return number


def operate(args, state, runner, inventory, known_hosts, temp, maintenance):
    if maintenance and (args.operation == "deploy" or
                        (args.operation in {"recover", "replace-node", "stop-node"} and maintenance["node"] != args.node)):
        raise OperatorError("Maintenance pending on " + maintenance["node"] + "; recover or replace that node first")
    if args.operation == "stop-node":
        state.begin_maintenance(args.node, args.maintenance_timeout)
    if args.operation in {"recover", "replace-node"}:
        runner.values["pxc_maintenance_active"] = bool(maintenance)
        runner.values["pxc_timeout_report"] = str(temp / "timeout")
    try:
        if args.operation == "replace-node":
            replace(state, runner, inventory, known_hosts, args.node,
                    args.replacement, args.old_node_isolated, args.resume, temp)
            result = 0
        else:
            result = runner.play(args.operation, inventory, known_hosts)
    finally:
        if (temp / "timeout").is_file():
            phase = (temp / "timeout").read_text().strip()
            state.event(args.operation, phase + "_timed_out", args.node)
            print("Recovery " + phase + " timed out; inspect status before retrying. SST was not stopped.", file=sys.stderr)
    if args.operation == "stop-node":
        state.finish_maintenance_step(args.node, "stop_failed" if result else "stopped")
    elif not result and maintenance and args.operation in {"recover", "replace-node"}:
        state.finish_maintenance_step(args.node, "recovered")
    if not result and args.operation == "replace-node":
        print("Replacement complete: " + args.node)
    return result


def inventory_hosts(value):
    hosts = value.get("pxc", {}).get("hosts", [])
    if sorted(hosts) != ["pxc-1", "pxc-2", "pxc-3"]:
        raise OperatorError("Inventory must have exactly pxc-1, pxc-2, pxc-3 in group pxc")
    addresses = []
    users = []
    for name in hosts:
        host = value["_meta"]["hostvars"][name]
        address = ipaddress.ip_address(host["ansible_host"])
        if address.version != 4 or address.is_loopback or address.is_unspecified or address.is_multicast:
            raise OperatorError("Use literal IPv4 addresses reachable directly from the controller")
        if any(host.get(key) for key in ["ansible_password", "ansible_ssh_pass", "ansible_private_key_file", "ansible_ssh_private_key_file", "ansible_private_key", "ansible_ssh_private_key"]):
            raise OperatorError("Use ssh-agent authentication, not inventory passwords/private key files")
        if host.get("ansible_connection", "ssh") != "ssh":
            raise OperatorError("Only direct SSH inventory connections are supported")
        if not host.get("ansible_user") or host["ansible_user"] == "root":
            raise OperatorError("Set a non-root ansible_user")
        if not host.get("pxc_data_path"):
            raise OperatorError("Set pxc_data_path for all three hosts")
        addresses.append(host["ansible_host"])
        users.append(host["ansible_user"])
    if len(set(addresses)) != 3:
        raise OperatorError("All three host addresses must differ")
    # The shared cluster role delegates paths across hosts; use one service identity.
    if len(set(users)) != 1:
        raise OperatorError("Use the same rootless service username on all three nodes")
    return hosts


def main():
    try:
        if len(sys.argv) == 1:
            if not sys.stdin.isatty():
                raise SystemExit("Interactive menu requires a terminal. Use --help for commands.")
            menu.interactive(command)
            return
        command(sys.argv[1:])
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted. Check status before retrying an operation.", file=sys.stderr)
        raise SystemExit(130)
    except BlockingIOError:
        raise SystemExit("Another operation holds this cluster-ID lock.")
    except (OSError, ValueError, TypeError, KeyError):
        raise SystemExit("Check the offline profile, local state and file permissions.")


def command(argv, selected=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["configure", "history", "close-incident", "check", "deploy", "verify", "stop-node", "recover", "status", "diagnose", "recover-auto", "replace-node"])
    parser.add_argument("inventory", type=Path, nargs="?", help="Omit to use the local profile or standard paths")
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--node", choices=menu.NODES)
    parser.add_argument("--allow-sst", action="store_true", help="Authorize state transfer overwriting the selected target data")
    parser.add_argument("--allow-stop", action="store_true", help="Authorize stopping exactly one selected node")
    parser.add_argument("--known-hosts", type=Path)
    parser.add_argument("--public-key", type=Path, help="Optional public key selector for IdentitiesOnly; never a private key")
    parser.add_argument("--cluster-id", help="Stable cluster identity shared by every invocation/inventory copy")
    parser.add_argument("--state-dir", type=Path, default=ROOT / "ansible/offline/local/clusters")
    parser.add_argument("--with-sql", action="store_true", help="Require a database credential for status")
    parser.add_argument("--json", action="store_true", help="Print status, diagnosis or recovery plan as JSON")
    parser.add_argument("--dry-run", action="store_true", help="Preview recover-auto without changing the cluster")
    parser.add_argument("--replacement", type=Path, help="Prepared-server JSON descriptor for replace-node")
    parser.add_argument("--old-node-isolated", action="store_true", help="Assert independently verified isolation of the old server")
    parser.add_argument("--resume", action="store_true", help="Resume the saved replacement; never undo SST")
    parser.add_argument("--start-timeout", type=seconds, default=900, help="Recovery startup deadline in seconds")
    parser.add_argument("--sync-timeout", type=seconds, default=1800, help="Galera synchronization deadline in seconds")
    parser.add_argument("--poll-interval", type=seconds, default=10, help="Recovery poll interval in seconds")
    parser.add_argument("--maintenance-timeout", type=seconds, default=3600, help="Maintenance warning after this many seconds")
    args = parser.parse_intermixed_args(argv)
    if args.operation == "recover-auto":
        if not args.dry_run and (not sys.stdin.isatty() or args.json):
            parser.error("Interactive recover-auto requires a terminal and confirmation. Use --dry-run for JSON or automation.")
        if args.node or args.allow_stop or args.allow_sst:
            parser.error("recover-auto selects its own candidate and accepts no stop or SST authorization")
    elif args.dry_run:
        parser.error("--dry-run applies only to recover-auto")
    if args.operation == "configure":
        if len(argv) != 1 or not sys.stdin.isatty():
            parser.error("Run configure in a terminal without additional arguments")
        menu.configure(menu.profile())
        return
    live_auto = args.operation == "recover-auto" and not args.dry_run
    needs_bundle = args.operation in {"deploy", "recover", "replace-node"} or live_auto
    if args.inventory is None:
        settings = selected or menu.profile()
        for key in ("inventory", "known_hosts", "public_key", "cluster_id"):
            if getattr(args, key) is None:
                setattr(args, key, settings[key])
        if needs_bundle and args.bundle is None:
            args.bundle = settings["bundle"]
    else:
        # Legacy explicit inventory commands must never inherit another cluster's profile.
        if args.known_hosts is None:
            args.known_hosts = Path.home() / ".ssh/known_hosts"
        if args.cluster_id is None:
            args.cluster_id = "main"
    if args.with_sql and args.operation != "status":
        parser.error("--with-sql applies only to status")
    if args.json and args.operation not in {"status", "diagnose", "recover-auto"}:
        parser.error("--json applies only to status, diagnose and recover-auto")
    if (args.replacement or args.old_node_isolated or args.resume) and args.operation != "replace-node":
        parser.error("Replacement flags apply only to replace-node")
    if args.resume and args.replacement:
        parser.error("--resume uses the saved descriptor; do not supply a new --replacement")
    if needs_bundle and args.bundle is None:
        parser.error("--bundle is required for deploy/recover/replace-node/interactive recover-auto")
    if args.operation in {"recover", "stop-node", "replace-node"} and args.node is None:
        parser.error("--node is required for recover/stop-node/replace-node")
    if args.operation in {"recover", "replace-node"} and not args.allow_sst:
        parser.error("recover/replace-node requires --allow-sst; SST can overwrite target data")
    if args.operation == "stop-node" and not args.allow_stop:
        parser.error("stop-node requires --allow-stop")
    if args.operation == "replace-node" and not args.old_node_isolated:
        parser.error("replace-node requires --old-node-isolated after independent isolation")
    if args.operation == "close-incident":
        if not sys.stdin.isatty() or args.node or args.allow_sst or args.allow_stop:
            parser.error("close-incident requires interactive confirmation by incident ID")
        raise SystemExit(menu.close_incident(args.cluster_id, args.state_dir))
    if args.operation == "history":
        menu.history(args.cluster_id, args.state_dir)
        return
    binaries = ["ansible-playbook", "ansible-inventory", "ssh", "ssh-add"]
    if args.operation == "replace-node":
        binaries.append("ssh-keygen")
    for binary in binaries:
        if not shutil.which(binary):
            parser.error("Install controller prerequisite: " + binary)
    try:
        if not args.inventory.is_file() or not args.known_hosts.is_file():
            raise OperatorError("Missing inventory or known_hosts. Check the paths with pxc.sh configure.")
        inventory = args.inventory.resolve(strict=True)
        known_hosts = args.known_hosts.resolve(strict=True)
        if not inventory.is_file() or not known_hosts.is_file() or known_hosts.stat().st_size == 0:
            raise OperatorError("Provide regular inventory and independently verified known_hosts files")
        agent_path = os.environ.get("SSH_AUTH_SOCK", "")
        if not agent_path or not stat.S_ISSOCK(Path(agent_path).stat().st_mode):
            raise OperatorError("Connect the PKCS11 token to a local ssh-agent first (SSH_AUTH_SOCK missing)")
        subprocess.run(["ssh-add", "-l"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ssh = ["-F", "/dev/null", "-o", "BatchMode=yes", "-o", "PreferredAuthentications=publickey",
               "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
               "-o", "ForwardAgent=no", "-o", "IdentityFile=none",
               "-o", "IdentityAgent=" + agent_path, "-o", "ProxyJump=none", "-o", "ProxyCommand=none",
               "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=/dev/null",
               "-o", "UpdateHostKeys=no", "-o", "UserKnownHostsFile=" + str(known_hosts)]
        if args.public_key:
            key = args.public_key.resolve(strict=True)
            if not key.read_text().startswith(("ssh-", "ecdsa-", "sk-")):
                raise OperatorError("--public-key expects an OpenSSH public key, never a private key")
            ssh.extend(["-i", str(key), "-o", "IdentitiesOnly=yes"])
        # ssh_args comes before common_args in Ansible's SSH command. Pin it as
        # an extra var too: an environment default can be overridden by inventory.
        values = {"ansible_ssh_args": "-C -o ControlMaster=auto -o ControlPersist=60s",
                  "ansible_ssh_common_args": shlex.join(ssh), "ansible_ssh_extra_args": "",
                  "ansible_ssh_executable": "ssh", "ansible_become": False, "ansible_ssh_use_tty": False,
                  "ansible_host_key_checking": True, "ansible_ssh_host_key_checking": True,
                  "ansible_private_key_file": "", "ansible_ssh_private_key_file": "",
                  "pxc_require_runtime_password": True, "pxc_container_engine": "podman",
                  "pxc_recovery_node": args.node or "", "pxc_recovery_allow_sst": args.allow_sst,
                  "pxc_start_timeout": args.start_timeout, "pxc_sync_timeout": args.sync_timeout,
                  "pxc_poll_interval": args.poll_interval,
                  "pxc_stop_allowed": args.allow_stop}
        if args.bundle:
            if not args.bundle.is_dir():
                raise OperatorError("Offline bundle missing. Check --bundle or configure. Use --dry-run to preview recover-auto without a bundle.")
            bundle = args.bundle.resolve(strict=True)
            info = validate_bundle(bundle)
            values.update(pxc_offline_archive=str(bundle / "pxc.oci.tar"),
                          pxc_offline_archive_sha256=info["archive_sha256"],
                          pxc_offline_image_id=info["image_id"])
        env = os.environ.copy()
        env.update(ANSIBLE_CONFIG=str(ROOT / "ansible/ansible.cfg"),
                   ANSIBLE_ROLES_PATH=str(ROOT / "ansible/roles"),
                   ANSIBLE_HOST_KEY_CHECKING="True", ANSIBLE_DEBUG="False")
        for key in ["ANSIBLE_PRIVATE_KEY_FILE", "ANSIBLE_SSH_PRIVATE_KEY_FILE", "ANSIBLE_PRIVATE_KEY"]:
            env.pop(key, None)
        # Only nonsecret transport/artifact variables go to this temporary JSON file.
        with ClusterState(args.state_dir, args.cluster_id) as state, tempfile.TemporaryDirectory(prefix="tassadar-pxc-offline-") as temp:
            if state.read("configuration.json") and not (args.operation == "replace-node" and args.resume):
                raise OperatorError("Local configuration update was interrupted; resume replace-node first")
            previous = state.read("replacement.json")
            maintenance = state.maintenance(persist=not args.dry_run)
            if maintenance and maintenance["phase"] == "maintenance_expired":
                print("Maintenance expired on " + maintenance["node"] + "; explicit recovery still required.", file=sys.stderr)
            if previous and previous.get("state") == "pending" and args.operation not in {"status", "diagnose", "recover-auto", "check", "verify", "replace-node"}:
                raise OperatorError("A replacement is incomplete; inspect status and resume replace-node")
            if args.operation == "replace-node" and args.resume:
                if not previous or previous.get("node") != args.node or previous.get("inventory") != str(inventory) or previous.get("known_hosts") != str(known_hosts):
                    raise OperatorError("No matching replacement is available to resume")
                state.commit_configuration()
            temp_path = Path(temp)
            runner = AnsibleRunner(ROOT, env, values, ssh, temp_path)
            inventory_hosts(runner.inventory(inventory, known_hosts))
            needs_password = args.operation not in {"check", "status"} or args.with_sql
            if needs_password and not env.get("PXC_ROOT_PASSWORD"):
                if not sys.stdin.isatty():
                    raise OperatorError("Set PXC_ROOT_PASSWORD through a protected environment for noninteractive runs")
                password = getpass.getpass("Current PXC root password (new password for fresh deploy): ")
                if args.operation == "deploy":
                    confirmation = getpass.getpass("Confirm PXC root password: ")
                    if password != confirmation:
                        raise OperatorError("Passwords do not match; no Ansible playbook started")
                if not password:
                    raise OperatorError("A nonempty current PXC password is required for this operation")
                env["PXC_ROOT_PASSWORD"] = password
            # Local serialization, not a distributed lock across different controllers.
            with inventory.with_name(inventory.name + ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if live_auto:
                    raise SystemExit(recover_auto(args, state, runner, inventory, known_hosts, temp_path))
                if args.operation in {"status", "diagnose", "recover-auto"}:
                    reports = runner.status(inventory, known_hosts)
                    progress = {key: previous.get(key) for key in ["id", "node", "state", "phase"]} if previous else None
                    snapshot = {"schema": 1, "cluster_id": args.cluster_id, "last_replacement": progress,
                                "maintenance": maintenance, "nodes": reports}
                    incident = incidents.active(state)
                    if incident and not args.dry_run and env.get("PXC_ROOT_PASSWORD"):
                        health = diagnose(snapshot, expected_image=values.get("pxc_offline_image_id"))
                        incident = incidents.observe(state, incident, snapshot, health)
                        if not incident and not args.json:
                            print("Устойчивое здоровье подтверждено. Инцидент закрыт.")
                    snapshot["incident"] = incident
                    if not args.json:
                        menu.print_incident(incident)
                    if args.operation in {"diagnose", "recover-auto"}:
                        analyze = recovery_plan if args.dry_run else diagnose
                        diagnosis = analyze(snapshot, expected_image=values.get("pxc_offline_image_id"))
                        diagnosis["incident"] = incident
                        if args.json:
                            print(json.dumps(diagnosis, indent=2))
                        else:
                            menu.print_diagnosis(diagnosis, maintenance)
                            if args.dry_run:
                                menu.print_plan(diagnosis)
                        raise SystemExit(0 if diagnosis["decision"] == "healthy" else 3)
                    if args.json:
                        print(json.dumps(snapshot, indent=2))
                    else:
                        if maintenance:
                            print(f"Maintenance: {maintenance['node']} phase={maintenance['phase']} until={maintenance['until']}")
                        if progress:
                            print("Last replacement: " + str(progress["node"]) + " state=" + str(progress["state"]) + " phase=" + str(progress["phase"]))
                        for name, report in sorted(reports.items()):
                            sql = report.get("sql", {})
                            print(name + ": SSH=" + report.get("ssh", "unknown") +
                                  " unit=" + report.get("units", {}).get("pxc.service", "unknown") +
                                  " SQL=" + sql.get("state", "unknown") +
                                  " cluster=" + sql.get("wsrep_cluster_status", "unknown") +
                                  " name=" + sql.get("wsrep_cluster_name", "unknown") +
                                  " datadir=" + sql.get("datadir", "unknown") +
                                  " size=" + sql.get("wsrep_cluster_size", "unknown") +
                                  " sync=" + sql.get("wsrep_local_state_comment", "unknown") +
                                  " UUID=" + sql.get("wsrep_cluster_state_uuid", "unknown") +
                                  " disk=" + report.get("storage", {}).get("state", "unknown"))
                    raise SystemExit(0)
                raise SystemExit(operate(args, state, runner, inventory, known_hosts, temp_path, maintenance))
    except (OperatorError, ReplacementError, incidents.IncidentError) as error:
        parser.exit(1, str(error) + "\n")
    except BlockingIOError:
        parser.exit(1, "Another operation holds this cluster-ID lock; retry after it finishes.\n")
    except (ValueError, KeyError, TypeError, OSError, EOFError, subprocess.SubprocessError):
        parser.exit(1, "Offline PXC input, SSH agent, host trust, bundle or local lock check failed; run --help and check the prerequisites. No credentials printed.\n")


if __name__ == "__main__":
    main()
