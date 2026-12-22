"""Pure analysis of a three-member PXC snapshot. Never authorize a restart here."""
import re
import sys
from pathlib import Path

if __package__:
    from .filter_plugins.pxc_health import sql_healthy
else:
    from filter_plugins.pxc_health import sql_healthy
    # Direct controller.py invocation only puts offline/ on the import path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pxc_diagnostics import diagnose_cluster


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
    """Apply the shared decision rules with the rootless Podman checks."""
    return diagnose_cluster(snapshot, node_state=node_state,
                            expected_uuid=expected_uuid, expected_image=expected_image)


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
