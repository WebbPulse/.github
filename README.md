# WebbPulse/.github

Organisation level GitHub configuration for WebbPulse: the reusable workflows every
repository calls, composite actions, and the public organisation profile.

This repository is public and holds nothing estate specific. No AWS account ids, role
ARNs, bucket names, registry hostnames, domain names, distribution ids or workspace
names live here. Every one of those values arrives from the calling repository as an
`input` or a `secret`.

## What is here

- **`.github/workflows/`** contains the shared `workflow_call` workflows, plus `ci.yml`,
  which lints this repository's own workflow files through `workflow-lint.yml`, checks
  its dependency pins through `dependency-pins.yml`, and runs the composite action test
  suites. Each reusable
  workflow is documented in
  [`.github/workflows/README.md`](.github/workflows/README.md).
- **`actions/`** contains composite actions:
  [`actions/affected-domains`](actions/affected-domains/action.yml), which works out which
  backend domains a diff affects so CI shards and deploys run only for the domains whose
  code changed;
  [`actions/base-image-cache`](actions/base-image-cache/action.yml), which resolves and
  caches a Dockerfile's base image so a build matrix pulls it once;
  [`actions/webbpulse-dependency-stamp`](actions/webbpulse-dependency-stamp/action.yml),
  which resolves the `DEPENDENCY_RESOLUTION` stamp from the newest published webbpulse
  version, or the run id on a fresh-dependencies run;
  [`actions/workflow-lint`](actions/workflow-lint/action.yml), which runs actionlint and
  enforces SHA-pinned actions, top-level permissions and job timeouts;
  [`actions/scanned-upload`](actions/scanned-upload/action.yml), which uploads test output
  as an artifact only after scanning it for credentials;
  [`actions/staging-turn`](actions/staging-turn/action.yml), which judges whether a
  staging deploy must hold for the suite on an older commit, for `staging-turn.yml`;
  [`actions/dependency-pins`](actions/dependency-pins/action.yml), which fails on
  unhashed lockfiles, floating installs, undigested images and unlocked Terraform;
  [`actions/all-needs-passed`](actions/all-needs-passed/action.yml), the body of every
  repository's required `all-checks-passed` gate job;
  [`actions/verify-tag-on-main`](actions/verify-tag-on-main/action.yml), which fails a
  library publish unless the tagged commit is already on `main`;
  [`actions/require-deploy-values`](actions/require-deploy-values/action.yml), which fails
  a deploy job that assumes its own AWS role when a deploy value is unpublished or
  malformed; and
  [`actions/standards`](actions/standards/action.yml), the code standards checker behind
  `standards.yml`. Run it over a local checkout with
  `python -I path/to/.github/actions/standards/run_local.py . --pin <ref>`; see
  [Running the standards check locally](.github/workflows/README.md#running-the-standards-check-locally).
- **`templates/e2e.yml`** is the product caller for `e2e.yml`: it runs on every deploy and
  on every push to `staging` and `main`, so each commit gets an `e2e (<environment>)` check
  run even when it deploys nothing. It is documented in
  [`.github/workflows/README.md`](.github/workflows/README.md#the-caller).
- **`templates/dependabot.yml`** is the Dependabot baseline every repository copies:
  cooldown on version updates, grouped minor and patch bumps, and every ecosystem that
  keeps a hash or digest pin current. It is documented in
  [`.github/workflows/README.md`](.github/workflows/README.md#dependabot-baseline).
- **`templates/pyproject.toml`**, **`templates/.npmrc`** and **`templates/pnpm-workspace.yaml`**
  are the install-time cooldown every repository copies: uv, npm and pnpm refuse a release
  younger than 7 days, except our own `webbpulse` and `@webbpulse/*`. They are documented in
  [`.github/workflows/README.md`](.github/workflows/README.md#install-time-cooldowns).
- **`profile/README.md`** is the organisation profile rendered on the WebbPulse GitHub
  organisation page.

## Reusable workflows

One line each, pointing at the section that documents the inputs, secrets and behaviour.

- [`python-ci.yml`](.github/workflows/README.md#python-ciyml) runs uv based lint, type
  check, security and a pytest matrix that fans out one job per domain.
- [`typescript-ci.yml`](.github/workflows/README.md#typescript-ciyml) runs Node install,
  lint, format check, typecheck, unit tests, build, and an optional Playwright job.
- [`container-image.yml`](.github/workflows/README.md#container-imageyml) builds one
  domain image with buildx, pushes it to ECR through OIDC, and returns the digest pinned
  image URI.
- [`lambda-image-deploy.yml`](.github/workflows/README.md#lambda-image-deployyml) points
  one or many Lambda functions at an image URI concurrently, waiting for each function
  to settle either side of the update.
- [`lambda-domains-deploy.yml`](.github/workflows/README.md#lambda-domains-deployyml) is
  the whole backend deploy for a repository that ships one image per domain onto one
  Lambda function per domain, composing the three workflows above.
- [`python-lambda-zip.yml`](.github/workflows/README.md#python-lambda-zipyml) builds the
  arm64 zip of a Python Lambda monolith with precompiled bytecode, smoke-imports every
  entrypoint, and uploads it to S3 under its content hash.
- [`lambda-api-deploy.yml`](.github/workflows/README.md#lambda-api-deployyml) publishes
  that zip to every function of a `lambda-api` module, or only its new configuration
  when the code is unchanged (since 3.84.0), moves and verifies the aliases, and smoke
  tests them by invoke and by URL.
- [`plane-apply-wait.yml`](.github/workflows/README.md#plane-apply-waityml) waits
  for a WebbPulse Terraform workspace's apply on the commit, so a deploy that needs it
  publishes the applied configuration (since 3.113.0).
- [`spa-deploy.yml`](.github/workflows/README.md#spa-deployyml) builds a frontend, syncs
  it to S3 in three ordered passes so the site is never briefly broken, and invalidates
  CloudFront. It resolves the deploy environment from the branch and reads its target
  from that environment's variables, so a caller needs no `resolve-env` job.
- [`e2e.yml`](.github/workflows/README.md#e2eyml) verifies a deployed environment through
  the real edge and publishes a check run on the deployed commit, and on opt in runs an
  OWASP ZAP baseline scan against staging, report only or, with `zap-fail-on: high`,
  gating the check on new High risk alerts (since 3.87.0).
- [`codeartifact-publish-python.yml`](.github/workflows/README.md#codeartifact-publish-pythonyml-and-codeartifact-publish-npmyml)
  builds a Python package with uv and publishes it to CodeArtifact, skipping a version
  that is already published.
- [`codeartifact-publish-npm.yml`](.github/workflows/README.md#codeartifact-publish-pythonyml-and-codeartifact-publish-npmyml)
  does the same for an npm package, reading the name and version from `package.json`.
- [`code-scanning.yml`](.github/workflows/README.md#code-scanningyml) runs CodeQL and
  Semgrep OSS on public repositories and uploads both to code scanning, report-only by
  default.
- [`workflow-lint.yml`](.github/workflows/README.md#workflow-lintyml) is the PR gate for
  the CI standard: actionlint with shellcheck, SHA-pinned third party actions, top-level
  `permissions` and a `timeout-minutes` on every job that runs steps.
- [`dependency-pins.yml`](.github/workflows/README.md#dependency-pinsyml) is the PR gate
  for the hash-pin standard: hashed lockfiles, frozen installs, image digests,
  three-platform Terraform provider locks and pinned tooling, with expiring exceptions.
- [`mutation.yml`](.github/workflows/README.md#mutationyml) runs mutmut or Stryker weekly,
  compares the mutation score with the previous run, and files one triage ticket on a drop.
- [`terraform-lint.yml`](.github/workflows/README.md#terraform-lintyml) runs
  `terraform fmt -check`, `terraform validate` and tflint over every root and module
  directory, with no registry token needed for init.

## Pinning

Callers pin a tag or a commit SHA of this repository, never `@main`, because a reusable
workflow referenced by a branch changes underneath every caller the moment this
repository is pushed to. Releases are cut as immutable `vMAJOR.MINOR.PATCH` tags and the
major tag is then moved onto that commit, so a caller pinned to the moving `v3` picks up
backward compatible fixes without editing anything, and a breaking change to any input,
secret or output means a new major tag instead. A repository that wants this to be an
explicit, reviewed event pins the 40 character SHA with the tag in a trailing comment,
exactly as this repository pins every third party action.

Full detail is in
[Releasing and what callers pin to](.github/workflows/README.md#releasing-and-what-callers-pin-to)
and [Pinning and updates](.github/workflows/README.md#pinning-and-updates).

## Delivery pipeline

Every deployable product ships through the same pipeline, built from these workflows.

1. **Pull request into `staging`.** The product's `ci.yml` runs the shared language CI and
   ends in `all-checks-passed`, and the WebbPulse Terraform App posts a speculative plan for
   each affected workspace. Read the speculative plan on the PR before merging; it is the
   only gate.
2. **Merge to `staging`.** The deploy workflows ship to the staging account, the
   `<Product>-staging` workspace applies automatically, and `e2e.yml` waits for that apply
   before it publishes `e2e (staging)` on the commit.
3. **Release.** A `staging` to `main` pull request, merged as a merge commit once
   `all-checks-passed` and `e2e (staging)` are green.
4. **Merge to `main`.** The deploy workflows ship to production, the production workspace
   applies automatically, and the production smoke test runs after the apply: `e2e.yml`
   waits for the `webbpulse-terraform/<workspace>` check run to finish before it starts.

Every WebbPulse Terraform workspace auto-applies, production included, and nobody confirms
an apply by hand. A run held for confirmation therefore means the workspace is
misconfigured, so the Terraform waits in
[`e2e.yml`](.github/workflows/README.md#waiting-on-terraform-runs) and
[`lambda-domains-deploy.yml`](.github/workflows/README.md#functions-the-plane-apply-creates)
fail on one rather than wait for a person.
