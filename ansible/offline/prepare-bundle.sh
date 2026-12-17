#!/usr/bin/env bash
# Online controller only: preserve the registry manifest digest, not a converted save/export.
set +x
set -euo pipefail
umask 077
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[[ $# == 1 ]] || { echo "Usage: bash $0 /absolute/path/to/new-bundle" >&2; exit 2; }
command -v skopeo >/dev/null || { echo 'Install skopeo on the online controller first' >&2; exit 1; }
command -v python3 >/dev/null
bundle_dir="$(realpath -m -- "$1")"
[[ ! -e "$bundle_dir" ]] || { echo 'Bundle destination already exists; choose a new directory' >&2; exit 1; }
mkdir -p -- "$(dirname -- "$bundle_dir")"
work_dir="$(mktemp -d "$(dirname -- "$bundle_dir")/.pxc-bundle.XXXXXX")"
trap 'rm -rf -- "$work_dir"' EXIT
image="$(python3 "$script_dir/bundle.py" pin)"
skopeo copy --preserve-digests --override-os linux --override-arch amd64   "docker://$image" "oci-archive:$work_dir/pxc.oci.tar:pxc"
python3 "$script_dir/bundle.py" create "$work_dir"
mv -- "$work_dir" "$bundle_dir"
echo "Bundle ready: $bundle_dir"
