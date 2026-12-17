#!/usr/bin/env bash
set -euo pipefail

BASE="${VERIFY_BASE:-main}"
SHA="${VERIFY_SHA:-}"
REPOSITORY="${VERIFY_REPOSITORY:-}"

if [ -z "$SHA" ] || [ -z "$REPOSITORY" ] || [ -z "$BASE" ]; then
  echo "::error title=Not on ${BASE}::sha, base and repository must all be set, refusing to publish."
  exit 1
fi

if ! STATUS="$(gh api "repos/${REPOSITORY}/compare/${BASE}...${SHA}" --jq .status)"; then
  echo "::error title=Not on ${BASE}::Could not compare ${SHA} with ${BASE} in ${REPOSITORY}, refusing to publish."
  exit 1
fi

case "$STATUS" in
  behind | identical)
    echo "${SHA} is ${STATUS} relative to ${BASE}."
    ;;
  *)
    echo "::error title=Not on ${BASE}::${SHA} is ${STATUS} relative to ${BASE}, refusing to publish."
    exit 1
    ;;
esac
