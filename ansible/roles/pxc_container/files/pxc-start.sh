#!/usr/bin/env bash
# Run as the image's mysql UID. Never invoke the vendor entrypoint or enable tracing.
set +x
set -euo pipefail
config="${PXC_CONFIG:-/etc/tassadar-pxc.cnf}"
mode="${1:-join}"
data=/var/lib/mysql
fail() { printf '%s\n' "$1" >&2; exit 1; }
[[ "$(id -u)" == 1001 ]] || fail 'PXC must run as UID 1001'
[[ -f "$config" && -r "$config" ]] || fail 'PXC configuration is missing'
# Empty gcomm:// implicitly bootstraps. It is forbidden even in the bootstrap file;
# only the separately authorized branch below may pass --wsrep-new-cluster.
grep -Eq '^wsrep_cluster_address=gcomm://[^[:space:]]+' "$config" || fail 'Nonempty Galera peers are required'
case "$mode" in
  bootstrap)
    [[ "${PXC_BOOTSTRAP_AUTHORIZED:-}" == true ]] || fail 'Explicit fresh-cluster bootstrap authorization is required'
    init_sql="${PXC_INIT_SQL:-/run/secrets/pxc-init.sql}"
    [[ -s "$init_sql" && -r "$init_sql" ]] || fail 'Protected initialization SQL file is required'
    [[ -d "$data" && ! -L "$data" ]] || fail 'Missing data directory'
    [[ -z "$(find "$data" -mindepth 1 -maxdepth 1 -print -quit)" ]] || fail 'Bootstrap requires an empty data directory'
    /usr/sbin/mysqld --defaults-file="$config" --initialize-insecure --wsrep-provider=none --skip-log-bin
    # A failed initialization leaves data behind, so a second bootstrap is refused.
    exec /usr/sbin/mysqld --defaults-file="$config" --wsrep-new-cluster --init-file="$init_sql"
    ;;
  join)
    position=()
    if [[ -d "$data/mysql" ]]; then
      # Discover the durable wsrep position after both clean and unclean stops.
      # No safe_to_bootstrap edits or automatic new-cluster fallback are allowed.
      recovery_log="$(mktemp /tmp/tassadar-wsrep.XXXXXX)"
      if ! /usr/sbin/mysqld --defaults-file="$config" --wsrep-recover --log-error="$recovery_log" --log-error-verbosity=3; then
        rm -f -- "$recovery_log"
        fail 'PXC position recovery failed; refusing startup'
      fi
      recovered="$(sed -nE 's/.*Recovered position: *([0-9a-f-]+:[0-9]+).*/\1/p' "$recovery_log" | tail -n 1)"
      rm -f -- "$recovery_log"
      [[ "$recovered" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9]+$ ]] || fail 'No valid recovered Galera position'
      position=("--wsrep-start-position=$recovered")
    fi
    exec /usr/sbin/mysqld --defaults-file="$config" "${position[@]}"
    ;;
  *) fail 'Choose bootstrap or join' ;;
esac
