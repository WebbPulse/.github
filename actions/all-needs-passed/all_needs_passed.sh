#!/usr/bin/env bash
set -euo pipefail

case "${GATE_ALLOW_SKIPPED:-true}" in
  true | false) ;;
  *)
    echo "::error::allow-skipped must be \"true\" or \"false\", not \"${GATE_ALLOW_SKIPPED}\"."
    exit 1
    ;;
esac

if ! printf '%s' "${GATE_NEEDS_JSON:-}" | jq -e 'type == "object"' >/dev/null 2>&1; then
  echo "::error::needs-json is not a JSON object. Pass \${{ toJSON(needs) }}."
  exit 1
fi

CHANGES_JOB="${GATE_CHANGES_JOB:-changes}"

if ! ERRORS="$(printf '%s' "$GATE_NEEDS_JSON" | jq -r \
  --argjson allow_skipped "$GATE_ALLOW_SKIPPED" \
  --arg spec "${GATE_REQUIRED_WHEN_CHANGED:-}" \
  --arg changes_job "$CHANGES_JOB" '
  . as $needs
  | [
      $spec
      | split("\n")[]
      | gsub("^\\s+|\\s+$"; "")
      | select(length > 0)
      | . as $line
      | (capture("^(?<job>[A-Za-z0-9_-]+)\\s*:\\s*(?<areas>[A-Za-z0-9_, -]+)$") // {job: null, line: $line})
      | if .job == null then .
        else {job, areas: [.areas | split(",")[] | gsub("^\\s+|\\s+$"; "") | select(length > 0)]}
        end
    ] as $rules
  | [$rules[] | select(.job == null) | "required-when-changed line \"\(.line)\" is not in the form job: area[, area]."] as $malformed
  | [$rules[] | select(.job != null)] as $rules
  | ($needs[$changes_job]) as $changes
  | (
      if ($rules | length) == 0 then []
      elif $changes == null then ["required-when-changed is set, but \($changes_job) is not in needs, so no area can be read."]
      elif ($changes.result // "missing") != "success" then ["\($changes_job) finished with result \($changes.result // "missing"), so which areas changed is unknown."]
      else
        [ $rules[]
          | . as $rule
          | (if $needs[$rule.job] == null then "required-when-changed names job \($rule.job), which is not in needs." else empty end),
            ($rule.areas[] | . as $area | select(($changes.outputs // {}) | has($area) | not)
              | "required-when-changed maps \($rule.job) to area \($area), which is not an output of \($changes_job).")
        ]
      end
    ) as $config
  | (
      [ $rules[]
        | select(. as $rule | $rule.areas | any(($changes.outputs // {})[.] == "true"))
        | {job, changed: [.areas[] | select(($changes.outputs // {})[.] == "true")]}
      ] | map({key: .job, value: .changed}) | from_entries
    ) as $required
  | (
      [ to_entries[]
        | .key as $job
        | (.value.result // "missing") as $result
        | if $result == "skipped" and ($required | has($job)) then
            "Upstream job \($job) was skipped, but area \($required[$job] | join(", ")) changed, so it had to run."
          elif $result != "success" and ($result != "skipped" or ($allow_skipped | not)) then
            "Upstream job \($job) finished with result \($result)."
          else empty
          end
      ]
    ) as $results
  | ($malformed + $config + $results)[]
')"; then
  echo "::error::The gate could not evaluate needs-json against required-when-changed."
  exit 1
fi

if [ -z "$ERRORS" ]; then
  echo "Every upstream job passed."
  exit 0
fi

while IFS= read -r LINE; do
  echo "::error::${LINE}"
done <<<"$ERRORS"
exit 1
