#!/usr/bin/env bash
set -euo pipefail

resolve() {
  if ! [[ "$REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || [ "${REPOSITORY%%/*}" != "$OWNER" ]; then
    echo "::error::repository must be owner/name in ${OWNER}, got '${REPOSITORY}'. The release App is installed in ${OWNER} only."
    exit 1
  fi
  if ! [[ "$SEARCH_DEPTH" =~ ^[0-9]+$ ]] || [ "$SEARCH_DEPTH" -lt 1 ] || [ "$SEARCH_DEPTH" -gt 100 ]; then
    echo "::error::search-depth must be a whole number from 1 to 100, got '${SEARCH_DEPTH}'."
    exit 1
  fi
  if [ -n "$INPUT_SHA" ] && ! [[ "$INPUT_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error::sha must be a full 40 character lowercase commit sha, got '${INPUT_SHA}'. A release pins one commit, and a branch or short sha can move or be ambiguous."
    exit 1
  fi

  ENCODED_CHECK=$(jq -rn --arg value "$CHECK_NAME" '$value | @uri')

  check_state() {
    gh api "repos/${REPOSITORY}/commits/$1/check-runs?check_name=${ENCODED_CHECK}&filter=all&per_page=100" \
      | jq -r --arg app "$CHECK_APP" '[.check_runs[] | select(.app.slug == $app)] | sort_by(.started_at, .id) | last // empty | if .status == "completed" then .conclusion else .status end'
  }

  if [ -n "$INPUT_SHA" ]; then
    RELATION=$(gh api "repos/${REPOSITORY}/compare/${STAGING_BRANCH}...${INPUT_SHA}" | jq -r '.status')
    if [ "$RELATION" != "behind" ] && [ "$RELATION" != "identical" ]; then
      echo "::error::${INPUT_SHA} is not on ${STAGING_BRANCH} (compare status '${RELATION}'). A release only ships commits ${STAGING_BRANCH} already carries."
      exit 1
    fi
    STATE=$(check_state "$INPUT_SHA")
    if [ "$STATE" != "success" ]; then
      echo "::error::${CHECK_NAME} on ${INPUT_SHA} is '${STATE:-missing}', not success. Release a commit whose ${CHECK_NAME} passed, or leave sha empty to pick the newest one."
      exit 1
    fi
    SHA=$INPUT_SHA
  else
    mapfile -t CANDIDATES < <(gh api "repos/${REPOSITORY}/commits?sha=${STAGING_BRANCH}&per_page=${SEARCH_DEPTH}" | jq -r '.[].sha')
    SHA=""
    for CANDIDATE in "${CANDIDATES[@]}"; do
      STATE=$(check_state "$CANDIDATE")
      echo "${CANDIDATE}: ${CHECK_NAME} is ${STATE:-missing}."
      if [ "$STATE" = "success" ]; then
        SHA=$CANDIDATE
        break
      fi
    done
    if [ -z "$SHA" ]; then
      echo "::error::None of the newest ${#CANDIDATES[@]} commits on ${STAGING_BRANCH} has a passing ${CHECK_NAME}, so there is nothing safe to release."
      exit 1
    fi
  fi
  echo "sha=${SHA}" >> "$GITHUB_OUTPUT"

  AHEAD=$(gh api "repos/${REPOSITORY}/compare/${PRODUCTION_BRANCH}...${SHA}" | jq -r '.ahead_by')
  if [ "$AHEAD" -eq 0 ]; then
    echo "${PRODUCTION_BRANCH} already contains ${SHA}, so there is nothing to release."
    echo "result=nothing-to-release" >> "$GITHUB_OUTPUT"
    exit 0
  fi

  PULLS=$(gh api "repos/${REPOSITORY}/pulls?state=open&base=${PRODUCTION_BRANCH}&per_page=100")
  if jq -e --arg head "$STAGING_BRANCH" 'any(.[]; .head.ref == $head)' <<<"$PULLS" >/dev/null; then
    echo "::warning::A ${STAGING_BRANCH} to ${PRODUCTION_BRANCH} pull request is still open. Close it: releases now come from a pinned release/* branch, and merging both would ship commits nobody validated together."
  fi
  OPEN=$(jq -c --arg repo "$REPOSITORY" '[.[] | select(.head.ref | startswith("release/")) | select(.head.repo.full_name == $repo) | {number, ref: .head.ref, sha: .head.sha}]' <<<"$PULLS")

  SAME=$(jq -r --arg sha "$SHA" '[.[] | select(.sha == $sha)] | first // empty | "\(.number) \(.ref)"' <<<"$OPEN")
  if [ -z "$SAME" ] && [ "$OPEN" != "[]" ] && [ "$SUPERSEDE" != "true" ]; then
    SAME=$(jq -r 'first | "\(.number) \(.ref)"' <<<"$OPEN")
  fi
  if [ -n "$SAME" ]; then
    read -r NUMBER REF <<<"$SAME"
    echo "Release pull request #${NUMBER} (${REF}) is already open and keeps its pinned commit. Pass supersede to replace it."
    {
      echo "result=existing"
      echo "pull-request=${NUMBER}"
      echo "branch=${REF}"
    } >> "$GITHUB_OUTPUT"
    exit 0
  fi

  SHORT=${SHA:0:7}
  {
    echo "result=release"
    echo "ahead=${AHEAD}"
    echo "date=$(date -u +%Y-%m-%d)"
    echo "branch=release/$(date -u +%Y-%m-%d)-${SHORT}"
    echo "superseded=${OPEN}"
    echo "repository-name=${REPOSITORY#*/}"
  } >> "$GITHUB_OUTPUT"
}

workflow_blobs() {
  gh api "repos/${REPOSITORY}/contents/.github/workflows?ref=$1" | jq -c 'map({(.path): .sha}) | add // {}'
}

explain_refused_cut() {
  local call="POST repos/${REPOSITORY}/git/refs" cut tip files
  if ! cut=$(workflow_blobs "$SHA" 2>/dev/null) || ! tip=$(workflow_blobs "$STAGING_BRANCH" 2>/dev/null); then
    echo "::error::Release held: GitHub refused '${call}' (create ${BRANCH} at ${SHA}) with HTTP 403, and the workflow files could not be read to compare them with ${STAGING_BRANCH}."
    return
  fi
  files=$(jq -rn --argjson cut "$cut" --argjson tip "$tip" \
    '[($cut + $tip | keys[]) | select($cut[.] != $tip[.])] | join(", ")')
  if [ -n "$files" ]; then
    echo "::error::Release held: GitHub refused '${call}' (create ${BRANCH} at ${SHA}) with HTTP 403. The release token has no workflows permission, and these workflow files differ from the tip of ${STAGING_BRANCH}: ${files}. Release a green commit whose workflow files match the tip."
  else
    echo "::error::Release held: GitHub refused '${call}' (create ${BRANCH} at ${SHA}) with HTTP 403. No workflow file differs from the tip of ${STAGING_BRANCH}, so the cause is something else, such as the token's contents permission, a ruleset or a rate limit."
  fi
}

open_release() {
  WORK=$(mktemp -d)

  EXISTING=$(gh api "repos/${REPOSITORY}/git/matching-refs/heads/${BRANCH}" \
    | jq -r --arg ref "refs/heads/${BRANCH}" 'map(select(.ref == $ref)) | first | .object.sha // empty')
  if [ -z "$EXISTING" ]; then
    jq -n --arg ref "refs/heads/${BRANCH}" --arg sha "$SHA" '{ref: $ref, sha: $sha}' > "${WORK}/ref.json"
    if ! gh api "repos/${REPOSITORY}/git/refs" --method POST --input "${WORK}/ref.json" >/dev/null 2>"${WORK}/ref.err"; then
      cat "${WORK}/ref.err" >&2
      if grep -q 'HTTP 403' "${WORK}/ref.err"; then
        explain_refused_cut
      fi
      exit 1
    fi
    echo "Created ${BRANCH} at ${SHA}."
  elif [ "$EXISTING" != "$SHA" ]; then
    echo "::error::${BRANCH} already exists at ${EXISTING}, not ${SHA}. A release branch never moves; delete it or release another commit."
    exit 1
  else
    echo "${BRANCH} already points at ${SHA}; reusing it."
  fi

  COMMITS=$(gh api "repos/${REPOSITORY}/compare/${PRODUCTION_BRANCH}...${SHA}" \
    | jq -r '.commits | reverse | .[] | "- \(.sha[0:7]) \(.commit.message | split("\n") | first)"')
  LISTED=$(grep -c '^- ' <<<"$COMMITS" || true)

  {
    echo "Releases \`${SHA}\` from \`${STAGING_BRANCH}\`, cut by the [${CUT_BY:-release branch workflow}](${RUN_URL})."
    echo ""
    echo "\`${CHECK_NAME}\` passed on this exact commit. The head, \`${BRANCH}\`, is pinned to it, so merges to \`${STAGING_BRANCH}\` after it do not move this pull request or restart its checks."
    echo ""
    echo "Merge it as a merge commit, never a squash, so \`${PRODUCTION_BRANCH}\` only ever gains \`${STAGING_BRANCH}\` ancestors and the next release has no conflicts."
    echo ""
    echo "## Commits (${AHEAD})"
    echo ""
    echo "$COMMITS"
    if [ "$LISTED" -lt "$AHEAD" ]; then
      echo ""
      echo "Only the oldest ${LISTED} are listed; the compare API returns at most that many."
    fi
    if [ -n "${INPUT_NOTES:-}" ]; then
      echo ""
      printf '%s\n' "$INPUT_NOTES"
    fi
  } > "${WORK}/body.md"

  TITLE=${INPUT_TITLE:-"Release ${RELEASE_DATE} at ${SHA:0:7}"}
  jq -n --arg title "$TITLE" --arg head "$BRANCH" --arg base "$PRODUCTION_BRANCH" --rawfile body "${WORK}/body.md" \
    '{title: $title, head: $head, base: $base, body: $body, maintainer_can_modify: false}' > "${WORK}/pull.json"
  CREATED=$(gh api "repos/${REPOSITORY}/pulls" --method POST --input "${WORK}/pull.json")
  NUMBER=$(jq -r '.number' <<<"$CREATED")
  URL=$(jq -r '.html_url' <<<"$CREATED")
  echo "Opened #${NUMBER}: ${URL}"

  while read -r OLD_NUMBER OLD_REF; do
    [ -n "$OLD_NUMBER" ] || continue
    jq -n --arg body "Superseded by #${NUMBER}, which releases \`${SHA}\`." '{body: $body}' > "${WORK}/comment.json"
    gh api "repos/${REPOSITORY}/issues/${OLD_NUMBER}/comments" --method POST --input "${WORK}/comment.json" >/dev/null
    jq -n '{state: "closed"}' > "${WORK}/close.json"
    gh api "repos/${REPOSITORY}/pulls/${OLD_NUMBER}" --method PATCH --input "${WORK}/close.json" >/dev/null
    gh api "repos/${REPOSITORY}/git/refs/heads/${OLD_REF}" --method DELETE >/dev/null
    echo "Closed #${OLD_NUMBER} and deleted ${OLD_REF}."
  done < <(jq -r '.[] | "\(.number) \(.ref)"' <<<"$SUPERSEDED")

  {
    echo "result=opened"
    echo "branch=${BRANCH}"
    echo "pull-request=${NUMBER}"
  } >> "$GITHUB_OUTPUT"
  {
    echo "### Release pull request"
    echo ""
    echo "[#${NUMBER}](${URL}) releases \`${SHA}\` (${AHEAD} commits) from \`${BRANCH}\`."
  } >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
}

case "${1:-}" in
  resolve) resolve ;;
  open) open_release ;;
  *)
    echo "::error::usage: release_branch.sh resolve|open" >&2
    exit 2
    ;;
esac
