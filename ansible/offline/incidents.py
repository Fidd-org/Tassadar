"""Durable recovery budget. Call only while holding the cluster lock."""
import time
import uuid

STABLE_SECONDS = 300
RESULTS = {"auto_started", "auto_interrupted", "auto_failed", "auto_timed_out",
           "auto_verification_failed", "auto_completed"}


class IncidentError(ValueError):
    """Fail closed if the local budget cannot be trusted."""


def valid_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def active(state):
    path = state.path / "incidents.json"
    if not path.exists() and not path.is_symlink():
        return None
    try:
        record = state.read("incidents.json")
    except (ValueError, OSError) as exc:
        raise IncidentError("Cannot read incidents.json. Inspect the local state before recovery.") from exc
    if (not record or record.get("schema") != 1 or record.get("attempt_count") != 1
            or record.get("node") not in ("pxc-1", "pxc-2", "pxc-3")
            or not isinstance(record.get("last_result"), str) or record["last_result"] not in RESULTS
            or record.get("state") not in ("open", "closed")
            or not valid_uuid(record.get("id")) or not valid_uuid(record.get("cluster_uuid"))):
        raise IncidentError("Invalid incidents.json. Inspect local recovery history.")
    if (not valid_uuid(record.get("disk_uuid"))
            or type(record.get("attempt_started")) is not int
            or type(record.get("consecutive_failures")) is not int
            or "healthy_since" not in record
            or (record["healthy_since"] is not None and type(record["healthy_since"]) is not int)):
        raise IncidentError("Invalid incident metadata in incidents.json.")
    if record["state"] == "closed":
        if record.get("resolution") not in ("operator_closed", "stable_health"):
            raise IncidentError("Invalid resolution in incidents.json.")
        return None
    return record


def begin(state, node, identity, disk):
    if not valid_uuid(identity) or not valid_uuid(disk):
        raise IncidentError("Invalid cluster or disk UUID. Recovery refused.")
    if active(state):
        raise IncidentError("Unresolved incident")
    record = {"schema": 1, "id": str(uuid.uuid4()), "state": "open", "node": node,
              "cluster_uuid": identity, "disk_uuid": disk, "attempt_count": 1,
              "attempt_started": int(time.time()), "attempt_finished": None,
              "last_result": "auto_started", "blocked_reason": "outcome_unknown",
              "healthy_since": None, "consecutive_failures": 0}
    # The durable record, not the append-only event stream, prevents another attempt.
    state.write("incidents.json", record)
    state.event(record["id"], "auto_started", node)
    return record


def finish(state, record, result):
    if result not in RESULTS - {"auto_started"}:
        raise ValueError("Invalid recovery result")
    now = int(time.time())
    success = result == "auto_completed"
    record.update(last_result=result, attempt_finished=now, healthy_since=now if success else None,
                  blocked_reason="awaiting_stability" if success else result)
    state.write("incidents.json", record)
    state.event(record["id"], result, record["node"])


def close(state, incident_id, resolution):
    record = active(state)
    if not record or record["id"] != incident_id or resolution not in ("operator_closed", "stable_health"):
        raise ValueError("Incident changed")
    record.update(state="closed", resolution=resolution, closed_at=int(time.time()), blocked_reason=None)
    state.write("incidents.json", record)
    state.event(incident_id, resolution, record["node"])


def observe(state, record, snapshot, report):
    """Only verified success can age out. A different cluster never clears the budget."""
    if not record:
        return None
    now = int(time.time())
    decision = report["decision"]
    node_state = report["nodes"].get(record["node"])
    target = snapshot["nodes"].get(record["node"], {})
    healthy = (decision == "healthy" and
               target["sql"]["wsrep_cluster_state_uuid"] == record["cluster_uuid"] and
               target["storage"].get("filesystem_uuid") == record["disk_uuid"])
    record["last_observed"] = now
    record["last_decision"] = decision
    if decision == "wait" and node_state in ("transition", "syncing"):
        record.setdefault("first_seen_" + node_state, now)
    record["consecutive_failures"] = 0 if healthy else record["consecutive_failures"] + 1
    if record["last_result"] == "auto_completed":
        since = record["healthy_since"]
        if not healthy:
            record["healthy_since"] = None
        elif since is None or now < since:
            record["healthy_since"] = now
        elif now - since >= STABLE_SECONDS:
            close(state, record["id"], "stable_health")
            return None
    state.write("incidents.json", record)
    return record
