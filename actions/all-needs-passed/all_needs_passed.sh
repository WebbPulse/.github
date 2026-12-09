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

FAILED="$(printf '%s' "$GATE_NEEDS_JSON" | jq -r --argjson allow_skipped "$GATE_ALLOW_SKIPPED" '
  to_entries[]
  | .key as $job
  | (.value.result // "missing") as $result
  | select($result != "success" and ($result != "skipped" or ($allow_skipped | not)))
  | "\($job)\t\($result)"
')"

if [ -z "$FAILED" ]; then
  echo "Every upstream job passed."
  exit 0
fi

while IFS=$'\t' read -r JOB RESULT; do
  echo "::error::Upstream job ${JOB} finished with result ${RESULT}."
done <<<"$FAILED"
exit 1
