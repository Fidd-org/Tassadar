#!/usr/bin/env bash
# Exercise the real plan helper; only OpenTofu and capacity access are fixtures.
set -euo pipefail
repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
test_directory="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/tassadar-plan-tests.XXXXXX")"
trap 'rm -rf -- "$test_directory"' EXIT
mkdir -p "$test_directory/bin" "$test_directory/scripts" "$test_directory/tassadar-infra"
cp "$repo_root/.github/scripts/plan-infrastructure.sh" "$test_directory/scripts/plan-infrastructure.sh"
cat > "$test_directory/bin/tofu" <<'FIXTURE'
#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  plan) exit 2 ;;
  show) cat "$FAKE_PLAN" ;;
  *) echo 'Unexpected OpenTofu command in plan-only test' >&2; exit 99 ;;
esac
FIXTURE
cat > "$test_directory/scripts/check-digitalocean-capacity.sh" <<'FIXTURE'
#!/usr/bin/env bash
set -euo pipefail
printf 'checked\n' > "$CAPACITY_CALL"
FIXTURE
chmod +x "$test_directory/bin/tofu"
export PATH="$test_directory/bin:$PATH"
export RUNNER_TEMP="$test_directory"
export FAKE_PLAN="$test_directory/plan.json"
export GITHUB_OUTPUT="$test_directory/output"
export CAPACITY_CALL="$test_directory/capacity"
passed=0
failed=0
change() {
  jq -cn --arg type "$1" --arg name "$2" --arg address "$3" --argjson actions "$4" \
    --arg previous "${5:-}" \
    '{mode:"managed",type:$type,name:$name,address:$address,change:{actions:$actions}} +
     (if $previous == "" then {} else {previous_address:$previous} end)'
}
run_case() {
  local label="$1" expect="$3" changes="$4" result=0 ok=false
  export OPERATION="$2"
  jq -cn --argjson changes "$changes" '{resource_changes:$changes, sensitive_token:"fixture-secret-marker"}' > "$FAKE_PLAN"
  : > "$GITHUB_OUTPUT"
  rm -f -- "$CAPACITY_CALL"
  bash "$test_directory/scripts/plan-infrastructure.sh" > "$test_directory/stdout" 2> "$test_directory/stderr" || result=$?
  case "$expect" in
    allow)
      if [[ "$result" == 0 ]] && grep -q '^forget=' "$GITHUB_OUTPUT"; then
        if [[ "$OPERATION" == plan || "$OPERATION" == apply ]]; then
          [[ -f "$CAPACITY_CALL" ]] && ok=true
        elif [[ ! -f "$CAPACITY_CALL" ]]; then ok=true
        fi
      fi ;;
    node)
      if [[ "$result" != 0 ]] && grep -Fq 'Ordinary deploy may only create or reuse PXC VMs and data attachments' "$test_directory/stderr"; then ok=true; fi ;;
    volume)
      if [[ "$result" != 0 ]] && grep -Fq 'Ordinary deploy cannot delete, replace or forget PXC data volumes' "$test_directory/stderr"; then ok=true; fi ;;
    rename)
      if [[ "$result" != 0 ]] && grep -Fq 'Ordinary deploy cannot rename protected PXC resources out of the plan guard' "$test_directory/stderr"; then ok=true; fi ;;
    destroy)
      if [[ "$result" != 0 ]] && grep -Fq 'Destroy plan must contain only delete or no-op actions' "$test_directory/stderr"; then ok=true; fi ;;
    *) exit 99 ;;
  esac
  if [[ "$expect" != allow ]] && { [[ -s "$GITHUB_OUTPUT" ]] || [[ -f "$CAPACITY_CALL" ]]; }; then ok=false; fi
  if grep -Fq 'fixture-secret-marker' "$test_directory/stdout" "$test_directory/stderr" "$GITHUB_OUTPUT"; then ok=false; fi
  if [[ "$ok" == true ]]; then
    passed=$((passed + 1)); printf 'PASS %s\n' "$label"
  else
    failed=$((failed + 1)); printf 'FAIL %s (exit %s)\n' "$label" "$result" >&2
  fi
}
for operation in plan apply; do
  fresh='[]'
  for node in pxc-1 pxc-2 pxc-3; do
    for spec in 'digitalocean_droplet pxc' 'digitalocean_volume pxc_data' 'digitalocean_volume_attachment pxc_data'; do
      read -r type name <<< "$spec"
      item="$(change "$type" "$name" "${type}.${name}[\"$node\"]" '["create"]')"
      fresh="$(jq -cn --argjson items "$fresh" --argjson item "$item" '$items + [$item]')"
    done
  done
  run_case "$operation fresh three-node cluster" "$operation" allow "$fresh"
  run_case "$operation existing PXC VM" "$operation" allow "[$(change digitalocean_droplet pxc 'digitalocean_droplet.pxc["pxc-1"]' '["no-op"]')]"
  for actions in '["delete","create"]' '["create","delete"]' '["delete"]' '["forget"]' '["update"]'; do
    run_case "$operation PXC VM $actions" "$operation" node "[$(change digitalocean_droplet pxc 'digitalocean_droplet.pxc["pxc-1"]' "$actions")]"
    run_case "$operation attachment $actions" "$operation" node "[$(change digitalocean_volume_attachment pxc_data 'digitalocean_volume_attachment.pxc_data["pxc-1"]' "$actions")]"
  done
  run_case "$operation all PXC VMs replaced" "$operation" node "$(jq -cn '[range(1;4) | {mode:"managed",type:"digitalocean_droplet",name:"pxc",address:("digitalocean_droplet.pxc[\"pxc-"+tostring+"\"]"),change:{actions:["delete","create"]}}]')"
  run_case "$operation renamed nested PXC VM" "$operation" node "[$(change digitalocean_droplet renamed 'module.cluster.digitalocean_droplet.renamed["pxc-1"]' '["delete","create"]' 'module.cluster.digitalocean_droplet.pxc["pxc-1"]')]"
  run_case "$operation renamed attachment" "$operation" node "[$(change digitalocean_volume_attachment renamed 'digitalocean_volume_attachment.renamed["pxc-1"]' '["forget"]' 'digitalocean_volume_attachment.pxc_data["pxc-1"]')]"
  for actions in '["delete","create"]' '["forget"]'; do
    run_case "$operation PXC data volume $actions" "$operation" volume "[$(change digitalocean_volume pxc_data 'digitalocean_volume.pxc_data["pxc-1"]' "$actions")]"
  done
  run_case "$operation renamed data volume" "$operation" volume "[$(change digitalocean_volume renamed 'digitalocean_volume.renamed' '["forget"]' 'module.cluster.digitalocean_volume.pxc_data["pxc-1"]')]"
  run_case "$operation renamed VM no-op" "$operation" rename "[$(change digitalocean_droplet renamed 'digitalocean_droplet.renamed' '["no-op"]' 'digitalocean_droplet.pxc["pxc-1"]')]"
  run_case "$operation renamed attachment no-op" "$operation" rename "[$(change digitalocean_volume_attachment renamed 'digitalocean_volume_attachment.renamed' '["no-op"]' 'digitalocean_volume_attachment.pxc_data["pxc-1"]')]"
  run_case "$operation renamed volume no-op" "$operation" rename "[$(change digitalocean_volume renamed 'digitalocean_volume.renamed' '["no-op"]' 'digitalocean_volume.pxc_data["pxc-1"]')]"
  run_case "$operation module move retaining PXC identity" "$operation" allow "[$(change digitalocean_droplet pxc 'module.cluster.digitalocean_droplet.pxc["pxc-1"]' '["no-op"]' 'digitalocean_droplet.pxc["pxc-1"]')]"
  run_case "$operation unrelated VM replacement" "$operation" allow "[$(change digitalocean_droplet bastion digitalocean_droplet.bastion '["delete","create"]')]"
  run_case "$operation retain default VPC" "$operation" allow "[$(change digitalocean_vpc pxc digitalocean_vpc.pxc '["forget"]')]"
done
for operation in destroy destroy-plan; do
  run_case "$operation explicit PXC deletion" "$operation" allow "[$(change digitalocean_droplet pxc 'digitalocean_droplet.pxc["pxc-1"]' '["delete"]'),$(change digitalocean_volume pxc_data 'digitalocean_volume.pxc_data["pxc-1"]' '["delete"]')]"
  for actions in '["create"]' '["update"]' '["forget"]'; do
    run_case "$operation rejects $actions" "$operation" destroy "[$(change digitalocean_droplet pxc 'digitalocean_droplet.pxc["pxc-1"]' "$actions")]"
  done
done
printf 'Plan safety: %s passed, %s failed, 0 skipped\n' "$passed" "$failed"
[[ "$failed" == 0 ]]
