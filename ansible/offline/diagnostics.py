"""Pure analysis of a three-member PXC snapshot. Never authorize a restart here."""
import re

if __package__:
    from .filter_plugins.pxc_health import sql_healthy
else:
    from filter_plugins.pxc_health import sql_healthy


def healthy(report, size, expected=None, image=None):
    sql = report.get("sql", {})
    return (report.get("ssh") == "reachable" and report.get("rootless") is True and
            report.get("cgroup") == "v2" and report.get("storage", {}).get("state") == "separate_disk" and
            report.get("container", {}).get("state") == "running" and report["container"].get("readonly") is True and
            (image is None or report["container"].get("image_id") == image) and
            report.get("units", {}).get("pxc.service") == "active" and
            report.get("units", {}).get("pxc-bootstrap.service") == "inactive" and
            sql.get("state") == "ok" and sql_healthy(sql, size, report.get("expected_cluster_name"), expected))


def node_state(name, report):
    if not isinstance(report, dict) or report.get("probe"):
        return "probe_failed"
    if report.get("ssh") != "reachable":
        return "ssh_unreachable" if report.get("ssh") == "unreachable" else "probe_failed"
    if report.get("schema") != 1 or report.get("rootless") is not True or report.get("cgroup") != "v2":
        return "runtime_invalid"
    if not all(isinstance(report.get(k), dict) for k in ("storage", "units", "container", "sql")):
        return "probe_failed"
    if report["storage"].get("state") != "separate_disk":
        return "storage_invalid"
    if not isinstance(report.get("expected_cluster_name"), str) or not report["expected_cluster_name"]:
        return "identity_unknown"
    units, container, sql = report["units"], report["container"], report["sql"]
    unit = units.get("pxc.service")
    if units.get("pxc-bootstrap.service") != "inactive":
        return "bootstrap_or_unknown"
    if sql.get("state") in ("auth_failed", "timeout", "query_failed", "not_requested"):
        return "sql_" + sql["state"]
    if unit in ("activating", "deactivating"):
        return "transition"
    if unit in ("failed", "inactive") and container.get("state") in ("absent", "stopped"):
        if report.get("unit_loaded") is not True:
            return "manual_check"
        if sql != {"state": "unavailable"}:
            return "inconsistent"
        if report.get("join_enabled") is not True or report.get("storage_verified") is not True:
            return "manual_check"
        return "stopped"
    if unit != "active" or container.get("state") != "running":
        return "inconsistent"
    if report.get("unit_loaded") is not True:
        return "manual_check"
    if container.get("readonly") is not True or not re.fullmatch("sha256:[0-9a-f]{64}", str(container.get("image_id"))):
        return "container_invalid"
    if sql.get("state") != "ok" or not all(isinstance(v, str) for v in sql.values()):
        return "sql_unavailable"
    if sql.get("wsrep_node_name") != name or sql.get("wsrep_cluster_name") != report["expected_cluster_name"]:
        return "identity_mismatch"
    if sql.get("wsrep_cluster_status") != "Primary":
        return "no_primary"
    if sql.get("wsrep_local_state_comment") in ("Joining", "Joined", "Donor/Desynced", "Waiting on SST"):
        return "syncing"
    if report.get("join_enabled") is not True or report.get("storage_verified") is not True:
        return "manual_check"
    if healthy(report, 3) or healthy(report, 2):
        return "synced"
    return "unhealthy"


def diagnose(snapshot, *, expected_uuid=None, expected_image=None):
    """Consume status --json. A candidate is a hint for further preflight, never a command."""
    states = {}

    def result(decision, reason, candidate=None):
        return {"schema": 1, "decision": decision, "reason": reason, "candidate": candidate, "nodes": states}

    if not isinstance(snapshot, dict) or snapshot.get("schema") != 1:
        return result("blocked", "invalid_snapshot")
    nodes = snapshot.get("nodes")
    if not isinstance(nodes, dict) or set(nodes) != {"pxc-1", "pxc-2", "pxc-3"}:
        return result("blocked", "unexpected_membership")
    states = {name: node_state(name, nodes[name]) for name in sorted(nodes)}
    if "last_replacement" not in snapshot or "maintenance" not in snapshot:
        return result("blocked", "missing_operation_state")
    last = snapshot["last_replacement"]
    if last is not None and (not isinstance(last, dict) or last.get("state") != "complete"):
        return result("blocked", "replacement_pending")
    maintenance = snapshot["maintenance"]
    if maintenance is not None:
        if (not isinstance(maintenance, dict) or not isinstance(maintenance.get("node"), str)
                or maintenance["node"] not in nodes):
            return result("blocked", "invalid_maintenance")
        reason = "maintenance_expired" if maintenance.get("phase") == "maintenance_expired" else "maintenance"
        return result("blocked", reason)
    if set(states.values()) - {"synced", "stopped", "transition", "syncing"}:
        return result("blocked", "check_nodes")
    members = [nodes[name] for name, state in states.items() if state in ("synced", "syncing")]
    if len(members) < 2:
        return result("blocked", "insufficient_members")
    if len({node["expected_cluster_name"] for node in nodes.values()}) != 1:
        return result("blocked", "cluster_name_mismatch")
    identity = members[0]["sql"].get("wsrep_cluster_state_uuid")
    if not identity or any(m["sql"].get("wsrep_cluster_state_uuid") != identity for m in members) or (
            expected_uuid is not None and identity != expected_uuid):
        return result("blocked", "cluster_uuid_mismatch")
    image = members[0]["container"]["image_id"]
    stopped_images = [node["container"] for node in nodes.values() if node["container"].get("state") == "stopped"]
    if any(c.get("readonly") is not True or c.get("image_id") != image for c in stopped_images):
        return result("blocked", "container_mismatch")
    if any(m["container"]["image_id"] != image for m in members) or (
            expected_image is not None and image != expected_image):
        return result("blocked", "image_mismatch")
    if "transition" in states.values() or "syncing" in states.values():
        return result("wait", "transition_in_progress")
    if any(m["sql"]["wsrep_cluster_size"] != str(len(members)) for m in members):
        return result("blocked", "inconsistent_membership")
    if len(members) == 3:
        return result("healthy", "primary_synced")
    target = next(name for name, state in states.items() if state == "stopped")
    return result("candidate", "one_stopped_two_synced", target)


def recovery_plan(snapshot, *, expected_uuid=None, expected_image=None):
    """Describe possible next steps from one snapshot. No execution or authorization."""
    report = diagnose(snapshot, expected_uuid=expected_uuid, expected_image=expected_image)
    plan = {**report, "dry_run": True, "steps": [], "survivors": [], "cluster_uuid": None,
            "sst_may_overwrite": False, "bundle_checked": expected_image is not None}
    if isinstance(snapshot, dict) and snapshot.get("incident") is not None:
        plan.update(decision="blocked", reason="incident_open", candidate=None)
        return plan
    if report["decision"] != "candidate":
        return plan
    survivors = sorted(name for name, state in report["nodes"].items() if state == "synced")
    plan.update(survivors=survivors,
                cluster_uuid=snapshot["nodes"][survivors[0]]["sql"]["wsrep_cluster_state_uuid"],
                sst_may_overwrite=True,
                steps=["confirm_sst", "validate_prerequisites", "prepare_target", "recheck_membership",
                       "rejoin_target", "verify_replication", "persist_peers"])
    return plan
