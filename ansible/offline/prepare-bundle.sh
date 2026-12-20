#!/usr/bin/env bash
# Prepare local Ansible tools and ensure the pinned PXC image is available.
set +x
set -euo pipefail
umask 077
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[[ $# -le 1 ]] || { echo "Usage: bash $0 [bundle-directory]" >&2; exit 2; }
bundle_dir="${1:-$script_dir/bundles/pxc-8.0.46}"
venv="$script_dir/.venv"

python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || {
  echo 'Python 3.12+ with venv and pip is required.' >&2
  exit 1
}
if [[ ! -x "$venv/bin/python" ]]; then
  python3 -m venv "$venv"
fi
"$venv/bin/python" -m pip install --disable-pip-version-check -r "$script_dir/../requirements.txt"

# A transferred bundle needs validation, not a second registry download.
if [[ -e "$bundle_dir" || -L "$bundle_dir" ]]; then
  "$venv/bin/python" "$script_dir/bundle.py" verify "$bundle_dir" >/dev/null
  echo "Bundle verified: $bundle_dir"
  exit 0
fi
command -v skopeo >/dev/null || { echo 'Install skopeo to download the PXC image.' >&2; exit 1; }
bundle_dir="$(realpath -m -- "$bundle_dir")"
mkdir -p -- "$(dirname -- "$bundle_dir")"
work_dir="$(mktemp -d "$(dirname -- "$bundle_dir")/.pxc-bundle.XXXXXX")"
trap 'rm -rf -- "$work_dir"' EXIT
image="$("$venv/bin/python" "$script_dir/bundle.py" pin)"
skopeo copy --preserve-digests --override-os linux --override-arch amd64 "docker://$image" "oci-archive:$work_dir/pxc.oci.tar:pxc"
"$venv/bin/python" "$script_dir/bundle.py" create "$work_dir"
mv -T -- "$work_dir" "$bundle_dir"
echo "Bundle ready: $bundle_dir"
