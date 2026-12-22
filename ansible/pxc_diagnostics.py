"""Shared three-node PXC decisions. No inventory access, commands or local state."""


def diagnose_cluster(snapshot, *, node_state, expected_uuid=None, expected_image=None):
    """Evaluate one snapshot. A candidate is a hint for preflight, never permission to start.

    The deployment-specific node_state(name, report) validates SSH, local runtime,
    storage and SQL evidence before returning synced, syncing, transition or
    stopped. A stopped service must be positively observed, not inferred from
    an unreachable host. Any other state blocks recovery.
    """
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
