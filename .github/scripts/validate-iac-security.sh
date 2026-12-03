#!/usr/bin/env bash
# Evaluate public Terraform source, with embedded checks and synthetic input values.
set -euo pipefail
umask 077
fail() {
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    printf '## Trivy configuration analysis\n\n**Scan failed:** %s\n' "$1" >> "$GITHUB_STEP_SUMMARY"
  fi
  printf '%s\n' "$1" >&2
  exit 1
}
: "${RUNNER_TEMP:?Install the pinned tools with RUNNER_TEMP set first}"
scanner="$RUNNER_TEMP/tassadar-analysis/bin/trivy"
[[ -x "$scanner" && ! -L "$scanner" ]] || fail 'Install the pinned Trivy executable first'
# Operator environment must not override the scan inputs or filtering policy.
for scanner_env_name in "${!TF_VAR_@}" "${!TRIVY_@}"; do
  unset "$scanner_env_name"
done
repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd -- "$repo_root"
scan_temp="$(mktemp -d "$RUNNER_TEMP/tassadar-trivy.XXXXXX")"
trap 'rm -rf -- "$scan_temp"' EXIT
mkdir -m 700 -- "$scan_temp/source"
git ls-files --cached --others --exclude-standard -z -- 'tofu/*.tf' 'tofu/*.hcl' > "$scan_temp/files"
mapfile -d '' -t files < "$scan_temp/files"
[[ "${#files[@]}" -gt 0 ]] || fail 'No Terraform source found'
for file in "${files[@]}"; do
  [[ -f "$file" && ! -L "$file" ]] || fail 'Refusing a missing or symlink Terraform source'
  mkdir -p -- "$scan_temp/source/$(dirname -- "$file")"
  cp -- "$file" "$scan_temp/source/$file"
done
# Match workflow defaults, not operator tfvars. Never read state or real credentials.
printf 'analysis-only-public-key-placeholder\n' > "$scan_temp/analysis.pub"
jq -n --arg key "$scan_temp/analysis.pub" \
  '{admin_cidr:"0.0.0.0/0", digitalocean_token:"analysis-placeholder", ssh_public_key_path:$key}' \
  > "$scan_temp/inputs.tfvars.json"
# A fresh private cache + skip-check-update uses only the checks embedded in the pinned binary.
if ! "$scanner" config --config '' --ignorefile '' --skip-check-update --skip-version-check \
  --disable-telemetry --misconfig-scanners terraform --tf-exclude-downloaded-modules \
  --tf-vars "$scan_temp/inputs.tfvars.json" --cache-dir "$scan_temp/cache" \
  --include-non-failures --severity UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL --exit-code 0 --format json --output "$scan_temp/findings.json" \
  "$scan_temp/source/tofu" > "$scan_temp/private.log" 2>&1; then
  fail 'Trivy could not complete the configuration scan'
fi
# Trivy can log parser failures without returning nonzero. Only the expected fresh-cache fallback is allowed.
if grep -E '(WARN|ERROR|FATAL)' "$scan_temp/private.log" | grep -Fv 'Falling back to embedded checks' > /dev/null; then
  fail 'Trivy reported parser/evaluation warnings; coverage cannot be trusted'
fi
if ! jq -r -f "$repo_root/.github/scripts/trivy-summary.jq" "$scan_temp/findings.json" > "$scan_temp/report.md"; then
  fail 'Cannot build the Trivy report or no applicable configuration checks ran'
fi
cat -- "$scan_temp/report.md"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  cat -- "$scan_temp/report.md" >> "$GITHUB_STEP_SUMMARY"
fi
blocking="$(jq '[.Results[] | .Misconfigurations[]? | select(.Status == "FAIL" and (.Severity == "HIGH" or .Severity == "CRITICAL"))] | length' "$scan_temp/findings.json")"
[[ "$blocking" == 0 ]] || exit 10
