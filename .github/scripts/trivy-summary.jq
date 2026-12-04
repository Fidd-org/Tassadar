def cell:
  tostring | @html | gsub("[\r\n\t]"; " ") | explode
  | map(if . == 33 or . == 35 or . == 40 or . == 41 or . == 42 or . == 91
           or . == 92 or . == 93 or . == 95 or . == 96 or . == 124
        then "&#\(.);" else [.] | implode end) | join("");
if .SchemaVersion != 2 or (.Results | type) != "array" then error("Unsupported Trivy report") else . end
| [.Results[] | .Misconfigurations[]? | select(.ID | startswith("DIG-"))] as $do_checks
| ($do_checks | length) as $checks
| if $checks <= 0 then error("No DigitalOcean checks ran") else . end
| [.Results[] as $r | $r.Misconfigurations[]? | select(.Status == "FAIL")
  | {rule:.ID, severity:.Severity, file:$r.Target, line:.CauseMetadata.StartLine,
      resource:.CauseMetadata.Resource, title:.Title}] as $findings
| if all($findings[]; (.rule | type == "string") and (.file | type == "string")
    and (.severity | IN("UNKNOWN","LOW","MEDIUM","HIGH","CRITICAL"))
    and (.line | type == "number" and . >= 1 and floor == .)
    and (.resource | type == "string") and (.title | type == "string"))
  then . else error("Unsupported finding schema") end
| "## Trivy configuration analysis", "",
  "**\($checks) DigitalOcean rule results**, **\($findings | length) findings**, **\([$findings[] | select(.severity == "HIGH" or .severity == "CRITICAL")] | length) blocking**.",
  "HIGH and CRITICAL findings block this check; lower severities are report-only. Documented inline exceptions remain in source; no blanket rule exclusions are applied.",
  "Coverage: Terraform source with embedded checks from the pinned Trivy release and synthetic inputs (public bastion CIDR). Provider-level PASS results may include checks for absent resource types. This does not inspect deployed VMs, Ansible runtime, OS packages or the existing Spaces bucket.", "",
  (if $findings | length == 0 then "No findings to report."
   else "| Rule | Severity | Count | Explanation |", "| --- | --- | ---: | --- |",
    ($findings | group_by([.rule,.severity])[] | "| \(.[0].rule | cell) | \(.[0].severity) | \(length) | \(.[0].title | cell) |"),
    "", "### Affected resources", "",
    "| Rule | File | Line | Resource |", "| --- | --- | ---: | --- |",
    ($findings[] | "| \(.rule | cell) | \(.file | cell) | \(.line) | \(.resource | cell) |")
   end)
