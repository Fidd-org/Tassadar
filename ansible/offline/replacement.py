"""Replace one already-prepared server; never provision or fence hardware."""
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import tempfile
import uuid
import yaml  # Already supplied by the pinned Ansible installation.

from local_state import atomic_write, digest, owned_file
from diagnostics import healthy


class ReplacementError(ValueError):
    pass


FIELDS = {"ansible_user", "ansible_port", "ansible_connection", "ansible_python_interpreter",
          "pxc_data_path", "pxc_data_uuid", "pxc_offline_runtime", "pxc_cluster_name"}


def static_inventory(source, node, spec):
    try:
        document = yaml.safe_load(source)
    except yaml.YAMLError:
        raise ReplacementError("Static replacement inventory is invalid YAML") from None
    try:
        if set(document) != {"all"} or set(document["all"]) != {"children"} or set(document["all"]["children"]) != {"pxc"}:
            raise ValueError()
        group = document["all"]["children"]["pxc"]
        if set(group) - {"vars", "hosts"} or set(group["hosts"]) != {"pxc-1", "pxc-2", "pxc-3"}:
            raise ValueError()
        if set(group.get("vars", {})) - FIELDS:
            raise ValueError()
        for host in group["hosts"].values():
            if not isinstance(host, dict) or set(host) - (FIELDS | {"ansible_host"}):
                raise ValueError()
        target = group["hosts"][node]
        target.update({key: spec[key] for key in ["ansible_host", "ansible_port", "pxc_data_path", "pxc_data_uuid"]})
    except (ValueError, KeyError, TypeError):
        raise ReplacementError("Replacement requires the standalone static inventory layout from inventory.example.yml; unsupported fields are never dropped") from None
    return (json.dumps(document, indent=2) + "\n").encode()


def descriptor(path):
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or set(value) != {"ansible_host", "ansible_port", "pxc_data_path", "pxc_data_uuid", "ssh_host_key"}:
        raise ReplacementError("Replacement descriptor must contain address, port, data path, filesystem UUID and public SSH host key")
    if any(not isinstance(value[key], str) for key in ["ansible_host", "pxc_data_path", "pxc_data_uuid", "ssh_host_key"]):
        raise ReplacementError("Descriptor address, path, UUID and host key must be strings")
    address = ipaddress.ip_address(value["ansible_host"])
    if address.version != 4 or address.is_loopback or address.is_unspecified or address.is_multicast:
        raise ReplacementError("Use a reachable literal IPv4 for the prepared server")
    if type(value["ansible_port"]) is not int or not 1 <= value["ansible_port"] <= 65535:
        raise ReplacementError("Invalid replacement SSH port")
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", value["pxc_data_path"]) or str(Path(value["pxc_data_path"])) != value["pxc_data_path"]:
        raise ReplacementError("Use a canonical data directory on the prepared disk")
    value["pxc_data_uuid"] = str(uuid.UUID(value["pxc_data_uuid"]))
    key = value["ssh_host_key"]
    if not isinstance(key, str) or len(key) > 8192 or any(ord(char) < 32 for char in key):
        raise ReplacementError("Provide one independently verified public SSH host key")
    parts = key.split()
    if len(parts) < 2 or parts[0] not in {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"}:
        raise ReplacementError("Provide a supported public host key, never a private key")
    value["ssh_host_key"] = " ".join(parts[:2])
    return value


def endpoint(host):
    port = int(host.get("ansible_port", 22))
    return host["ansible_host"] if port == 22 else "[" + host["ansible_host"] + "]:" + str(port)


def host_keys(original, old, spec, temp):
    with tempfile.TemporaryDirectory(prefix="host-keys-", dir=temp) as directory:
        directory = Path(directory)
        key = directory / "host.pub"
        key.write_text(spec["ssh_host_key"] + "\n")
        result = subprocess.run(["ssh-keygen", "-l", "-f", str(key)], capture_output=True)
        if result.returncode:
            raise ReplacementError("Replacement public host key is invalid")
        file = directory / "known_hosts"
        file.write_bytes(original)
        file.chmod(0o600)
        for name in set([endpoint(old), endpoint(spec)]):
            result = subprocess.run(["ssh-keygen", "-R", name, "-f", str(file)], capture_output=True)
            if result.returncode:
                raise ReplacementError("Could not stage dedicated known_hosts")
        return file.read_bytes().rstrip(b"\n") + b"\n" + (endpoint(spec) + " " + spec["ssh_host_key"] + "\n").encode()


def restored(reports, identity, image):
    return (set(reports) == {"pxc-1", "pxc-2", "pxc-3"} and
            all(healthy(value, 3, identity, image) for value in reports.values()) and
            len({value["sql"]["wsrep_cluster_name"] for value in reports.values()}) == 1)


def survivors(reports, node, expected=None, image=None):
    rest = [value for name, value in reports.items() if name != node]
    if len(rest) != 2 or not all(healthy(value, 2, expected, image) for value in rest):
        raise ReplacementError("Replacement requires two authenticated Synced members of one two-node Primary; recovery not started")
    identity = rest[0]["sql"]["wsrep_cluster_state_uuid"]
    if (rest[1]["sql"]["wsrep_cluster_state_uuid"] != identity or
            rest[1]["sql"]["wsrep_cluster_name"] != rest[0]["sql"]["wsrep_cluster_name"]):
        raise ReplacementError("Survivor cluster identities differ")
    return identity


def phase(state, record, name):
    record["phase"] = name
    state.write("replacement.json", record)
    state.event(record["id"], name, record["node"])


def ensure_configuration(state, record):
    if state.read("configuration.json"):
        state.commit_configuration()
        return
    paths = [Path(record["inventory"]), Path(record["known_hosts"])]
    current = [digest(path.read_bytes()) for path in paths]
    after = [record["inventory_after"].encode(), record["known_hosts_after"].encode()]
    if current == [digest(value) for value in after]:
        return
    if current != record["before_hashes"]:
        raise ReplacementError("Configuration differs from the saved replacement; inspect it before resuming")
    state.stage_configuration(*paths, *after, record["before_hashes"])
    state.commit_configuration()


def replace(state, runner, inventory, known_hosts, node, descriptor_path, isolated, resume, temp):
    if not isolated:
        raise ReplacementError("Confirm independent isolation with --old-node-isolated; SSH failure is not fencing")
    image = runner.values["pxc_offline_image_id"]
    record = state.read("replacement.json")
    if resume:
        if not record or record["state"] != "pending" or record["node"] != node or record["inventory"] != str(inventory) or record["known_hosts"] != str(known_hosts):
            raise ReplacementError("No matching replacement is available to resume")
        ensure_configuration(state, record)
    else:
        if record and record["state"] == "pending":
            raise ReplacementError("An unfinished replacement requires --resume")
        if descriptor_path is None:
            raise ReplacementError("Provide --replacement with the prepared-server descriptor")
        spec = descriptor(descriptor_path)
        owned_file(inventory)
        owned_file(known_hosts)
        original = inventory.read_bytes(), known_hosts.read_bytes()
        before_hashes = [digest(data) for data in original]
        old_hosts = runner.inventory(inventory, known_hosts)["_meta"]["hostvars"]
        if any(value["ansible_host"] == spec["ansible_host"] for name, value in old_hosts.items() if name != node):
            raise ReplacementError("Prepared server address belongs to a survivor")
        identity = survivors(runner.status(inventory, known_hosts), node, image=image)
        staged_inventory = temp / "candidate.json"
        new_inventory = static_inventory(original[0], node, spec)
        atomic_write(staged_inventory, new_inventory)
        staged_keys = temp / "candidate_hosts"
        new_keys = host_keys(original[1], old_hosts[node], spec, temp)
        atomic_write(staged_keys, new_keys)
        if runner.play("check", staged_inventory, staged_keys):
            raise ReplacementError("Prepared server prerequisites failed; original configuration retained")
        reports = runner.status(staged_inventory, staged_keys)
        survivors(reports, node, identity, image)
        target = reports.get(node, {})
        storage = target.get("storage", {})
        if (target.get("ssh") != "reachable" or storage.get("state") != "separate_disk" or
                storage.get("filesystem_uuid", "").lower() != spec["pxc_data_uuid"] or
                target.get("container", {}).get("state") not in {"absent", "stopped"}):
            raise ReplacementError("Prepared target must be stopped on the specified user-owned separate filesystem")
        if [digest(path.read_bytes()) for path in (inventory, known_hosts)] != before_hashes:
            raise ReplacementError("Configuration changed externally during checks; review it and retry")
        record = {"schema": 1, "id": str(uuid.uuid4()), "state": "pending", "node": node,
                  "inventory": str(inventory), "known_hosts": str(known_hosts), "cluster_uuid": identity,
                  "isolation_confirmed_by_operator": True, "old_endpoint": endpoint(old_hosts[node]), "new_endpoint": endpoint(spec),
                  "before_hashes": before_hashes,
                  "inventory_after": new_inventory.decode(), "known_hosts_after": new_keys.decode()}
        phase(state, record, "checked")
        ensure_configuration(state, record)
    phase(state, record, "configuration_committed")
    runner.values["pxc_expected_cluster_uuid"] = record["cluster_uuid"]
    reports = runner.status(inventory, known_hosts)
    if not restored(reports, record["cluster_uuid"], image):
        survivors(reports, node, record["cluster_uuid"], image)
        phase(state, record, "recovering")
        if runner.play("recover", inventory, known_hosts):
            phase(state, record, "recovery_failed")
            raise ReplacementError("Recovery incomplete; configuration and progress retained. Diagnose, then use --resume")
    # Also needed after interruption between successful SST and persisting peer IPs.
    if runner.play("persist-peers", inventory, known_hosts) or runner.play("verify", inventory, known_hosts):
        phase(state, record, "verification_failed")
        raise ReplacementError("Final verification incomplete; inspect status and resume")
    if not restored(runner.status(inventory, known_hosts), record["cluster_uuid"], image):
        phase(state, record, "verification_failed")
        raise ReplacementError("Final status does not confirm three healthy members of the original cluster; inspect before resuming")
    record["state"] = "complete"
    phase(state, record, "complete")
    return record
