#!/usr/bin/env bash
# Scan committed history only. Never print raw scanner output or source snippets.
set -euo pipefail
umask 077
fail() {
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    printf '## Gitleaks analysis\n\n**Scan failed:** %s\n' "$1" >> "$GITHUB_STEP_SUMMARY"
  fi
  printf '%s\n' "$1" >&2
  exit 1
}
: "${RUNNER_TEMP:?Install the pinned tools with RUNNER_TEMP set first}"
scanner="$RUNNER_TEMP/tassadar-analysis/bin/gitleaks"
[[ -x "$scanner" && ! -L "$scanner" ]] || fail 'Install the pinned Gitleaks executable first'
repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd -- "$repo_root"
[[ "$(git rev-parse --is-shallow-repository)" == false ]] || fail 'Gitleaks requires full history; use fetch-depth: 0'
git rev-parse --verify HEAD > /dev/null || fail 'Cannot resolve the history to scan'
# Catch Git failures before invoking the scanner; do not expose commit contents.
git log --no-ext-diff --no-textconv --format=oneline HEAD > /dev/null || fail 'Cannot read committed history'
scan_temp="$(mktemp -d "$RUNNER_TEMP/tassadar-gitleaks.XXXXXX")"
trap 'rm -rf -- "$scan_temp"' EXIT
# Use only the pinned built-in rules; local/global config and ignore files cannot hide findings.
printf '[extend]\nuseDefault = true\n' > "$scan_temp/config.toml"
: > "$scan_temp/.gitleaksignore"
scan_exit=0
"$scanner" git --config "$scan_temp/config.toml" --gitleaks-ignore-path "$scan_temp/.gitleaksignore" \
  --log-opts=HEAD --redact=100 --no-banner --log-level=fatal \
  --exit-code=10 --report-format=json --report-path="$scan_temp/findings.json" . \
  > "$scan_temp/private.log" 2>&1 || scan_exit=$?
case "$scan_exit" in 0|10) ;; *) fail 'Gitleaks could not complete the scan; raw diagnostics withheld to protect secrets' ;; esac
# Publish only allowlisted metadata, never Secret, Match, Description or commit messages.
if ! jq -r -f "$repo_root/.github/scripts/gitleaks-summary.jq" "$scan_temp/findings.json" > "$scan_temp/report.md"; then
  fail 'Cannot build the Gitleaks report'
fi
count="$(jq 'length' "$scan_temp/findings.json")"
if [[ "$scan_exit" == 0 && "$count" != 0 || "$scan_exit" == 10 && "$count" == 0 ]]; then
  fail 'Gitleaks exit code and findings disagree'
fi
cat -- "$scan_temp/report.md"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  cat -- "$scan_temp/report.md" >> "$GITHUB_STEP_SUMMARY"
fi
exit "$scan_exit"
