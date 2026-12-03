# Only metadata from the versioned scanner report may enter public logs/Summary.
def cell:
  tostring | @html | gsub("[\r\n\t]"; " ") | explode
  | map(if . == 33 or . == 35 or . == 40 or . == 41 or . == 42 or . == 91
           or . == 92 or . == 93 or . == 95 or . == 96 or . == 124
        then "&#\(.);" else [.] | implode end) | join("");
if type != "array" then error("Expected findings array") else . end
| if all(.[]; (.RuleID | type == "string") and (.File | type == "string")
    and (.StartLine | type == "number" and . >= 1 and floor == .)
    and (.Commit | type == "string" and test("^[a-f0-9]{40,64}$")))
  then . else error("Unsupported findings schema") end
| "## Gitleaks analysis", "",
  "**\(length) potential secrets** in committed history reachable from HEAD. Any finding blocks this check.",
  "Values and source snippets are withheld. This scan does not revoke credentials or prevent the original push.", "",
  (if length == 0 then "No findings to report."
   else "| Rule | File | Line | Commit |", "| --- | --- | ---: | --- |",
    (.[] | "| \(.RuleID | cell) | \(.File | cell) | \(.StartLine) | \(.Commit[0:12]) |")
   end)
