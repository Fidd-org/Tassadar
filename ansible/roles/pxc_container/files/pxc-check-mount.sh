#!/usr/bin/env bash
# Host-side read-only guard, before Podman can see the data directory.
set -euo pipefail
device="${1:-}"
[[ "$device" =~ ^/dev/disk/by-id/scsi-0DO_Volume_pxc-[123]-data$ && -b "$device" ]] || {
  echo 'Expected the designated PXC block device' >&2; exit 1;
}
expected="$(lsblk --nodeps --noheadings --output 'MAJ:MIN' "$device" | tr -d '[:space:]')"
actual="$(findmnt --noheadings --raw --output 'MAJ:MIN' --mountpoint /var/lib/mysql | tr -d '[:space:]')"
[[ "$expected" =~ ^[0-9]+:[0-9]+$ && "$actual" == "$expected" ]] || {
  echo 'MySQL data directory is not mounted from its designated volume' >&2; exit 1;
}
[[ "$(findmnt --noheadings --raw --output FSROOT --mountpoint /var/lib/mysql)" == / ]] || {
  echo 'MySQL requires the complete data filesystem' >&2; exit 1;
}
options="$(findmnt --noheadings --raw --output OPTIONS --mountpoint /var/lib/mysql)"
[[ ",$options," == *,rw,* ]] || { echo 'MySQL data volume is not writable' >&2; exit 1; }
[[ "$(stat --format=%u:%g /var/lib/mysql)" == 1001:1001 ]] || {
  echo 'MySQL volume has an unexpected owner; no ownership changes attempted' >&2; exit 1;
}
