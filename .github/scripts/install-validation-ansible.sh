#!/usr/bin/env bash
set -euo pipefail
ansible_venv="$RUNNER_TEMP/tassadar-validation-venv"
python3 -m venv "$ansible_venv"
"$ansible_venv/bin/python" -m pip install --disable-pip-version-check -r ansible/requirements.txt
echo "$ansible_venv/bin" >> "$GITHUB_PATH"
