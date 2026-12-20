#!/usr/bin/env bash
# Linux controller entry; PKCS11 signing remains in the existing local ssh-agent.
set +x
set -euo pipefail
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# Use the same Python and Ansible tools in every new shell.
export PATH="$script_dir/.venv/bin:$PATH"
exec python3 "$script_dir/controller.py" "$@"
