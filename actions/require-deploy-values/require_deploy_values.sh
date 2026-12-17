#!/usr/bin/env bash
set -euo pipefail

PLACEHOLDER=unpublished
ROLE_ARN_PATTERN='^arn:aws(-[a-z]+)*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$'
ENVIRONMENT="${DEPLOY_ENVIRONMENT:-}"
ROLE="${DEPLOY_ROLE:-}"
ROLE_NAME="${DEPLOY_ROLE_NAME:-vars.AWS_DEPLOY_ROLE_ARN}"
VALUES="${DEPLOY_VALUES:-}"
FAILED=0

trim() {
  local text="$1"
  text="${text#"${text%%[![:space:]]*}"}"
  printf '%s' "${text%"${text##*[![:space:]]}"}"
}

fail() {
  echo "::error title=Deploy value::$1"
  FAILED=1
}

check_published() {
  if [ -z "$2" ]; then
    fail "$1 is not set on ${ENVIRONMENT}: set it on the Environment, then re-run."
    return 1
  fi
  if [ "$2" = "$PLACEHOLDER" ]; then
    fail "$1 is unpublished on ${ENVIRONMENT}: apply the workspace, then re-run Platform."
    return 1
  fi
  return 0
}

if [ -z "$ENVIRONMENT" ]; then
  echo "::error title=Deploy value::environment is empty, so the deploy values cannot be checked."
  exit 1
fi

if check_published "$ROLE_NAME" "$ROLE" && ! [[ "$ROLE" =~ $ROLE_ARN_PATTERN ]]; then
  fail "${ROLE_NAME} on ${ENVIRONMENT} is not an IAM role ARN (arn:aws:iam::<account>:role/<name>)."
fi

while IFS= read -r LINE || [ -n "$LINE" ]; do
  LINE="${LINE%$'\r'}"
  [[ "$LINE" =~ ^[[:space:]]*$ ]] && continue
  if [[ "$LINE" != *=* ]]; then
    fail "values line '${LINE}' is not in name=value form."
    continue
  fi
  NAME="$(trim "${LINE%%=*}")"
  if [ -z "$NAME" ]; then
    fail "values line '${LINE}' has no name before the '='."
    continue
  fi
  check_published "$NAME" "$(trim "${LINE#*=}")" || true
done <<< "$VALUES"

exit "$FAILED"
