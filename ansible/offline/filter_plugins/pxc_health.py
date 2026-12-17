"""SQL criteria shared by offline Ansible guards and the replacement controller."""
import re


def sql_healthy(sql, size, cluster_name, expected_uuid=None):
    identity = sql.get("wsrep_cluster_state_uuid", "")
    return (bool(cluster_name) and sql.get("wsrep_cluster_name") == cluster_name and
            sql.get("datadir", "").rstrip("/") == "/var/lib/mysql" and
            sql.get("wsrep_cluster_size") == str(size) and sql.get("wsrep_cluster_status") == "Primary" and
            sql.get("wsrep_local_state_comment") == "Synced" and
            sql.get("wsrep_connected") == "ON" and sql.get("wsrep_ready") == "ON" and
            bool(re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", identity)) and
            identity != "00000000-0000-0000-0000-000000000000" and
            (expected_uuid is None or identity == expected_uuid))


class FilterModule:
    def filters(self):
        return {"pxc_sql_healthy": sql_healthy}
