#!/usr/bin/env bash
# Never force-remove a running container or adopt an unrelated container by name.
set +x
set -euo pipefail
engine=(/usr/bin/docker --host=unix:///var/run/docker.sock)
case "${1:-}" in prepare|stop|remove) ;; *) exit 2 ;; esac
present="$("${engine[@]}" container ls --all --filter 'name=^/tassadar-pxc$' --format '{{.Names}}')"
[[ -n "$present" ]] || exit 0
[[ "$present" == tassadar-pxc ]] || exit 1
owner="$("${engine[@]}" inspect --format '{{index .Config.Labels "io.tassadar.pxc.engine"}}' tassadar-pxc)"
[[ "$owner" == docker ]] || { echo 'Refusing an unmanaged PXC container' >&2; exit 1; }
if [[ "$1" == stop ]]; then
  "${engine[@]}" stop --time=120 tassadar-pxc
else
  running="$("${engine[@]}" inspect --format '{{.State.Running}}' tassadar-pxc)"
  [[ "$running" == false ]] || { echo 'Refusing to remove a running PXC container' >&2; exit 1; }
  "${engine[@]}" rm --volumes tassadar-pxc
fi
