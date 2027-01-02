# WebbPulse reusable workflows

Shared `workflow_call` workflows for every WebbPulse repository. Call them from an
application repository instead of copying CI and deploy steps around.

## The rule this repository lives by

**This repository is public, and the reusable workflows and actions hard-code no deploy
target.** No credentials, role ARNs, bucket names or CloudFront distribution ids are
committed here. Every one of those values arrives from the caller as an `input`, a
`secret` or a variable on the caller's GitHub Environment.

Some names that identify the estate are here, so treat them as public: the release tooling
lists product repositories, Terraform workspaces and tracking issues in
[`tools/auto-release/repos.json`](../../tools/auto-release/repos.json), and the
install and Dependabot templates, with some examples below, name the CodeArtifact registry
and its account id.

Practical consequences for callers:

- Account scoped values that are not sensitive but do identify the estate (bucket
  name, distribution id, ECR repository, region) are passed as `inputs`, normally
  sourced from a GitHub Environment `vars` entry.
- Role ARNs and the CodeArtifact domain owner account id are passed as `secrets`.
- Use a GitHub Environment per stage so a `staging` run can never read `production`
  values. Every deploy workflow takes an `environment` input for exactly this.

Every third party action is pinned to a full commit SHA with a version comment, per
GitHub's [security hardening guidance](https://docs.github.com/en/actions/security-for-github-actions/security-guides/security-hardening-for-github-actions#using-third-party-actions).
Each workflow sets the least privilege `permissions:` it needs, and deploy workflows
carry a `concurrency` group so two runs never overlap on one target.

### Unpublished deploy values

Platform sets a deploy variable to the placeholder `unpublished` until the product's
workspace has applied and published the real value. `spa-deploy.yml`,
`lambda-api-deploy.yml`, `lambda-domains-deploy.yml`, `lambda-image-deploy.yml` and
`python-lambda-zip.yml` check every value a run actually uses (the role, the bucket, the distribution, the
deploy targets, the smoke URL, the canary and, when `codeartifact-domain` is set,
the domain owner) before any AWS call, whether it came from a variable, an input or
a secret. A placeholder fails the run with
`<VAR> is unpublished on <environment>: apply the workspace, then re-run Platform.`
The role must also look like an IAM role ARN
(`arn:<partition>:iam::<12 digit account>:role/<name>`), so a bad value fails with
the variable's name instead of configure-aws-credentials' "Source Account ID is
needed" error. Values a run does not use, such as everything on a staging run gated
off by its staging variable, are not checked. A caller that opted into skipping an
unconfigured target (`skip-unconfigured` on `spa-deploy.yml`, `allow-unprovisioned`
on `lambda-api-deploy.yml`) skips with a warning instead of failing. A secret that
holds the placeholder is masked in the log, so its message reads `***` for the word.

A deploy job that calls configure-aws-credentials itself, rather than through one of
these workflows, gets the same check from
[`actions/require-deploy-values`](#actionsrequire-deploy-values).

---

## `python-ci.yml`

**uv only.** Every job installs with uv from a committed `uv.lock`, pinned to uv 0.13.14 since 3.80.0 (PLAT-510).
Lint, type check and security each run once. Pytest fans out into **one job per domain**
plus a `shared` job carrying everything outside the domain directories, so wall clock time
tracks the largest domain rather than the sum of every domain. A final `all-checks-passed`
job is the single stable context a branch ruleset requires.

An optional CodeArtifact step runs before the install in every job that installs, minting a
token and exporting it as `UV_INDEX_<NAME>_USERNAME` and `UV_INDEX_<NAME>_PASSWORD` so uv can
resolve the private index. The token is masked and never printed.

After the install, an **activate** step puts `<working-directory>/.venv/bin` on `PATH` and
sets `VIRTUAL_ENV`, so `ruff`, `pyright`, `bandit`, `pip-audit`, `python` and `pytest` resolve
from the project environment without a `uv run` prefix.

Every job that installs the project runs those steps, uv, the CodeArtifact token, the
install and the activate step, through one composite action,
[`actions/python-ci-setup`](#actionspython-ci-setup-and-actionstypescript-ci-setup), checked
out at `tooling-ref`. Since 3.126.0 (PLAT-722).

### Jobs

| Job | Runs when | Notes |
| --- | --- | --- |
| `Discover domains` | always | Walks the test tree in a bare interpreter, no install. |
| `Lint` | `ruff-target` or `lint-commands` non empty | `ruff check`, `ruff format --check`, then each extra command. Each one runs even when an earlier one fails. See [Every failure in one run](#every-failure-in-one-run). |
| `Type check` | `typecheck-command` non empty | With `combine-static-checks`, a step of `Lint` instead. |
| `Security` | `security-commands` non empty | With `combine-static-checks`, a step of `Lint` instead. |
| `Tests (<domain>)` | one per discovered domain, after `domains-filter` | `fail-fast: false`, so a two-domain break needs one run, not two. |
| `Tests (shared)` | `run-shared` is true | Everything outside the domain directories. Whole suite when there are none. |
| `Tests (<group> <k>/<n>)` | a group listed in `pytest-shards`, or sized by `pytest-shard-target-seconds` | Replaces that group's single job with `n` duration-balanced shards. Since 3.118.0; sized from recorded durations since 3.151.0. |
| `Test durations` | `pytest-shards` or `pytest-shard-target-seconds` is set, and the event is not `pull_request` | Merges each shard's recorded per-file durations over the ones the run planned from, saves them to the Actions cache on push, schedule and workflow_dispatch runs, and uploads them as the `pytest-durations-<scope>` artifact, with the slowest files in the job summary. Not a need of `all-checks-passed`. Since 3.118.0; not started on pull requests, which never save durations, since 3.197.0. |
| `Coverage gate` | `coverage_min_lines` or `coverage_min_branches` non empty, and no shard failed | Combines every shard's coverage.py data, writes a job summary table of the line and branch totals, and fails below a threshold. Gated only when the whole suite ran: with `domains-filter` set or `run-shared` false it reports without failing. |
| `Property tests` | `property_tests` is true | Runs the tests marked `property` with the `tools/property-tests` pytest plugin and `--hypothesis-seed` set to the seed in the log and job summary. Since 3.61.0. |
| `all-checks-passed` | always | The context to require. Runs [`actions/all-needs-passed`](#actionsall-needs-passed) on every job above: a failed or cancelled job fails it, and a skipped one passes unless `required-when-changed` says its area changed. Since 3.68.0 (PLAT-392). See [Merging: auto-merge on green](#merging-auto-merge-on-green). |

### Every failure in one run

Since 3.199.0 (PLAT-1132) the `Lint` job here and the main job of `typescript-ci.yml` run every
independent check once setup has succeeded, even when an earlier check failed. The job is red if
any check failed, and its summary ends with a `Failed checks` list. A passing run does the same
work as before.

- Nothing runs after a failed install or a cancelled run.
- In `typescript-ci.yml`, no check runs until the `Confirm the setup finished` step has seen the
  CI tooling leave the workspace and, when `codeartifact-domain` is set, the npm login removed.
  A failed audit still removes the login, and the checks still run.
  The [affected test selection](#affected-test-selection) waits for the same step.
- A step that needs another one's result is skipped when that one fails: the circular import
  check needs madge, the coverage gate needs passing unit tests, and the bundle budget needs a
  successful build.

### Domains are directories

There is no domain list to maintain. A domain is an **immediate subdirectory of
`domains-root` that contains at least one `test_*.py` or `*_test.py` anywhere below it**.
Each domain job runs pytest on `<domains-root>/<domain>`; the `shared` job runs
`<test-root> --ignore=<domains-root>`, so the jobs together run each test exactly once.

The calling repository's `pyproject.toml` configures the roots:

```toml
[tool.webbpulse.ci]
test-root = "tests"
domains-root = "tests/domains"
entrypoints = "app/entrypoints"
```

| Key | Default | Meaning |
| --- | --- | --- |
| `test-root` | `tests` | Directory the `shared` job sweeps. |
| `domains-root` | `<test-root>/domains` | Parent of the per-domain test directories. |
| `entrypoints` | `""` | When set, every domain directory must have a matching entrypoint. |

Paths are relative to `working-directory`. With `entrypoints` set, a domain directory
`tests/domains/identity` requires **either** a flat `app/entrypoints/identity.py` **or** a
domain package `app/domains/identity/entrypoint.py`; a hyphen in a directory name maps to an
underscore in the module name. Either layout satisfies the check, so a repository moving to
the `common` plus `domains` layout keeps the guard instead of deleting the key, and a
repository part way through the move can hold both. Discovery **fails** naming the directories
with no entrypoint and listing what does exist in both layouts, so a test directory can never
drift away from the deployable it covers.

A repository with no `domains-root` directory gets no domain jobs and a `shared` job carrying
everything, so the workflow can be called unconditionally.

A `[tool.webbpulse.ci.domains]` table is a **hard error** in v3. Discovery stops and points at
the directory convention.

### Adding a domain

1. Create `tests/domains/<name>/` with the domain's tests, and the matching entrypoint
   (`app/entrypoints/<name>.py` or `app/domains/<name>/entrypoint.py`) if `entrypoints` is set.
2. Open the pull request. `Discover domains` picks it up and a `Tests (<name>)` job appears.

No workflow edit and **no ruleset edit**: the required context is `all-checks-passed`, which
does not change when the matrix does.

Add `pytest-xdist` to the project's dev dependency group. The `pytest-workers` input defaults
to `auto`, and without the plugin the workflow drops `-n` and logs a warning rather than
running the domains in parallel.

### Running only the domains a change touched

`domains-filter` and `run-shared` narrow the matrix without changing what a domain is.
Discovery still walks the test tree and still enforces the `entrypoints` guard against
**every** domain, so a filtered run cannot hide a test directory that has drifted away from
its deployable. The filter is applied last, intersecting the discovered domains with the
array, so a name in the filter that is not a domain is ignored rather than conjuring a shard.

Pair it with [`actions/affected-domains`](#actionsaffected-domains), which works out the list:

```yaml
jobs:
  affected:
    runs-on: ubuntu-latest
    outputs:
      domains: ${{ steps.affected.outputs.domains }}
      shared: ${{ steps.affected.outputs.shared }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - id: affected
        uses: WebbPulse/.github/actions/affected-domains@v3
        with:
          base: ${{ github.event.pull_request.base.sha }}
          mode: ci

  backend-ci:
    needs: affected
    uses: WebbPulse/.github/.github/workflows/python-ci.yml@v3
    with:
      domains-filter: ${{ needs.affected.outputs.domains }}
      run-shared: ${{ needs.affected.outputs.shared == 'true' }}
```

Omitting both inputs keeps the previous behaviour exactly: every discovered domain gets a
shard and the `shared` shard always runs. Lint, type check and security are untouched by
either input, because they read the whole tree regardless of which domain moved.

`all-checks-passed` stays the required context. A skipped shard counts as a pass there, so a
filtered run still reports the one context a branch ruleset waits on, and no ruleset edit is
needed to adopt this.

#### Folding the affected job into discover

Since 3.127.0 (PLAT-709), `affected-domains: true` moves that `affected` job into this
workflow's `Discover domains` job. Discover then clones with full history, checks out
`actions/affected-domains` at `tooling-ref`, runs it with `base-from-event: "true"`, `head:
${{ github.sha }}` and `mode: ci`, the inputs every product's `affected` job passed, and
uses its `domains` as the filter and its `shared` to gate the `shared` shard. The caller's
chain `changes` then `affected` then `discover` loses one job and one runner start. Since 3.157.0 (PLAT-875), a `push` passes `base-from-event: "false"` instead, so
every push to `staging` or `main` runs every domain: the full suite gates the branch and
records the durations that size later shards.
The caller's change looks like this:

```yaml
  backend:
    needs: changes
    if: needs.changes.outputs.backend == 'true'
    uses: WebbPulse/.github/.github/workflows/python-ci.yml@v3
    with:
      affected-domains: true
      summary-job: false
```

Drop the `affected` job and its line in the caller's `required-when-changed`. Setting
`domains-filter` as well fails the run, since there would be two filters. The coverage gate treats
an `affected-domains` run as partial and reports advisory, exactly as it did for the
`domains-filter` the caller's `affected` job used to pass.

### One summary job per caller

Every product's `ci.yml` ends in its own `all-checks-passed`, which needs the job that calls
this workflow, and this workflow ended in a second `all-checks-passed` that showed up as
`Backend / all-checks-passed`. The rulesets require only the bare `all-checks-passed`
context, so the inner one was never a required check; it cost a runner start and a checkout
at the end of the critical path on every run.

Since 3.127.0 (PLAT-709), `summary-job: false` skips the inner job. Nothing is lost: a
reusable workflow's call job fails when any of its jobs fails and is cancelled when one is
cancelled, and the caller's [`actions/all-needs-passed`](#actionsall-needs-passed) fails on
both. A skipped inner job is not a failure either way. The default stays `true` so a v3
caller that does not gate on the call job keeps its gate. `required-when-changed` is
enforced by the inner job, so setting it with `summary-job: false` fails the run in the
first step of `Discover domains`; enforce it in the caller's gate instead, which every
product already does. [`typescript-ci.yml`](#typescript-ciyml) takes the same input.

### One test job for a small suite

Since 3.128.0 (PLAT-711), `test-groups: single` runs the whole suite in one job:

```yaml
    with:
      test-groups: single
```

Each test job pays a runner start, a checkout, a uv install and the CodeArtifact login
before its first test, so a suite that runs in a minute or two loses more to a job per
domain than it gains from running them side by side. With `single`, `Discover domains`
still walks the test tree and still enforces the `entrypoints` guard, then plans no domain
jobs and one `Tests (all)` job that runs pytest over the whole `test-root`, domain
directories included. Coverage, durations and the `all-checks-passed` gate read its
`coverage-all` and `pytest-all` files the same way they read any shard's.

`single` fails the run in the first step of `Discover domains` when combined with
`pytest-shards`, `domains-filter`, `affected-domains` or `run-shared: false`, since each
would split or narrow a run that is meant to be the whole suite in one job. The default,
`domains`, keeps the matrix every caller already has. Job names change from
`Tests (<domain>)` and `Tests (shared)` to `Tests (all)`; no ruleset requires them.

### Sharding a slow group

A domain or the `shared` group whose job sets the PR's critical path can run as several jobs.
List it in `pytest-shards`:

```yaml
    with:
      pytest-shards: '{"integrations": 3, "shared": 2}'
```

`Discover domains` then plans `Tests (integrations 1/3)` through `Tests (integrations 3/3)`
with [`tools/pytest-shards`](../../tools/pytest-shards/pytest_shards.py). Each test file goes to
one shard, heaviest first into the lightest shard, weighed by `pytest-durations-file`. A file
the durations file does not list weighs the mean of the files it does list, and with no file
at all every test file weighs the same. A count above the group's file count is capped.

Every test still runs exactly once. Shards 2 to `n` run their own files. Shard 1 runs the
group root with every other shard's files passed to `--ignore`, so a module pytest collects
through a custom `python_files` pattern still runs, in shard 1. Coverage data and JUnit
reports are named per shard (`coverage-integrations-shard-2.data`), and the coverage gate
combines them like any other shard. Groups not listed keep their `Tests (<group>)` job and
artifact names, so a caller that does not set the input sees no change, and the required
context stays `all-checks-passed`.

Sharding splits by file, so one file can never finish faster than its own duration on one
xdist worker, and with `--dist=loadfile` that is the floor of its shard. Discovery warns when
a file takes longer than its share, `total / (shards x workers)`, and names the file to split.

**Sizing the shards from recorded durations.** Set a target instead of counts:

```yaml
    with:
      pytest-shard-target-seconds: "180"
```

Every group with recorded durations then gets `ceil(seconds / (workers x target))` shards,
capped by `pytest-max-shards` (default 8), the group's file count, and
`pytest-max-total-shards` (default 24) across all running groups, which takes shards from the
group whose shards stay shortest. A small group keeps one job, since every extra job costs a
runner start, a queue wait and an install. A group with no recorded durations falls back to
its `pytest-shards` count, or one job, which is the behaviour without a target. Discovery
warns about any file slower than the target on its own, and writes the plan to its job
summary.

**Pooling small domains.** A target alone still starts one job per domain, and a domain with
20 seconds of tests spends most of its job on setup. Add `pytest-pool-domains: true` and the
selected domains are sized together and run as `Tests (domains <k>/<n>)`, with files of
several domains in one job. Every test still runs exactly once. Files of different domains
then share a pytest process, so a suite whose domains only pass in isolation has to be fixed
first. The pool is capped by `pytest-max-total-shards` and its file count, not by
`pytest-max-shards`. `shared` stays its own group. With one selected domain, or with no
recorded durations to size by, the jobs are the same as without pooling.

**Where the durations come from.** Each shard records per-file seconds from its JUnit
report, and the `Test durations` job merges them over the ones the run planned from and drops
files that no longer exist. Push, schedule and workflow_dispatch runs save the result to the
Actions cache under `pytest-durations-<scope>-<run id>-<attempt>`, `<scope>` being
`working-directory` with every other character turned into `-`. `Discover domains` restores
the newest entry; a pull request can only read its base and default branch entries, so it
never plans from its own or a fork's timings, and no token scope is needed. With no cache
entry it uses the committed `pytest-durations-file`, and with neither every file weighs the
same. Discovery shares the exact durations it planned from with the shards as the
`pytest-shard-durations-<scope>` artifact, so plan and selection always agree. A caller whose
CI runs only on `pull_request` records nothing: add a `push` trigger on `staging` or the
default branch.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `python-version` | string | `3.13` | Python uv provisions for the project environment. |
| `working-directory` | string | `backend` | Directory holding `pyproject.toml` and `uv.lock`. |
| `install-command` | string | `uv sync --locked` | Run in `working-directory`. Keep it frozen to `uv.lock`: internal packages such as `webbpulse` are bumped in a PR, never re-locked in CI. |
| `ruff-target` | string | `.` | Paths for ruff. Empty skips both ruff steps. |
| `lint-commands` | string | `""` | Extra lint commands, one per line. Every line runs, each in its own shell, so a `cd` or `export` does not reach the next line; the step fails when any line failed. Before 3.199.0 the first failing line stopped the rest. |
| `typecheck-command` | string | `""` | Empty skips the type check job. |
| `security-commands` | string | `""` | Security scans, one per line, run like `lint-commands`. Empty skips the job. |
| `pytest-args` | string | `""` | Appended to every pytest run, after its own `--tb=short`. **Not for paths.** |
| `pytest-workers` | string | `auto` | Value for xdist `-n`. Empty omits `-n` for a suite that is not xdist safe. |
| `pytest-shards` | string | `""` | JSON object of group names (a domain, or `shared`) to shard counts from 1 to 32, such as `{"integrations": 3, "shared": 2}`. See [Sharding a slow group](#sharding-a-slow-group). Empty keeps one job per group. Since 3.118.0 (PLAT-706). |
| `pytest-durations-file` | string | `.test_durations` | Per-file seconds the shards balance by when the Actions cache holds none, relative to `working-directory`. Since 3.118.0 (PLAT-706). |
| `pytest-shard-target-seconds` | string | `""` | Seconds of test time per worker one shard should take, such as `180`. Sizes every group with recorded durations. See [Sharding a slow group](#sharding-a-slow-group). Empty keeps the `pytest-shards` counts. Since 3.151.0 (PLAT-875). |
| `pytest-max-shards` | string | `8` | Most shards the target gives one group, 1 to 32. Since 3.151.0 (PLAT-875). |
| `pytest-max-total-shards` | string | `24` | Most shards the target gives all running groups together; `0` is no limit. Since 3.151.0 (PLAT-875). |
| `pytest-pool-domains` | boolean | `false` | True sizes the selected domains together, so short domains share a job. Needs `pytest-shard-target-seconds`. See [Sharding a slow group](#sharding-a-slow-group). Since 3.197.0 (PLAT-1130). |
| `combine-static-checks` | boolean | `false` | True runs `typecheck-command` and `security-commands` as steps of the `Lint` job. Each step runs even when an earlier one fails, and any failure fails the job. `required-when-changed` must then name `lint`, not `typecheck` or `security`. Since 3.197.0 (PLAT-1130). |
| `run-tests` | boolean | `true` | False runs only the static checks, such as on a draft pull request. This workflow's own `all-checks-passed` then fails, so it never reports a pass; a caller with `summary-job: false` must make its own gate fail. Since 3.197.0 (PLAT-1130). |
| `coverage-source` | string | `app` | Package measured by coverage. |
| `coverage_min_lines` | string | `""` | Minimum combined line coverage, 0 to 100. At or above passes, below fails. Empty turns the gate off. Since 3.60.0. |
| `coverage_min_branches` | string | `""` | Minimum combined branch coverage, 0 to 100. Setting it adds `--cov-branch` to every shard. Empty turns the gate off. Since 3.60.0. |
| `property_tests` / `property_tests_profile` / `property_tests_seed` | boolean / string / string | `false` / `""` / `""` | Runs the Hypothesis property tests (marked `property`; `hypothesis` must be a dev dependency) in a `Property tests` job. Profile `ci` runs 200 examples seeded from the commit, `deep` 5000 seeded from the run id; empty picks `deep` on `schedule` and `ci` otherwise. A seed replays a logged failure. Since 3.61.0. |
| `tooling-ref` | string | `""` | Ref of `WebbPulse/.github` whose [`actions/python-ci-setup`](#actionspython-ci-setup-and-actionstypescript-ci-setup) installs the project, whose [`tools/coverage-gate`](../../tools/coverage-gate/coverage_gate.py) the coverage gate runs, with coverage.py installed from its hashed `requirements.txt`, and whose `actions/all-needs-passed` runs as the body of the `all-checks-passed` job. Empty uses the commit this workflow was called at (`job.workflow_sha`); see [Check tooling follows the pinned commit](#check-tooling-follows-the-pinned-commit). Ignored on `WebbPulse/.github`, which uses the commit under test. |
| `required-when-changed` | string | `""` | Passed to [`actions/all-needs-passed`](#a-skipped-job-on-a-changed-area-fails). Lines of `job: area` naming this workflow's jobs (`lint`, `typecheck`, `security`, `domain-tests`, `shared-tests`, `coverage-gate`, `property-tests`); a listed job skipped while its area changed fails `all-checks-passed`. Empty lets every skipped job pass, as before. Since 3.68.0 (PLAT-392). |
| `changed-areas` | string | `""` | The caller's path-filter outputs as a JSON object, `${{ toJSON(needs.changes.outputs) }}`, that `required-when-changed` reads. Required when `required-when-changed` is set: without it the gate fails. Since 3.68.0 (PLAT-392). |
| `test-env-json` | string | `{}` | Env vars exported before pytest. Not for secrets: inputs appear in the log. |
| `domains-filter` | string | `""` | JSON array intersected with the discovered domains. `[]` means no domain shards. Empty means no filtering. |
| `run-shared` | boolean | `true` | False skips the `shared` shard. |
| `test-groups` | string | `domains` | `domains` runs one `Tests (<domain>)` job per domain plus `Tests (shared)`. `single` runs the whole test root in one `Tests (all)` job. See [One test job for a small suite](#one-test-job-for-a-small-suite). Since 3.128.0 (PLAT-711). |
| `affected-domains` | boolean | `false` | True has the `Discover domains` job run [`actions/affected-domains`](#actionsaffected-domains) itself and use its result as `domains-filter` and `run-shared`, so the caller needs no separate `affected` job. Leave `domains-filter` empty with it. See [Folding the affected job into discover](#folding-the-affected-job-into-discover). Since 3.127.0 (PLAT-709). |
| `summary-job` | boolean | `true` | False skips this workflow's own `all-checks-passed` job. See [One summary job per caller](#one-summary-job-per-caller). Cannot be combined with `required-when-changed`. Since 3.127.0 (PLAT-709). |
| `runs-on` | string | `ubuntu-latest` | Runner label. |
| `codeartifact-domain` | string | `""` | Non empty enables the CodeArtifact auth step. |
| `codeartifact-index` | string | `codeartifact` | Name of the `[[tool.uv.index]]` entry the token authenticates. |
| `aws-region` | string | `""` | Region for the CodeArtifact token. Empty means `us-west-2`, where the domain lives. |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | no | Role that reads CodeArtifact. Empty reads `vars.CI_AWS_ROLE_ARN`, then the org variable `vars.CODEARTIFACT_READ_ROLE_ARN`. See [CodeArtifact role fallback](#codeartifact-role-fallback). |
| `codeartifact-domain-owner` | no | Account id owning the domain. Empty reads `vars.CODEARTIFACT_DOMAIN_OWNER`, then the account of `vars.CODEARTIFACT_READ_ROLE_ARN`. |

Outputs: none.

### CodeArtifact role fallback

When `codeartifact-domain` is set, each job that installs resolves the role it assumes for the
CodeArtifact token in this order: the `role-to-assume` secret, the caller's
`vars.CI_AWS_ROLE_ARN`, then the org variable `vars.CODEARTIFACT_READ_ROLE_ARN`. That org role
lives in the Artifacts account and can only read packages, so a new product's backend lints,
type checks, tests and builds on its first PR, before its staging workspace has created a
product CI role. The domain owner resolves from the `codeartifact-domain-owner` secret,
`vars.CODEARTIFACT_DOMAIN_OWNER`, then the account id in `vars.CODEARTIFACT_READ_ROLE_ARN`.
When none of them is set the job fails with an `::error::` naming the variable to set; it is
never skipped. Callers should not gate their CI job on `vars.CI_AWS_ROLE_ARN`; keep that
condition only on jobs that need the product account itself.

### The `codeartifact` index name

`codeartifact-index` must match the `name` of the `[[tool.uv.index]]` entry in the caller's
`pyproject.toml`. The workflow upper-cases it and replaces every non-alphanumeric character
with an underscore to build the variable names, so the conventional `codeartifact` becomes
`UV_INDEX_CODEARTIFACT_USERNAME` and `UV_INDEX_CODEARTIFACT_PASSWORD`:

```toml
[[tool.uv.index]]
name = "codeartifact"
url = "https://<domain>-<owner>.d.codeartifact.<region>.amazonaws.com/pypi/<repository>/"
explicit = true

[tool.uv.sources]
webbpulse = { index = "codeartifact" }
```

`explicit = true` plus the `tool.uv.sources` binding means the private package can only ever
be satisfied from CodeArtifact, never from PyPI.

Coverage is collected per job and uploaded as an artifact per domain. It is **not** gated per
domain: a domain job sees only its own tests, so any per-job threshold would measure the wrong
thing. The `shared` job writes the coverage summary, labelled as the floor it is.

```yaml
jobs:
  backend-ci:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/python-ci.yml@v3
    with:
      working-directory: backend
      coverage-source: app
      typecheck-command: pyright
      codeartifact-domain: webbpulse
      aws-region: us-west-2
      security-commands: |
        bandit -r app -ll
        uv export --frozen --no-dev --no-emit-project --no-hashes -o /tmp/requirements-audit.txt && pip-audit --no-deps -r /tmp/requirements-audit.txt
    secrets:
      role-to-assume: ${{ secrets.AWS_CI_ROLE_ARN }}
      codeartifact-domain-owner: ${{ secrets.CODEARTIFACT_DOMAIN_OWNER }}
```

The default `uv sync --locked` installs exactly what `uv.lock` pins. Internal packages
(`webbpulse`, `@webbpulse/*`) are bumped in a pull request that updates the lockfile, so CI,
deploys and production all run the version that pull request tested. No shared workflow
re-locks or floats a package at run time.

---

## `typescript-ci.yml`

Node setup with the package manager cache, install, lint, format check, typecheck,
unit tests, and build. Each check runs even when an earlier one fails; see
[Every failure in one run](#every-failure-in-one-run). An optional CodeArtifact npm login runs before the install.
A second `playwright` job runs only when `run-playwright` is true, runs the same
CodeArtifact npm login before its own install, and uploads the report and test results as an artifact named per caller. Every job installs through one composite action, [`actions/typescript-ci-setup`](#actionspython-ci-setup-and-actionstypescript-ci-setup), checked out at `tooling-ref`; since 3.126.0 (PLAT-722). A final `all-checks-passed` job gates both, and is the context
a branch ruleset requires. See [Merging: auto-merge on green](#merging-auto-merge-on-green).

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `node-version` | string | `22` | |
| `working-directory` | string | `frontend` | |
| `package-manager` | string | `npm` | `npm` or `pnpm`. Picks the cache and lockfile. `pnpm` runs `corepack enable` before setup-node, so the caller's `package.json` must pin pnpm in `packageManager` with its `+sha512.` hash. |
| `cache-dependency-path` | string | `""` | Lockfile path for the setup-node cache, from the repository root. Empty derives `<working-directory>/package-lock.json`. See [Workspaces monorepos](#workspaces-monorepos). |
| `install-command` | string | `""` | Empty means `npm ci` or `pnpm install --frozen-lockfile`. |
| `lint-command` | string | `npm run lint` | Empty skips the step. |
| `format-check-command` | string | `""` | Empty skips the step. |
| `typecheck-command` | string | `npm run type-check` | Empty skips the step. |
| `test-command` | string | `npm test -- --run --coverage` | Empty skips the step. |
| `coverage_min_lines` / `coverage_min_branches` | string | `""` | Minimum Vitest v8 line and branch coverage, 0 to 100, checked after the unit tests from `coverage/coverage-summary.json` (the `json-summary` reporter) or else `coverage/coverage-final.json` (the default `json` reporter) under `working-directory`. Writes a job summary table; at or above passes, below fails. Empty turns the gate off. Since 3.60.0. |
| `vitest-shards` | number | `1` | Parallel jobs for `test-command`, 1 to 8. 1 runs the unit tests in the main job as before. Above 1, the main job keeps every other check and its name, while `Unit tests (shard i of n)` jobs run `test-command` with `--shard=i/n`, the default and blob reporters and the four global coverage thresholds zeroed, and a `Unit test report` job runs `vitest --merge-reports` with the coverage flags of `test-command`, so the merged coverage is written where a single run writes it, `vitest.config` thresholds apply to the whole suite, and the `coverage_min_*` gate runs on it. Needs Vitest 2.1 or later installed under `working-directory` or a parent up to the workspace root. An `npm` command without `--` gets one appended so the flags reach Vitest. See [Sharded tests](#sharded-tests). Since 3.121.0 (PLAT-707). |
| `vitest-shard-target-seconds` | string | `""` | Seconds each Vitest shard should take; sizes and balances the shards from recorded per-file durations instead of the fixed `vitest-shards` count. A `Plan the unit test shards` job restores the durations from the Actions cache and plans `ceil(total / target)` shards, clamped to 1, `vitest-max-shards` and the file count, filling them slowest file first. With no durations recorded yet, `vitest-shards` and `--shard=i/n` are used. The unit tests always run in shard jobs, and the report job records the measured durations, saved to the cache only on `push`, `schedule` and `workflow_dispatch` runs. A file slower than the target is warned about. Empty, the default, is off. See [Sharded tests](#sharded-tests). Since 3.153.0 (PLAT-875). |
| `vitest-max-shards` | string | `"8"` | The most shards `vitest-shard-target-seconds` may plan, 1 to 8. Since 3.153.0 (PLAT-875). |
| `property_tests` / `property_tests_command` / `property_tests_profile` / `property_tests_seed` | boolean / string / string / string | `false` / `npx vitest run --testNamePattern @property` / `""` / `""` | Runs `property_tests_command` in a `Property tests` job with `WEBBPULSE_PROPERTY_EXAMPLES` and `WEBBPULSE_PROPERTY_SEED` set; pass them to `fc.configureGlobal({ numRuns, seed })` in the Vitest setup file. Profiles and seeds as in python-ci. Since 3.61.0. |
| `build-command` | string | `npm run build` | Empty skips the step. |
| `audit-level` | string | `""` | `low`, `moderate`, `high` or `critical`: runs `npm audit --audit-level=<level>` (or `pnpm audit`) after the install. Empty skips the audit. A registry outage (a 5xx from the audit endpoint, a 400 from the retired `audits/quick` fallback that npm calls when the bulk advisory endpoint fails, or `ENOTFOUND`, `ETIMEDOUT`, `ECONNRESET`, `ECONNREFUSED`, `EAI_AGAIN`) with no audit report is tried up to 4 times, backing off 10, 20 and 40 seconds, then the step warns and passes. Findings at or above the level, and any other failure, still fail. The install steps set `NPM_CONFIG_AUDIT=false` and `NPM_CONFIG_FUND=false`, so `npm ci`, `pnpm install` and any `install-command` override never make their own implicit audit call; this step is the only audit. |
| `circular-imports-path` | string | `""` | Path under `working-directory`, for example `src/`, checked with `madge --circular --extensions ts,tsx`. madge 8.0.0 and its whole dependency tree are installed with `npm ci` from the hashed lockfile in [`tools/madge`](../../tools/madge/package-lock.json) of this repository at `tooling-ref`, outside the caller's tree. Empty skips the check. |
| `bundle-budget-config` | string | `bundle-budget.json` | Bundle budget file under `working-directory`. When it exists, a step after the build runs `webbpulse-bundle-budget --config <file> --dist <bundle-budget-dist> --summary` from `@webbpulse/bundle-budget` (PLAT-604), found in `node_modules/.bin` of `working-directory` or any parent up to the workspace root. No file skips the step, so no existing caller changes. See [Frontend budgets](#frontend-budgets). Since 3.98.0 (PLAT-606). |
| `bundle-budget-dist` | string | `dist` | Build output under `working-directory` holding the plugin's `.bundle-budget/manifest.json`. Since 3.98.0. |
| `enforce-bundle-budget` | boolean | `false` | Deprecated since 3.103.0 (PLAT-623): accepted, has no effect, and prints a notice. A bundle breach (CLI exit 1) is always a warning. Exit 2, a broken budget file or a missing manifest, and a missing CLI always fail. Since 3.98.0. |
| `run-playwright` | boolean | `false` | Enables the end to end job. |
| `playwright-command` | string | `npx playwright test` | |
| `playwright-shards` | number | `1` | Parallel jobs for `playwright-command`, 1 to 8. 1 keeps the single `Playwright end to end tests` job. Above 1, `Playwright end to end tests (shard i of n)` jobs run `playwright-command` with `--shard=i/n --reporter=list,blob`, each uploading its own `test-results/` as `<report name>-shard-<i>`, and a `Playwright report` job runs `playwright merge-reports --reporter=html` and uploads the one report under the usual report name. See [Sharded tests](#sharded-tests). Since 3.121.0 (PLAT-707). |
| `playwright-browsers` | string | `chromium` | Passed to `playwright install`. |
| `playwright-uv-project` | string | `""` | Directory, from the repository root, of a Python project the end to end server runs from. When set, the `playwright` job installs the uv the shared Python CI pins (setup-uv at the same commit and version), runs `uv sync --locked` there before the browsers install, and leaves `uv` on `PATH` for the Playwright command or its `webServer`. Empty installs no Python. Since 3.72.0 (PLAT-464). |
| `playwright-python-version` | string | `""` | Python version uv provisions for `playwright-uv-project`. Empty lets uv choose from the project's `.python-version` or `requires-python`. Since 3.72.0 (PLAT-464). |
| `playwright-report-name` | string | `""` | Artifact name for the `playwright` job's upload of `playwright-report/` and `test-results/` (traces from `trace: 'retain-on-failure'`) under `working-directory`. Empty derives `playwright-report-<working-directory>`, with every run of characters outside letters, digits, `.`, `-` and `_` turned into one `-` (`frontend/dashboard` uploads `playwright-report-frontend-dashboard`), so two calls from different directories in one run never collide. Set it when one caller runs the job more than once from the same directory, as in a matrix. Since 3.88.0 (PLAT-407); before, every call uploaded `playwright-report/` alone as `playwright-report`. |
| `build-env-json` | string | `{}` | JSON object of build variables, for example `VITE_` values. |
| `runs-on` | string | `ubuntu-24.04` | Pinned because Playwright's `install --with-deps` cannot resolve its font packages on the ubuntu-26.04 image that `ubuntu-latest` serves. Since 3.46.0. |
| `codeartifact-domain` / `codeartifact-repository` / `aws-region` | string | `""` | Same gating as `python-ci.yml`. |
| `codeartifact-namespace` | string | `"@webbpulse"` | npm scope to bind. Must start with `@`; the workflow fails when `codeartifact-domain` is set and this is empty or unscoped. See [Scope the npm login](#scope-the-npm-login). |
| `summary-job` | boolean | `true` | False skips this workflow's own `all-checks-passed` job, for a caller whose own `all-checks-passed` needs the call job. See [One summary job per caller](#one-summary-job-per-caller). Since 3.127.0 (PLAT-709). |
| `affected-tests` | string | `"off"` | `report` selects the unit and local end to end tests a pull request can affect and adds an `Affected test report` job that compares the selection with the full run. The full suites still run and gate. Any other value than `off` or `report` fails the main job. See [Affected test selection](#affected-test-selection). Since 3.154.0 (PLAT-876). |
| `affected-tests-base` | string | `""` | Commit the selection diffs against. Empty uses the first parent of the pull request merge commit. Since 3.154.0 (PLAT-876). |
| `affected-run-all-paths` | string | `""` | Newline-separated globs, from the repository root, whose change selects every test, on top of the built-in ones. Since 3.154.0 (PLAT-876). |
| `e2e-test-map` | string | `""` | JSON object from changed-path globs, from the repository root, to Playwright spec paths or globs, from `working-directory`. `[]` marks paths with no end to end tests; an unmapped change selects every test. Since 3.154.0 (PLAT-876). |
| `e2e-smoke-tests` | string | `""` | Newline-separated Playwright spec paths or globs, from `working-directory`, that every end to end selection includes. Since 3.154.0 (PLAT-876). |
| `tooling-ref` | string | `""` | Ref of `WebbPulse/.github` whose [`actions/typescript-ci-setup`](#actionspython-ci-setup-and-actionstypescript-ci-setup) installs the project in every job, whose `tools/madge` lockfile the circular-imports check installs from, whose `tools/coverage-gate` checks the coverage thresholds, whose `tools/test-shards` builds the sharded Vitest and Playwright commands, whose `tools/affected-tests` selects and reports the affected tests, and whose `actions/all-needs-passed` runs as the body of the `all-checks-passed` job. Empty uses the commit this workflow was called at (`job.workflow_sha`), so the checker always matches the ref the caller pins in `uses:`; see [Check tooling follows the pinned commit](#check-tooling-follows-the-pinned-commit). Set it only to override that commit. Ignored on `WebbPulse/.github`, which uses the commit under test. |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | no | Role that reads CodeArtifact. Same fallback as `python-ci.yml`. |
| `codeartifact-domain-owner` | no | Account id owning the domain. Same fallback as `python-ci.yml`. |

### Sharded tests

`vitest-shards` and `playwright-shards` split the slowest steps of a frontend's CI
across parallel jobs on the same standard runners. Both default to 1, so a caller
that does not set them runs exactly as before. Each shard job repeats the checkout,
CodeArtifact login and install, which costs 30 to 40 seconds, so sharding pays off
once a suite runs for more than about two minutes; 3 is the recommended value.

Shards never skip a test: Vitest and Playwright split the test files between them,
and a failed shard fails `all-checks-passed`. The Playwright report job runs even
when a shard fails, so the merged report shows the failures. A Vitest shard cannot pass a
whole-suite coverage threshold on its own, so shards zero the thresholds and the
report job enforces them, and the `coverage_min_*` gate, on the merged coverage.

With `vitest-shard-target-seconds`, the Vitest shard count follows the suite instead
of a fixed number. The report job reads each file's time out of the shard blob
reports and keeps it in the Actions cache, keyed by working directory; pull request
runs only restore it, so a pull request cannot change the plan of `staging` or `main`.
The plan job uploads the exact file assignment it made, and every shard and the
report job read that artifact, so the matrix and the shards cannot disagree. Shard 1
runs the whole suite minus every other shard's files, so a new file runs exactly once,
there; the other shards run their own files by path. Files whose names hold shell
glob characters, such as `[id].test.ts`, always go to shard 1. Because Vitest matches
path filters as substrings, a new file whose path contains a planned file's path also
runs in that file's shard until its own time is recorded; the report job warns when a
file ran twice.

```yaml
    with:
      test-command: npm run test:run -- --coverage
      vitest-shards: 3
      vitest-shard-target-seconds: "60"
```

`all-checks-passed` waits on the shard and report jobs. Existing required check names
do not change; the shard and report jobs add new check names, which a ruleset does
not need to require because `all-checks-passed` covers them.

```yaml
    with:
      test-command: npm run test:run -- --coverage
      vitest-shards: 3
      run-playwright: true
      playwright-shards: 3
```

### Affected test selection

`affected-tests: report` measures whether running only the tests a pull request can
affect would be safe, before anything relies on it (PLAT-876). It is report-only: the
full unit and end to end suites still run on every pull request and every push, and
still gate `all-checks-passed`; coverage thresholds stay on the full run. Off, the
default, changes nothing.

On a pull request the main job diffs the merge commit against its first parent
(checked out with `fetch-depth: 2`). A change to a package manifest, lockfile,
`.npmrc`, Node version file, Vite, Vitest, TypeScript, Babel or Playwright config,
shared test setup file, env file, `.github/workflows/**`, `.github/actions/**` or an
`affected-run-all-paths` glob selects every test. Otherwise the unit tests are what
`vitest list --changed <base> --filesOnly` lists, which follows the import graph from
the changed files, and a deleted or renamed file inside `working-directory` selects
every unit test. The end to end tests are `e2e-smoke-tests` plus every spec
`e2e-test-map` maps a changed path to; a changed path no key matches selects every
spec. Pushes, schedules and dispatches report "full suite by policy".

The full run's unit tests write a Vitest blob report (the single-job command gets
`--reporter=default --reporter=blob`, and failed shards upload theirs too), and the
Playwright jobs write a JSON report (`--reporter=list,html,json`, or `list,blob,json` in
a shard). These flags replace the reporters in the caller's configs. The
`Affected test report` job reads them and writes a table to the job summary and
`affected-tests-report-<dir>` as an artifact. Its verdicts: *caught every failure*
when each failing file is in the selection or everything was selected; *MISSED a
failure*, with a warning naming the files; *cannot tell* when a narrowed selection
meets a failure no file carries, such as a coverage threshold, a crash or a
Playwright global error; *no failures to catch*; *no selection*. Every step in it is
`continue-on-error`, it has `contents: read` only, and `all-checks-passed` does not
need it, so it never gates.

```yaml
    with:
      working-directory: frontend
      affected-tests: report
      e2e-test-map: >-
        {"frontend/src/routes/billing/**": ["e2e/billing*.spec.ts"],
        "frontend/src/**": ["e2e/app/**"],
        "docs/**": []}
      e2e-smoke-tests: |
        e2e/home.spec.ts
```

### Frontend budgets

Two performance gates come with the shared CI, each off until a repository adds its budget
file (PLAT-606, STUP-1009). Since 3.103.0 (PLAT-623) they fail only on what users
experience: the median time until a page is ready, its LCP, and its INP where it can be
measured. Request count, waterfall depth and bundle bytes are proxies: they are reported in
the job summary next to their ceilings and never fail a check.

**Bundle size** (`typescript-ci.yml`), report-only. The caller adds `@webbpulse/bundle-budget`
as a devDependency, `bundleBudgetPlugin()` to its Vite config, and `bundle-budget.json` next
to `package.json`. The file's schema belongs to the package: `initial` (the entry chunk and
its static imports, brotli), `perChunk`, `total` and optional per-route globs, with byte
strings such as `"180 kB"`. The CLI writes bytes against budget to the job summary. Its exit
1, a breach, is a warning and never fails the job. Exit 2, a bad config or missing manifest,
and a budget file without the CLI installed still fail. `enforce-bundle-budget` is
deprecated: it is accepted, has no effect, and prints a notice when set.

**Page load** (`e2e.yml` and `e2e-local.yml`). The caller adds `page-budget.json` to the e2e
`working-directory`:

```json
{
  "runs": 5,
  "pages": {
    "home": {"max_ready_ms": 2500, "max_lcp_ms": 3000, "max_requests": 32, "max_depth": 7},
    "board": {"max_ready_ms": 3500, "max_lcp_ms": 4000, "max_inp_ms": 200}
  }
}
```

| Key | Gated | Meaning |
|---|---|---|
| `runs` | - | How many times the suite measures each page. Optional positive integer, default 5. Exported to the suite as `PERF_RUNS`. |
| `max_ready_ms` | yes | Ceiling on the median time until the page is ready, in milliseconds. |
| `max_lcp_ms` | yes | Ceiling on the median largest contentful paint, in milliseconds. |
| `max_inp_ms` | yes | Ceiling on the median interaction to next paint, in milliseconds. Optional. |
| `max_requests` | no | Request count ceiling, shown next to the median and never enforced. |
| `max_depth` | no | Waterfall depth ceiling, shown next to the median and never enforced. |
| `cpu_benchmark_target_ms` | - | Top level, optional positive number, read by the webbpulse-python harness and ignored by the gate. When set, the harness calibrates the DevTools CPU throttling rate on each navigation to this target divided by the browser's measured benchmark time (clamped) instead of the fixed 4x, so timings do not swing with the runner's CPU speed. Since 3.146.0 (STUP-1184). |

Every threshold is an optional positive integer, set from the page's staging baseline under
the throttle profile below. Each product sets its own. Keys the gate does not read are
ignored. A `runs` that is not a positive integer, a threshold that is not, or a page that is
not an object fails the step even while warn-only.

Every caller either has the file or says why not. A missing or unreadable file, or an empty
`page-budget-config`, prints an `::error` annotation and a job-summary line saying the gate did
not run; with `require-page-budget: true` it fails the job. A caller with no pages to load,
such as an API-only suite, passes `page-budget-opt-out-reason` instead, and the step skips the
gate with a notice quoting it. `require-page-budget` defaults to `false` until every product
caller has a budget file or an opt-out, then flips to `true` (PLAT-701).

When the file exists the workflow exports `PERF_RESULTS_PATH` (kept if the caller already
sets it) and `PERF_RUNS` before the suite. The suite helper, `webbpulse.e2e.page_budget` in
webbpulse-python (PLAT-595, PLAT-624), measures each page `runs` times and appends one JSON
line per page per run:

```json
{"page": "home", "run": 1, "ready_ms": 1834.5, "lcp_ms": 1910.2, "inp_ms": null, "request_count": 28, "waterfall_depth": 6, "network": "slow4g"}
```

| Field | Type | Meaning |
|---|---|---|
| `page` | string | The page's name, matching a key of `pages`. Required. |
| `run` | integer | The run's number, from 1. |
| `ready_ms` | number or null | Milliseconds until the page was ready. |
| `lcp_ms` | number or null | Largest contentful paint in milliseconds; null when the page had no LCP sample. |
| `inp_ms` | number or null | Interaction to next paint in milliseconds; null when not measured, which is every run today. |
| `request_count` | integer | Requests the page made. Required. |
| `waterfall_depth` | integer | Longest chain of dependent requests. Required. |
| `network` | string | The throttle profile, `slow4g` or `none`. Shown in the summary. |
| `cpu_benchmark_ms` | number or null | The browser's unthrottled fixed-workload benchmark time, measured right before the navigation. Optional; its median is reported and never gated. Since 3.146.0 (STUP-1184). |
| `cpu_rate` | number or null | The DevTools CPU throttling rate applied to the navigation. Optional; its median is reported and never gated. Since 3.146.0 (STUP-1184). |

Other fields the helper adds (`browser`, `duplicates`, `fan_outs`, `last_api_response_ms`,
`critical_path`, `server_wait_ms`, `critical_wait_ms` and caller extras) are ignored. A line
that is not JSON, has no page, or has a mistyped field fails the step even while warn-only.

After the suite, even a failed one, the gate takes the median of each metric per page over
every run, leaving out null samples, and writes one table row per page to the job summary:
runs, network, then `median / threshold` for ready, LCP, INP, requests and depth, and a
result. A second table, "Spread over the runs", follows it with each page's run count, ready and
LCP as `min / p50 / p90 / max` (p90 is the inclusive 90th percentile, the single reading for one
run), and the medians of `cpu_benchmark_ms` and `cpu_rate`, a dash when absent. The spread is
reported only (since 3.146.0, STUP-1184). A page fails the gate when:

- a timing median is over its threshold;
- the page has a timing threshold and was not measured at all, so deleting its test cannot
  pass the gate;
- the page has a timing threshold and was measured in fewer than `runs` runs.

A timing threshold whose metric was null in every run is reported as not measured and does
not fail. A page with only count ceilings is report-only, and a measured page with no budget
is listed only. Counts over their ceilings print a notice and never fail. With
`enforce-page-budget: true` a failing page fails the job and so the `e2e` check; otherwise it
is a warning. Enforcing timing on results measured with `network: none` prints a warning,
because an unthrottled run measures the runner rather than a user. In `e2e-local.yml` the
gate's failure counts as a suite failure, so it blocks only with `fail-on-suite-failure:
true`; most products enforce on `e2e.yml` only.

**Throttle profile.** The helper applies it, not this workflow, and `slow4g` is the default
for `E2E_PERF_NETWORK`. The only other accepted value is `none`.

| Profile | Latency | Download | Upload | CPU |
|---|---|---|---|---|
| `slow4g` | 150 ms | 1638.4 kbps (1.6 Mbps) | 750 kbps | 4x slowdown |
| `none` | unthrottled | unthrottled | unthrottled | unthrottled |

Throughputs convert to bytes per second as kbps × 1024 / 8 for the Chrome DevTools
Protocol; the CPU slowdown is applied through CDP as well. The helper itself never fails on a
measurement; this gate is the only enforcer.

**Migrating from 3.98.0.** A count-only `page-budget.json` keeps working unchanged and becomes
report-only: its ceilings show in the summary and never fail, even with
`enforce-page-budget: true`. To gate again:

1. Bump the webbpulse-python helper to the release that writes the format above (PLAT-624).
2. Run the suite on staging under `slow4g` and read each page's medians from the job summary.
3. Add `max_ready_ms` and `max_lcp_ms` (and `max_inp_ms` once INP is measured) a margin
   above those medians, and set `runs` if 5 is not right for the suite's runtime.
4. Keep `max_requests` and `max_depth` if their numbers are useful to read; they no longer
   gate.
5. Drop `enforce-bundle-budget` from the `typescript-ci.yml` call; it does nothing.

### Scope the npm login

`aws codeartifact login --tool npm` without `--namespace` rewrites the runner's default
npm registry, so every `npm ci` pulls the entire public registry through CodeArtifact and
bills it as CodeArtifact data transfer and requests. `codeartifact-namespace` binds a single
scope instead, so only that scope resolves from CodeArtifact and everything else goes
straight to npmjs.org.

It defaults to `@webbpulse`, the scope for the shared packages, and the workflow fails
before the login when `codeartifact-domain` is set and the namespace is empty or does not
start with `@`. A caller with a different scope passes it; no caller can turn the binding
off. The same input and the same rule exist on `spa-deploy.yml` and `e2e-local.yml`.

Outputs: none.

```yaml
jobs:
  frontend-ci:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/typescript-ci.yml@v3
    with:
      working-directory: frontend
      node-version: "22"
      audit-level: moderate
      circular-imports-path: src/
      run-playwright: true
```

---

## `container-image.yml`

Builds one domain image with buildx for a single platform, logs in to ECR through
OIDC, pushes the immutable tag `sha-<full git sha>` (or
`sha-<full git sha>-<image-tag-suffix>`), and returns the digest and the
digest pinned image URI so a deploy job can pin the exact artifact. Optionally mints
a CodeArtifact token for the build, logs in to a second account's registry so a
cross account base image can be pulled, skips a build whose tag already exists, and
writes each build's digest to its own artifact so a matrix of calls can be collected.

**The deployed commit.** Since PLAT-737 every build gets `DEPLOY_COMMIT_SHA=<github.sha>`
as a build argument, ahead of the caller's `build-args`, so a caller's own value wins. It
reaches the running container only through `ARG DEPLOY_COMMIT_SHA` and
`ENV DEPLOY_COMMIT_SHA=$DEPLOY_COMMIT_SHA` in the final stage; put them late, after the
dependency layers, because a changed argument invalidates every layer below it. See
[The deployed commit in the image](#the-deployed-commit-in-the-image).

**Why `provenance: false`.** When buildx attaches provenance or SBOM attestations it
publishes an OCI image index (a manifest list) rather than a single image manifest.
The [Lambda container image
requirements](https://docs.aws.amazon.com/lambda/latest/dg/images-create.html) state:
"Lambda provides multi-architecture base images. However, the image you build for
your function must target only one of the architectures. Lambda does not support
functions that use multi-architecture container images." A function pointed at an
index fails. Lambda accepts Docker image manifest V2 schema 2 and OCI specification
v1.0.0 and up, which is what a single platform build without attestations produces.
The workflow also asserts the pushed manifest media type is not an index, so a bad
build fails here rather than at deploy time.

**Why the CodeArtifact token is a BuildKit secret, not a build argument.** A build
argument is recorded in `docker history` and readable by anyone who can pull the
image. The token is minted after the credentials step, masked with `::add-mask::`,
exported to the job environment, and handed to `docker/build-push-action` through
`secret-envs`, which names the variable rather than carrying the value. The
Dockerfile reads it with `RUN --mount=type=secret,id=codeartifact_token`. The
mount id is the `codeartifact-secret-id` input, defaulting to `codeartifact_token`.
The input names match `python-ci.yml` so the two workflows are configured the same
way, with one difference: `codeartifact-domain-owner` is an input here, not a
secret, because it is an account id rather than a credential and a matrix caller
usually already has it in a repository variable.

`codeartifact:GetAuthorizationToken` alone is not enough. The assumed role also
needs `sts:GetServiceBearerToken` conditioned on
`sts:AWSServiceName = codeartifact.amazonaws.com`; without it the call fails with a
denial that names no CodeArtifact action at all.

**Why `additional-ecr-registries` exists, and what it changes.** `amazon-ecr-login`
with no `registries:` authenticates the caller's own account registry and nothing
else, so a `FROM` pointing at a base image in another account fails with a 401 from
a host Docker holds no credential for. That is a missing Docker credential, not a
missing IAM grant, and it does not present as one. Passing account ids here logs in
to those registries as well.

Two consequences are handled inside the workflow. `amazon-ecr-login` takes a comma
delimited list and stops assuming the default registry once a list is given, so the
caller's own account id is prepended automatically and does not need naming. And its
`registry` output is documented as not set when it logs in to more than one
registry, so the workflow resolves the caller's own registry host from
`sts get-caller-identity` plus `aws-region` instead of reading that output. The push
target is unchanged either way: the caller's own account.

**Why `ecr-public-login` exists.** A `FROM` on `public.ecr.aws` with no credential
pulls anonymously, and the anonymous quota is counted per source IP. Shared GitHub
hosted runner IPs exhaust it, and the pull then fails with a 429 `Data limit
exceeded`. With `ecr-public-login: true` the workflow runs
`aws ecr-public get-login-password --region us-east-1` against the assumed role and
pipes it into `docker login public.ecr.aws`, after the ECR login and before any base
image pull or build, so both `skopeo` and BuildKit pull with the account's
authenticated quota. ECR Public authentication only exists in `us-east-1`, whatever
`aws-region` says. The role needs `ecr-public:GetAuthorizationToken` and
`sts:GetServiceBearerToken`, both on `Resource: "*"`:

```json
{
  "Effect": "Allow",
  "Action": ["ecr-public:GetAuthorizationToken", "sts:GetServiceBearerToken"],
  "Resource": "*"
}
```

Left at `false` no login runs and the workflow behaves exactly as before.

**Why the existing tag guard.** ECR repositories in this estate are created with
`IMMUTABLE` tags and the default tag is `sha-<full git sha>`, so re-running a green
commit pushes a tag that already exists. If the rebuild is byte identical ECR treats
the re-tag as a no-op and it succeeds; if anything moved, `PutImage` fails with
`ImageTagAlreadyExistsException` for a reason unrelated to the commit under test.
With `skip-if-tag-exists` left at its default the workflow resolves the tag first
and, when it is already there, skips the build and emits the existing digest as the
outputs, so the rerun is green and still returns a usable URI.

The check uses `aws ecr batch-get-image`, not `describe-images`. A consumer deploy
role typically holds `ecr:BatchGetImage` on its own domain repositories but
`ecr:DescribeImages` only on the shared base image repository, so `describe-images`
would be denied on exactly the repositories this needs to read.

**Why `image-tag-suffix` exists.** The skip is keyed on the tag, and the tag is keyed
on the commit alone, so a rebuild that is meant to change the image without changing
the commit is skipped and the old digest is redeployed. A dependency refresh is the
case that matters: a caller stamps a build argument so the layer that resolves the
newest package rebuilds, but on an already built commit the tag is unchanged and no
build runs at all. Passing a suffix gives that run its own immutable tag, so the
build happens and a new digest is pushed. Left empty the tag and the skip behave
exactly as before. The suffix is validated against `[A-Za-z0-9_.-]+` and the whole
tag against the 128 character ECR limit, so an unusable tag fails at the first step
rather than at `PutImage`.

**Why the base image is served from the Actions cache.** The layer cache
(`cache-from`/`cache-to: type=gha`) caches the layers the build produces, not the
layers it pulls. BuildKit still fetches every `FROM` layer from the registry to
export the final image, so a cross account base image was downloaded from ECR on
every build of every domain, billed as ECR data transfer out.

Before the build, the workflow reads the `ARG BASE_IMAGE=` default out of the
Dockerfile it is about to build, keys an `actions/cache` entry on that reference
plus the platform, and keeps a single platform OCI layout of the base image there.
On a miss it copies the image out of ECR with `skopeo`, which is preinstalled on
`ubuntu-latest` and reuses the `amazon-ecr-login` credentials already in the Docker
config. It then passes `build-contexts: <reference>=oci-layout://<dir>@<manifest
digest>` to `docker/build-push-action`, so BuildKit resolves the `FROM` out of the
local layout. ECR is read once per base digest per repository rather than on every
build.

The `ARG BASE_IMAGE=` line stays the single source of truth, so Dependabot's docker
ecosystem updates continue to drive the base image and no caller repository changes.
The cache path is skipped, and the build behaves exactly as before, when the
Dockerfile has no `ARG BASE_IMAGE=` default, when that default is not pinned by
digest, when `platform` names more than one platform, or when the copy produced no
single platform manifest. The `additional-ecr-registries` login therefore still
matters: it is what makes the cache miss path work.

The restore, copy and save live in [`actions/base-image-cache`](#actionsbase-image-cache)
so the same logic serves both this workflow and the
[`base-image-cache.yml`](#base-image-cacheyml) warm up job. A caller with no warm up
job keeps working unchanged: every matrix leg still restores, and still falls back to
`skopeo` on a miss.

**Why the manifest artifact.** A matrix of reusable workflow calls collapses to one
`needs` entry in the caller whose `outputs` hold whichever leg finished last, and a
job with `uses:` cannot carry `steps:` to capture them itself. With
`upload-manifest-artifact: true` each leg uploads a one file artifact named
`image-<sanitised repository>-<tag>` containing:

```json
{
  "repository": "webbpulse-staging/content",
  "tag": "sha-<full git sha>",
  "digest": "sha256:...",
  "image_uri": "<account>.dkr.ecr.<region>.amazonaws.com/webbpulse-staging/content@sha256:..."
}
```

A downstream job reads all of them with `actions/download-artifact` using
`pattern: image-*` and `merge-multiple: true`, which lands one JSON file per leg in
a single directory, and assembles the `function-image-map` that
`lambda-image-deploy.yml` takes.

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `ecr-repository` | string | required | Repository name only, no registry host. |
| `aws-region` | string | required | |
| `context` | string | `.` | Docker build context. |
| `dockerfile` | string | `Dockerfile` | |
| `platform` | string | `linux/arm64` | Exactly one platform. |
| `build-args` | string | `""` | Newline separated build arguments. |
| `codeartifact-domain` | string | `""` | Empty skips minting a token. |
| `codeartifact-domain-owner` | string | `""` | Account id owning the domain. Required when `codeartifact-domain` is set. |
| `codeartifact-repository` | string | `""` | Required when `codeartifact-domain` is set. |
| `codeartifact-secret-id` | string | `codeartifact_token` | BuildKit secret id the Dockerfile mounts. |
| `additional-ecr-registries` | string | `""` | Comma or newline separated account ids. The caller's own is always included. |
| `ecr-public-login` | boolean | `false` | Log in to `public.ecr.aws` with the assumed role before the build. Needs `ecr-public:GetAuthorizationToken` and `sts:GetServiceBearerToken` on `*`. |
| `image-tag-suffix` | string | `""` | Appended to the tag as `sha-<full git sha>-<suffix>`. Empty keeps the plain `sha-<full git sha>`. Must match `[A-Za-z0-9_.-]+`. |
| `skip-if-tag-exists` | boolean | `true` | Skip the build when the tag already resolves, and emit the existing digest. |
| `upload-manifest-artifact` | boolean | `false` | Upload the per leg JSON manifest. |
| `artifact-name` | string | `""` | Overrides the default `image-<sanitised repository>-<tag>`. |
| `environment` | string | `""` | GitHub Environment the build job binds to. Set it here rather than on the caller job: GitHub rejects a job that both `uses:` a reusable workflow and declares `environment:`. |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `actions/base-image-cache` runs. Empty uses `job.workflow_sha`, the commit the caller pinned. Since PLAT-933. |
| `runs-on` | string | `ubuntu-latest` | |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | yes | Allowed to push to the ECR repository, and to read CodeArtifact and any additional registry when those are used. |

| Output | Notes |
| --- | --- |
| `image-digest` | `sha256:...`, whether built or already present. |
| `image-uri` | `registry/repository@sha256:...` |
| `image-tag` | `sha-<full git sha>`, with `-<image-tag-suffix>` appended when that input is set. |
| `image-existed` | `true` when the tag already resolved and the build was skipped. |

Single image, no CodeArtifact, no cross account base:

```yaml
jobs:
  image:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/container-image.yml@v3
    with:
      ecr-repository: ${{ vars.ECR_REPOSITORY }}
      aws-region: ${{ vars.AWS_REGION }}
      context: backend
      dockerfile: backend/Dockerfile
    secrets:
      role-to-assume: ${{ secrets.AWS_DEPLOY_ROLE_ARN }}
```

Four domain images from one Dockerfile, with the CodeArtifact token, a base image
pulled from the Artifacts account, and the per leg manifests collected into a
`function-image-map`. The deploy role ARN lives in an environment variable, and a
job that `uses:` a reusable workflow can neither declare `environment:` nor read
environment scoped `vars`, so a small `resolve-env` job binds to the environment,
exports the ARN, and the build legs pass the environment name through the
`environment` input instead:

```yaml
jobs:
  resolve-env:
    runs-on: ubuntu-latest
    environment: ${{ github.ref_name == 'main' && 'production' || 'staging' }}
    permissions:
      contents: read
    outputs:
      name: ${{ github.ref_name == 'main' && 'production' || 'staging' }}
      role-arn: ${{ vars.AWS_DEPLOY_ROLE_ARN }}
    steps:
      - run: 'true'

  build-images:
    needs: resolve-env
    strategy:
      fail-fast: false
      matrix:
        domain: [content, resume, identity, public]
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/container-image.yml@v3
    with:
      environment: ${{ needs.resolve-env.outputs.name }}
      ecr-repository: webbpulse-${{ needs.resolve-env.outputs.name }}/${{ matrix.domain }}
      aws-region: us-west-2
      context: backend
      dockerfile: backend/Dockerfile
      platform: linux/arm64
      build-args: |
        DOMAIN=${{ matrix.domain }}
        READINESS_PROTOCOL=${{ matrix.domain == 'public' && 'tcp' || 'http' }}
      codeartifact-domain: webbpulse
      codeartifact-domain-owner: ${{ vars.CODEARTIFACT_DOMAIN_OWNER }}
      codeartifact-repository: python
      # The Artifacts account, which holds the shared python-lambda-base image the
      # Dockerfile's FROM pins by digest.
      additional-ecr-registries: "432410731887"
      upload-manifest-artifact: true
    secrets:
      role-to-assume: ${{ needs.resolve-env.outputs.role-arn }}

  image-map:
    needs: build-images
    runs-on: ubuntu-latest
    permissions:
      contents: read
    outputs:
      function-image-map: ${{ steps.map.outputs.function-image-map }}
    steps:
      - uses: actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c # v8.0.1
        with:
          path: manifests
          pattern: image-*
          merge-multiple: true

      - id: map
        env:
          ENVIRONMENT: ${{ github.ref_name == 'main' && 'production' || 'staging' }}
        run: |
          set -euo pipefail
          MAP=$(python3 - <<'PY'
          import json, os, pathlib

          env = os.environ["ENVIRONMENT"]
          out = {}
          for path in sorted(pathlib.Path("manifests").glob("*.json")):
              m = json.loads(path.read_text())
              domain = m["repository"].rsplit("/", 1)[-1]
              out[f"webbpulse-{env}-{domain}"] = m["image_uri"]
          print(json.dumps(out))
          PY
          )
          echo "function-image-map=${MAP}" >> "$GITHUB_OUTPUT"
```

---

## `base-image-cache.yml`

Runs [`actions/base-image-cache`](#actionsbase-image-cache) once, on a single job, so a
caller can warm the key before its build matrix fans out. Call it before
`container-image.yml` and every matrix leg then restores instead of pulling.

**The two problems it fixes.** The cache key is derived from the base image reference
plus the platform, so the first run after the base image moves has every matrix leg
miss at the same time and pull the same image concurrently, once per leg. And GitHub
lets a branch read the default branch's caches but never the reverse, so a key written
only on `staging` is never readable on `main`: without a warm up, every production
deploy misses on every leg, forever. One job writing the key ahead of the fan out
fixes both, and on `main` it writes the key where the matrix can read it.

```yaml
  warm-base-image:
    name: Warm the base image cache
    needs: [resolve-env, affected]
    if: needs.affected.outputs.any == 'true'
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/base-image-cache.yml@v3
    with:
      environment: ${{ needs.resolve-env.outputs.name }}
      aws-region: us-west-2
      dockerfile: backend/Dockerfile
      platform: linux/arm64
      additional-ecr-registries: "432410731887"
    secrets:
      role-to-assume: ${{ needs.resolve-env.outputs.role-arn }}
```

The build matrix then adds `warm-base-image` to its `needs`. That is the whole caller
change: one job block plus one `needs` entry.

| Input | Default | Notes |
| --- | --- | --- |
| `aws-region` | required | Region holding the ECR registries. |
| `dockerfile` | `Dockerfile` | Path to the Dockerfile the matrix builds. Pass the same value the matrix passes. |
| `working-directory` | `""` | Directory the dockerfile path resolves against. Empty means the workspace root. |
| `platform` | `linux/arm64` | Must match what the matrix passes, since the key covers the platform. |
| `additional-ecr-registries` | `""` | Further registry account ids to log in to. The caller's own account is always included. |
| `ecr-public-login` | `false` | Log in to `public.ecr.aws` with the assumed role before the pull, for an ECR Public base image. Needs `ecr-public:GetAuthorizationToken` and `sts:GetServiceBearerToken` on `*`. |
| `environment` | `""` | GitHub Environment to bind the job to. |
| `tooling-ref` | `""` | Ref of WebbPulse/.github whose `actions/base-image-cache` runs. Empty uses `job.workflow_sha`, the commit the caller pinned. Since PLAT-933. |
| `runs-on` | `ubuntu-latest` | Runner label. |

| Secret | Notes |
| --- | --- |
| `role-to-assume` | Required. IAM role ARN assumed via OIDC, needing only read access to the base image repository. |

| Output | Notes |
| --- | --- |
| `cache-key` | The key the build matrix will restore. |
| `cache-hit` | `true` when the layout was already cached, so nothing was pulled. |
| `base-image` | The digest pinned reference read out of the Dockerfile. |
| `enabled` | `true` when the cache applies to this Dockerfile and platform. |

The job needs `id-token: write` from the caller.

Because the build matrix reaches it through `needs`, a failed warm up does stop the
deploy rather than degrading it. That is the price of keeping the caller change to one
job block plus one `needs` entry. The correctness of the build does not depend on it:
the matrix legs still restore the key themselves and still fall back to `skopeo` on a
miss, so a caller that would rather trade the pull for the resilience can add
`always() &&` to its build job's `if` and let the warm up fail open.

---

## `lambda-image-deploy.yml`

Points one or many functions at an image URI: waits for the function to settle,
runs `update-function-code --image-uri`, waits again with `function-updated-v2`
(container image functions stay `Pending` while Lambda optimizes the image), then
optionally probes a smoke URL with retries.

**AWS calls retry adaptively.** The workflow sets `AWS_RETRY_MODE=adaptive` and `AWS_MAX_ATTEMPTS=10`, so Lambda control plane throttling (`TooManyRequestsException`) backs off client side instead of failing the job after the CLI default of 2 retries.

**Every function updates concurrently.** The per function work runs in the background
inside the one job, so a fleet takes about as long as its slowest function instead of
the sum of all of them. Almost all of the roughly ten seconds a function takes is
Lambda's own image update latency, so a thirteen function map went from about 140
seconds to about 20. Output stays readable: each function's log is captured to its own
file and the files are printed as `::group::<function>` blocks in map order once every
function has finished, so nothing interleaves. A failing function does not abort its
siblings; the step waits for all of them, prints every group, then fails naming the
functions that failed.

**Why it waits before updating, and retries.** Terraform owns function configuration
in this estate, and `image_uri` is under `ignore_changes` in the Lambda module, so a
deploy only ever moves the digest. But a Terraform apply changing configuration can be
in flight when a deploy starts. The Lambda documentation states that while
`"LastUpdateStatus": "InProgress"`, `UpdateFunctionCode`, `UpdateFunctionConfiguration`
and `PublishVersion` all fail. So the deploy waits with `function-updated-v2` **before**
calling `update-function-code`, and additionally retries `ResourceConflictException`
with a backoff, because an apply can still start in the gap between the wait returning
and the update landing. Any other error fails the deploy immediately.

Pass either `function-name` plus `image-uri`, or a `function-image-map` JSON object
of function name to image URI. The map form is how a multi domain deploy fans out.

**No deploy target fails the run.** The first step checks the target before any AWS
call: an empty `role-to-assume` secret, or neither a map nor both single form inputs,
fails with `::error::No deploy target: ...` naming what is empty and the environment to
set it on (`AWS_DEPLOY_ROLE_ARN` by convention for the role). A caller that has not
configured its environment yet sees a red deploy, not a green run that shipped nothing.
`lambda-domains-deploy.yml` already fails the same way on an unset `role-arn-variable`.

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `function-name` | string | `""` | Single function form. |
| `image-uri` | string | `""` | Single function form. |
| `function-image-map` | string | `""` | JSON object, wins over the single form. |
| `aws-region` | string | required | |
| `publish-version` | boolean | `true` | Publish a version after the update. |
| `environment` | string | `""` | GitHub Environment for scoped vars and approvals. |
| `concurrency-group` | string | `""` | Defaults to workflow plus ref. |
| `smoke-url` | string | `""` | Empty skips the smoke test. |
| `smoke-expected-status` | string | `200` | |
| `smoke-attempts` | number | `10` | |
| `smoke-delay-seconds` | number | `6` | |
| `runs-on` | string | `ubuntu-latest` | |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | yes | Allowed to update the functions. |
| `smoke-header` | no | Extra request header as `Name: value`, for a gated staging host. |

Outputs: none.

```yaml
jobs:
  deploy:
    needs: image
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/lambda-image-deploy.yml@v3
    with:
      aws-region: ${{ vars.AWS_REGION }}
      environment: production
      function-image-map: >-
        {"${{ vars.API_FUNCTION_NAME }}": "${{ needs.image.outputs.image-uri }}"}
      smoke-url: ${{ vars.API_BASE_URL }}/health
    secrets:
      role-to-assume: ${{ secrets.AWS_DEPLOY_ROLE_ARN }}
```

---

## `lambda-domains-deploy.yml`

The whole backend deploy for a repository whose backend ships as **one image per domain
onto one Lambda function per domain**. It runs the pipeline three products were each
carrying a private copy of: resolve the environment and the affected domains, warm the base
image cache, build the images, assemble the function image map and drop the functions that
do not exist yet, point each function at its new image, and smoke test each one. Two opt in
jobs then deploy the functions the plane apply on the same commit created; see
[Functions the plane apply creates](#functions-the-plane-apply-creates).

### The deployed commit in the image

Since PLAT-737. [`container-image.yml`](#container-imageyml), which builds every image here,
passes `--build-arg DEPLOY_COMMIT_SHA=<github.sha>` ahead of the caller's `build-args`,
and image tags are already `sha-<commit>`, so the stamp always names the commit the image
was built from. A build arg reaches the running function only when the Dockerfile turns
it into an environment variable, so each domain Dockerfile's final stage carries:

```dockerfile
ARG DEPLOY_COMMIT_SHA
ENV DEPLOY_COMMIT_SHA=$DEPLOY_COMMIT_SHA
```

`/health` then reads it under the same contract as
[`python-lambda-zip.yml`](#the-deployed-commit-in-the-zip): the environment variable first, then
`$LAMBDA_TASK_ROOT/DEPLOY_COMMIT_SHA`, otherwise `commit: null`. A Dockerfile without the
lines builds exactly as before.

### The serial chain

Each job boundary costs a runner pickup. On the Standupless staging deploys after 3.124.0
the step time was flat at three to four minutes and all of the variance was pickup: at p50,
pickup plus steps measured 0.5 minutes for `resolve-env`, 0.5 for `warm-base-image`, 2.4
for the nine build legs, 1.0 (up to 4.0) for `image-map`, 0.9 for `deploy-images` and 0.8
for `smoke-domains`. The pipeline was eight serial jobs, five or six since 3.120.0, and
since 3.145.0 (PLAT-536) is three whatever the number of domains:

| Before | After |
| --- | --- |
| `resolve-env`, `affected`, `warm-base-image` | `resolve-env`: binds the environment, reads its variables, stamps the dependency layer, works out the affected domains and, when more than one domain builds, warms the base image cache |
| `build-images` | `build-images` |
| `image-map`, `existing-functions`, `deploy-images`, `smoke-domains` | `deploy-images`: collects the manifests, probes which functions exist, points each existing function at its new image and smoke tests it |

The warm up runs the same [`actions/base-image-cache`](#actionsbase-image-cache) step
`base-image-cache.yml` runs, as a step of `resolve-env`, which already holds the
environment, the role and the checkout. A single leg warms the same cache itself in
`container-image.yml`, so the step is skipped then.

`deploy-images` is a plain job rather than a call to `lambda-image-deploy.yml`, because a
job that calls a reusable workflow can carry no steps before or after the call. Its update
step runs the same script as `lambda-image-deploy.yml`, which a test holds byte for byte
equal, with the same role, the same GitHub Environment, the same `contents: read` and
`id-token: write`, and the same concurrency group, so a deploy still never overlaps another
deploy or the `deploy-new-functions` call for the same environment. A run whose
`deploy-enabled-variable` is off deploys nothing, so its job takes a per-run group instead
and never queues behind a deploy. A failed smoke test still fails the run without holding
back the plane follow up, which reads the update step's outcome rather than the job's
result. The workflow outputs, the inputs and the permissions a caller grants are unchanged.

**AWS calls retry adaptively.** The workflow sets `AWS_RETRY_MODE=adaptive` and `AWS_MAX_ATTEMPTS=10`, so Lambda control plane throttling (`TooManyRequestsException`) backs off client side instead of failing the job after the CLI default of 2 retries.

It builds through [`container-image.yml`](#container-imageyml), warms through
[`actions/base-image-cache`](#actionsbase-image-cache), deploys created functions through
[`lambda-image-deploy.yml`](#lambda-image-deployyml) and calls
[`actions/affected-domains`](#actionsaffected-domains) for the diff. None of those
contracts changed.

A caller is a trigger block and a `uses:`. Everything product specific is an input.

### Why the products were 91 percent identical

The three copies shared all eight jobs in the same order and a byte identical 68 line
`resolve-env`. What actually differed was the ECR repository and Lambda function naming,
one product's stream consumer table, one product's `prod` resource slug, and a handful of
log lines. Those are the inputs below; everything else is now in one place.

### Nesting depth

GitHub allows "a maximum of ten levels of workflows - that is, the top-level caller
workflow and up to nine levels of reusable workflows". A product's `deploy-backend.yml` is
level one, this workflow is level two, and the two workflows it calls are level three,
so there are seven levels of headroom. A `strategy: matrix` on a job that `uses:` a
reusable workflow is explicitly supported, which is what the build fan out relies on.

Two GitHub rules shape the design and are worth knowing before changing it:

- **A job with `uses:` can carry neither `steps:` nor `environment:`.** That is why
  `resolve-env` exists as a plain job: it binds to the GitHub Environment, reads the
  environment scoped `vars`, and exports them as job outputs for the `uses:` jobs, which
  take the environment name through each called workflow's `environment` input instead.
- **A matrix of reusable workflow calls collapses to one `needs` entry** whose `outputs`
  hold whichever leg finished last. The build legs therefore each upload a one file
  manifest and `deploy-images` collects them, exactly as `container-image.yml` documents.

**The inner calls follow the caller's ref.** `container-image.yml` and `lambda-image-deploy.yml`
are called by local path, which resolves at the commit the caller pinned, and
`actions/affected-domains` and `actions/base-image-cache` run from a checkout of this repository
at `job.workflow_sha`. A product that pins this workflow to a SHA therefore runs that same SHA at
every level below it. Since PLAT-933.

**Secrets do not propagate through nesting.** In the chain caller to this workflow to
`container-image.yml`, a secret reaches the innermost workflow only because it is passed
at each hop. This workflow takes no `secrets:` at all: the deploy role ARN is read from
the GitHub Environment as a **variable**, by name, so the caller has nothing to forward.
See [The role ARN is a variable, not a secret](#the-role-arn-is-a-variable-not-a-secret).

### The two name templates

`ecr-repository-template` and `function-name-template` are the whole of the naming
difference between the products. Three placeholders are substituted:

| Placeholder | Expands to |
| --- | --- |
| `{domain}` | The domain, hyphenated unless `hyphenate-domain-names` is false. |
| `{environment}` | The resolved GitHub Environment name, for example `production`. |
| `{env-slug}` | That name mapped through `env-slug-map-json`, for a product whose resources say `prod` where the environment says `production`. |

```yaml
ecr-repository-template: myproduct-{environment}/{domain}
function-name-template: myproduct-{environment}-{domain}
```

```yaml
# A product whose resource names use a short slug and a fixed repository namespace.
ecr-repository-template: myproduct-terraform/{domain}
function-name-template: myproduct-terraform-{env-slug}-{domain}
env-slug-map-json: '{"production": "prod"}'
```

Substitution happens in Python, in the `resolve-env` and `deploy-images` jobs, because GitHub
expressions have **no string replace function**; a `{domain}` template cannot be expanded
in a `with:` block. The `resolve-env` job therefore emits a matrix of `{domain, repository}`
objects and each build leg reads `matrix.leg.repository`.

### Stream consumers

A consumer runs the image of the domain it belongs to, under a different entrypoint set in
the product's infrastructure. Declare them and each one is added to the map alongside its
domain:

```yaml
consumers-json: >-
  {"catalog": ["catalog-votes-consumer", "catalog-part-purge-consumer"],
   "users": ["users-delete-consumer"]}
```

Each name is expanded through `function-name-template` in place of `{domain}`. **A
consumer is only ever added when its domain was rebuilt in this run**, so on a partial
deploy a consumer whose domain did not change keeps the image it is already on. Consumers
are excluded from the smoke probe by `smoke-exclude-suffix`, which defaults to
`-consumer`, because they have no API Gateway route to answer `GET /health`.

### The role ARN is a variable, not a secret

The deploy role ARN is read from `vars.AWS_DEPLOY_ROLE_ARN` on the resolved environment,
named by `role-arn-variable`, rather than passed as a secret. A role ARN is an identifier
protected by its trust policy, not a credential, and reading it on the environment is what
makes the caller a trigger block with no `secrets:` block at all. It is also what keeps the
staging and production ARNs impossible to cross: the value is scoped to the Environment the
branch resolved to.

The same applies to the two enablement flags and the CodeArtifact domain owner: the
workflow reads them by variable **name** on the resolved environment, because `vars` on
the caller resolves against the repository rather than against the environment this run
targets. That is also why the build and deploy gates are evaluated inside `resolve-env`
rather than in a job level `if:`.

### `fresh-dependencies`

A manual redeploy has to be able to pick up a newly published shared package on a commit
that is already deployed. The input does three things at once, and all three are needed:

1. The dependency stamp becomes the run id rather than the newest published version, so
   the layer that resolves dependencies rebuilds.
2. Every domain rebuilds, because the diff base is dropped.
3. `image-tag-suffix` becomes `deps-<run id>`, giving the run its own immutable tag, so
   `skip-if-tag-exists` does not skip a build on an already built commit and a new digest
   is actually pushed.

Without the third, a green deploy run is not proof a new image shipped. Expose the input
on the caller's `workflow_dispatch` and pass it straight through.

`dependency-package` is what the stamp is read from. Leave it empty and no
`DEPENDENCY_RESOLUTION` build argument is passed at all, which suits a repository that is
itself the shared package.

### Changed path gating

`extra-full-paths` is passed to `actions/affected-domains`; a caller lists its own deploy
workflow path and its Terraform paths, and a change to any of them rebuilds every domain.
The diff base is the head sha of the last **successful** run of the caller's workflow on
this branch, resolved from the Actions API, so a run that failed part way never becomes a
base and the next run rebuilds whatever it left behind. A manual dispatch and an
unresolvable base both yield every domain.

`deploy-workflow-file` defaults to the caller's own file name, derived from
`github.workflow_ref`, so a caller does not name itself.

### Functions the plane apply creates

A function that does not exist yet is dropped from the deploy by the existence filter in `deploy-images` and
reported in the `missing-function-image-map` output. On its own that is the whole story,
which suits a product that only ever creates functions ahead of the code.

A product whose plane apply on the same commit creates a new domain or consumer function
has a gap: the apply seeds the function from the newest image in its repository, which can
predate the commit, and the function stays on that seed image until the next deploy. Set
`plane-check-name` and a workspace per environment to close it:

```yaml
    permissions:
      contents: read
      actions: read
      checks: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/lambda-domains-deploy.yml@v3
    with:
      plane-check-name: webbpulse-terraform
      plane-workspace-production: Standupless
      plane-workspace-staging: Standupless-staging
```

The `new-functions` job then runs after the main deploy whenever a function was missing.
It reads the newest `<plane-check-name>` check run on `GITHUB_SHA`, published by the GitHub
App whose slug is also `<plane-check-name>`, and then the newest
`<plane-check-name>/<workspace>` one:

- No aggregate check run yet means the plane has not reported, so it keeps waiting.
- An aggregate but no workspace check run means the workspace did not run on this commit,
  so it stops waiting and creates nothing.
- An unfinished run counts as still waiting. That includes an auto-apply run between its
  plan and its apply, which the plane shows in progress as "Planned, auto-applying".
- A run that concluded `action_required` is held for confirmation. Every WebbPulse
  Terraform workspace auto-applies and nobody confirms an apply by hand, so this fails the
  job at once with an error saying the workspace should be set to auto-apply. Any other
  conclusion ends the wait, failed applies included.

It then probes the missing functions again and `deploy-new-functions` points the ones that
now exist at this commit's image through `lambda-image-deploy.yml`, with the same
`publish-version` and concurrency group as the main deploy. That map is the
`created-function-image-map` output. A wait that outlasts
`plane-wait-minutes-production` or `plane-wait-minutes-staging` fails the job; re-run it
once the plane run finishes. Created functions are not smoke tested.

**`checks: read` is only needed when `plane-check-name` is set.** The job declares no
`permissions:` and inherits the caller's grant, and the workflow has no workflow level
permissions block for that reason. Declaring `checks: read` on the job would fail every
caller that does not grant it, because GitHub validates a nested job's permissions even
when the job is skipped. Every other job declares its own.

An empty `plane-check-name`, the default, and an empty workspace for the resolved
environment both skip the wait, so a caller that sets neither behaves as before.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `aws-region` | string | **required** | Region holding the ECR repositories and the functions. |
| `ecr-repository-template` | string | **required** | See [The two name templates](#the-two-name-templates). |
| `function-name-template` | string | **required** | As above. |
| `production-branch` | string | `main` | Branch whose pushes deploy production. |
| `production-environment` | string | `production` | Environment used on that branch. |
| `staging-environment` | string | `staging` | Environment used on every other branch. |
| `build-enabled-variable` | string | `BACKEND_IMAGE_BUILD_ENABLED` | Variable that must equal `true` before anything builds. Empty runs unconditionally. |
| `deploy-enabled-variable` | string | `BACKEND_IMAGE_DEPLOY_ENABLED` | Variable that must equal `true` before any function is updated. Images still build when false. |
| `staging-enabled-variable` | string | `""` | Extra gate for non production branches only. |
| `role-arn-variable` | string | `AWS_DEPLOY_ROLE_ARN` | Environment variable holding the deploy role ARN. |
| `env-slug-map-json` | string | `{}` | Maps an environment name to the `{env-slug}` value. |
| `consumers-json` | string | `{}` | Domain to extra function suffixes. See [Stream consumers](#stream-consumers). |
| `working-directory` | string | `backend` | Python project root, for `affected-domains`. |
| `dockerfile` | string | `backend/Dockerfile` | Dockerfile every domain image is built from. |
| `build-context` | string | `backend` | Docker build context. |
| `platform` | string | `linux/arm64` | Exactly one platform. Lambda rejects a multi architecture image. |
| `hyphenate-domain-names` | boolean | `true` | Translate the underscored Python package name to the hyphenated deploy spelling. |
| `unattributed` | string | `all` | Passed to `affected-domains`. `none` suits a tree with a reachability test. |
| `extra-full-paths` | string | `""` | Globs that force every domain, one per line. |
| `deploy-workflow-file` | string | `""` | Workflow file whose last green run is the diff base. Empty derives the caller's own. |
| `fresh-dependencies` | boolean | `false` | See [`fresh-dependencies`](#fresh-dependencies). |
| `dependency-package` | string | `""` | Package whose newest version stamps the layer. Empty passes no build argument. |
| `dependency-package-format` | string | `pypi` | CodeArtifact format for that package. |
| `codeartifact-domain` | string | `""` | Empty skips the build token and the stamp lookup. |
| `codeartifact-repository` | string | `""` | Required with `codeartifact-domain`. |
| `codeartifact-domain-owner-variable` | string | `CODEARTIFACT_DOMAIN_OWNER` | Environment variable holding the owning account id. |
| `additional-ecr-registries` | string | `""` | Further registry account ids, for a cross account base image. |
| `warm-base-image` | boolean | `true` | Run the warm up once before the matrix fans out, as a `resolve-env` step since 3.145.0. A single leg warms its own cache, so since 3.120.0 (PLAT-536) the warm up is skipped then. |
| `skip-if-tag-exists` | boolean | `true` | Skip a build whose immutable tag already resolves. |
| `publish-version` | boolean | `true` | Publish a Lambda version after each update. |
| `run-smoke` | boolean | `true` | Invoke each deployed function with a synthetic `GET /health`. |
| `smoke-exclude-suffix` | string | `-consumer` | Function suffix excluded from the probe. Empty probes everything. |
| `smoke-user-agent` | string | `""` | Empty derives `<repository>-deploy-smoke`. |
| `bootstrap-note` | string | see below | Summary line shown when no function exists yet. |
| `concurrency-group` | string | `""` | For the deploy job. Empty derives one from the environment. |
| `plane-check-name` | string | `""` | Plane check run name and App slug, for example `webbpulse-terraform`. Empty disables the wait. See [Functions the plane apply creates](#functions-the-plane-apply-creates). |
| `plane-workspace-production` | string | `""` | Workspace waited on for production-environment. Empty skips the wait there. |
| `plane-workspace-staging` | string | `""` | Workspace waited on for staging-environment. Empty skips the wait there. |
| `plane-wait-minutes-production` | number | `45` | Minutes the wait may take on production before failing. |
| `plane-wait-minutes-staging` | number | `20` | Minutes the wait may take on staging before failing. |
| `plane-poll-seconds` | number | `20` | Seconds between check run reads. |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `actions/affected-domains` and `actions/base-image-cache` run, and which `container-image.yml` receives. Empty uses `job.workflow_sha`, the commit the caller pinned. Since PLAT-933. |
| `runs-on` | string | `ubuntu-latest` | Runner label. |

`bootstrap-note` defaults to "The first apply that creates the functions is what the next
run deploys to."

**Secrets: none.** Everything the workflow needs is an input or an environment variable.

| Output | Notes |
| --- | --- |
| `environment` | The GitHub Environment this run resolved to. |
| `env-slug` | The resource slug that environment maps to. |
| `domains` | JSON array of the domains built, in the deploy spelling. |
| `any` | `true` when at least one domain was affected. |
| `reason` | One human readable line explaining the scope verdict. |
| `base` | The commit the diff was taken from. Empty means unknown, so every domain. |
| `dependency-stamp` | The value stamped into `DEPENDENCY_RESOLUTION`. |
| `function-image-map` | Every function to its digest pinned image URI, before the existence filter. |
| `deployed-function-image-map` | The same map filtered to the functions that exist, which is what was deployed. |
| `missing-function-image-map` | The functions that did not exist when the deploy started. Empty when the existence filter did not run. |
| `created-function-image-map` | The missing functions the plane apply created and that were then deployed. Empty when the wait did not run. |

### What the caller must grant

```yaml
permissions:
  id-token: write
  contents: read
  actions: read
```

A caller that sets `plane-check-name` also grants `checks: read`; see
[Functions the plane apply creates](#functions-the-plane-apply-creates).

`actions: read` is what lets the base commit resolution poll previous runs of the
workflow. `id-token: write` is required because a called workflow can never hold a
permission its caller did not, and every job here assumes a role through OIDC.

### The callers

Three products collapsed to these; each was between 554 and 596 lines. Only Standupless
still calls this workflow. CarModPicker and WebbPulse-Terraform now ship zips through
[`python-lambda-zip.yml`](#python-lambda-zipyml) and
[`lambda-api-deploy.yml`](#lambda-api-deployyml), and their blocks stay as examples of
the inputs.

**CarModPicker.** Stream consumers, a reachability test that makes `unattributed: none`
safe, and a bootstrap note pointing at its split plan.

```yaml
name: Deploy Backend

on:
  workflow_dispatch:
    inputs:
      fresh-dependencies:
        description: >-
          Force a fresh dependency resolution instead of keying the layer on the
          newest published webbpulse version. The images are pushed under their own
          tag, so this rebuilds and redeploys even on a commit that is already
          deployed.
        type: boolean
        required: false
        default: false
  push:
    branches: [main, staging]
    paths:
      - "backend/**"
      - "!backend/tests/**"
      - "!backend/e2e/**"
      - "!backend/scripts/**"
      - "!backend/README.md"
      - "!backend/docs/**"
      - ".github/workflows/deploy-backend.yml"

permissions:
  id-token: write
  contents: read
  actions: read

concurrency:
  group: backend-images-${{ github.ref_name }}
  cancel-in-progress: false

jobs:
  deploy:
    permissions:
      contents: read
      actions: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/lambda-domains-deploy.yml@v3
    with:
      aws-region: us-west-2
      ecr-repository-template: carmodpicker-{environment}/{domain}
      function-name-template: carmodpicker-{environment}-{domain}
      unattributed: none
      fresh-dependencies: ${{ inputs.fresh-dependencies || false }}
      dependency-package: webbpulse
      codeartifact-domain: webbpulse
      codeartifact-repository: python
      additional-ecr-registries: "432410731887"
      bootstrap-note: >-
        Row 13 of the split plan creates the first function and the next run
        deploys it.
      extra-full-paths: |
        .github/workflows/deploy-backend.yml
      consumers-json: >-
        {"catalog": ["catalog-votes-consumer", "catalog-part-purge-consumer"],
         "admin": ["admin-price-alerts-consumer"],
         "users": ["users-delete-consumer"]}
```

**Standupless.** The same shape with its own consumer table and the default
`unattributed: all`.

```yaml
jobs:
  deploy:
    permissions:
      contents: read
      actions: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/lambda-domains-deploy.yml@v3
    with:
      aws-region: us-west-2
      ecr-repository-template: standupless-{environment}/{domain}
      function-name-template: standupless-{environment}-{domain}
      fresh-dependencies: ${{ inputs.fresh-dependencies || false }}
      dependency-package: webbpulse
      codeartifact-domain: webbpulse
      codeartifact-repository: python
      additional-ecr-registries: "432410731887"
      extra-full-paths: |
        .github/workflows/deploy-backend.yml
      consumers-json: >-
        {"views": ["views-notify-consumer", "views-search-consumer"],
         "planning": ["planning-rollup-consumer"],
         "integrations": ["integrations-events-consumer",
                          "integrations-dispatch-consumer",
                          "integrations-stream-consumer"]}
```

**WebbPulse-Terraform.** A `prod` resource slug, a fixed repository namespace with no
environment in it, no consumers, an extra staging gate, and `skip-if-tag-exists: false`.

```yaml
jobs:
  deploy:
    permissions:
      contents: read
      actions: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/lambda-domains-deploy.yml@v3
    with:
      aws-region: us-west-2
      ecr-repository-template: webbpulse-terraform/{domain}
      function-name-template: webbpulse-terraform-{env-slug}-{domain}
      env-slug-map-json: '{"production": "prod"}'
      staging-enabled-variable: STAGING_DEPLOY_ENABLED
      skip-if-tag-exists: false
      smoke-exclude-suffix: ""
      fresh-dependencies: ${{ inputs.fresh-dependencies || false }}
      dependency-package: webbpulse
      codeartifact-domain: webbpulse
      codeartifact-repository: python
      additional-ecr-registries: "432410731887"
      concurrency-group: backend-deploy-${{ github.ref_name }}
      bootstrap-note: >-
        The first apply with a non-empty bootstrap_image_tag creates the
        functions and the next run deploys them.
      extra-full-paths: |
        .github/workflows/deploy-backend.yml
```

`inputs.fresh-dependencies || false` is what makes the input work on both triggers: on a
`push` there is no `inputs` context, so the fallback supplies the boolean the input
requires.

### What stayed in the caller, and why

- **The `on:` block.** A reusable workflow cannot declare its own triggers, and the path
  filter is the product's own answer to which changes deploy.
- **`concurrency` at the workflow level.** The group has to be evaluated in the caller's
  context to serialise that repository's runs.
- **The `workflow_dispatch` input declaration.** Only the caller can expose it in the
  Actions UI, so it is declared there and passed through.
- **The additional ECR registry account id**, which is estate specific and so reaches the
  workflow as a caller `vars` entry rather than living here.

---

## `python-lambda-zip.yml`

Since 3.74.0 (PLAT-476). Builds the zip a Python Lambda monolith ships as: resolves
the locked dependencies for the arm64 Lambda runtime with `uv export` and
`uv pip install --python-platform aarch64-manylinux_2_28`, copies each
`source-paths` entry into the zip root, strips tests, caches and (unless the project
declares it) the AWS SDK the runtime already carries, compiles unchecked-hash `.pyc`
bytecode with the target interpreter so a cold start does not compile every module,
and writes a deterministic zip whose key is the hash of its contents. It then imports
every entrypoint module under `python -X importtime` on an arm64 runner, so a zip that
cannot import never reaches S3, checks that the handler file and every root `.sh`
script are executable inside the zip, and fails above `max-unzipped-mb`.

The upload is content addressed and never overwrites: `<key-prefix>/<artifact-name>/<content-hash>.zip`
is written with `If-None-Match: *`, so a rebuild of unchanged code reuses the object
and reports `uploaded: false`. `source-code-hash` is read back from the stored object's
metadata, which is what `aws_lambda_function.source_code_hash` and the deploy's
CodeSha256 check compare against. With `seed-bootstrap-key` set, the first build also
copies the zip to the key a new `lambda-api` function is created from, never
replacing an existing object.

Moved here from WebbPulse-Artifacts unchanged in behaviour: a caller moves by changing
only its `uses:` line. The packaging script lives in
[`tools/python-lambda-zip`](../../tools/python-lambda-zip/build_lambda_zip.py) and is
checked out at `tooling-ref`, the commit the caller pinned, like every other tool here.

### The deployed commit in the zip

Since PLAT-737. The build writes the commit it was built from, the full 40 character
sha with no newline, to a file named `DEPLOY_COMMIT_SHA` at the zip root, so `/health`
can report which commit is serving. The file sits in the Lambda task root, and the
reader contract every backend follows is: the `DEPLOY_COMMIT_SHA` environment variable
first, then `$LAMBDA_TASK_ROOT/DEPLOY_COMMIT_SHA`, otherwise `commit: null`. A reader of
`/health` treats a missing field, `null` and anything that is not a 40 character hex sha
the same way: unknown, which is reported and never fails a check. The stamp is baked into the artifact rather than set on the function
configuration so it needs no Terraform module change and cannot drift from the code
that is actually running.

The file is part of the content hash, so every commit produces its own key and a new
Lambda version, even when the sources did not change. Excluding it from the hash would
let a later commit reuse an older zip that names an older commit, which is the lie the
stamp exists to prevent. A caller that prefers zip reuse over a truthful `/health`
passes `stamp-commit: false`.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `environment` | string | required | GitHub Environment the job binds to; the role, bucket and CodeArtifact owner variables are read from it. |
| `artifact-name` | string | required | Key segment, for example `standupless-workspaces`. Letters, digits, dot, underscore, hyphen. |
| `source-paths` | string | required | Repository paths, one per line, each copied into the zip root under its basename. `backend/app` lands as `app/`. |
| `handler` | string | required | A file such as `run.sh` (mode 0755 inside the zip, for the Lambda Web Adapter pattern) or a dotted `module.attribute`. Every other root `.sh` must be executable too. |
| `import-targets` | string | `""` | Modules, space or newline separated, each imported for the import check. Required when `handler` is a file; empty with a dotted handler imports its module and checks the attribute is callable. |
| `import-target` | string | `""` | Deprecated alias of `import-targets`. |
| `lockfile` | string | `backend/uv.lock` | A `uv.lock` with `pyproject.toml` beside it, or a requirements `.txt`. |
| `python-version` | string | `3.13` | Lambda runtime the zip targets. |
| `python-platform` | string | `aarch64-manylinux_2_28` | uv target platform for wheels. |
| `runner` | string | `ubuntu-24.04-arm` | Keep it on the target architecture, or the import check cannot load compiled wheels. |
| `uv-version` | string | `0.13.14` | |
| `max-unzipped-mb` | number | `200` | Lambda's own hard limit is 250. |
| `keep-aws-sdk` | string | `auto` | `auto` keeps boto3, botocore and s3transfer only when the project declares boto3 or botocore; `true` or `false` forces it. |
| `upgrade-packages` | string | `""` | Packages, one per line, re-resolved to their newest version before export (`uv.lock` only). Pass `webbpulse` so the zip matches the image builds. |
| `uv-export-args` | string | `""` | Extra `uv export` arguments, one per line, for example `--extra=lambda`. |
| `exclude-patterns` | string | `""` | Further fnmatch patterns, one per line, removed from the package. |
| `compile-bytecode` | boolean | `true` | `false` ships sources only. |
| `stamp-commit` | boolean | `true` | Writes `DEPLOY_COMMIT_SHA` at the zip root; see [The deployed commit in the zip](#the-deployed-commit-in-the-zip). `false` leaves it out. |
| `import-check` | boolean | `true` | Import every target under `-X importtime`; the job summary lists the slowest imports. |
| `import-env` | string | `""` | `KEY=VALUE` lines for the import check only. |
| `importtime-top` | number | `25` | How many imports the summary lists. |
| `upload` | boolean | `true` | `false` builds and checks the zip, reports `content-hash`, and uploads nothing. |
| `require-bucket` | boolean | `false` | Fail when no bucket is set instead of skipping the upload. |
| `artifact-bucket` | string | `""` | Empty reads `vars[artifact-bucket-variable]`. |
| `artifact-bucket-variable` | string | `LAMBDA_ARTIFACT_BUCKET` | |
| `seed-bootstrap-key` | string | `""` | Full key the zip is copied to when that object does not exist, for example `lambda/<name>-api/bootstrap.zip`. |
| `key-prefix` | string | `lambda` | Prefix in front of `<artifact-name>/<content-hash>.zip`. |
| `role-to-assume` | string | `""` | Empty reads `vars[role-arn-variable]`. |
| `role-arn-variable` | string | `AWS_DEPLOY_ROLE_ARN` | |
| `aws-region` | string | `us-west-2` | Region of the bucket and the CodeArtifact domain. |
| `codeartifact-domain` | string | `webbpulse` | Empty installs from public PyPI with no token. |
| `codeartifact-repository` | string | `python` | |
| `codeartifact-domain-owner` | string | `""` | Empty reads `vars[codeartifact-domain-owner-variable]`. |
| `codeartifact-domain-owner-variable` | string | `CODEARTIFACT_DOMAIN_OWNER` | |
| `uv-index-name` | string | `codeartifact` | The `[[tool.uv.index]]` entry `upgrade-packages` authenticates to. |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `tools/python-lambda-zip` runs. Empty uses `job.workflow_sha`, the commit the caller pinned. |

### Outputs

| Output | Notes |
| --- | --- |
| `s3-bucket` | Bucket holding the zip; empty when the upload was skipped. |
| `s3-key` | `<key-prefix>/<artifact-name>/<content-hash>.zip`; empty when skipped. |
| `s3-object-version` | Version id, empty on an unversioned bucket. |
| `content-hash` | Hex sha256 over the sorted paths, modes and file digests of the package. |
| `source-code-hash` | Base64 sha256 of the stored zip, for `source_code_hash` and the deploy's check. |
| `unzipped-bytes` | Unzipped size. |
| `uploaded` | `true` when this run wrote the object, `false` when the key existed or the upload was skipped. |
| `skipped` | `true` when no upload was attempted. |
| `bootstrap-seeded` | `true` when this run created `seed-bootstrap-key`. |

### IAM the role needs

The job assumes the role only when it uploads or reads CodeArtifact. The caller grants
`contents: read` and `id-token: write`.

- `s3:GetObject` and `s3:PutObject` on `arn:aws:s3:::<bucket>/<key-prefix>/<artifact-name>/*`,
  plus `s3:GetObject` and `s3:PutObject` on `seed-bootstrap-key` when it is set.
- `s3:ListBucket` on the bucket, so a missing key answers 404 rather than 403 and the
  upload proceeds.
- `codeartifact:GetAuthorizationToken` on the domain, `codeartifact:ReadFromRepository`
  on the repository, and `sts:GetServiceBearerToken` conditioned on
  `sts:AWSServiceName = codeartifact.amazonaws.com`, unless `codeartifact-domain` is empty.

## `lambda-api-deploy.yml`

Since 3.74.0 (PLAT-476). Ships a zip built by `python-lambda-zip.yml` to the functions
of a `lambda-api` module: for each function in `deploy-targets` it waits for the
function to settle, runs `update-function-code --publish` from the S3 object, waits for
the version to go active and checks its CodeSha256 equals `source-code-hash`. Only once
every function has published does it move the aliases, then reads each alias back to
verify it serves the version this run published, optionally invokes an alias directly
with an HTTP API v2 `GET` event (`smoke-invoke-function`), and optionally probes a
`smoke-url`. A failure after an alias moved rolls it back (since 3.165.0, below).
Deploys to one environment run one at a time (`concurrency` on the environment, never
cancelled).

Since 3.84.0 (PLAT-276) it first decides, per function, what needs publishing. With
`source-code-hash` set it reads `$LATEST` and the version each target alias serves, and:

- publishes the new code, as before, when `$LATEST`'s CodeSha256 is not the zip's;
- runs `publish-version` pinned to `$LATEST`'s CodeSha256 when the code is unchanged but
  the served version differs from `$LATEST` in its code or in any of `Role`, `Handler`,
  `Runtime`, `MemorySize`, `Timeout`, environment variables, layer ARNs, `Architectures`,
  `EphemeralStorage`, `TracingConfig`, `VpcConfig`, `DeadLetterConfig`, `KMSKeyArn`,
  `FileSystemConfigs`, `LoggingConfig`, `SnapStart` or `PackageType`, or when the
  aliases are on different versions, on `$LATEST`, or weighted; so a Terraform-only
  change applied under `code_delivery = "ci"` reaches `live` on the next deploy, which the
  `lambda-api` module's `api_live_alias_serves_current_configuration` check (2.66.0) flags;
- publishes nothing and moves no alias when neither changed. `published-versions` then
  names the version the aliases already serve, `alias-moves` leaves them out, and the
  check and smokes still run.

The job summary lists each decision and the drifted field names; environment values are
never printed. Without `source-code-hash` every function publishes its code, as before.

An empty `s3-key` skips the deploy with a notice, so it can follow a zip job that
skipped its upload; `require-deploy: true` turns that, and a missing target function,
into a failure. `allow-unprovisioned: true` lets the first deploy run before the
Terraform apply has created the functions.

Since 3.89.0 (PLAT-545) it can shift one alias through a CodeDeploy canary instead of
`update-alias`. Pass the `lambda-api` module's `canary` output (2.74.0, `canary_enabled`)
as `canary`, or store it in an environment variable named by `canary-variable`. After the
versions publish, the job reads the canary alias's current version and, when it differs
from the one just published, runs `aws deploy create-deployment` with an `AppSpecContent`
revision naming the function, the alias, `CurrentVersion` and `TargetVersion`. It polls
the deployment every 15 seconds for up to `canary-wait-minutes` and fails when it ends
`Failed` or `Stopped`, which is CodeDeploy rolling the alias back on an alarm. Still
running at the deadline, it is stopped with auto-rollback and the job fails. Every other
alias moves with `update-alias` as before, and with no canary set nothing changes.

Since 3.165.0 (PLAT-919) no alias moves to a version that has not answered `/health`.
With `smoke-invoke-function` set, once every function has published the job invokes that
function's new version by its version number, never the live alias, with the same `GET`
event the invoke smoke sends, retried `smoke-attempts` times. Anything but `statusCode`
200, or a `FunctionError` such as a runtime that exits at startup, fails the job before
the first alias moves, the CodeDeploy canary included, saying the alias did not move. A
function that published nothing is not invoked. The role needs `lambda:InvokeFunction` on
`function:NAME:*`; a role that may invoke only the alias gets a warning and the aliases move
unchecked, as before, until it is granted.

When a check after the shift fails (the alias read-back, the invoke smoke or the
`smoke-url` probe), or an alias move fails part way, or the job is cancelled, the job moves
every alias it moved back to the version it served before the run, with weighted routing
cleared, and reads each back. A CodeDeploy deployment still in flight is stopped with
auto-rollback first, and its alias is pinned back too. The job still fails: its error and
the summary say rolled back, and from which version to which. Only when an alias could
not be restored does the summary keep the manual rollback commands. A healthy deploy
runs exactly as before.

Moved here from WebbPulse-Artifacts unchanged in behaviour. The planner and checker live
in [`tools/lambda-api-deploy`](../../tools/lambda-api-deploy/deploy_targets.py),
checked out at `tooling-ref`.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `environment` | string | required | GitHub Environment; the role and targets variables are read from it. |
| `s3-bucket` | string | required | `python-lambda-zip.yml`'s `s3-bucket`. |
| `s3-key` | string | required | `python-lambda-zip.yml`'s `s3-key`. Empty skips the deploy. |
| `s3-object-version` | string | `""` | Empty deploys the current object at the key. |
| `source-code-hash` | string | `""` | When set, every published version's CodeSha256 must equal it, or no alias moves. |
| `deploy-targets` | string | `""` | JSON object of function name to alias list, the `lambda-api` module's `deploy_targets` output. Empty reads `vars[deploy-targets-variable]`. |
| `deploy-targets-variable` | string | `LAMBDA_DEPLOY_TARGETS` | |
| `aws-region` | string | `us-west-2` | |
| `role-to-assume` | string | `""` | Empty reads `vars[role-arn-variable]`. |
| `role-arn-variable` | string | `AWS_DEPLOY_ROLE_ARN` | |
| `smoke-url` | string | `""` | Base URL probed after the aliases move; any 2xx passes. Empty reads `vars[smoke-url-variable]`; empty too skips it. |
| `smoke-url-variable` | string | `""` | |
| `smoke-path` | string | `/health` | |
| `smoke-invoke-function` | string | `""` | A target function whose new version is invoked before any alias moves, and whose aliases are invoked after; each must answer `statusCode` 200. |
| `smoke-invoke-path` | string | `/health` | |
| `smoke-attempts` | number | `6` | Tries, five seconds apart. |
| `require-deploy` | boolean | `false` | Fail rather than skip when nothing would be published. |
| `allow-unprovisioned` | boolean | `false` | Skip, with a notice, targets Terraform has not created yet. `AccessDeniedException` always fails. |
| `canary` | string | `""` | The `lambda-api` module's `canary` output as JSON. Its alias moves through a CodeDeploy deployment. Empty or `null` reads `vars[canary-variable]`; empty too runs no canary. |
| `canary-variable` | string | `""` | Empty reads no variable. |
| `canary-wait-minutes` | number | `15` | How long to wait for the canary; past it the deployment is stopped and rolled back. Must be less than `timeout-minutes`. |
| `timeout-minutes` | number | `20` | The job's timeout. Raise it with `canary-wait-minutes` for longer canary steps. |
| `runner` | string | `ubuntu-24.04` | |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `tools/lambda-api-deploy` runs. Empty uses `job.workflow_sha`. |

### Outputs

| Output | Notes |
| --- | --- |
| `published-versions` | JSON object of function name to the version its aliases serve after this run: the one it published, or, since 3.84.0, the one they already served when nothing changed. |
| `alias-moves` | JSON list of `{function, alias, from, to}` for every alias moved; an unchanged function's aliases are not moved. |
| `skipped` | `true` when nothing was deployed. |
| `deployed-functions` | JSON list of the target functions deployed to. |
| `skipped-functions` | JSON list of targets skipped because they do not exist yet. |

### IAM the role needs

The `lambda-api` module's `deploy_policy_json` output is exactly this policy; attach it
to the deploy role. The caller grants `contents: read` and `id-token: write`.

- `lambda:UpdateFunctionCode`, `lambda:PublishVersion`, `lambda:GetFunction` and
  `lambda:GetFunctionConfiguration` on every target function and its versions, on ARNs
  built from the names so a function not created yet reads as `ResourceNotFoundException`.
- `lambda:GetAlias` and `lambda:UpdateAlias` on every target alias.
- `lambda:InvokeFunction` on the aliases of `smoke-invoke-function`, when it is set.
- `RunCanaryDeployments`, with `canary_enabled`: `codedeploy:CreateDeployment`,
  `GetDeployment` and `StopDeployment` (among others) on the canary's application,
  deployment group and deployment config.
- `s3:GetObject` and `s3:GetObjectVersion` under the artifact prefix.

### The caller

```yaml
jobs:
  zip:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/python-lambda-zip.yml@v3
    with:
      environment: staging
      artifact-name: example-api
      source-paths: backend/app
      handler: run.sh
      import-targets: app.main
      upgrade-packages: webbpulse

  deploy:
    needs: zip
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/lambda-api-deploy.yml@v3
    with:
      environment: staging
      s3-bucket: ${{ needs.zip.outputs.s3-bucket }}
      s3-key: ${{ needs.zip.outputs.s3-key }}
      s3-object-version: ${{ needs.zip.outputs.s3-object-version }}
      source-code-hash: ${{ needs.zip.outputs.source-code-hash }}
      smoke-url-variable: API_URL
      require-deploy: true
```

---

## `plane-apply-wait.yml`

Since 3.113.0 (PLAT-526). Waits for one WebbPulse Terraform workspace's run on the
commit to finish its apply, so the jobs that need it start after the apply rather than
racing it.

A merge that changes only a Lambda's Terraform configuration (memory, environment,
layers) applies it to `$LATEST`, but `live` moves only when a deploy publishes a version.
A product closes that gap in two steps. First, it adds its Terraform paths to the backend
deploy workflow's `paths:`, so a Terraform-only merge starts a deploy at all. Second, it
makes the deploy job need this wait, so `lambda-api-deploy.yml` publishes after the apply
and its PLAT-276 drift check carries the new configuration to the aliases in the same run.
Without the wait, the deploy can read `$LATEST` before the apply and republish the old
configuration.

The `wait` job reads the newest `<plane-check-name>` check run on `GITHUB_SHA`, published
by the GitHub App whose slug is also `<plane-check-name>`, and then the newest
`<plane-check-name>/<workspace>` one. The rules match the wait in
`lambda-domains-deploy.yml`:

- No aggregate check run yet means the plane has not reported, so it keeps waiting.
- An aggregate but no workspace check run means the workspace did not run on this commit,
  for example a code-only merge, so the wait succeeds at once.
- An unfinished run, including an auto-apply run shown as "Planned, auto-applying", is
  waited for.
- `action_required` means the run is held for confirmation. Every workspace auto-applies,
  so this fails with an error saying the workspace should be set to auto-apply, and the
  jobs that need the wait do not start.
- `success` or `neutral` (a discarded run) ends the wait.
- Any other conclusion, an errored or cancelled apply, ends the wait with a warning that
  the functions may not carry this commit's configuration, so the code still ships.
- Past `wait-minutes` the wait fails and the jobs that need it do not start; re-run it
  once the plane run finishes.

It is a workflow of its own, not inputs on `lambda-api-deploy.yml`, so that every job keeps
least privilege. The `wait` job declares `contents: read` and `checks: read`. GitHub
validates a nested job's permissions against the caller's grant even when the job is
skipped, so putting `checks: read` inside `lambda-api-deploy.yml` would fail every
caller that does not grant it. Only callers that call this workflow grant `checks: read`.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `plane-check-name` | string | required | The plane's check run name and App slug, `webbpulse-terraform`. |
| `workspace` | string | required | The workspace that applies the environment deployed next. |
| `wait-minutes` | number | `30` | How long the wait may take before it fails. |
| `poll-seconds` | number | `20` | Seconds between check run reads. |
| `runner` | string | `ubuntu-24.04` | |

### The caller

Call it without an `if:`, and list it in the deploy job's `needs:`. The deploy then
starts only once the wait succeeded, which it does at once on a commit the workspace did
not run on, and never after a failed or cancelled wait. A caller that adds an `if:` to the
wait must give the deploy
`if: ${{ !cancelled() && contains(fromJSON('["success", "skipped"]'), needs.plane-apply.result) }}`,
or a skipped wait skips the deploy too.

```yaml
on:
  push:
    branches: [staging]
    paths:
      - backend/**
      - terraform/**

jobs:
  plane-apply:
    permissions:
      contents: read
      checks: read
    uses: WebbPulse/.github/.github/workflows/plane-apply-wait.yml@v3
    with:
      plane-check-name: webbpulse-terraform
      workspace: Example-staging

  deploy:
    needs: [zip, plane-apply]
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/lambda-api-deploy.yml@v3
    with:
      environment: staging
      s3-bucket: ${{ needs.zip.outputs.s3-bucket }}
      s3-key: ${{ needs.zip.outputs.s3-key }}
      source-code-hash: ${{ needs.zip.outputs.source-code-hash }}
```

---

## `spa-deploy.yml`

Builds the frontend, syncs to S3 in three passes, and invalidates CloudFront. An
optional CodeArtifact npm login runs before the install. Left without a bucket, it
resolves the deploy environment from the branch and reads its target from that
environment's variables, as `lambda-domains-deploy.yml` does, so a product's frontend
deploy is one `uses:` call with no `resolve-env` job of its own.

### Waiting for the backend

Since 3.129.0 (PLAT-737). On 2026-12-17 a Standupless release's SPA went live at 10:09Z
while its backend deploy was still waiting on a DynamoDB index apply, so the new frontend
called the old API and every issue rendered empty fields. `backend-workflows` closes that
gap: it names the product's backend deploy workflows, one per line, by their `name:`, for
example `Deploy Backend`. When it is set, a `wait-backend` job runs first and the deploy
job starts only if that job succeeded.

The job reads the workflow runs on the same commit and branch
(`GET /repos/{repo}/actions/runs?head_sha=...`) and takes the newest run of each named
workflow, so a passing re-run supersedes a failed run:

| The newest backend run | What the SPA deploy does |
|---|---|
| Concluded `success` | Deploys. The run's own jobs, including its Terraform apply wait and its `/health` smoke, all passed. |
| Queued, waiting or in progress, for example held on a plane apply | Waits, reading again every `backend-poll-seconds`. |
| Concluded `cancelled` | Follows the later runs of that workflow on the branch whose heads contain this commit (3.152.0, PLAT-878). The newest one to finish decides, whatever is queued behind it (3.195.0, PLAT-1128): its success deploys, and its failure fails the deploy unless a newer one is still going. Until one finishes the job waits; with none by the timeout it fails. A cancelled run alone never deploys. |
| Concluded anything else (`failure`, `timed_out`, ...) | Fails with an error naming the run. Nothing is deployed. |
| Concluded `skipped` or `neutral` | Counts as no run, since it deployed nothing (3.195.0, PLAT-1128). |
| None on this commit and branch | Judges the newest backend run on an earlier commit this one contains, or a newer run that contains this commit (3.195.0, PLAT-1128). Its success deploys, its failure fails the deploy, and the job waits while it is going or was cancelled. With no such run the deploy fails, since nothing shows the API is live. A run on the commit is still expected for `backend-grace-seconds` (default 60) after this run was created, since runs for one push appear a few seconds apart. |

The backend deploy workflows need no change: the run conclusion already carries the
smoke result of `lambda-api-deploy.yml`, `lambda-domains-deploy.yml` and
`lambda-image-deploy.yml`. A commit with no backend change produces no run at all, but it still
contains the backend changes before it, whose deploy may be queued, cancelled or failed. The job
then reads that workflow's newest 100 runs on the branch (`GET /repos/{repo}/actions/workflows`
for its id, then `.../workflows/{id}/runs?branch=...`) under the same repository and event checks.
A `backend-workflows` name that no workflow or more than one has fails the deploy.
Runs on another branch never count, so a staging run on the same sha cannot release a
production SPA. A `workflow_dispatch` rollback deploys at once when the newest
backend deploy passed, and still waits on one that is in progress.

A newest run that was cancelled is usually one that concurrency superseded with a run for a
newer push, and the newer push may touch no frontend path, so no later SPA deploy would
follow it. Only then does the job read the branch's runs created since the cancelled one
(`GET /repos/{repo}/actions/runs?branch=...&created=>=...`) and compare each candidate head
with this commit (`GET /repos/{repo}/compare/{sha}...{head}`, `ahead` or `identical` counts).
Each head is compared once per wait. A head that does not contain the commit, such as after
a force push, is ignored. A stand-in must also share the cancelled run's `workflow_id` and
`head_repository.full_name` and be triggered by `push` or `workflow_dispatch`, so a fork pull
request run named like the backend on a branch named like this one cannot fake a pass; the
compare is only asked for runs that pass those checks.

The wait is bounded by `backend-wait-minutes` (default 90, at most 110 inside the job's
120 minute timeout) and polls no faster than every 120 seconds (`backend-poll-seconds`,
PLAT-318). Running out of time fails the deploy. A 5xx or rate limited read is retried at
the next poll; a 401, 403 or 404 fails at once, except a 404 from the compare, which means
the commits share no history and the head is ignored.

The wait job declares no `permissions` and inherits the calling job's grant, because a
declared `actions: read` would fail every caller that does not grant it, even with the job
skipped. A caller that sets `backend-workflows` therefore adds `actions: read` to its
calling job, beside the `contents: read` the deploy already needs and the compare reads; one that leaves it empty, the default, needs nothing new and deploys at once.

```yaml
jobs:
  deploy-frontend:
    permissions:
      actions: read
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/spa-deploy.yml@v3
    with:
      aws-region: us-west-2
      backend-workflows: Deploy Backend
```

### Resolving the environment

A job that `uses:` a reusable workflow can neither declare `environment:` nor read
environment scoped `vars`, which is why every product used to carry a `resolve-env` job
that bound the environment and republished its variables as outputs. The deploy job
does that binding itself now. Which environment it binds to:

1. `environment` set: that one, exactly as before.
2. `environment` and `s3-bucket` both empty: `production-environment` on a push to
   `production-branch`, `staging-environment` on every other branch.
3. `environment` empty and `s3-bucket` set: none, exactly as before.

The first step of the job then resolves the target on the bound environment. An explicit
`s3-bucket` keeps the caller's `s3-bucket` and `cloudfront-distribution-id`. An empty
one reads `vars[bucket-variable]` and, unless `cloudfront-distribution-id` is set,
`vars[distribution-variable]`. The `role-to-assume` and `codeartifact-domain-owner`
secrets win when passed; empty, they fall back to `vars[role-arn-variable]` and
`vars[codeartifact-domain-owner-variable]`. An empty bucket or role fails the job and
names the variable, or, with `skip-unconfigured: true`, warns and deploys nothing.

`staging-enabled-variable` names a variable that must be `'true'` before a branch other
than `production-branch` deploys. It is read on the bound environment, so it sees the
environment's value over the repository's. A gated run binds the environment and then
skips every later step, so it shows green with the reason in the step log.

`build-env-from-vars` maps a build variable to the environment variable it comes from,
either by name or as `{"variable": ..., "suffix": ...}`. An unset variable leaves its key
out of the build rather than setting it empty. `build-env-json` is merged on top, so a
literal that differs by branch is passed there with an expression on `github.ref_name`.

Before any pass, the job deletes `.bundle-budget/` from `build-output-directory`. That
is the size manifest `bundleBudgetPlugin()` from `@webbpulse/bundle-budget` writes into
the build output for the CI bundle budget; it describes the build and is never served.
Deleting it rather than filtering it lets the prune pass remove a copy an earlier deploy
uploaded. Since 3.101.0 (PLAT-620).

Three passes, in this order, so a deploy is never briefly broken:

1. **Hashed assets**, `max-age=31536000, immutable`, no `--delete`. The assets the
   currently served `index.html` references stay in place.
2. **Entry files** (`index.html` and anything else unhashed), `no-cache`, still no
   `--delete`. Once this lands the edge serves the new HTML, and both the new and the
   previous asset sets are present, so no request can miss.
3. **Prune**, `--delete` over the whole tree. Its only filters are the
   `delete-exclude` globs, empty by default.

Between passes two and three, `.well-known/apple-app-site-association`, when the build
output has one, is uploaded on its own with `Content-Type: application/json` and the
entry file cache header. Pass two excludes it, because `aws s3 sync` guesses
`binary/octet-stream` for a file with no extension and Apple requires JSON. Pass three
finds the object already current and leaves it alone, and still deletes it once a build
stops shipping the file. A build without it skips the step. The `spa-frontend` module
from v2.42.0 serves `/.well-known/` without the SPA rewrite, so the two together publish
the file for iOS universal links and passkeys.

Pass three is separate on purpose. The AWS CLI documents `--delete` as "Files that
exist in the destination but not in the source are deleted during sync. Note that
files excluded by filters are excluded from deletion." A `--delete` carried on either
filtered pass would therefore never prune what that pass filtered out, so stale hashed
assets would accumulate in the bucket forever. Pass three uploads nothing new, because
the first two passes already uploaded every source file, so the cache headers set
above are preserved.

`delete-exclude` keeps objects that something other than the build writes into the
bucket, such as a Lambda that renders `pages/<id>/status.json` next to a status page SPA.
Each line is one glob, relative to `s3-prefix`, passed as `--exclude` to pass three only,
so a glob may contain spaces; blank lines are ignored. The same AWS CLI rule that makes
the separate pass necessary is what protects these keys: an excluded destination key is
never deleted. Passes one and two ignore the input, so a build that does produce a file
under an excluded glob still uploads it, and pass three never removes it once the build
stops shipping it. Since 3.63.0 (PLAT-436).

### Rebuilding when a build variable changes

A frontend bakes `build-env-from-vars` values such as `API_BASE_URL` into its bundle, so
a deploy workflow filtered to `frontend/**` keeps serving the old value after Platform
changes the variable. `skip-unchanged: true` lets a caller drop that filter and run on
every push to `staging` and `main`, on a `schedule`, or on a `workflow_dispatch` that
Platform sends after it changes a variable, without rebuilding an unchanged frontend on
each one.

With it set, the role is assumed before the install, and a step after the checkout
hashes the committed trees of `fingerprint-paths` (default `working-directory` plus
`cache-dependency-path`), the resolved build environment, and `node-version`,
`package-manager`, `install-command`, `build-command`, `build-output-directory` and
`immutable-asset-globs`. It lists `<s3-prefix>/.spa-deploy/` in the bucket, which the
deploy role's `s3:ListBucket` already covers. When the key `.spa-deploy/<sha256>` is
there, the install, build, uploads and invalidation are skipped and the job is green;
otherwise the deploy runs as before, and its last step writes that empty marker object.
The prune pass deletes the previous marker, so the bucket holds one. A listing that
fails warns and deploys; a fingerprint path missing from the commit fails the job.

A change to the shared workflow itself does not change the fingerprint, so pass
`skip-unchanged: ${{ github.event_name != 'workflow_dispatch' }}` to force a rebuild by
hand. Values are hashed, never printed. Without `skip-unchanged` nothing changes. Since
3.109.0 (PLAT-639).

`/index.html` and `/` are always invalidated: `/` is what a visitor requests and
`/index.html` is what the origin serves for it. Hashed assets never need invalidating,
because a new build gives them new keys. `invalidation-paths` appends extra paths, and
`/*` invalidates everything. The invalidation then waits for completion so the job does
not report success before the edge is serving the build.

**Most callers should turn the invalidation off.** Pass two uploads the entry files with
`no-cache, no-store, must-revalidate`, and the `spa-frontend` module's default cache policy
is the managed CachingOptimized policy, whose minimum TTL is one second. CloudFront therefore
holds an entry file for about a second and refetches it from S3, so a deploy is live on the
next request with or without an invalidation. CloudFront bills invalidations per path
submitted, the first 1000 a month free and shared across the whole organisation under
consolidated billing, then USD 0.005 each, and a viewer request function that rewrites
`/about` to `/about/index.html` means the cache key is the rewritten path, so listing
`/about` matches nothing. Set `invalidate-cloudfront: false` unless the distribution gives
the entry files a real TTL; in that case invalidate `/*`, which counts as one path.

**Private packages.** A frontend that imports the shared `@webbpulse/*` packages needs
`codeartifact-domain`, `codeartifact-repository` and the `codeartifact-domain-owner`
secret. The login runs from the repository root, before the install, so `npm ci`
resolves the scoped packages. Setting `codeartifact-domain` also moves the OIDC role
assumption ahead of the install, since the login needs credentials; the single session
then carries through to the S3 and CloudFront steps. Leave `codeartifact-domain` empty
and the role is assumed after the build, exactly as before.

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `node-version` | string | `22` | |
| `working-directory` | string | `frontend` | |
| `package-manager` | string | `npm` | `npm` or `pnpm`. `pnpm` runs `corepack enable` before setup-node, so the caller's `package.json` must pin pnpm in `packageManager` with its `+sha512.` hash. |
| `cache-dependency-path` | string | `""` | Lockfile path for the setup-node cache, from the repository root. Empty derives `<working-directory>/package-lock.json`. See [Workspaces monorepos](#workspaces-monorepos). |
| `install-command` | string | `""` | Empty means `npm ci` or `pnpm install --frozen-lockfile`. |
| `build-command` | string | `npm run build` | |
| `build-output-directory` | string | `dist` | Relative to `working-directory`. |
| `build-env-json` | string | `{}` | JSON object of build variables. Overrides `build-env-from-vars` key by key. |
| `build-env-from-vars` | string | `{}` | JSON object mapping a build variable to a variable name, or to `{"variable": ..., "suffix": ...}`. Unset variables are left out. |
| `s3-bucket` | string | `""` | Empty resolves the target from the environment. See [Resolving the environment](#resolving-the-environment). |
| `s3-prefix` | string | `""` | Optional key prefix. |
| `cloudfront-distribution-id` | string | `""` | Empty skips the invalidation. |
| `invalidate-cloudfront` | boolean | `true` | `false` skips the invalidation even when a distribution id is set. The right value for a distribution whose entry files carry `no-cache` under a minimum TTL of a second or less. |
| `invalidation-paths` | string | `""` | Space separated **extra** paths. `/index.html` and `/` are always invalidated. Ignored when `invalidate-cloudfront` is `false`. |
| `immutable-asset-globs` | string | `assets/*` | Files treated as content hashed. |
| `delete-exclude` | string | `""` | Newline separated globs, relative to `s3-prefix`, that the prune pass never deletes, for objects a runtime writes into the bucket. Empty prunes everything the build did not produce. Since 3.63.0. |
| `aws-region` | string | required | |
| `environment` | string | `""` | GitHub Environment. Empty with `s3-bucket` empty resolves it from the branch. |
| `production-branch` | string | `main` | Branch that resolves to `production-environment`. |
| `production-environment` | string | `production` | |
| `staging-environment` | string | `staging` | Every branch other than `production-branch`. |
| `bucket-variable` | string | `FRONTEND_S3_BUCKET` | Read when `s3-bucket` is empty. |
| `distribution-variable` | string | `CLOUDFRONT_DISTRIBUTION_ID` | Read when `s3-bucket` and `cloudfront-distribution-id` are empty. Unset skips the invalidation. |
| `role-arn-variable` | string | `AWS_DEPLOY_ROLE_ARN` | Read when the `role-to-assume` secret is empty. |
| `codeartifact-domain-owner-variable` | string | `CODEARTIFACT_DOMAIN_OWNER` | Read when the `codeartifact-domain-owner` secret is empty. |
| `staging-enabled-variable` | string | `""` | Variable that must be `'true'` before a non production branch deploys. Empty leaves staging ungated. |
| `skip-unconfigured` | boolean | `false` | Warn and deploy nothing, instead of failing, when the bucket or the role resolves empty, or a value it uses is `unpublished`. |
| `concurrency-group` | string | `""` | Defaults to workflow plus ref. |
| `runs-on` | string | `ubuntu-latest` | |
| `codeartifact-domain` | string | `""` | Non empty enables the npm login before the install. |
| `codeartifact-repository` | string | `""` | Required with `codeartifact-domain`, validated at run time. |
| `codeartifact-namespace` | string | `"@webbpulse"` | npm scope to bind. Must start with `@`; the workflow fails when `codeartifact-domain` is set and this is empty or unscoped. See [Scope the npm login](#scope-the-npm-login). |
| `skip-unchanged` | boolean | `false` | Skip the build and upload when the bucket already holds this fingerprint. See [Rebuilding when a build variable changes](#rebuilding-when-a-build-variable-changes). Since 3.109.0. |
| `fingerprint-paths` | string | `""` | Newline separated paths from the repository root the fingerprint covers. Empty covers `working-directory` and `cache-dependency-path`. Since 3.109.0. |
| `backend-workflows` | string | `""` | Names of the backend deploy workflows, one per line, that must succeed on this commit before the SPA deploys. Empty deploys at once. |
| `backend-wait-minutes` | number | `90` | Minutes the backend wait may take before it fails and nothing is deployed. At most 110. |
| `backend-poll-seconds` | number | `120` | Seconds between workflow run reads during the wait. At least 120. |
| `backend-grace-seconds` | number | `60` | Seconds after this run was created during which a backend workflow with no run on the commit is still expected to appear. |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `tools/spa-deploy` the backend wait runs. Empty uses `job.workflow_sha`, the commit the caller pinned. |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | no | Writes the bucket and invalidates the distribution. Empty reads `role-arn-variable`. |
| `codeartifact-domain-owner` | no | Account id owning the domain. Empty reads `codeartifact-domain-owner-variable`; one of the two is required with `codeartifact-domain`. |

Outputs: none.

A caller that resolves from the branch, with the `FRONTEND_S3_BUCKET`,
`CLOUDFRONT_DISTRIBUTION_ID`, `AWS_DEPLOY_ROLE_ARN` and `API_BASE_URL` variables on its
`staging` and `production` environments and `CODEARTIFACT_DOMAIN_OWNER` on the
repository:

```yaml
on:
  push:
    branches: [main, staging]

permissions:
  contents: read

jobs:
  deploy-frontend:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/spa-deploy.yml@v3
    with:
      invalidate-cloudfront: false
      aws-region: us-west-2
      codeartifact-domain: webbpulse
      codeartifact-repository: npm
      concurrency-group: frontend-deploy-${{ github.ref_name }}
      staging-enabled-variable: STAGING_DEPLOY_ENABLED
      build-env-from-vars: >-
        {"VITE_API_BASE_URL": {"variable": "API_BASE_URL", "suffix": "/api/v1"}}
```

A caller that passes `environment`, `s3-bucket` and the `role-to-assume` secret itself
keeps working unchanged.

---

## `e2e.yml`

Verifies a **deployed** environment after its deploy jobs succeed, then publishes a check
run on the deployed commit so a release pull request can require a green staging run.

What it checks, through the real edge rather than a mock:

- **Route cut.** Every live gateway route is exercised and the access log entry is read back,
  so the assertion is that the expected `routeKey` and integration served the request.
- **Coverage.** Every OpenAPI operation matches a live route key under API Gateway
  precedence, with the authorizer attached exactly where the operation needs auth.
- **Reachability.** Every parameterless operation is called anonymously and as the durable
  e2e user, and the status must be one the specification declares, never a gateway 404, a
  403 from the gate, or a 5xx.
- **Identity.** Login, refresh, logout and JWKS, with the token's algorithm, issuer and
  audience checked against this environment. Staging additionally exercises minted tokens.
- **Frontend.** The web origin serves the app shell, a bad path still renders it, the bundle
  references the configured API base URL and none of the legacy route names, and a CORS
  preflight from the web origin allows the headers the shared client sends.
- **Browser.** Playwright for Python drives the deployed origin: sign in and sign out through
  the real UI, route guard behaviour, every declared route rendering clean, and each
  product-declared journey.

The suite lives in `webbpulse.e2e` and in each product's `e2e/` directory; this workflow only
supplies the environment and reports the result. The API and browser groups are one pytest
run, so there is a single suite step.

**Read-only production.** The full suite, sign in and browser journeys and every write
included, runs against staging only. After a production deploy the same workflow runs a
read-only smoke: anonymous, no sign in, no mutations, and no e2e user in production.
`read-only-environments` lists the environments that run this way and defaults to
`production`. When the environment the gate resolved is in that list the job exports
`E2E_READ_ONLY=true` and the plugin skips every signed-in and mutating test; otherwise it
exports `false`. In read-only mode `E2E_USER_EMAIL` and `E2E_USER_PASSWORD` are neither
resolved nor required, so a production Environment with no e2e user and no password secret is
the expected shape. The check run keeps the name `e2e (<environment>)` and its title and
summary say `read-only`, so a reader of the production check knows what was verified.

**Signed-in read-only on main.** Since 3.143.0 (PLAT-752). `read-only-signed-in: true` lets
a read-only production run sign in as the durable e2e user for the tests marked
`e2e_signed_in_read_only` (webbpulse-python 0.206.0 or later), and still make no mutations.
It is honoured only when all of these hold: the gate decided the run is read only,
`github.ref` is `refs/heads/main`, the event is not `pull_request` or `pull_request_target`,
a `workflow_run` trigger came from this repository's `main` and not from a pull request, and
the job runs in the `production` Environment. Then the job exports
`E2E_READ_ONLY_SIGNED_IN=true` and `E2E_USER_EMAIL`, and the `E2E_USER_PASSWORD` secret
reaches only the suite step, never the job environment, so the pre-suite command and every
other step never see it; a pre-suite command cannot supply it in this mode. The required
values check fails when the secret or the email is empty. The browser artifacts upload is
skipped, so no Playwright traces, videos, screenshots, HARs or storage state leave the
runner; the junit report still uploads. The check title says `read-only, signed in` and the
summary describes the mode. When the input is set but a condition fails, the gate prints a
notice naming the reason and the run stays anonymous, exactly as without the input.

**Secrets stay out of the log.** The job passes the SSM parameter name as
`E2E_GATE_SSM_PARAMETER` and the suite reads the SecureString itself with boto3 at run time.
Right after assuming the role, before any other step uses it, `Mask the access gate value`
reads the same parameter and registers the value with `::add-mask::`, so a failing test that
prints it shows `***`. It never exports the value, and it fails the job when the parameter is
set but cannot be read or is empty. Since 3.180.0 (PLAT-994). The e2e user's password
arrives as a secret, so GitHub masks it.

**The gate value is scrubbed from the artifacts.** A mask covers the log only. Before the
uploads, `Scrub the access gate value from the artifacts` replaces the value with `***` in
`e2e-results.xml` and everything under `e2e-browser-artifacts`, including inside `trace.zip`,
then reads every file again. It prints counts only. If the value cannot be read, a file cannot
be processed or the second scan still finds the value, the job fails, its check cannot pass
and neither artifact is uploaded. Without a gate parameter it does nothing. It covers the gate
value only (PLAT-998).

**The artifacts are scanned before upload.** Both uploads then go through
[`actions/scanned-upload`](#actionsscanned-upload), which looks for passwords, tokens, signed
cookies and signed URLs, and for the job's own password and AWS credentials by value. On a hit
that artifact is not uploaded, a warning names the rule, and the job's result does not change.
When the junit report is withheld, the check run says so and does not name the failed tests.
Since 3.185.0 (PLAT-1014).

**The gate cookie inputs.** The staging web origin sits behind the access gate, so browser and
frontend requests need minted CloudFront signed cookies. `gate-signing-key-ssm-parameter`,
`gate-key-pair-id` and `gate-cookie-domain` carry what the suite needs to mint them, and the
signing key is read from SSM by the suite so the PEM never reaches the workflow. All three are
empty in production, which has no gate.

**The gate key pair id comes from SSM.** Since 3.137.0 (PLAT-763). After the access gate's
key rotated, the suite read the new signing key from SSM but the old key pair id from the
hand-set `E2E_GATE_KEY_PAIR_ID`, so CloudFront refused every gated request. The
staging-access-gate module now publishes the id as a String parameter, `signing-key-pair-id`,
next to `signing-private-key`. Once the role is assumed, the suite job reads it from the same
prefix as `gate-signing-key-ssm-parameter` and exports it as `E2E_GATE_KEY_PAIR_ID`, and the
ZAP baseline mints its cookies with the same id:

- The parameter holds a CloudFront public key id (uppercase letters and digits, 12 to 32
  characters): the run uses it. When `gate-key-pair-id` or the variable names a different
  key, a notice says the variable is stale.
- The parameter is missing, unreadable, or not shaped like a key id: the run falls back to
  `gate-key-pair-id` or `E2E_GATE_KEY_PAIR_ID`, with a notice to bump the module.
- Neither yields a valid id: the step fails before the suite starts.

With no `gate-signing-key-ssm-parameter`, as in production, the step does nothing. The step
reads only the id, never the private key: the suite still reads the key with boto3, and the
ZAP baseline as before.

**The check run is always published** once the suite job runs, unless a push run yields to a
deploy that appeared during the Terraform wait. The last step runs under `if: always()` with
`checks: write` and creates a check named `check-name` on the `sha` input, defaulting to the
caller's `github.sha`. Its summary links the run, reports the suite outcome, and lists the
failed test ids parsed out of the junit report when one was written. The job itself still
fails on a red suite, so the deploy workflow goes red and GitHub notifies.

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `environment` | string | `""` | `staging` or `production`. Empty derives it from the deployed branch. |
| `sha` | string | `""` | Commit the check run lands on. Empty lets the gate resolve it. When set, it must be a full 40 character lowercase sha already on the branch the run is for, or the gate fails before anything else runs. Since 3.81.0 (SEC-45). |
| `deploy-workflows` | string | `""` | Comma separated deploy workflow names. The one whose successful run finished last owns the suite; list order breaks a tie. On a `push` run, any of them having a run on the commit, or having push filters that match the pushed diff, makes the push run yield; with neither, the push run owns the suite and verifies what is already deployed. Empty disables the sibling wait. |
| `newest-commit-only` | boolean | `false` | Staging only, with `deploy-workflows` set: verify only the newest commit on the branch and never hold a runner waiting for a deploy. See [Newest commit only](#newest-commit-only). The template sets it. Leave it off with `staging-turns: true`: this mode yields while any listed deploy on the branch is unfinished, a held one included, so the suite the turn waits for never starts. Since 3.131.0 (PLAT-708) |
| `staging-turns` | boolean | `false` | Set `true` when every listed deploy workflow runs [`staging-turn.yml`](#staging-turnyml) before its other jobs: a newer commit's deploy that is still held then neither delays nor supersedes the suite, a newer commit's Terraform run supersedes it, and a push run yields while an older commit's deploy is unfinished. Leave `newest-commit-only` off with it. Off, every rule is as it was before. Since 3.200.0 (PLAT-1076). |
| `production-branch` | string | `main` | Branch whose deploys mean production. |
| `read-only-environments` | string | `production` | Comma separated environments that run read only. Sets `E2E_READ_ONLY`. |
| `read-only-signed-in` | boolean | `false` | Let a read-only run on `main` in the `production` Environment sign in for the tests marked `e2e_signed_in_read_only`. Sets `E2E_READ_ONLY_SIGNED_IN`. See **Signed-in read-only on main** above. Since 3.143.0 (PLAT-752). |
| `api-base-url` | string | `""` | Empty reads `vars.E2E_API_BASE_URL`. |
| `health-path` | string | `"/health"` | Path under the API base URL whose JSON body carries the deployed commit as `commit`. See [Deploy check](#deploy-check). Since 3.132.0 (PLAT-737) |
| `backend-deploy-workflow` | string | `""` | The listed deploy that ships the backend. An older backend commit passes the deploy check only when this workflow's newest run on the branch deployed exactly that commit. Empty flags every mismatch. Since 3.132.0 (PLAT-737) |
| `enforce-deploy-sha` | boolean | `false` | Fail before the suite when the deploy check has a finding. False reports it only. Since 3.132.0 (PLAT-737). Since 3.138.0 (PLAT-769) a `/health` that answers without a valid `commit` is a finding when enforced. |
| `web-base-url` | string | `""` | Empty reads `vars.E2E_WEB_BASE_URL`. |
| `aws-region` | string | `us-west-2` | |
| `api-id` | string | `""` | API Gateway v2 api id. Empty reads `vars.E2E_API_ID`. |
| `access-log-group` | string | `""` | Empty reads `vars.E2E_ACCESS_LOG_GROUP`. |
| `gate-ssm-parameter` | string | `""` | Empty reads `vars.E2E_GATE_SSM_PARAMETER`. |
| `gate-signing-key-ssm-parameter` | string | `""` | Empty reads `vars.E2E_GATE_SIGNING_KEY_SSM_PARAMETER`. |
| `gate-key-pair-id` | string | `""` | Empty reads `vars.E2E_GATE_KEY_PAIR_ID`. Since 3.137.0 (PLAT-763) only a fallback for a gate whose module does not publish `signing-key-pair-id` yet. See the gate key pair id note above the table. |
| `gate-cookie-domain` | string | `""` | Empty reads `vars.E2E_GATE_COOKIE_DOMAIN`. |
| `user-email` | string | `""` | Durable e2e user. Empty reads `vars.E2E_USER_EMAIL`. Optional on a full run that can mint. |
| `working-directory` | string | `.` | Python project root with `pyproject.toml` and `uv.lock`. |
| `e2e-directory` | string | `e2e` | Directory pytest collects, relative to `working-directory`. |
| `install-command` | string | `uv sync --locked --only-group e2e` | |
| `seed-profile` | string | `""` | Staging seed profile as `module:object`, run with `python -m webbpulse.seed` before the suite. Staging only. See [Seeding staging before the suite](#seeding-staging-before-the-suite). Empty skips it. Since 3.118.0 (PLAT-714). |
| `pre-suite-command` | string | `""` | Run in `working-directory` inside the suite job, after the role is assumed, the e2e group is installed and the browser is ready, and just before pytest. See [Preparing credentials before the suite](#preparing-credentials-before-the-suite). Empty skips it. Since 3.108.0 (PLAT-627). |
| `python-version` | string | `3.13` | |
| `pytest-args` | string | `""` | Appended after the workflow's own arguments. Since 3.66.0 (PLAT-432) pytest always runs with `-rs`, so the log lists every skipped test with its reason. It also runs with `--tb=short`, even when this passes `-o addopts=`; a `--tb` here overrides it. |
| `browser` | string | `chromium` | Playwright browser the suite drives. |
| `page-budget-config` | string | `page-budget.json` | Page-load budget file under `working-directory`: timing thresholds, report-only counts and `runs`. The step logs the absolute path it resolved. Since 3.115.0 (PLAT-701) a missing or unreadable file, or an empty value, is an `::error` annotation and a job-summary line unless `page-budget-opt-out-reason` is set, and fails the job with `require-page-budget: true`. See [Frontend budgets](#frontend-budgets). Since 3.98.0 (PLAT-606). |
| `enforce-page-budget` | boolean | `false` | True fails on a page whose median ready, LCP or INP time is over its threshold, or a timed page left unmeasured or short of `runs`. Request and depth counts never fail. False warns, and since 3.115.0 (PLAT-701) prints a warning that the budget file is warn-only. Since 3.98.0; timing only since 3.103.0 (PLAT-623). |
| `page-budget-opt-out-reason` | string | `""` | Why this caller runs no page-load budget, such as an API-only suite. Set, the budget is skipped with a `::notice` and a job-summary line quoting the reason; a budget file that exists anyway fails the step. Since 3.115.0 (PLAT-701). |
| `require-page-budget` | boolean | `false` | True fails the job when the budget file is missing or unreadable, or `page-budget-config` is empty, and no `page-budget-opt-out-reason` is set. False reports the same error annotation without failing. The default flips to `true` once every caller has a budget file or an opt-out (PLAT-701). Since 3.115.0. |
| `browser-channel` | string | `""` | Playwright channel the suite launches, exported as `E2E_BROWSER_CHANNEL` for the `webbpulse.e2e` browser fixture (webbpulse-python 0.161.0, PLAT-575). `chromium` is Chrome for Testing, the full Chromium build; `chrome`, `msedge` and the other branded channels are installed with `playwright install --with-deps <channel>` after the browser itself. A channel needs `browser: chromium`, or the install step fails. Empty runs Playwright's default build, as before. Since 3.96.0 (PLAT-606). |
| `timeout-minutes` | number | `90` | Minutes the suite job may run before GitHub cancels it, so a hung run never blocks the next one queued in the concurrency group. |
| `headless` | boolean | `true` | Run the browser headless. |
| `check-name` | string | `""` | Empty derives `e2e (<environment>)`. |
| `legacy-route-names` | string | `""` | Comma separated, must not appear in the bundle. Empty reads `vars.E2E_LEGACY_ROUTE_NAMES`. |
| `identity-route-keys` | string | `""` | Route keys on which the staging access gate enforces an identity token: the list the product passes to the gate module as `identity_jwt_route_keys`, as a JSON array (`jsonencode(...)`) or a comma or newline separated list of `METHOD /path` keys. Empty reads `vars.E2E_IDENTITY_ROUTE_KEYS`. Sets `E2E_IDENTITY_ROUTE_KEYS` on staging runs only; any other environment never receives it, even from its Environment variables. With it, the suite checks each gate-only route's authorizer against the operation instead of skipping `test_authorizer_matches_the_operation` (webbpulse 0.131.0 or later). Since 3.66.0 (PLAT-432). |
| `mint-enabled` | boolean | `false` | Also turns on when the resolved KMS key id is non-empty. |
| `kms-key-id` | string | `""` | Empty reads `vars.E2E_KMS_KEY_ID`. |
| `issuer` | string | `""` | Empty reads `vars.E2E_ISSUER`. |
| `audience` | string | `""` | Empty reads `vars.E2E_AUDIENCE`. |
| `codeartifact-domain` | string | `""` | Empty skips the CodeArtifact auth step. |
| `codeartifact-index` | string | `codeartifact` | |
| `runs-on` | string | `ubuntu-24.04` | Pinned because Playwright's `install --with-deps` cannot resolve its font packages on the ubuntu-26.04 image that `ubuntu-latest` serves. Since 3.46.0. |
| `terraform-workspaces` | string | `""` | Comma separated plane workspace names whose runs on the deployed commit must finish first. Empty skips the wait. `none` declares no workspace yet and skips it with a notice. See [Waiting on Terraform runs](#waiting-on-terraform-runs). |
| `terraform-settle-seconds` | number | `60` | Seconds after the newest of those runs finished before the suite starts. |
| `terraform-timeout-minutes` | number | `20` | Minutes the wait may take before it fails the job. |
| `live-alias-targets` | string | `""` | JSON object of Lambda function name to alias list, the `lambda-api` module's `deploy_targets` output. Before the suite, every alias named here, in the environment variable `LAMBDA_DEPLOY_TARGETS`, or in an alias-qualified integration of the HTTP API is compared with `$LATEST`, and one that serves something else fails the check. Empty checks the variable and the API's integrations only. |
| `live-alias-reconcile` | boolean | `true` | Before that check, publish `$LATEST` and move the alias when only configuration lags: the code is the same and no canary is shifting the alias. Code lag is never promoted. `false` only reports lag. |
| `live-alias-canary` | string | `""` | The `lambda-api` module's `canary` output as JSON. Empty reads the environment variable `LAMBDA_CANARY`. See [Waiting out a canary before the live alias check](#waiting-out-a-canary-before-the-live-alias-check). |
| `live-alias-canary-wait-minutes` | number | `15` | How long that check waits for a canary in flight before it compares anyway. Keep it under `timeout-minutes`. |
| `staging-branch` | string | `staging` | Branch whose `e2e (staging)` check a hotfix pull request into `production-branch` is judged against. A pull request from this branch is a release, and the hotfix job does not run for it. |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `tools/hotfix-e2e` the hotfix job runs. Empty uses `job.workflow_sha`, the commit the caller pinned. |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | no | Reads the gateway, the access log group and the gate parameter. Empty reads `vars.AWS_DEPLOY_ROLE_ARN`. |
| `E2E_USER_PASSWORD` | staging only | Durable e2e user's password. Define it as an Environment secret on staging: the job runs under the target environment, so that value is the one read, and the repository-level value may stay unset. Production is read only, so the secret is unset there and the caller's mapping simply resolves empty. Not needed when `pre-suite-command` exports it at run time, or on a full run that can mint. `e2e-user-password` is the deprecated name. |
| `codeartifact-domain-owner` | no | Required when `codeartifact-domain` is set. Empty reads `vars.CODEARTIFACT_DOMAIN_OWNER`. |

Outputs: none. The result is the check run and the job conclusion.

The caller must grant `actions: read` so the gate can poll sibling deploy runs.

### Preparing credentials before the suite

`pre-suite-command` is the hook for a credential that must not be stored, such as a staging
e2e user password rotated on every run (SEC-56). A masked value cannot cross jobs as an
output, so the command runs in the suite job itself, with the role already assumed and the
project environment on `PATH`. It masks the value and exports it through `GITHUB_ENV`, and
every later step, pytest included, reads it:

```yaml
    with:
      pre-suite-command: >-
        password=$(python -m e2e.rotate_password) &&
        echo "::add-mask::$password" &&
        echo "E2E_USER_PASSWORD=$password" >> "$GITHUB_ENV"
```

With the hook set, an empty `E2E_USER_PASSWORD` no longer fails the required-values check,
so the caller drops the `E2E_USER_PASSWORD` secret mapping and any placeholder. A step after
the command checks it instead, and fails before pytest starts when a full run still has no
password and cannot mint. Read-only runs skip that check. The command arrives through the step's `env` and
runs with `eval`, the same way `install-command` does, so it is never interpolated into the
script. It gets no token and no permission the job did not already hold. When it fails, the
suite does not run and the check run says the pre-suite command failed. Since 3.108.0
(PLAT-627).

### Waiting out a canary before the live alias check

A backend deploy can still be in its CodeDeploy canary when the suite job starts: `$LATEST`
already holds the new code while `live` serves the old version, so the live alias check would
fail on code that is fine. With `live-alias-canary`, or the environment variable
`LAMBDA_CANARY` when the input is empty, set to the lambda-api module's `canary` output, the
check first lists the deployments in flight on that deployment group (`Created`, `Queued`,
`InProgress`, `Ready`) and waits for them to finish, for at most
`live-alias-canary-wait-minutes` (15 by default). Only then does it compare. A canary that
promoted passes; one that rolled back leaves `live` on the old code and fails with the usual
lagging message. The e2e role needs `codedeploy:ListDeployments` and `codedeploy:GetDeployment`
on the deployment group. Without `ListDeployments` the check says so and waits only while the
alias's routing is weighted. Empty or `null` waits for nothing. Since 3.149.0 (PLAT-864).

### Seeding staging before the suite

`seed-profile` takes a `module:object` reference, such as `e2e.seed:PROFILE`, to a
`webbpulse.seed` profile in the caller's repository. When it is set and the gate resolved
`staging`, the suite job runs `python -m webbpulse.seed --profile <ref> --report <file>` in
`working-directory`, under the staging Environment's OIDC role and with `ENVIRONMENT=staging`.
The step comes after the Terraform wait, the AWS credentials, the live alias check and the e2e
group install, and before the browser install and the suite, so every suite and page-load run
measures the same organisation. The CLI's Markdown report (reads, writes, skipped, elapsed) is
appended to the job summary.

The seed reuses the environment `install-command` built and installs nothing of its own, so a
seed whose manifest already matches finishes in seconds. That environment needs
`webbpulse[dynamodb]` 0.186.0 or later, and the profile's module must import from it: with the
template's `uv sync --locked --group e2e` the project itself is installed, while
`--only-group e2e` imports the profile from `working-directory` with only the e2e group's
dependencies. A missing `webbpulse.seed` fails the step before anything is written.

Production never seeds. The step's condition requires the gate's environment to be `staging`,
so a production run skips it even when the caller passes the same `seed-profile`; the
script refuses any other environment again, and the library's own guard refuses anything but
`local`, `test` or `staging`. A guard refusal (exit 2) or any other failure fails the job before
the suite starts. Since 3.118.0 (PLAT-714).

### The caller

The workflow carries the gate, the environment resolution and the value lookup, so a caller
is a trigger block and a `uses:`. This is the standard shape for every product, kept as
[`templates/e2e.yml`](../../templates/e2e.yml) to copy:

```yaml
name: E2E

on:
  workflow_run:
    workflows: ["Deploy Backend", "Frontend Deploy"]
    types: [completed]
    branches: [main, staging]
  push:
    branches: [staging, main]
  pull_request:
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read
  actions: read
  id-token: write

concurrency:
  group: e2e-${{ github.event.workflow_run.head_branch || github.ref_name }}-${{ github.event.workflow_run.head_sha || github.sha }}
  cancel-in-progress: true

jobs:
  e2e:
    permissions:
      contents: read
      actions: read
      id-token: write
      checks: write
    uses: WebbPulse/.github/.github/workflows/e2e.yml@99294ae4226e3d5de8d091744a8dae16b119c094 # v3.169.0
    with:
      deploy-workflows: "Deploy Backend, Frontend Deploy"
      newest-commit-only: true
      terraform-workspaces: ${{ (github.event.workflow_run.head_branch || github.ref_name) == 'main' && 'Example' || 'Example-staging' }}
      working-directory: backend
      install-command: uv sync --locked --group e2e
      pytest-args: "--no-cov"
    secrets:
      E2E_USER_PASSWORD: ${{ secrets.E2E_USER_PASSWORD }}
```

The `push` stanza is what gives every `staging` and `main` commit a check run. Every deploy
workflow is path filtered to application code, so a merge that only changes `terraform/`,
docs, CI or anything else outside those paths starts no deploy and therefore no
`workflow_run` e2e. Without the stanza no `e2e (staging)` is ever published on that commit,
and the release pull request waits on a required check that cannot arrive. Leave `paths` off:
the gate, not the trigger, decides whether the push run or a deploy-triggered run owns the
suite, so a commit that touches both application code and anything else still gets exactly
one suite. Pass `terraform-workspaces` so the suite runs after the plane's apply.

`deploy-workflows` must list the same workflow names as the `workflow_run` trigger. List
order only breaks a tie between deploys that finished in the same second. `actions: read` is what lets the gate poll sibling runs, and `checks: write`
must be granted on the calling job, not only inside this workflow, because a reusable workflow
can never hold a permission its caller did not.

The concurrency group is one per verified commit, and `cancel-in-progress: true` lets only a
newer run for the **same** commit cancel an older one: a second deploy's e2e run replaces the
first one's while its gate is still waiting on the sibling, and a re-run of a deploy replaces
the run it supersedes. Runs for different commits never share a group. A group per branch
would let an older commit's late `workflow_run` run displace a newer commit's pending push
run, which leaves the branch head with no check run, and a staging and a production run would
cancel each other.

With `newest-commit-only` the run-level group stays per commit, and the suite job adds its own
group, one per caller workflow and environment, with `cancel-in-progress: false`. A running
suite is never cancelled; GitHub keeps one suite job pending behind it, and a newer pending job
replaces the older one, so a burst of staging merges runs the suite at most twice. Production
and dispatched runs keep a group per run.

**The check is open from the gate on.** Since 3.150.0 (PLAT-872), the gate creates
`e2e (<environment>)` as `in_progress`, linked to the run, as soon as it accepts the run, and
every later step updates that same check run. A run waiting for the suite slot says so and
links the run that holds it. A `finalize` job, which needs only `checks: write`, completes the
check on every path: a cancel, a timeout, a setup failure or a replaced pending job ends it
`cancelled` or `failure`, never a pass and never left open.

**The slot holder yields to a newer commit.** With `newest-commit-only`, the suite polls every
two minutes for a newer commit on the branch whose check is waiting for the slot. When it finds
one, it stops its own suite, publishes `cancelled` titled `yielded the suite slot to <sha>`, and
the waiter starts. The bound is alternation: a run that received the slot from a run that
yielded never yields itself, so at least every second slot holder finishes its suite, and the
branch head gets a result within about two suite durations after merges stop. A run that
cannot read the previous holder from the Checks API does not yield. No extra permission is
involved: the yield is the holder stopping itself, never one run cancelling another.

Two GitHub rules shape the caller. A `workflow_run` or `workflow_dispatch` workflow only exists
once its file is on the default branch, so a caller merged to `staging` alone never fires; land
the identical file on `main` first. And a `workflow_run` run always executes on the default
branch, so the `staging` GitHub Environment's deployment branch policy must allow the default
branch as well as `staging`.

The symptom of the missing policy entry is a staging suite that fails in about a second, before
its first step, with "Branch main is not allowed to deploy to staging due to environment
protection rules", and no `e2e (staging)` check run is ever published, so the release pull
request waits on a check that cannot arrive. Add the default branch to the policy once per
repository:

```bash
gh api repos/<owner>/<repo>/environments/staging/deployment-branch-policies -f name=main -f type=branch
```

### Hotfix pull requests

A hotfix branches from `main` and opens a pull request into `main`. Where `main` requires
`e2e (staging)`, that pull request can only merge once the check sits on its head commit, and
the staging suite never runs on a hotfix commit. The `pull_request` stanza in the caller lets
the `hotfix` job earn the check instead: it publishes `e2e (staging)` from GitHub Actions on
the pull request's head commit, with success only when

- every file the pull request changes against `main` has the same content and mode on the
  `staging-branch` head, a file it deletes or renames away is gone from staging too, and
- that staging head carries a green `e2e (staging)` check run from GitHub Actions. While it is
  still running the job reads it again every two minutes for up to half an hour.

A head commit already on `staging-branch` (an ancestor of its head), such as a `release/*`
branch the auto-release cut from an older staging commit, is read first on its own: when the
staging pipeline published a green `e2e (staging)` on that commit, the job publishes success
without comparing it with the newer staging head. Only check runs carrying the pipeline's
external ids (`e2e-run`, `e2e-slot:waiting`, `e2e-slot:held`, `e2e-slot:yielded`) count there,
so a check run the hotfix job published can never certify a commit. Otherwise the head is
compared with the staging head as above.

Anything else publishes a failure naming the paths staging does not hold, or the state of the
staging e2e. **Land the change on staging first**: open the same change as a pull request
into `staging`, merge it, let `e2e (staging)` pass on the staging head, then open the hotfix
into `main` (or re-run its `hotfix` job) and merge it. Back-merge `main` into `staging`
afterwards as usual.

The job reads trees only (`tools/hotfix-e2e/hotfix_e2e.py`, checked out from this repository
at the called commit) and never runs the pull request's code. It holds `contents: read` and
`checks: write`, runs on `pull_request` and never `pull_request_target`, and skips a pull
request from a fork, whose token cannot write checks. A pull request whose head is the
`staging-branch` is a release; the hotfix job does not run for it and the staging push run's
check carries it as before. The gate, and so the deployed suite and ZAP, skip every
`pull_request` event, so adding the stanza never runs the suite against a pull request.

### The gate

The first job decides whether this run owns the suite, which commit it verifies, and which
environment it targets.

Before anything else, a set `sha` input is checked. It must be a full 40 character lowercase
commit sha, and the compare API between the branch the run is for and that sha must report
`identical` or `behind`, so the sha is already on the branch. The branch is the triggering
deploy's `head_branch` on a `workflow_run`, and `github.ref_name` otherwise. Any other answer
fails the gate, so a dispatch cannot point the suite, which runs with the Environment's
credentials and publishes `e2e (<environment>)`, at a commit from a fork or an unmerged branch.
Since 3.81.0 (SEC-45).

- When `deploy-workflows` is empty, or on any event that is not `workflow_run`, `push` or
  `workflow_dispatch`, the run owns the suite. The commit is the `sha` input or
  `github.sha`, and the environment is the `environment` input or derived from
  `github.ref_name`.
- On `workflow_dispatch` with `deploy-workflows` set, the commit and environment are found the
  same way. Since 3.203.0 (PLAT-938) the gate then waits up to 30 minutes for every listed
  deploy on that commit. If one ended without a success, it publishes the failed check and the
  suite does not run. It does the same when the latest finished run of a listed deploy, on that
  commit or an older one, did not succeed. If one is still unfinished after the wait, the run fails and publishes no
  check. A run that had to wait yields when another run opened the check after the last deploy
  finished, so one suite judges the commit. With `staging-turns` on, the run also fails without
  a check while a listed deploy of an older commit is unfinished.
- On `push` with `deploy-workflows` set, the commit is the `sha` input or `github.sha` and the
  environment is derived from the pushed branch the same way. The gate looks up runs of every
  listed name on that commit. If any exists, whatever its state, the run that deploy triggers
  owns the suite: the push run yields with a notice and publishes no check run.
- With no run yet, the gate has to tell "no deploy will run for this commit" apart from "a
  deploy has not been queued yet". Neither the absence of a run nor a timeout settles that on
  its own, so it asks what GitHub asked: it checks out `.github/workflows` at the pushed
  commit (sparse, without credentials), and evaluates each listed workflow's `on.push`
  `branches`, `branches-ignore`, `tags`, `paths` and `paths-ignore` filters against the
  pushed diff, which it reads from the compare API between `github.event.before` and the
  commit. Patterns follow GitHub's filter syntax: `*`, `**`, `?`, `+`, character classes and
  ordered `!` negations.
- When a listed workflow's filters match, its run is expected, so the gate polls for it every
  2 minutes for up to 6 minutes and yields as soon as it appears. When no listed workflow's
  filters match, nothing deploys this commit: the gate waits 30 seconds, looks once more for a
  run in case a deploy has a trigger it could not see, and otherwise owns the suite, which
  verifies what is already deployed. A green no-op is never published, because the deployed
  state is what `main` will receive.
- An answer the gate cannot compute counts as expected: a new branch with no `before`, a
  refused compare, a diff of 300 or more files (where GitHub runs every filtered workflow), no
  `yq` on the runner, a listed name with no workflow file, a file that does not parse, or a
  workflow with a `workflow_run` trigger. An expected deploy that never starts leaves a
  warning, and the push run owns the suite, so the commit still gets its check run.
- Before owning the suite the gate waits, every 2 minutes for up to 20 minutes, until no
  listed deploy is still queued or running on the branch for another commit, so the suite
  verifies a settled environment rather than one an earlier merge is half way through
  deploying. If one is still running after that, a warning says so and the suite runs anyway.
- A commit that deploys nothing inherits whatever the branch last deployed, so the gate then
  reads the listed deploys' runs on the branch. If the latest finished run of any of them did
  not conclude `success`, `neutral` or `skipped`, the environment does not hold the branch's
  code: the suite does not run and the check is published as a failure on the commit, naming
  that run. Re-run or fix the deploy to green and the next e2e run verifies the head. A refused
  runs list leaves a warning and the push run owns the suite. Since 3.148.0 (PLAT-855)
- A deploy can still be queued after the push run's gate decided. The suite job therefore
  looks again once the `terraform-workspaces` wait has finished, and if a listed deploy now
  has a run on the commit it yields the same way, skipping the suite and the check run.
- On `workflow_run` the commit is the deploy's `head_sha`, and the environment is
  `production` when the deploy's branch equals `production-branch` and `staging` otherwise.
  An explicit `environment` input wins over the derivation.
- Each name in `deploy-workflows` is then polled on that commit, every 2 minutes for up to
  30 minutes, which keeps the gate inside the repository's shared REST budget. A name with
  **no run on the commit** was path filtered and is ignored. A name still running is waited
  for. A run that concluded `success`, `neutral` or `skipped` is green.
- A name whose every run on the commit concluded anything else (`failure`, `cancelled`,
  `timed_out`, `startup_failure`) means the environment does not hold the commit. The gate
  stops waiting at once, skips the suite, and publishes `e2e (<environment>)` as a
  **failure** on that commit, naming the deploy run and its conclusion. Whichever e2e run
  sees the failure first publishes it, so a sibling deploy that finishes later may add a
  second, identical failure. A cancellation counts: on a busy staging branch a deploy that a
  newer commit superseded leaves a red check on the superseded commit, which is accurate,
  and the branch head always carries its own deploy's result.
- If the deploys are still running after 30 minutes the gate warns and yields; the e2e run
  that the last deploy's completion triggers decides the check.
- Ownership is deterministic: once every name is green, the deploy whose latest green
  run finished **last** (the run's `updated_at`) owns the suite, and list order breaks a tie.
  Only the e2e run triggered by that exact run id and attempt runs the suite; every other
  triggering run yields, so two green deploys on one commit produce exactly one suite run
  rather than two.
- A deploy that failed and is re-run to green is therefore the last to turn green, so its own
  e2e run owns the suite, and its check run replaces the failure published earlier. Earlier releases let the first listed deploy always own the suite,
  and a re-run of any other deploy yielded to a gate that had already skipped, leaving the
  commit unverified.
- The gate does not look for an earlier e2e run that ran the suite instead. A `workflow_run`
  run carries the default branch head as its `head_sha`, not the deployed commit, so staging
  e2e runs cannot be found by commit, and two gates evaluating at the same moment would both
  see no suite yet and both run it.

### Newest commit only

Since 3.131.0 (PLAT-708). The per-commit gate above holds a runner for up to 30 minutes on
every deploy and for up to 20 minutes on every push while an earlier deploy settles. On a busy
staging branch that parks one runner per merge, and every one of them verifies a commit that
the next merge is about to replace. A release pull request only needs `e2e (staging)` on its
head, which is the staging branch head, so with `newest-commit-only: true` a staging run
verifies only that head and never waits for a deploy. Production, dispatched runs, and runs
with the input off keep the per-commit gate.

- **Superseded commits get no check.** A push run whose commit is no longer the branch head
  yields at once. A `workflow_run` run whose deployed commit is behind the head verifies the
  head instead. A commit that is no longer the head is never a release head, so a missing
  check on it blocks nothing.
- **Nobody waits on a deploy.** Whenever any listed deploy is queued or running anywhere on
  the branch, the run yields at once with a notice: that deploy's completion triggers another
  run that decides. A push whose filters expect a deploy looks once more after 100 seconds,
  and owns the suite if none started, so the commit still gets its check.
- **The last finished deploy decides.** With nothing in flight, only the run triggered by the
  listed deploy run that finished last on the branch (its `updated_at`, then run id) runs the
  suite, on the branch head. Every other triggering run yields, so a burst of deploys runs the
  suite once.
- **A failed deploy fails the head.** If the latest run of any listed deploy on the branch did
  not conclude `success`, `neutral` or `skipped`, the environment does not hold a green build,
  and `e2e (staging)` is published as a failure on the head, naming that run. A later green
  run of the same deploy replaces it, because only each deploy's latest run counts.
- **The head always gets a check.** The last event on the branch, a push or a deploy
  completion, always finds nothing in flight and so owns the suite for the head. Re-running
  that e2e run owns again.
- If GitHub refuses the branch's run listing, a `workflow_run` run falls back to the
  per-commit wait and a push run owns the suite with a warning, so a check is never skipped
  for lack of an answer. A refused branch lookup treats the run's commit as the head.

### Deploy check

Since 3.132.0 (PLAT-737). On 2026-12-17 a Standupless release's frontend went live while its
backend deploy was still waiting on a Terraform apply, so the new SPA called the old API. The
suite job therefore checks, before the suite starts, that the environment holds the commit it
verifies:

- **The backend's commit.** It reads `api-base-url` plus `health-path` and compares the JSON
  body's `commit` field, the full 40 character sha the backend was built from, with the
  verified commit. A backend that reports an older commit is a finding, unless
  `backend-deploy-workflow` is set, the reported commit is an ancestor of the verified one, and
  that workflow's newest run on the branch deployed exactly the reported commit: then the
  backend had nothing newer to ship.
- **Pending deploys.** Any listed `deploy-workflows` run on the verified commit that has not
  completed is a finding.
- A `commit` that is missing, null, or anything but a 40 character lowercase hex sha means
  unknown. Report-only, it passes with a notice. Since 3.138.0 (PLAT-769), with
  `enforce-deploy-sha: true` it is a finding that fails the step: an enforced check that
  cannot see the backend's commit would otherwise pass without checking anything.
- A `/health` that does not answer passes with a notice, enforced or not. The suite's
  reachability tests judge an unreachable backend.

The check lands report-only, per PLAT-726: findings are warnings, go to the job summary, and
are named in the `e2e (<environment>)` check run, whose conclusion they do not change. With
`enforce-deploy-sha: true` a finding fails the step, the suite never starts, and the check run
is a failure that names it. Turn it on once the product's `/health` reports `commit` and a few
staging runs show no false findings.

### Waiting on Terraform runs

A deploy and the Terraform apply for the same merge start together, so the suite can race
the apply, or IAM changes the apply made that are still propagating. A caller whose deploy
pairs with plane workspaces names them in `terraform-workspaces`, and the first step of the
suite job then waits for them. Leaving the input empty skips the step, so callers that do
not pass it behave as before.

The wait needs no plane credential. The WebbPulse Terraform plane reports every VCS run back
to GitHub through its App: a `webbpulse-terraform/<workspace>` check run on the commit the
run is for, and a `webbpulse-terraform` aggregate on every push it ingests. The step reads
those check runs on the deployed commit with the job's own `github.token`, which the
`checks: write` the caller already grants covers, so nothing long lived is minted or stored.

- Until the aggregate exists the plane has not picked the push up yet, so the step waits.
  If it is still missing after 30 seconds and none of the 10 commits before this one carries
  it either, the repo has no workspace on the plane, and the job fails at once with an error
  naming the repo and the workspaces instead of waiting out the timeout. Wire the workspace
  in WebbPulse-Platform, or pass `terraform-workspaces: none` until it exists, which skips
  the wait with a notice saying so.
- For each named workspace it takes the newest check run of that name from the plane's App,
  so only the newest one counts.
- A workspace with no check run on the commit did not run for it and is skipped.
- A run that is queued, planning, applying or auto-applying is waited for. Between its plan
  and its apply an auto-apply run shows in progress as "Planned, auto-applying", so the
  wait lasts until the apply finishes. On production that means the read-only smoke always
  runs after the production apply.
- A run held for confirmation completes as `action_required` and fails the job at once.
  Every WebbPulse Terraform workspace auto-applies, production included, and the
  speculative plan on the pull request is the only gate, so a held run means the workspace
  is not set to auto-apply. The error names it; set auto-apply on it in
  WebbPulse-Platform, discard the held run, and re-run the job.
- A run that concluded `success` or `neutral` (a discarded run) counts as done. A run that
  errored or was cancelled means the environment does not hold the commit: once nothing is
  active the job fails with an error naming the workspace, the suite does not start, and the
  published `e2e (<environment>)` check is a failure.
- Once nothing is active the step waits until `terraform-settle-seconds` have passed since
  the newest finished run, which is usually less than the full window by the time the deploy
  is done.
- The check runs are polled every 20 seconds. If something is still active after
  `terraform-timeout-minutes`, the job fails with an error naming the workspaces and the run
  state it was waiting on, and the published `e2e (<environment>)` check says the suite
  never started.

Name the workspaces for the environment the run targets. A caller with one job per
environment passes a literal on each, and a caller with a single job picks by branch:

```yaml
      terraform-workspaces: ${{ (github.event.workflow_run.head_branch || github.ref_name) == 'main' && 'Example' || 'Example-staging' }}
```

Workspace names are case sensitive, as they are in `wp-tf -w`.

### Environment variables

Every value resolves as the explicit `with:` input when non-empty, and otherwise as a
variable on the GitHub Environment the gate selected. Products that follow the convention set
variables and pass no value inputs at all.

| Variable | staging | production |
| --- | --- | --- |
| `E2E_API_BASE_URL` | required | required |
| `E2E_WEB_BASE_URL` | required | required |
| `E2E_USER_EMAIL` | required unless minting is on | unset |
| `AWS_DEPLOY_ROLE_ARN` | required | required |
| `E2E_API_ID` | required | required |
| `E2E_ACCESS_LOG_GROUP` | required | required |
| `E2E_ISSUER` | required | required |
| `E2E_AUDIENCE` | required | required |
| `E2E_LEGACY_ROUTE_NAMES` | optional | optional |
| `CODEARTIFACT_DOMAIN_OWNER` | with `codeartifact-domain` | with `codeartifact-domain` |
| `E2E_GATE_SSM_PARAMETER` | required | unset |
| `E2E_GATE_SIGNING_KEY_SSM_PARAMETER` | required | unset |
| `E2E_GATE_KEY_PAIR_ID` | fallback, until the gate module publishes `signing-key-pair-id` | unset |
| `E2E_GATE_COOKIE_DOMAIN` | required | unset |
| `E2E_KMS_KEY_ID` | required | unset |

`E2E_USER_PASSWORD` is an Environment **secret**, not a variable, and is the one value the
caller still passes through `secrets:`. It is staging only, and so is `E2E_USER_EMAIL`:
production runs read only, so neither is resolved or required there.

A full run that can mint requires neither (PLAT-982), because the suite creates
its own ephemeral user. That needs `webbpulse` 0.240.0 or later: an older version still refuses
at collection without them. A product whose deployment does not offer the ephemeral user route
keeps both set, because its suite signs in as the durable user even when it mints.

The gate variables and `E2E_KMS_KEY_ID` are unset in production because production has no
access gate and refuses minted tokens. Minting turns on when the resolved `E2E_KMS_KEY_ID` is
non-empty or `mint-enabled` is true, so leaving the production variable unset is what keeps
minting to staging.

A step before anything else lists every required value that resolved empty in one error, so a
missing variable fails in seconds rather than midway through the suite.

**Explicit inputs are overrides.** A product that cannot use the variable names, or that needs
a value the convention does not cover, passes it with `with:` and that wins. The inputs are
unchanged, so a caller written against the earlier tag keeps working.

**Every `E2E_` variable is forwarded, not just the table.** The table lists the names this
workflow resolves itself. Before anything else runs, a step reads the calling repository's
Environment variables and exports every name beginning with `E2E_` to the suite, so a product
that needs a value this workflow has never heard of, `E2E_RUN_ROLE_ARN` for example, sets it
as an Environment variable and the plugin reads it. A name the workflow already resolved from
an input or a secret is left alone, so explicit inputs still win and `E2E_USER_PASSWORD`
remains an Environment secret. Adding a new `E2E_` name needs no change here and no new tag.

**`E2E_RUN_ID` is unique per attempt.** The workflow sets `E2E_RUN_ID=<run_id>-<run_attempt>`,
matching `e2e-local.yml`. The plugin derives ephemeral slugs from it, so a re-run gets fresh
slugs instead of colliding with the previous attempt's resources that are still in their
deletion grace period, which the API rejects with a 409.

**Branch protection.** `e2e (staging)` is the required check for the release pull request into
`main`. Add it, or whatever `check-name` resolves to on staging, to the required status checks
on `main` in the product's ruleset. The staging deploy publishes that check on the commit it
deployed, and the release pull request from `staging` to `main` carries the same commit, so a
red staging run blocks promotion. The production run is a read-only smoke that reports only:
it publishes `e2e (production)` after the fact and is never a required check.

**A newer deploy supersedes the run.** Two merges a minute apart can deploy the newer commit
while the older commit's suite is still running, and the older suite then fails against an
environment that no longer holds its commit. Just before publishing, the suite job lists the
runs of every `deploy-workflows` name on the run's branch created since the verified commit was
committed. It compares the verified commit with each other commit those runs deploy, skipping
runs that are still queued or concluded `skipped`. When the compare API reports one as
`ahead`, a descendant on the branch, the environment has moved on: the check run is published
as **neutral**, titled `superseded by <sha>`, and the summary names the deploy and the suite's
result. A superseded run never reports a pass, the ZAP baseline is skipped, and the newer
commit's own run publishes the real result. Since 3.150.0 (PLAT-868), only a superseded run
whose suite fully passed is neutral; one whose suite failed, or that never finished it,
publishes **failure**, because neutral counts as passing and an unfinished run never does. A deploy of an older commit, such as a re-run, never supersedes a newer one, so
the branch head always gets a real result. A cancelled suite stays `cancelled`. An API error
leaves a warning and keeps the suite's result. This replaces a per-environment
`cancel-in-progress` group, which would cancel the older suite only once the newer commit's
e2e run started, after its deploys finished, and would reintroduce the displacement the
per-commit group avoids. Since 3.93.0 (PLAT-581). With `staging-turns: true`
(since 3.200.0, PLAT-1076) a newer run that did not succeed counts only once a job other than its
[`staging-turn.yml`](#staging-turnyml) checks has started, so a deploy still held by its turn,
or cancelled before it, leaves the suite's result alone. The jobs of every attempt count, so a
re-run held by its turn still counts when an earlier attempt changed staging. An unknown job, a
failed read or a run of more than 100 jobs counts as a change. The plane applies a commit's
Terraform on merge, before its deploy gets a turn, so a `webbpulse-terraform/<workspace>` run of a
newer commit on any `terraform-workspaces` entry supersedes the suite too, unless it is still
queued, planned no changes, was discarded or gave way to a newer commit.

With that input the push gate looks only at deploys of older commits, because a newer one may be
holding for this very suite. It yields without a check run as soon as it finds an unfinished one,
since a turn can hold it for an hour and staging lacks that commit until then. The caller's
`workflow_run` job must then verify the branch head once that deploy settles.

**Which check suite the check lands in.** The suite job publishes `e2e (<environment>)` through
the Checks API with the job's `github.token`, and GitHub files that check run into the oldest
GitHub Actions check suite already on the commit. A ruleset counts a required check only when
it sits in a suite created by a `push` or `pull_request` event. The `push` trigger in the
caller is what guarantees every `staging` and `main` commit has such a suite before any check
is published on it. A `workflow_dispatch` run on a commit with no push or pull_request suite
publishes into its own dispatch suite, the ruleset reports the check as "expected", and the
release pull request shows BLOCKED with every check green. A dispatched run therefore writes a
warning to its job summary.

**Manual fallback.** When a staging head has no `e2e (staging)`, or a red one to retry, re-run
the push run of the caller on that commit instead of dispatching a new one, so the check lands
in the push suite:

```bash
gh run list --workflow e2e.yml --event push --commit <sha> --json databaseId --jq '.[0].databaseId'
gh run rerun <push E2E run id>
```

Do not use `gh workflow run e2e.yml --ref staging` for this; its check may not count.

**Release step.** Merge a release pull request only when `gh pr view <n> --json mergeStateStatus`
reports `CLEAN`. If it shows `BLOCKED` while every listed check is green, the ruleset is not
counting a check: report it to the hub with the pull request and the commit, and wait. Never
merge it by API, with an admin bypass, or by any other route.

### ZAP baseline

Since 3.76.0 (SEC-12). Set `zap-baseline: true` and a staging run also gets an OWASP ZAP baseline scan, in its own
`zap baseline` job after the suite. The baseline spiders each target for
`zap-spider-minutes` and passively inspects the responses for missing security headers,
cookie flags and information leaks. It never runs an active scan, and nothing it finds is
an attack against the environment.

| Input | Default | Meaning |
| --- | --- | --- |
| `zap-baseline` | `false` | Opt in. Off, the job is skipped. |
| `zap-target-urls` | the web base URL | Comma separated https URLs, scanned one after another. |
| `zap-rules-file` | empty | A reviewed rules file in the caller's repository, passed to `zap-baseline.py -c`. |
| `zap-spider-minutes` | `1` | Spider budget per target. |
| `zap-fail-on` | `off` | `off` keeps the scan report only. `high` gates `e2e (staging)` on new High risk alerts, below. Anything else fails the job. |
| `zap-image` | `ghcr.io/zaproxy/zaproxy:stable@sha256:…` | The ZAP container, which must pin a digest. |

**Staging only.** The job's condition requires the gate to have resolved `staging`, and the
scan step refuses any other environment again before it pulls the image, so no input or
variable can point it at production. It also runs only for the run that owned the suite,
so a push run that yielded to a deploy-triggered run scans nothing.

**Report only by default.** With `zap-fail-on: off`, ZAP runs with `-I`, the step treats
ZAP's FAIL and WARN exit codes as a finished scan, and the job is `continue-on-error`, so
findings never fail the job or the workflow. Nothing waits on the job, and `e2e (staging)` is published by the suite job
before the scan starts, so the scan never changes the check. Only ZAP's own error, exit
code 3, marks the job failed. The HTML, JSON and Markdown reports upload as
`zap-baseline-staging`, kept seven days, and the Markdown report is in the job summary.
The job opens no issues and holds no `issues` permission: `contents: read` to check out
the rules file, `id-token: write` for the web gate, and `checks: write` to complete a held
check.

**Gating with `zap-fail-on: high`.** Since 3.87.0 (SEC-49). The suite job still publishes
`e2e (staging)`, but when the suite passed it publishes it `in_progress`, titled as waiting
for the ZAP baseline, and hands the check run id to the `zap baseline` job. After the
scans, the job reads each JSON report and collects every alert with risk code 3 (High)
whose rule id the rules file does not mark `IGNORE` or `WARN`. A `FAIL` line, a commented
line or no rules file at all accepts nothing. Any such alert, a scan that did not finish,
or a scan that wrote no JSON report fails the step, the job (no longer
`continue-on-error`), and the check, which the job's last step completes with the verdict
appended to the suite's summary. Medium and lower alerts never block. A failed suite is
published as failed straight away and the ZAP job leaves it alone. A cancelled run can
leave the check in progress, which blocks a release until the run is retried.

Roll it out one product at a time: run with `off`, review the current alerts in the
`zap-baseline-staging` artifact, commit a rules file that accepts the reviewed High
findings with a reason, then set `zap-fail-on: high`.

**The web gate.** Staging sits behind the CloudFront access gate, so an anonymous scan would
only ever see the redirect to sign in. When `E2E_GATE_SIGNING_KEY_SSM_PARAMETER` resolves,
the job assumes the deploy role, reads the signing key and mints one hour of the same
`CloudFront-Policy`, `CloudFront-Signature` and `CloudFront-Key-Pair-Id` cookies the suite
mints, and hands them to ZAP through its `ZAP_AUTH_HEADER_VALUE` variable with
`ZAP_AUTH_HEADER_SITE` set to `E2E_GATE_COOKIE_DOMAIN`, so ZAP sends them only to hosts under
the staging domain. The key goes to a temporary file that is removed straight after signing,
and the signature and the cookie header are masked.

**Rules file.** Accepted findings live in the caller's repository, reviewed like any other
change, as ZAP's tab separated format: one line per rule id with `IGNORE`, `WARN` or `FAIL`
and the rule's name.

```text
10038	IGNORE	(Content Security Policy (CSP) Header Not Set)
```

---

## `e2e-local.yml`

Runs the same `webbpulse.e2e` suite as `e2e.yml`, but against a **local stack built from
source on the runner** rather than a deployed environment. It is meant for pull requests, so
a broken handler, a broken login, a broken bundle or a broken page is caught before the branch
is deployed.

The stack is three processes and no AWS runtime calls:

- **DynamoDB Local** as a service container, published on `dynamodb-port` (8001 by default).
- **floci**, only when `floci-image` is set, started with `docker run -d` on 127.0.0.1 at
  `floci-port` (4566 by default) for AWS services DynamoDB Local does not cover, such as S3 and
  SES. A wait step polls `/_floci/health` for up to 60 seconds. Without `floci-image` neither
  step runs and the stack is the three processes below.
- **The backend**, started from source by `backend-start-command`, which defaults to
  `uv run --no-sync uvicorn app.composition.app:app --host 127.0.0.1 --port 8000`. That is the composed
  app carrying every domain on one port, which is contract equivalent to the deployed fan out
  for everything the suite asserts locally.
- **The SPA**, built by `frontend-build-command` and served by `preview-command`, which
  defaults to `npx vite preview --host 127.0.0.1 --port 4173`.

The only AWS the job touches is the existing OIDC plus CodeArtifact token exchange during the
dependency install, because the shared `webbpulse` package and the `@webbpulse/*` npm scope
have no public mirror. Everything else is local: no Secrets Manager, no KMS, no SES, no S3, no
gateway, no SSM, no X-Ray. With floci on, S3, SES and the other services it emulates are
served on the runner with dummy credentials, and still reach no AWS endpoint.

**What runs locally, and what stays post deploy.** The local run carries **Reachability**,
**Identity** minus minting, **Frontend** and **Browser**. **Route cut** is skipped, since
nothing local forwards an API Gateway request context and there is no access log group, and
**Coverage** is degraded to comparing the OpenAPI document against a route table synthesized
from that same document. Per domain isolation, the authorizer, the staging access gate, the
stream consumers and the SQS work queues have no local analogue at all. A green local run is
therefore not a substitute for `e2e (staging)`; the post deploy run stays required.

**Secrets are the caller's.** This workflow generates no values. Every per run secret the
stack needs, `SECRET_KEY` and the rest, arrives in `backend-env-json` from the caller. Those
are local throwaway values for a stack that is destroyed with the runner, not real secrets, so
the input appearing in the run log is the expected shape. Do not put a real secret in it.

### Non required by default, blocking on opt in

By default the local suite reports without blocking:

- **The job never fails the caller.** The suite step is `continue-on-error: true`, the check
  run is published with the suite's real conclusion, and the job then ends green. A red local
  suite shows as a red `e2e (local)` check and a green job.
- **Keep the calling job out of `all-checks-passed`'s `needs`.** That aggregator is the
  required context in every product ruleset. A caller cannot set `continue-on-error` on a job
  that calls a reusable workflow, so the job result is the only signal the aggregator sees.

A product that wants a red local suite to block its pull requests sets
`fail-on-suite-failure: true` and adds the calling job to `all-checks-passed`'s `needs`. The
last step then exits non-zero for any suite outcome other than success, after the check run,
the junit report, the browser artifacts and the stack logs are published, so the job and the
aggregator go red together with the check run. Without the input, a calling job in the
aggregator's `needs` stays green on a red suite and the pull request looks mergeable.

The check run is created through the API under `check-name`, so it is not one of the job's own
statuses and never appears in branch protection unless someone adds it. On a `pull_request`
event `head_sha` is `github.event.pull_request.head.sha`, not `github.sha`, which is the merge
commit nobody is looking at.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `working-directory` | string | `backend` | Python project root with `pyproject.toml` and `uv.lock`. |
| `e2e-directory` | string | `e2e` | Directory pytest collects, relative to `working-directory`. |
| `install-command` | string | `uv sync --locked --group e2e` | Run in `working-directory`. |
| `python-version` | string | `3.13` | |
| `pytest-args` | string | `""` | A project whose `pytest.ini` pins `--cov` in `addopts` passes `-o addopts=`; the run keeps its own `--tb=short`. |
| `codeartifact-domain` | string | `""` | Empty skips both CodeArtifact auth steps. |
| `codeartifact-index` | string | `codeartifact` | The `[[tool.uv.index]]` entry the token authenticates. |
| `codeartifact-repository` | string | `""` | Empty skips the npm login. Required to resolve `@webbpulse/*`. |
| `codeartifact-namespace` | string | `"@webbpulse"` | npm scope to bind. Must start with `@`; the workflow fails when the npm login runs and this is empty or unscoped. See [Scope the npm login](#scope-the-npm-login). |
| `aws-region` | string | `us-west-2` | For the CodeArtifact token. The stack calls no AWS API. |
| `node-version` | string | `22` | |
| `frontend-directory` | string | `frontend` | Holds `package.json` and `package-lock.json`. |
| `frontend-install-command` | string | `""` | Run in `frontend-directory`. Empty means `pnpm install --frozen-lockfile` when a `pnpm-lock.yaml` is present, otherwise `npm ci`. A `pnpm-lock.yaml` also switches the setup-node cache to pnpm and runs `corepack enable` first, so pin pnpm in `packageManager` with its hash. The install is frozen to the lockfile; internal `@webbpulse/*` packages are bumped in a PR. |
| `frontend-build-command` | string | `npm run build` | Run in `frontend-directory`. |
| `frontend-build-env-json` | string | `{}` | Exported before the build, for the Vite variable carrying the local API base URL. |
| `preview-command` | string | `npx vite preview --host 127.0.0.1 --port 4173` | Backgrounded in `frontend-directory`. |
| `web-base-url` | string | `http://127.0.0.1:4173` | Must match `preview-command`. Becomes `E2E_WEB_BASE_URL`. |
| `backend-env-json` | string | `{}` | The whole local stack configuration. See below. |
| `backend-start-command` | string | `uv run --no-sync uvicorn app.composition.app:app --host 127.0.0.1 --port 8000` | Backgrounded in `working-directory`. |
| `api-base-url` | string | `http://127.0.0.1:8000` | Must match `backend-start-command`. Becomes `E2E_API_BASE_URL`. |
| `health-path` | string | `/health` | Polled until 200, capped at 60 seconds. |
| `table-bootstrap-command` | string | `""` | For example `uv run python scripts/create_dynamo_tables.py`. Empty skips the step. |
| `dynamodb-image` | string | `amazon/dynamodb-local:3.3.2@sha256:6ada631ec7aa5fc83446855eb17233e3dad184fec47477e8140c6c569cfe0c86` | The image's default command is already `-inMemory -sharedDb`. |
| `dynamodb-port` | number | `8001` | Host port. `backend-env-json` must point at it. |
| `floci-image` | string | `""` | Empty skips floci. Pin it by digest, such as `floci/floci:2.2.0@sha256:e97cd0c1dc2aa14e7697fb5ef5018404c4d6345169dbd276315f0bed2c7b0520`. An image without a valid digest is refused since 3.77.0 (SEC-14), as is a `latest` or `nightly` tag even with a digest. Point the backend at it through `backend-env-json`, for example `AWS_ENDPOINT_URL_S3=http://127.0.0.1:4566`. |
| `floci-port` | number | `4566` | Host port on 127.0.0.1. `FLOCI_BASE_URL` is set to match, so presigned URLs point at it. |
| `floci-services` | string | `{}` | JSON object of `FLOCI_SERVICES_*` variables passed to the container, for example `{"FLOCI_SERVICES_SQS_ENABLED": "false"}`. Other keys are refused. |
| `browser` | string | `chromium` | |
| `page-budget-config` | string | `page-budget.json` | Page-load budget file under `working-directory`: timing thresholds, report-only counts and `runs`. The step logs the absolute path it resolved. Since 3.115.0 (PLAT-701) a missing or unreadable file, or an empty value, is an `::error` annotation and a job-summary line unless `page-budget-opt-out-reason` is set, and fails the job with `require-page-budget: true`. See [Frontend budgets](#frontend-budgets). Since 3.98.0 (PLAT-606). |
| `enforce-page-budget` | boolean | `false` | True fails on a page whose median ready, LCP or INP time is over its threshold, or a timed page left unmeasured or short of `runs`. Request and depth counts never fail. False warns, and since 3.115.0 (PLAT-701) prints a warning that the budget file is warn-only. Since 3.98.0; timing only since 3.103.0 (PLAT-623). |
| `page-budget-opt-out-reason` | string | `""` | Why this caller runs no page-load budget, such as an API-only suite. Set, the budget is skipped with a `::notice` and a job-summary line quoting the reason; a budget file that exists anyway fails the step. Since 3.115.0 (PLAT-701). |
| `require-page-budget` | boolean | `false` | True fails the job when the budget file is missing or unreadable, or `page-budget-config` is empty, and no `page-budget-opt-out-reason` is set. False reports the same error annotation without failing. The default flips to `true` once every caller has a budget file or an opt-out (PLAT-701). Since 3.115.0. |
| `browser-channel` | string | `""` | Playwright channel the suite launches, exported as `E2E_BROWSER_CHANNEL` for the `webbpulse.e2e` browser fixture (webbpulse-python 0.161.0, PLAT-575). `chromium` is Chrome for Testing, the full Chromium build; `chrome`, `msedge` and the other branded channels are installed with `playwright install --with-deps <channel>` after the browser itself. A channel needs `browser: chromium`, or the install step fails. Empty runs Playwright's default build, as before. Since 3.96.0 (PLAT-606). |
| `headless` | boolean | `true` | |
| `read-only` | boolean | `false` | True sets `E2E_READ_ONLY=true`, so the plugin skips every signed-in and mutating test and needs no `E2E_USER_EMAIL` or `E2E_USER_PASSWORD`. For products with no sign-in. Since 3.44.0. |
| `check-name` | string | `e2e (local)` | |
| `fail-on-suite-failure` | boolean | `false` | True fails the job when the suite did not succeed. See [Non required by default, blocking on opt in](#non-required-by-default-blocking-on-opt-in). |
| `timeout-minutes` | number | `30` | |
| `runs-on` | string | `ubuntu-24.04` | Pinned because Playwright's `install --with-deps` cannot resolve its font packages on the ubuntu-26.04 image that `ubuntu-latest` serves. Since 3.46.0. |
| `affected-tests` | string | `"off"` | `report` selects the pytest end to end tests a pull request can affect and writes to the job summary whether that selection would have caught every failure the full run found. The full suite, the check run and `fail-on-suite-failure` behave exactly as with `off`. Any other value than `off` or `report` fails the job. See [Affected end to end selection](#affected-end-to-end-selection). Since 3.155.0 (PLAT-876). |
| `affected-tests-base` | string | `""` | Commit the selection diffs against. Empty uses the first parent of the pull request merge commit. Since 3.155.0 (PLAT-876). |
| `affected-run-all-paths` | string | `""` | Newline-separated globs, from the repository root, whose change selects every test, on top of the built-in ones. Since 3.155.0 (PLAT-876). |
| `e2e-test-map` | string | `""` | JSON object from changed-path globs, from the repository root, to pytest test files or globs, from `working-directory`. `[]` marks paths with no end to end tests; an unmapped change selects every test. Since 3.155.0 (PLAT-876). |
| `e2e-smoke-tests` | string | `""` | Newline-separated pytest test files or globs, from `working-directory`, that every selection includes. Since 3.155.0 (PLAT-876). |
| `visual-review` | boolean | `false` | Capture the listed pages after a passing suite, for [`visual-review.yml`](#visual-reviewyml). Pass whether the frontend changed. It can use up to 6 minutes of `timeout-minutes`, so raise that for a job already near its limit. Since 3.201.0 (PLAT-1131). |
| `visual-review-path` | string | `e2e/visual_review.py` | The pytest file that captures them, from `working-directory`. Since 3.201.0 (PLAT-1131). |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `tools/affected-tests` runs in report mode. Empty uses the commit this workflow was called at (`job.workflow_sha`). Since 3.155.0 (PLAT-876). |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | no | Reads CodeArtifact and nothing else. Same fallback as `python-ci.yml`. |
| `codeartifact-domain-owner` | no | Same fallback as `python-ci.yml`. |

Outputs: none. The result is the check run.

### Affected end to end selection

`affected-tests: report` does for the pytest suite what it does for `typescript-ci.yml`'s
Playwright specs (see [Affected test selection](#affected-test-selection)), and is just as
report-only: the suite still runs in full and nothing about the check run or the job's
result changes (PLAT-876). Off, the default, skips every new step and checks out with
`fetch-depth: 1` as before.

On a pull request the job checks the merge commit out with `fetch-depth: 2`, before the
stack starts, and diffs it against its first parent. The built-in run-all globs are
`typescript-ci.yml`'s, because the suite drives the built SPA, plus `pyproject.toml`,
`uv.lock`, `poetry.lock`, `requirements*.txt` and `.in`, `.python-version`, `pytest.ini`,
`setup.cfg`, `tox.ini` and any `conftest.py`. Otherwise the selection is
`e2e-smoke-tests` plus every test file `e2e-test-map` maps a changed path to, and a changed
path no key matches selects every test. Pushes, schedules and dispatches report "full
suite by policy".

After the suite, the job reads the `e2e-results.xml` JUnit report the suite always writes,
pins each test case to a Python file under `e2e-directory` (by its `file` attribute, or
its dotted class name under pytest's default xunit2 family), and compares. It writes a
table to the job summary and `selection.json` and `report.json` as the
`affected-e2e-local-report-<dir>` artifact, with a `::warning` naming the failing files on
a miss. The verdicts are the same: *caught every failure*, *MISSED a failure*, *cannot
tell* when a failure is pinned to no single file or there is no JUnit report, *no failures
to catch*, *no selection*. The verdict judges the pytest run itself, not the page-load
budget. Every new step is `continue-on-error`, the job's permissions are unchanged, and no
cache is saved.

```yaml
    with:
      working-directory: backend
      affected-tests: report
      e2e-test-map: >-
        {"backend/app/billing/**": ["e2e/test_billing*.py"],
        "frontend/src/routes/billing/**": ["e2e/test_billing*.py"],
        "docs/**": []}
      e2e-smoke-tests: |
        e2e/test_health.py
```

### Environment the workflow sets itself

`E2E_ENVIRONMENT=local`, `E2E_API_BASE_URL`, `E2E_WEB_BASE_URL`, `E2E_AWS_REGION`,
`E2E_BROWSER`, `E2E_BROWSER_CHANNEL` (from `browser-channel`, empty by default), `E2E_HEADLESS`,
`E2E_READ_ONLY` (from `read-only`, `false` by default) and
`E2E_RUN_ID=<run_id>-<run_attempt>`. `E2E_API_ID`, `E2E_ACCESS_LOG_GROUP`,
`E2E_GATE_SSM_PARAMETER` and `E2E_MINT_ENABLED` are deliberately left unset, which is what
selects the local behaviour in the plugin. `E2E_USER_EMAIL` and `E2E_USER_PASSWORD` come from
`backend-env-json`, pointing at a user the product's own seed creates locally, not at the
durable staging user. A product with no sign-in sets `read-only: true` instead
and passes neither.

Alongside those, a first step forwards every `E2E_` variable visible to the job, skipping any
name this workflow already set itself. This job runs in no GitHub Environment, so the names it
sees are the calling repository's and organisation's variables. A product needing an extra
`E2E_` value sets the variable and no change is needed here.

### The caller

```yaml
  e2e-local:
    needs: changes
    if: needs.changes.outputs.backend == 'true' || needs.changes.outputs.frontend == 'true'
    permissions:
      contents: read
      id-token: write
      checks: write
    uses: WebbPulse/.github/.github/workflows/e2e-local.yml@v3
    with:
      working-directory: backend
      frontend-directory: frontend
      table-bootstrap-command: uv run python scripts/create_local_tables.py
      pytest-args: "-o addopts="
      codeartifact-domain: webbpulse
      codeartifact-repository: webbpulse
      codeartifact-namespace: "@webbpulse"
      frontend-build-env-json: '{"VITE_API_BASE_URL": "http://127.0.0.1:8000/api/v1"}'
      backend-env-json: ${{ vars.E2E_LOCAL_BACKEND_ENV }}
    secrets:
      role-to-assume: ${{ secrets.CI_AWS_ROLE_ARN }}
      codeartifact-domain-owner: ${{ secrets.CODEARTIFACT_DOMAIN_OWNER }}
```

`checks: write` must be granted on the calling job, not only inside this workflow, because a
reusable workflow can never hold a permission its caller did not. Gate the job on the existing
`changes` job so a docs only pull request does not pay for it, and leave it out of
`all-checks-passed`'s `needs` unless `fail-on-suite-failure` is true.

Two traps the products hit. `vite preview` does not proxy, so the SPA must be built with a
full `http://` API URL rather than a bare host, and the preview origin must be allowed by the
backend's CORS configuration and be in the preview server's `allowedHosts`. And cookies must
be usable over plain http, so the identity cookie has to be non secure with `samesite=lax`;
`samesite=none` requires `secure`, which a plain http origin never sets.

---

## `visual-review.yml`

Shows an agent what a pull request did to the product's pages. `e2e-local.yml` takes an image
of each listed page at phone, tablet and desktop size, in light and dark, on the stack its
suite just used. This workflow compares them with the base branch's latest images and
publishes one artifact, `visual-review`, kept for 7 days:

| File | What it holds |
| --- | --- |
| `changed-N.png` | Before, after and difference, side by side, for each changed image. Look here first. |
| `all-<size>-N.png` | Every page at one screen size, as small images. |
| `manifest.json` | Every image: page, size, theme, status, diff percentage, sideways scroll in pixels, console errors, and the two commits. |
| `head/`, `base/`, `diff/` | The full images. The last two hold only what changed. |

One comment on the pull request, updated in place, names the changed pages and gives the
command that downloads the artifact. It is posted when a page changed, could not be captured,
or scrolls sideways or logs console errors more than on the base branch. Otherwise only the
job summary is written.
**Nothing here fails on how a page looks**, so keep the job out of `all-checks-passed`.

Images are never committed. The baseline is the `visual-baseline` artifact from the newest
push to the base branch that captured, kept for 30 days. A pull request with no baseline gets
its images with nothing compared.

### Adopting it

1. List the pages in `e2e/visual_review.py`, as the `webbpulse` README's Visual review section
   shows. It needs `webbpulse` 0.262.0 or later.
2. Pass `visual-review` to the local e2e job, on pull requests and on pushes to the base branch:

   ```yaml
   e2e-local:
     uses: WebbPulse/.github/.github/workflows/e2e-local.yml@v3
     with:
       visual-review: ${{ needs.changes.outputs.frontend == 'true' }}
   ```

3. Add the comparison as its own job:

   ```yaml
   visual-review:
     needs: [changes, e2e-local]
     if: >-
       !cancelled() && github.event_name == 'pull_request'
       && !github.event.pull_request.draft && needs.changes.outputs.frontend == 'true'
     permissions:
       actions: read
       contents: read
       pull-requests: write
     uses: WebbPulse/.github/.github/workflows/visual-review.yml@v3
   ```

### Why it is a separate job

The capture runs the pull request's own code, so that job must not hold a token that can write.
The comparison holds `pull-requests: write` and runs only code from this repository: it never
checks out the caller. It treats the captures as untrusted. Names must match a strict pattern,
only PNG files of a bounded size are decoded, the step that decodes them has no token, and a
page's own text goes in the manifest and never in the comment. A pull request from a fork is
skipped, because its token is read-only.

### Where it may run

**Capture only the local stack with seeded, made-up data, never staging or production.** The
artifacts are public on a public repository. `webbpulse.e2e.visual` refuses any stage but
`local` and any address that is not loopback, but the seed is the product's own: never load it
with real people's data.

**Do not turn this on in a private repository until someone has checked the storage it would
use.** Artifacts there count toward the organization's paid storage allowance. Each frontend
pull request run keeps its captures for 1 day and its review for 7, and each frontend push to
the base branch keeps a baseline for 30. One capture of 15 pages is about 9 MB.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `runs-on` | string | `ubuntu-latest` | |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose actions run. Empty uses the commit this workflow was called at (`job.workflow_sha`). |

Secrets: none. Outputs: none.

## `mutation.yml`

Weekly mutation testing. It runs mutmut for a Python project or Stryker for a TypeScript
project, records the mutation score, compares it with the previous run's score, and, when
the score falls by more than `max-drop` percentage points, files exactly one ticket listing
the surviving mutants in Standupless or Linear, whichever `tracker` names. No drop files
nothing. Mutation
runs are too slow for every pull request, so the job runs only when the caller was started
by `schedule` or `workflow_dispatch`; called from any other event it is skipped.

The score is the percentage of valid mutants the tests detected: killed and timed out
mutants count as detected, survived and uncovered ones as undetected, and compile errors and
ignored mutants are left out. Each run uploads its score, with the surviving mutants, as the
`baseline-artifact` artifact (90 day retention), and the next run on the same branch
downloads the newest unexpired one. The first run only sets the baseline. The baseline
always moves to the latest score, so a drop is reported once rather than every week.

mutmut and Stryker install from hash-pinned lockfiles in this repository's `tools/mutmut`
and `tools/stryker` at `tooling-ref`. mutmut is installed into the project's uv environment
after `install-command`; Stryker is installed under `node_modules/.mutation-stryker` without
its peer dependencies, so the Vitest or Jest runner resolves the project's own test runner.
Since 3.105.0 (PLAT-559) mutmut installs with `UV_NO_CONFIG=1`, so the project's
`[tool.uv]` or `uv.toml`, such as an `exclude-newer` cooldown, cannot change how it resolves.
Configure what is mutated in the project: `[tool.mutmut]` in `pyproject.toml`, or a
`stryker.config.*` file or `stryker-args`.

| Input | Default | Purpose |
|---|---|---|
| `language` | required | `python` or `typescript` |
| `working-directory` | `.` | Directory holding `pyproject.toml` or `package.json` |
| `install-command` | `uv sync --locked` or `npm ci` | Installs the project and its tests |
| `python-version`, `node-version` | `3.13`, `22` | Toolchain versions |
| `stryker-test-runner` | `vitest` | `vitest` or `jest` |
| `stryker-args` | `""` | Extra `stryker run` arguments |
| `max-drop` | `2` | Largest fall in percentage points that files nothing |
| `baseline-artifact` | `mutation-baseline` | Artifact carrying the score between runs |
| `file-ticket` | `false` | File a ticket on a drop |
| `tracker` | `standupless` | `standupless` or `linear` |
| `standupless-api-url`, `standupless-workspace-id`, `standupless-team-id` | `""` | Where a Standupless ticket goes; required with `file-ticket` and `tracker: standupless` |
| `linear-team-id` | `""` | Linear team id (UUID); required with `file-ticket` and `tracker: linear` |
| `linear-state-id` | `""` | Linear workflow state to file into, such as the team's Triage state; empty uses the team's default |
| `timeout-minutes` | `120` | Job timeout |
| `runs-on` | `ubuntu-latest` | Runner label |
| `codeartifact-*`, `aws-region` | as in the CI workflows | CodeArtifact login for private packages |
| `tooling-ref` | `""` | Ref of this repository the tools install from; empty uses `job.workflow_sha`, the commit the caller pinned (PLAT-933) |

Secrets: `standupless-api-key`, a Standupless workspace API key allowed to create issues in
the team, required with `file-ticket` and `tracker: standupless` (store it as the repository
secret `STANDUPLESS_API_KEY`); `linear-api-key`, a Linear API key allowed to create issues in
the team, for `tracker: linear` (store it as `LINEAR_API_KEY`; while it is unset a drop
warns and files nothing); `role-to-assume` and `codeartifact-domain-owner` as in the CI
workflows. Outputs: `score`, `baseline-score` and `dropped`. With `file-ticket` off a drop
still writes a warning and the job summary. The caller grants `contents: read`,
`actions: read` (to find the previous artifact) and `id-token: write` (for CodeArtifact).

```yaml
name: Mutation testing

on:
  schedule:
    - cron: "0 6 * * 1"
  workflow_dispatch:

permissions:
  contents: read

jobs:
  mutation:
    uses: WebbPulse/.github/.github/workflows/mutation.yml@v3
    permissions:
      contents: read
      actions: read
      id-token: write
    with:
      language: python
      max-drop: 2
      file-ticket: true
      standupless-api-url: ${{ vars.STANDUPLESS_API_URL }}
      standupless-workspace-id: ${{ vars.STANDUPLESS_WORKSPACE_ID }}
      standupless-team-id: ${{ vars.STANDUPLESS_TEAM_ID }}
    secrets:
      standupless-api-key: ${{ secrets.STANDUPLESS_API_KEY }}
```

The same caller filing in Linear instead. The issue is created through Linear's GraphQL
`issueCreate` with medium priority; pass `linear-state-id` to land it in a specific state.

```yaml
    with:
      language: python
      max-drop: 2
      file-ticket: true
      tracker: linear
      linear-team-id: ${{ vars.LINEAR_TEAM_ID }}
      linear-state-id: ${{ vars.LINEAR_TRIAGE_STATE_ID }}
    secrets:
      linear-api-key: ${{ secrets.LINEAR_API_KEY }}
```

---

## `code-scanning.yml`

Static security analysis that reports to GitHub code scanning. It runs CodeQL for each
language the repository holds and Semgrep OSS over the whole tree, and uploads both as SARIF.
Since 3.82.0 (SEC-3, SEC-11).

Code scanning is free on public repositories only; a private one needs GitHub Code Security,
billed per committer. So every job is skipped when `github.event.repository.private` is true,
and calling this from a private repository enables nothing paid. A pull request from a fork
gets a read-only token, so its analysis runs but nothing is uploaded.

| Job | Notes |
| --- | --- |
| `Detect CodeQL languages` | Reads `languages`, or detects `python`, `javascript-typescript`, `go` and `actions` from the files git tracks. |
| `CodeQL (<language>)` | One job per language: `init` and `analyze` from `github/codeql-action`. Go builds with `autobuild`, the rest with `build-mode: none`. Category `/language:<language>`. |
| `Semgrep` | Semgrep OSS from the hash-pinned `tools/semgrep/requirements.txt` at `tooling-ref`, with `--metrics=off`. Registry rulesets download anonymously: no Semgrep login, no token, no Semgrep App. A `.semgrep/` directory at the repository root is added as a config when present. `tools/semgrep/sarif_gate.py` writes a findings-per-level table to the job summary, then `upload-sarif` uploads under the category `semgrep`. Since 3.105.0 (PLAT-559) the install runs from `$RUNNER_TEMP` with `UV_NO_CONFIG=1`, so the caller's `[tool.uv]`, `uv.toml` or index settings, such as an `exclude-newer` cooldown, cannot break it. Since 3.157.1 (SEC-70) the lockfile is compiled with `--override tools/semgrep/overrides.txt`, which lifts Semgrep's own `mcp==1.29.0` and `wcmatch~=8.3` pins to the patched `mcp>=1.30.0,<2` and `wcmatch>=13.0.0`, and every install passes `--no-deps` so it takes that hashed lock as is instead of re-resolving it against those pins. |

Only the CodeQL and Semgrep jobs hold `security-events: write`; the workflow default and the
detect job hold `contents: read`.

### Analysis error check

Since 3.147.0 (PLAT-825), each job that uploads SARIF then runs
`tools/code-scanning/analysis_check.py` on the upload's `sarif-id`. It reads
`GET /repos/{repo}/code-scanning/analyses?sarif_id=<id>` and fails the job, naming the SARIF
id and the error text, when any analysis carries a non-empty `error`. The upload actions'
`wait-for-processing` does not catch this: it polls the SARIF upload, which on
webbpulse-python #405 reported `processing_status: complete` with no errors while its analysis
held `error: "Unknown Error"` and 0 results, and the `Semgrep OSS` check sat queued for over
an hour. The check waits up to 120 seconds, reading every 10, while no analysis exists yet. An
analysis that never appears, or an API read that keeps failing, prints a warning and passes,
so the check is not a new flaky gate. It uses the job's own token; the `security-events: write`
the upload already needs covers the read. The CodeQL job checks the tooling out only after
`analyze`, so CodeQL never scans it, and a fork pull request uploads nothing, so the check is
skipped.

The workflow is **report-only by default**. Findings land in the repository's code scanning
alerts and never fail CodeQL; Semgrep fails only when `semgrep-fail-on` is `error` or
`warning` and a finding reaches that level. Keep the jobs out of `all-checks-passed` until a
repository's first-run findings are triaged. Semgrep's default ignore list skips `tests/`
and `test/` directories, so findings come from product code.

| Input | Default | Purpose |
|---|---|---|
| `languages` | `""` | CodeQL languages separated by whitespace; empty detects them |
| `codeql-queries` | `""` | CodeQL query suite, for example `security-extended`; empty runs the default suite |
| `semgrep-configs` | `p/ci p/python p/typescript p/golang p/terraform p/github-actions` | Semgrep registry rulesets or config paths |
| `semgrep-fail-on` | `none` | `none`, `error` or `warning` |
| `semgrep-exclude-rules` | the five rules below | Semgrep rule IDs to skip, separated by whitespace, each passed as `--exclude-rule`; empty runs every rule. Since 3.106.0 |
| `tooling-ref` | `""` | Ref of this repository whose `tools/semgrep` and `tools/code-scanning` run; empty uses `job.workflow_sha` |

### Excluded Semgrep rules

SEC triaged every open Semgrep warning and note across the estate on 2026-12-11 (PLAT-557)
and judged these rules noise for our stack, so `semgrep-exclude-rules` skips them by
default. An excluded rule produces no SARIF result, so `sarif_gate.py` neither counts it nor
fails on it, and its open alerts close as fixed on the next scan that uploads.

| Rule | Why it is excluded |
| --- | --- |
| `terraform.aws.security.aws-lambda-x-ray-tracing-not-active.aws-lambda-x-ray-tracing-not-active` | We trace with OpenTelemetry; X-Ray is a paid feature that stays off by default. |
| `terraform.aws.security.aws-dynamodb-table-unencrypted.aws-dynamodb-table-unencrypted` | DynamoDB always encrypts at rest; a customer-managed key is opt-in. |
| `terraform.aws.security.aws-cloudfront-insecure-tls.aws-insecure-cloudfront-distribution-tls-version` | The default certificate cannot set a TLS version; custom domains already enforce TLSv1.2_2021 or later. |
| `yaml.github-actions.security.audit.unsafe-add-mask-workflow-command.unsafe-add-mask-workflow-command` | Every use masks a single-line value. |
| `yaml.github-actions.security.secrets-inherit.secrets-inherit` | Every hit calls a first-party reusable workflow that needs Environment secrets. |

Rules SEC kept, whose hits are fixed instead: `run-shell-injection`,
`github-actions-mutable-action-tag`, `aws-kms-no-rotation`, and the uv and npm cooldown
rules. A caller that passes its own `semgrep-exclude-rules` replaces the default, so copy
the five IDs into the list when adding to it.

### The caller

Call it from the product's `ci.yml` on pull requests and from a push to the default branch,
so code scanning has a baseline to compare pull requests against. Grant
`security-events: write` on the calling job only.

This repository does the second half with `code-scanning-baseline.yml`, which is not
reusable: on every push to `main` it calls `code-scanning.yml` by its local path.

```yaml
on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read

jobs:
  code-scanning:
    name: Code scanning
    uses: WebbPulse/.github/.github/workflows/code-scanning.yml@v3
    permissions:
      contents: read
      security-events: write
```

---

## `codeartifact-publish-python.yml` and `codeartifact-publish-npm.yml`

Build a shared package and publish it to CodeArtifact through OIDC into a role in
the artifacts account. Both are idempotent: the version is looked up with
`describe-package-version` before publishing, and an already published version is
skipped with a `::notice::` rather than failing, so re-running a released tag stays
green.

The Python workflow builds with `uv build` (uv pinned to 0.13.14), reads the name and
version off the wheel filename, and uploads with `uv publish`, pointed at the repository
through `UV_PUBLISH_URL` and authenticated with `UV_PUBLISH_USERNAME=aws` plus a masked
`UV_PUBLISH_PASSWORD` token. No pip, build or twine is installed. The npm workflow reads name and version
from `package.json`, splits a scoped name into the CodeArtifact namespace and package
name, and publishes with `aws codeartifact login --tool npm` followed by `npm publish`.

**CodeArtifact auth.** `GetAuthorizationToken` requires **both**
`codeartifact:GetAuthorizationToken` and `sts:GetServiceBearerToken` on the assumed
role. Missing `sts:GetServiceBearerToken` is the usual cause of a login that fails
with an access denied that mentions no CodeArtifact action. The publishing role also
needs `codeartifact:PublishPackageVersion`, `codeartifact:PutPackageMetadata`,
`codeartifact:ReadFromRepository` and `codeartifact:DescribePackageVersion` on the
repository. Tokens last 12 hours by default.

Shared inputs: `working-directory`, `codeartifact-domain` (required),
`codeartifact-repository` (required), `aws-region` (required), `environment` and
`runs-on`. `codeartifact-publish-python.yml` adds `python-version`, which is the Python
uv builds against. Inputs, secrets and outputs are unchanged from v2.

`codeartifact-publish-npm.yml` adds:

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `node-version` | string | `22` | |
| `package-manager` | string | `npm` | `npm` or `pnpm`. Picks the cache and lockfile. `pnpm` runs `corepack enable` before setup-node, so the caller's `package.json` must pin pnpm in `packageManager` with its `+sha512.` hash. |
| `cache-dependency-path` | string | `""` | Lockfile path for the setup-node cache, from the repository root. Empty derives `<working-directory>/package-lock.json`, or `pnpm-lock.yaml` for pnpm. See [Workspaces monorepos](#workspaces-monorepos). |
| `install-command` | string | `""` | Install command, run from `working-directory`. Empty means `npm ci` or `pnpm install --frozen-lockfile`. See [Workspaces monorepos](#workspaces-monorepos). |
| `build-command` | string | `npm run build` | Empty skips the build. |

| Secret | Required | Notes |
| --- | --- | --- |
| `role-to-assume` | yes | Role in the artifacts account allowed to publish. |
| `codeartifact-domain-owner` | yes | Account id owning the domain. |

| Output | Notes |
| --- | --- |
| `package-name` | Published package name. |
| `package-version` | Published version. |
| `published` | `true` when this run uploaded, `false` when it already existed. |

```yaml
jobs:
  publish:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/codeartifact-publish-python.yml@v3
    with:
      codeartifact-domain: ${{ vars.CODEARTIFACT_DOMAIN }}
      codeartifact-repository: ${{ vars.CODEARTIFACT_REPOSITORY }}
      aws-region: ${{ vars.AWS_REGION }}
    secrets:
      role-to-assume: ${{ secrets.CODEARTIFACT_PUBLISH_ROLE_ARN }}
      codeartifact-domain-owner: ${{ secrets.CODEARTIFACT_DOMAIN_OWNER }}
```

The npm workflow is called the same way:

```yaml
jobs:
  publish:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/.github/.github/workflows/codeartifact-publish-npm.yml@v3
    with:
      codeartifact-domain: ${{ vars.CODEARTIFACT_DOMAIN }}
      codeartifact-repository: ${{ vars.CODEARTIFACT_REPOSITORY }}
      aws-region: ${{ vars.AWS_REGION }}
      working-directory: packages/shared
    secrets:
      role-to-assume: ${{ secrets.CODEARTIFACT_PUBLISH_ROLE_ARN }}
      codeartifact-domain-owner: ${{ secrets.CODEARTIFACT_DOMAIN_OWNER }}
```

**Scoped npm packages.** `login --tool npm` sets the *default* registry, but npm
resolves the publish target for `@scope/name` from a `@scope:registry` setting or from
`publishConfig` in `package.json` before falling back to the default. The workflow
therefore binds `@scope:registry` to the CodeArtifact endpoint explicitly, and asserts
the resolved registry is CodeArtifact before uploading, so a private package can never
be published to the public registry by accident.

### Workspaces monorepos

Applies to `codeartifact-publish-npm.yml`, `typescript-ci.yml` and `spa-deploy.yml`.

In a single package repository the lockfile sits next to `package.json`, so deriving
the setup-node cache path as `<working-directory>/package-lock.json` is right. An npm
**workspaces** repository breaks that assumption in two places at once:

1. **The lockfile is only at the repository root.** `packages/<name>/package-lock.json`
   does not exist, and `actions/setup-node` **fails the step** when the cache path
   matches nothing, with `Some specified paths were not resolved, unable to cache
   dependencies`. The job dies at setup, before any build or publish step runs.
2. **The install has to run at the root.** `npm ci` inside a package directory installs
   that package's own dependencies only. Build tooling such as `tsup` and `typescript`
   is normally a root `devDependency`, so a package level install leaves the build
   without its binaries.

`working-directory` must still be the package directory, because the metadata, build
and publish steps read `package.json` and run `npm publish` there. Point the other two
at the root instead:

```yaml
with:
  working-directory: packages/api-client
  cache-dependency-path: package-lock.json
  install-command: npm ci --no-progress --prefix ../..
  build-command: npm run build --if-present --prefix ../.. --workspace "@webbpulse/api-client"
```

`cache-dependency-path` is relative to the **repository root**, not to
`working-directory`, because `actions/setup-node` resolves it from the workspace root.
`install-command` runs from `working-directory`, so it reaches the root with a relative
`--prefix`. Both default to `""`, which reproduces the previous derived behaviour
exactly, so a single package caller changes nothing.

Before these inputs existed the only workaround was to fold the root install into
`build-command`. That still left the setup-node cache step failing on the missing
lockfile, so it never actually got as far as building.

---

## `actions/affected-domains`

A composite action that works out which backend domains a diff actually affects, so CI
shards and deploys run only for the domains whose code changed. It reads the tree it is
run against, so there is no list to maintain and nothing estate specific in it.

A **domain** is an immediate subdirectory of `<working-directory>/app/domains/` that
contains an `entrypoint.py`, which is the same thing the image build means by `DOMAIN`.

```yaml
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false

      - id: affected
        uses: WebbPulse/.github/actions/affected-domains@v3
        with:
          base-from-event: "true"
          mode: deploy
          extra-full-paths: |
            terraform/**
            .github/workflows/deploy.yml
```

| Input | Default | Notes |
| --- | --- | --- |
| `working-directory` | `backend` | Directory holding the Python project. |
| `base` | `""` | Commit sha or ref to diff from. Empty, unresolvable, or not an ancestor of `head` means **unknown**, which yields every domain. |
| `base-from-event` | `"false"` | `"true"` resolves an empty `base` from the triggering event: `pull_request.base.sha` for `pull_request` and `pull_request_target`, `merge_group.base_sha` for `merge_group`, and `before` for `push`. The all-zero `before` of a branch's first push, and any other event, stay unknown. A `base` the caller passes always wins, and a base missing from a shallow clone is fetched as for `base`. |
| `head` | `HEAD` | Commit sha or ref to diff to. |
| `mode` | `ci` | `deploy` attributes only what ships in an image. `ci` also attributes the test tree and reports `shared`. |
| `extra-full-paths` | `""` | Repo-relative globs, one per line, that force every domain. |
| `unattributed` | `all` | What an `app/` file no entrypoint reaches yields. `none` suits a tree whose reachability test already forbids one. |

| Output | Notes |
| --- | --- |
| `domains` | JSON array of affected domain names, ready to pass to `domains-filter`. |
| `all` | `true` when every domain is affected, so a caller can keep its previous behaviour. |
| `any` | `true` when `domains` is non-empty. |
| `shared` | `ci` mode only: whether the shared test shard has to run. Always `false` in `deploy` mode. |
| `reason` | One human readable line, also written to the step summary. |
| `base` | The base the diff was taken from, after any event resolution. Empty when unknown. |

### How a path is attributed

| Changed path | Affects |
| --- | --- |
| Anything matching `extra-full-paths` | every domain |
| `<wd>/` outside `app/`, `tests/`, `e2e/`, `scripts/`, `docs/` and `README*` | every domain, since the Dockerfile, `pyproject.toml`, `uv.lock` and runtime files rebuild every image |
| `<wd>/app/domains/<name>/**` | that domain, plus every other domain whose entrypoint closure reaches the file |
| `<wd>/app/common/**.py` | every domain whose entrypoint closure reaches the file |
| `<wd>/app/common/**` non Python | every domain, because the walk cannot follow a data file |
| Other `<wd>/app/**`, for example `app/main.py` | per `unattributed` |
| `<wd>/tests/domains/<name>/**` | in `ci` mode, that domain plus every other domain whose test closure reaches the file; nothing in `deploy` mode |
| `<wd>/tests/conftest.py`, `<wd>/tests/domains/conftest.py` | in `ci` mode, every domain and `shared`, because every shard loads them; nothing in `deploy` mode |
| Other `<wd>/tests/**.py` | in `ci` mode, `shared` plus every domain whose test closure reaches the file; nothing in `deploy` mode |
| Other `<wd>/tests/**` non Python, except `README*` | in `ci` mode, every domain and `shared`, because the walk cannot follow a data file; nothing in `deploy` mode |
| `<wd>/e2e/**`, `<wd>/scripts/**`, docs, a `README*` under `tests/` | `shared` only in `ci` mode, nothing in `deploy` mode |
| Anything outside `<wd>/` and not in `extra-full-paths` | nothing |

The action writes a changed path to domains table to `$GITHUB_STEP_SUMMARY`, so a run
records why each domain was or was not built.

### The import walk

The closure is computed **statically**, by parsing rather than importing, so it holds for
the image that ships without needing an environment. It follows module level imports and
function body imports transitively, skips `TYPE_CHECKING` blocks because they never run,
and attributes a lazy `app.domains.<name>` import made from outside any domain to `<name>`
alone. That last rule is the per-domain router loader, and it is the property that lets one
`app/` tree ship as several single-domain images.

The closure also decides cross-domain imports. A file under `app/domains/<name>/` always
belongs to `<name>`, and it additionally belongs to every other domain whose entrypoint
closure reaches it, so a fix to a module one domain imports from another deploys both
functions instead of leaving the importer on stale code. A file no closure reaches, such as
a test helper, stays with `<name>` alone.

### The test walk

In `ci` mode the action builds the same static graph over `<wd>/tests/`, following
`tests.*` imports, relative imports and `pytest_plugins` entries. A domain's **test
closure** is every file its shard loads: all of `tests/domains/<name>/`, the `conftest.py`
and `__init__.py` files at `tests/` and `tests/domains/`, and everything those import,
whether at module level or inside a test. A change to a shared fixture or helper such as
`tests/common/factories.py` therefore runs exactly the shards that load it, and a
per-domain `conftest.py` stays with its domain unless another domain's tests import it.

### Modules loaded by name

A module reached only through `importlib.import_module` is invisible to a static walk. A
repository with a registry like that declares it in `<working-directory>/pyproject.toml`:

```toml
[tool.webbpulse.reachability]
anchor = "app.common.db.dynamo.registry"
loaded-by-name = ["app.common.db.dynamo.*"]
```

| Key | Meaning |
| --- | --- |
| `loaded-by-name` | Dotted **module globs**, matched against the module name each file provides. |
| `anchor` | The module doing the by-name loading. A matched file is attributed to every domain whose closure reaches this module. |

`anchor` is what keeps the registry honest: a repository where only some domains touch the
registry gets only those domains, rather than every domain on every repository file. Omit it
and the globs fall back to **all** domains, which is the safe reading rather than the useful
one. The table is optional; without it a by-name module is simply unreached and takes the
`unattributed` policy.

Globs are `fnmatch` patterns over dotted module names, so `app.common.db.dynamo.*` matches
`app.common.db.dynamo.users` and also `app.common.db.dynamo.registry` itself.

---

## `actions/base-image-cache`

A composite action holding the base image restore, `skopeo` copy and save that
`container-image.yml` runs before a build. It exists separately so
[`base-image-cache.yml`](#base-image-cacheyml) can run the same logic once, ahead of a
build matrix, and the two can never drift apart.

```yaml
      - id: base
        uses: WebbPulse/.github/actions/base-image-cache@v3
        with:
          dockerfile: backend/Dockerfile
          platform: linux/arm64
          aws-region: us-west-2
          role-to-assume: ${{ secrets.AWS_DEPLOY_ROLE_ARN }}
          ecr-registries: "432410731887"
```

| Input | Default | Notes |
| --- | --- | --- |
| `dockerfile` | `Dockerfile` | Path to the Dockerfile whose `ARG BASE_IMAGE=` default is read. |
| `working-directory` | `""` | Directory the dockerfile path resolves against. Empty means the workspace root. |
| `platform` | `linux/arm64` | One platform. More than one skips the cache, since the layout holds one. |
| `aws-region` | required | Region holding the ECR registries. |
| `role-to-assume` | `""` | Role assumed via OIDC. Empty skips the credentials step. |
| `ecr-registries` | `""` | Further registry account ids for the login. The caller's own account is always included. |
| `skip-login` | `false` | `true` leaves the credentials and the ECR login to the caller, which is how `container-image.yml` calls it. |
| `ecr-public-login` | `false` | `true` logs in to `public.ecr.aws` with the assumed role before the pull. Ignored with `skip-login`. Needs `ecr-public:GetAuthorizationToken` and `sts:GetServiceBearerToken` on `*`. |

| Output | Notes |
| --- | --- |
| `enabled` | `true` when the cache applies, so `build-contexts` is worth passing on. |
| `cache-key` | `base-image-v1-<sha256 of the reference plus the platform>`. |
| `cache-hit` | `true` when the layout was restored rather than copied out of the registry. |
| `layout-path` | Directory holding the OCI layout. |
| `base-image` | The digest pinned reference read out of the Dockerfile. |
| `build-contexts` | The `<reference>=oci-layout://<dir>@<digest>` line for `docker/build-push-action`, or empty when the cache does not apply. |

Every skip path leaves `enabled` false and `build-contexts` empty rather than failing,
so a build that cannot use the cache resolves its `FROM` exactly as it did before.

---

## `actions/webbpulse-dependency-stamp`

A composite action that resolves the value a backend image build stamps into its
`DEPENDENCY_RESOLUTION` build argument, for a product deploy workflow that builds its
images itself rather than through [`lambda-domains-deploy.yml`](#lambda-domains-deployyml).
It replaces the "Resolve the dependency resolution stamp" step those workflows each
carried a copy of.

```yaml
      - name: Configure AWS credentials via OIDC
        if: inputs.fresh-dependencies != true
        uses: aws-actions/configure-aws-credentials@cbe3b392738ccf3f987d68400dafcf4b0624a56c # v6.2.4
        with:
          role-to-assume: ${{ steps.values.outputs.role-arn }}
          aws-region: us-west-2

      - id: stamp
        uses: WebbPulse/.github/actions/webbpulse-dependency-stamp@v3
        with:
          fresh-dependencies: ${{ inputs.fresh-dependencies }}
          domain-owner: ${{ vars.CODEARTIFACT_DOMAIN_OWNER }}
```

| Input | Default | Notes |
| --- | --- | --- |
| `fresh-dependencies` | `"false"` | `"true"` stamps `run-id`, so the dependency layer rebuilds. No AWS call is made. |
| `run-id` | `${{ github.run_id }}` | The stamp on a fresh-dependencies run. |
| `domain-owner` | `""` | Account id owning the CodeArtifact domain. Required unless `fresh-dependencies` is `"true"`. |
| `package` | `webbpulse` | Package whose newest Published version is the stamp. Always the `pypi` format. |
| `repository` | `python` | CodeArtifact repository holding the package. |
| `domain` | `webbpulse` | CodeArtifact domain holding the repository. |

| Output | Notes |
| --- | --- |
| `dependency-stamp` | The run id on a fresh-dependencies run, otherwise the newest Published version. |

The caller configures AWS credentials that may call `codeartifact:ListPackageVersions`.
The lookup runs `list-package-versions --sort-by PUBLISHED_TIME --query
'versions[0].version' --output text --no-paginate`. Pagination is off because the CLI
applies `--query` to every page, so once the version list spans two pages a paginated
call writes one line per page and the step output breaks with `Invalid format`. The step
fails when the reply is empty, is `None`, or holds more than one line.

---

## `actions/python-ci-setup` and `actions/typescript-ci-setup`

Composite actions holding the install setup that every installing job of `python-ci.yml`
and `typescript-ci.yml` used to carry a copy of (PLAT-722, since 3.126.0). PLAT-707's shard
jobs brought typescript-ci to six copies of the same eight steps, and python-ci had six of
its own; a cooldown, auth or cache change made by hand could reach one job and miss the
rest.

| Action | Steps |
| --- | --- |
| `actions/typescript-ci-setup` | `corepack enable` for pnpm, setup-node with the package manager cache, the CodeArtifact input check, role resolution, AWS credentials and the scoped `aws codeartifact login --tool npm`, then the install (`install-command`, `pnpm install --frozen-lockfile` or `npm ci`). |
| `actions/python-ci-setup` | setup-uv at the pinned uv version with its cache, role resolution, AWS credentials and the `UV_INDEX_<NAME>_*` token for the CodeArtifact index, `install-command`, then the activate step that puts `.venv/bin` on `PATH`. |

Each job checks the caller's repository out first, then resolves `tooling-ref`, then checks
out `WebbPulse/.github` at that commit into `.typescript-ci-tooling` or `.python-ci-tooling`
with a non-cone sparse checkout of the action and only the tools that job needs, moves the
tools to `$RUNNER_TEMP`, and runs the action from `./.<dir>/actions/<name>`. A local action
has to sit in the workspace while it runs, so the step right after it moves the whole
`.<dir>` to `$RUNNER_TEMP/<dir>-action` before any format, lint, type check, test or build
command of the caller's runs; a repo-wide `prettier --check .` or test glob therefore never
sees its `action.yml` (PLAT-751, since 3.134.0; 3.126.0 to 3.133.0 left it in place and
failed callers' format checks). The job's last step, `Put the CI tooling back for the post
steps`, runs with `if: always()` and moves it back, because the runner reloads the local
action's `action.yml` from the workspace to run the post steps of setup-node, setup-uv and
configure-aws-credentials.

Composite actions cannot read the `secrets` or `vars` contexts, so the workflow passes
`role-to-assume`, `codeartifact-domain-owner`, `CI_AWS_ROLE_ARN`,
`CODEARTIFACT_READ_ROLE_ARN` and `CODEARTIFACT_DOMAIN_OWNER` in as inputs. Their run steps
set `working-directory` themselves, since a composite step ignores the job's
`defaults.run`. Job names, check names and the caller's inputs are unchanged.

---

## `actions/scanned-upload`

Every upload of test output (junit XML, traces, screenshots, coverage, HTML reports) goes
through this composite action instead of `actions/upload-artifact`. It copies the files to a
private directory, scans the copy, opening zip, tar, gzip, bzip2 and xz files, uploads that
copy and deletes it. On any hit, or on any file it cannot read or finish scanning, it uploads
nothing. The warning and the job summary name the file, the rule and the count, never the
match, its length or a hash. Since 3.185.0 (PLAT-1014).

Since 3.188.0 (PLAT-1023) every test-output upload in the shared workflows goes through it:
the ZAP reports in `e2e.yml`, the affected report, browser artifacts, junit report and stack
logs in `e2e-local.yml`, and the durations, coverage, shard plans, blob reports and HTML
reports in `python-ci.yml` and `typescript-ci.yml`. The uploads a later job depends on (the
pytest shard durations, the coverage data, the Vitest shard plan, and the Vitest and Playwright
shard reports) set `enforce: "true"`, so a withheld artifact fails the uploading job and the
coverage gate or merged report never passes on missing data. In `python-ci.yml` the pytest
JUnit report is its own `junit-<label>` artifact and only warns: no gate reads it, and a
parametrized test ID often quotes a fake credential. The Playwright step in
`typescript-ci.yml` runs without `GITHUB_EVENT_PATH`, so Playwright does not copy the pull
request's diff into its reports, where a test's fake credential would withhold them. With
`playwright-shards` above 1, a withheld report of any kind is an error naming the file and the
rule, a withheld blob fails its shard, and the merge job skips only when every shard passed
and none wrote a report. The `e2e.yml` and `e2e-local.yml` uploads also name the job's CodeArtifact token and AWS access key, secret
key and session token, so the scan finds each by value; `e2e-local.yml` also names its npm
login token and deletes it from the npm config once the frontend install finishes. `typescript-ci.yml` and
`mutation.yml` delete theirs before the tests run. `python-ci-setup`
and `typescript-ci-setup` output the masked token (`codeartifact-token`) and the role's keys
(`aws-access-key-id`, `aws-secret-access-key`, `aws-session-token`), and every upload in a
`python-ci.yml` or `typescript-ci.yml` job that runs the setup names all four. The CodeArtifact
token now reaches the dependency install step only: the
`Authenticate the CodeArtifact index for uv` step writes the username to `$GITHUB_ENV` and
the password's variable name as an output, and the install step fetches the token itself.
In `e2e-local.yml`, `mutation.yml`, `python-ci-setup` and `typescript-ci-setup` the
CodeArtifact role's AWS credentials go to the login and install steps only, not to the
test steps. Those steps still see `AWS_REGION` and `AWS_DEFAULT_REGION`. `e2e.yml` keeps the environment role's credentials in the job, because seeding
and the suite use them. `container-image.yml` passes its token to the build step through a
step output instead of `$GITHUB_ENV`.

```yaml
- name: Upload the test report
  if: always()
  uses: WebbPulse/.github/actions/scanned-upload@v3
  env:
    TEST_USER_PASSWORD: ${{ secrets.TEST_USER_PASSWORD }}
  with:
    name: test-report
    path: |
      junit.xml
      test-results
    known-secret-env: TEST_USER_PASSWORD
```

| Input | Default | Meaning |
| --- | --- | --- |
| `name` | required | The artifact's name. |
| `path` | required | Files, directories and globs, one per line. Exclusions are not supported. |
| `known-secret-env` | `""` | Names, never values, of environment variables that hold the job's secrets. Their values are searched for as they are and in base64, URL, HTML and JSON spellings. A named variable that is unset or empty fails the job. |
| `enforce` | `"false"` | Whether withholding the artifact also fails the job. The artifact is withheld either way. |
| `retention-days` | `"7"` | Days to keep the artifact. |
| `if-no-files-found` | `"warn"` | `warn`, `error` or `ignore`. |
| `overwrite` | `"false"` | Whether to replace an artifact of the same name. |

The output `clean` is `true` when the scan passed and empty when the artifact was withheld.

A token with no name beside it is found by its shape in a URL fragment (`/invites#<token>`)
and after a route such as `/reset-password/` or `/invite/`. In any other path segment it looks
the same as an id, so it is found only when its variable is in `known-secret-env`.

Since 3.188.0 (PLAT-1023) the CloudFront signed gate cookies (`CloudFront-Policy`,
`CloudFront-Signature`, `CloudFront-Key-Pair-Id`) are found by name wherever a value follows:
in `Cookie` and `Set-Cookie` headers, storage state, traces, log lines and printed mappings.
Archives inside archives are opened up to 8 levels deep, including the base64 zip inside
Playwright's HTML report. Anything deeper, over 512 MiB in one file or over 2 GiB in all
withholds the artifact.

The scan cannot read text inside a screenshot or video. Mask a credential the job mints or
fetches with `::add-mask::` immediately after capturing it; that covers the log, and naming its
variable in `known-secret-env` covers the artifacts.

`credential_names.py` is a copy of webbpulse's own definitions at a recorded commit. CI fails
when the copy differs from that commit and warns when webbpulse's `main` has moved on.

---

## `actions/staging-turn`

A composite action that judges once whether a push deploy to `staging` must hold, and writes
`held`. [`staging-turn.yml`](#staging-turnyml) runs it; call that workflow rather than the action.

- **What holds a deploy:** an unfinished run, on one of the last 99 commits before the deployed
  one, of a workflow named in the repository's `e2e.yml` `workflow_run` trigger; an unfinished
  `e2e (staging)` check on the newest of those commits that is live, or on a later one that
  deploys nothing (at most 30 commits are read); and, after such a deploy lands, the check its
  suite is about to open, for 6 minutes or for as long as an `e2e.yml` run started since then is
  still queued or running.
- **What it lets past:** a deploy whose commit already has another listed deploy live, because the
  older commit is gone from staging by then; and an older frontend deploy that is waiting for this
  very backend, because the backend run it needs was cancelled or failed.
- **What it ignores:** newer commits, deploys of the same commit and `pull_request` runs, so two
  deploys never hold each other.
- **It never fails a deploy.** On the last check, or at once when GitHub refuses a read, it
  prints a warning and the deploy goes ahead.

## `staging-turn.yml`

Holds a push deploy to `staging` until the suite verifying an older commit has finished. Since
3.200.0 (PLAT-1076). Without it, steady merges replaced the environment under every suite, no
commit ever got a verdict and no release was cut.

```yaml
jobs:
  turn:
    permissions:
      contents: read
    uses: WebbPulse/.github/.github/workflows/staging-turn.yml@v3

  deploy:
    needs: turn
    uses: WebbPulse/.github/.github/workflows/lambda-api-deploy.yml@v3
```

- **Every job that can start first must need it**, directly or through another job. The suite's
  supersede step treats any other started job as a change to staging.
- **Set `staging-turns: true` on `e2e.yml` too.** Without it a held deploy still delays and
  supersedes the suite.
- **Leave `newest-commit-only` off on `e2e.yml`.** The template sets it, so remove it. That mode
  yields while any listed deploy on the branch is unfinished, including a held newer one. The
  older commit's suite then never starts, and the turn lets the newer deploy go after about 6
  minutes.
- **A held deploy uses no runner.** One check runs at once. While it holds, up to six more
  follow, each behind the `staging-turn` GitHub Environment's 10-minute wait timer, so a check
  takes a runner for seconds and a deploy waits about an hour at most.
- **Declare the environment first.** WebbPulse-Platform owns it: a wait timer of 10, `staging` as
  the only branch, no variables or secrets. Without the timer the checks run back to back and
  the deploy goes ahead with a warning.
- **Only the newest deploy is kept.** The caller's per-branch `concurrency` group lets one deploy
  run and keeps only the newest behind it.
- **Elsewhere it is free at once.** Off a push to `staging` the first check succeeds without
  judging, so production and hand-dispatched deploys go straight on.

It needs only `contents: read` in a public repository. A private caller needs `actions: read`
and `checks: read` too, which `staging-turn-check.yml` does not request yet.

## `actions/all-needs-passed`

A composite action that is the body of every repository's required `all-checks-passed`
job. It replaces the inline step each product carried a copy of, which grepped
`toJSON(needs)` for `"result": *"(failure|cancelled)"` and so depended on the JSON's
whitespace. The action parses the document with `jq` and reads each job's `result`
field.

The job stays in the caller, because its `needs:` list is per repository and the
rulesets in WebbPulse-Platform require the check by the name `all-checks-passed`:

```yaml
  all-checks-passed:
    name: all-checks-passed
    runs-on: ubuntu-latest
    timeout-minutes: 5
    needs: [lint, test, build]
    if: always()
    steps:
      - name: Fail unless every upstream job passed
        uses: WebbPulse/.github/actions/all-needs-passed@v3
        with:
          needs-json: ${{ toJSON(needs) }}
```

| Input | Default | Notes |
| --- | --- | --- |
| `needs-json` | required | The caller's `needs` context, as `${{ toJSON(needs) }}`. |
| `allow-skipped` | `"true"` | `"false"` also fails on a skipped job. |
| `required-when-changed` | `""` | Lines of `job: area` or `job: area, area`. A listed job must succeed when any of its areas changed. |
| `changes-job` | `"changes"` | The needed path-filter job whose outputs `required-when-changed` reads. |

The step prints one `::error::` line per upstream job whose result is anything other
than `success`, or `skipped` while skips are allowed, so `failure` and `cancelled`
each name their job. An empty `{}` passes, since a gate with no upstream jobs has
nothing to fail. Input that is not a JSON object, or an `allow-skipped` other than
`true` or `false`, fails the step rather than passing vacuously. Without `if: always()`
the gate job is itself skipped when an upstream job fails, and a skipped required check
counts as passing, so the caller must keep it.

The `all-checks-passed` jobs of `python-ci.yml`, `typescript-ci.yml` and this repository's
own `ci.yml` run the action from a checkout at `tooling-ref` rather than by `uses:` ref.
Since 3.135.0 (PLAT-750) that checkout fetches one commit (`fetch-depth: 1`) and only
`actions/all-needs-passed` (cone sparse checkout), and each attempt has its own
`timeout-minutes: 3` with `continue-on-error`. When the first attempt fails or stalls, one
retry runs; when both do, `Fail when the all-needs-passed action could not be checked out`
prints an `::error::` and fails the job, so a missing action never passes the gate. The
job timeout is 10 minutes, enough for both attempts. Before this a single checkout that
stalled for five minutes used up the old 5-minute job timeout and cancelled the gate on a
change whose upstream jobs had all passed.

### A skipped job on a changed area fails

A job whose `if:` reads a path-filter output skips both when its area did not change,
which is a pass, and when its own condition is false although its area did change,
which is not. Flagvane's backend job did the second for every backend PR while
`CI_AWS_ROLE_ARN` was unset (FLAG-29), and the gate stayed green. `required-when-changed`
tells the gate which area each job checks, read from the outputs of `changes-job`
(`changes` by default, the dorny/paths-filter job every product runs). A mapped job
whose area changed must finish `success`; skipped fails with an error naming the job and
the area. The same job skipped on a docs-only PR still passes.

```yaml
  all-checks-passed:
    name: all-checks-passed
    runs-on: ubuntu-latest
    timeout-minutes: 5
    needs: [changes, backend, frontend, e2e-local, workflow-lint]
    if: always()
    steps:
      - name: Fail unless every upstream job passed, and every job whose area changed ran
        uses: WebbPulse/.github/actions/all-needs-passed@v3
        with:
          needs-json: ${{ toJSON(needs) }}
          required-when-changed: |
            backend: backend
            frontend: frontend
            e2e-local: backend, frontend
```

The rules are checked against `needs` too, so a typo cannot pass quietly: a rule naming a
job that is not in `needs`, an area that is not an output of `changes-job`, or a line not
in `job: area` form fails the gate, and so does a `changes-job` that did not succeed,
because then which areas changed is unknown. Jobs not named in the rules keep the
`allow-skipped` behaviour. The input is empty by default, so a caller sees no change until
it lists its areas.

---

## `actions/verify-tag-on-main`

A composite action that fails a library publish unless the commit being published is
already on `main`. It replaces the "Fail unless the commit is an ancestor of main" step
that the `publish.yml` of webbpulse-python and webbpulse-typescript each carried a copy
of (PLAT-635). A release tag can be pushed on any commit, including one on a branch that
never merged, and without this check that commit would publish to CodeArtifact.

The calling job needs only `contents: read` and no checkout, because the action asks the
compare API rather than reading local history:

```yaml
jobs:
  publish:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    permissions:
      contents: read
    steps:
      - name: Fail unless the commit is an ancestor of main
        uses: WebbPulse/.github/actions/verify-tag-on-main@v3
```

| Input | Default | Notes |
| --- | --- | --- |
| `sha` | `${{ github.sha }}` | The commit being published. On a tag push this is the tagged commit. |
| `base` | `main` | The branch the commit must already be on. |
| `token` | `${{ github.token }}` | Token the compare call authenticates with; it needs contents read. |
| `repository` | `${{ github.repository }}` | The `owner/name` repository holding the commit and the base. |

The step calls `gh api repos/<repository>/compare/<base>...<sha> --jq .status` and passes
only when the status is `identical` (the commit is the tip of the base) or `behind` (the
commit is an ancestor of it). `ahead` and `diverged` mean the commit is not on the base,
and fail with an error annotation titled `Not on <base>` that names the sha and its
status. A failed API call, such as a 404 for an unknown sha, fails with the same title
rather than passing. A tag-triggered publish passes no inputs; pass `sha` only when the
job publishes a commit other than the one the workflow runs on. Since 3.107.0 (PLAT-637).

---

## `actions/require-deploy-values`

A composite action that runs the [unpublished deploy value](#unpublished-deploy-values)
check for deploy jobs that do not use the reusable deploy workflows: jobs that call
`aws-actions/configure-aws-credentials` themselves with `vars.AWS_DEPLOY_ROLE_ARN`, as
Watchlamp's `publish-zip` job did when its first production release failed with
configure-aws-credentials' "Source Account ID is needed" error (PLAT-602). Put it
directly before the credentials step, passing the same expressions:

```yaml
    environment: ${{ needs.gate.outputs.environment }}
    steps:
      - name: Fail on unpublished deploy values
        uses: WebbPulse/.github/actions/require-deploy-values@v3
        with:
          environment: ${{ needs.gate.outputs.environment }}
          role-to-assume: ${{ vars.AWS_DEPLOY_ROLE_ARN }}
          values: |
            vars.LAMBDA_ARTIFACT_BUCKET=${{ vars.LAMBDA_ARTIFACT_BUCKET }}
            vars.API_BASE_URL=${{ vars.API_BASE_URL }}

      - name: Configure AWS credentials
        uses: aws-actions/configure-aws-credentials@<sha> # <version>
        with:
          role-to-assume: ${{ vars.AWS_DEPLOY_ROLE_ARN }}
          aws-region: us-west-2
```

| Input | Default | Notes |
| --- | --- | --- |
| `environment` | required | The Environment the job deploys to, named in every error. |
| `role-to-assume` | required | The role ARN the job assumes. |
| `role-to-assume-name` | `vars.AWS_DEPLOY_ROLE_ARN` | Where the role came from, named in its error. |
| `values` | `""` | Other values the job uses, one `name=value` per line. Blank lines are ignored. |

The role must be set, must not be `unpublished`, and must match
`arn:<partition>:iam::<12 digit account>:role/<name>`, the pattern the reusable workflows
use. Each line of `values` must be set and must not be `unpublished`; surrounding
whitespace is ignored. List only values the job actually uses, because an empty value
fails here, where the reusable workflows leave empty-value behaviour to each input. A
placeholder fails with `<name> is unpublished on <environment>: apply the workspace, then
re-run Platform.`, an empty value with `<name> is not set on <environment>: set it on the
Environment, then re-run.`, and a line without `=` or without a name also fails. Every
problem gets its own error annotation before the step fails, so one run lists them all.
The action makes no AWS or API call and needs no permissions. Since 3.112.0 (PLAT-602).

---

## `check-runs-gate.yml`

Answers one question, **are the checks on this exact commit actually green**, in a way
that the three ways we have been fooled in production cannot fool again. It polls the
check runs API for a sha the caller supplies, classifies every conclusion, and writes a
step summary listing each check it counted so a human can see the reasoning without
re-querying the API.

This exists because gating code that reasons about checks informally keeps reaching the
wrong verdict. The rule below is the standard, so callers do not each invent one.

### The three failure modes it defends against

**1. A cancelled run is not a failure, and it is not a pass.** Every CI workflow here sets
`cancel-in-progress: true`, so a second push seconds after the first silently cancels the
first run. A cancelled check looks red at a glance and gets read as a real failure, and
someone goes hunting for a bug that does not exist. It is neither verdict: the run never
finished, so it says nothing about the commit. The gate reports `cancelled` for any of
`cancelled`, `timed_out`, `stale` or `action_required`, and the message says in words that
the run needs re-running rather than debugging.

**2. Zero check runs on a sha is the dangerous case.** GitHub sometimes drops the
`pull_request` event outright: `mergeable` stays `UNKNOWN` and no run is ever queued. Code
that filters the check list for failures finds none, concludes green and merges something
nothing ever built. Silence is not success. `require-minimum`, 1 by default, makes an empty
list a loud `missing` failure instead of a quiet pass.

**3. Checks on an older sha are not checks on this one.** Asking for "the pull request's
checks" aggregates across heads, so a green answer can come from a commit two pushes ago.
`sha` is required and has no default for that reason. Always pass the head sha you actually
mean, which on a `pull_request` event is `github.event.pull_request.head.sha` and not
`github.sha`, the merge commit nobody is looking at.

### `filter=latest` does not mean the latest run on the sha

The check runs API takes `filter=latest`, and the obvious reading of the name is wrong. It
deduplicates by check name *within a single check suite*, not across the sha. Each workflow
run gets its own suite, so when two runs exist for one commit both are the latest of their
own suite and both survive the filter. The response then holds the same check name more than
once with conclusions that disagree.

Close and reopen a pull request, or push twice in quick succession, and that is exactly what
happens. `cancel-in-progress` cancels the first run seconds in while the second goes on to
pass, and the sha ends up carrying a cancelled copy and a successful copy of every name. Code
that scans the whole list for a `failure` finds the superseded run's aggregating check and
reports a failure for a commit that is entirely green, which is failure mode 1 arriving
through the filter that was supposed to prevent it.

So the gate deduplicates itself rather than trusting the flag. It reads the workflow runs for
the sha, maps each check suite to the workflow that owns it, and keys every check run on the
owning workflow plus the publishing app plus the check name. Within a key it keeps only the
newest attempt, ordered by `started_at` and broken by check run id, since `started_at` is
only accurate to the second and two runs can start inside the same second. Superseded runs
drop out before any conclusion is read, so they cannot produce a verdict.

The key is deliberately not the name alone. Two different workflows may each define a job
called `build`, and collapsing those into one entry would discard a real failure from one of
them. Keying on the owning workflow keeps genuinely distinct checks apart while still folding
away repeat runs of the same workflow. A check suite with no matching workflow run, which is
what a third-party app produces, falls back to its own suite id and is left alone.

Deduplication happens before the count as well as before the verdict, so `require-minimum`
counts distinct checks. This matters in both directions: the duplicates used to inflate the
count, so a sha with three real checks reported six and satisfied a floor of four that it
should have failed.

### Empty is ambiguous, so the gate disambiguates

Zero check runs does not always mean a dropped event. A docs only pull request can
legitimately have zero, because path filters correctly skipped every workflow. Those are
opposite conditions with identical check lists, so the gate asks a second question the
check runs API cannot answer: does the Actions API show any workflow runs for this sha?

| Check runs | Workflow runs | Verdict | Reading |
| --- | --- | --- | --- |
| below minimum | more than zero | `missing` | Workflows ran and produced no check runs. Genuinely anomalous. |
| below minimum | zero | `missing` | Nothing was triggered. Dropped event **or** correct path filtering, and the gate says so rather than guessing. |
| below minimum | zero, `allow-no-checks: true` | `success` | The caller declared beforehand that a change triggering nothing is expected here. |

`allow-no-checks` only applies when there are no workflow runs at all. Runs that produce no
check runs stay a failure whatever the flag says. Set it on a docs only path deliberately,
so the opt in is a decision in the caller rather than the gate silently forgiving silence.
The step summary always prints both counts, so whoever reads the run can see which row of
that table they landed in.

### Absence of one name is weaker evidence than absence of all names

The table above reads an empty check list. A caller that waits on one named check reads
something narrower, and the same empty result now has a third cause. An aggregating check
such as `all-checks-passed` does not exist until the jobs it summarises have finished, so
while a run is in progress it is genuinely absent. Dropped event, correct path filtering and
still running all look identical to a waiter polling for that one name, and only the third
resolves itself.

This gate does not have the problem, because it polls every check run on the sha and honours
`status`, so an unfinished run keeps it waiting rather than reading as missing. The trap
belongs to hand written waiters, and it is worth stating because the obvious thing to poll
for is exactly the aggregating check.

If a specific name is missing, count the other check runs on the sha before concluding
anything. Any at all means work is under way and the right move is to keep waiting. It is
the same widening that turns a negative check into a real answer: ask what exists rather
than whether one expected thing does. And if the name is present with a definite
`failure`, check the conclusion of the workflow run that owns it before believing it, for
the reason the next section gives.

### An aggregating check's `failure` does not mean the work failed

The mirror of the section above. There the aggregating check is absent and the absence is
read as a verdict; here it is present, reports a definite conclusion, and that conclusion is
wrong. A job like `all-checks-passed` that depends on every other job fails when any
dependency does not succeed, and a dependency that was cancelled does not succeed. So the
aggregator reports `failure` whether the work was broken or the run was simply killed
mid flight.

Two commits in `WebbPulse/Standupless` show it. `0224ea9` is a genuine Prettier failure and
`63551d4` is green work whose run a force push cancelled. At the check run level the two are
byte for byte the same answer, `all-checks-passed | completed/failure`. At the workflow run
level they separate cleanly: run 35566138513 is `completed/failure` and run 35566458071 is
`completed/cancelled`. The check run is a lossy projection of the run that produced it, and
the distinction survives one layer up, in the Actions runs API for the sha, in the run's own
`conclusion` field.

This gate is not immune to it the way it is immune to the absence problem. Polling every
check run and honouring `status` is what saves it there, and it does nothing here: an
aggregator that has finished reports a completed `failure`, the gate reads that conclusion at
face value, and nothing in the gate currently re-reads the owning workflow run's conclusion to
find out which kind of `failure` it was. Treat that as a known limitation. When an aggregating
check reports a definite `failure`, check the conclusion of the run that owns it before
acting on the verdict.

The reading rule is what is at stake. `cancelled` means no verdict and re-run it, `failure`
means a real failure and go debug it, and an aggregating check quietly converts the first into
the second. Anything that tests for `failure` first gets a confident wrong answer and sends
someone hunting a bug that does not exist, which is failure mode 1 again, arriving through yet
another door.

### A green third-party status is not evidence

This gate counts check runs and workflow runs, which are things that actually executed. Some
third-party integrations post a status that goes green without any run ever being queued.
A Terraform status on a pull request can do exactly this, passing within seconds without a
plan having run. Confirm on the WebbPulse Terraform plane that a run exists for the head
commit, and treat a status of that kind as unverified until then. It is not a
substitute for this gate, and a repository that relies on one is back in failure mode 2 with
a green tick on top.

### A green suite is not evidence about data already written

This gate verifies that checks ran and what they concluded. It cannot tell you that the data
in an environment is correct, and a passing suite is not evidence that it is. After a change
to how rows are keyed, named or indexed, tests write new rows in the new shape and read them
back, so the suite goes green while rows written before the change keep the old shape. The
failure is silent by construction: nothing in the run ever looks at them. A renamed GSI key
attribute is the worst version, because the index simply indexes nothing and every assertion
still passes.

That check belongs in the product's own runbook, not here, because catching it means knowing
that product's schema. What is general is the reading rule: treat a green suite as evidence
about the code path the tests exercised and about nothing else. Audit pre-existing rows
separately, before the change that strands them.

### A negative check is not evidence either

The same trap runs in reverse, and it is worth knowing because the response is different.
A verification that comes back empty looks like proof a change did not land, which reads as a
partial apply: the resource arrived, the permission did not, the kind of gap that surfaces
much later as a runtime denial rather than a red run. But a query that inspects the wrong
subset returns empty too, and it does not error. Reading an IAM role's first inline policy
when the grant sits in the third is indistinguishable, at the terminal, from the grant being
absent.

When a check contradicts a plan or an apply that said the change was made, suspect the query
before the infrastructure. The plan is the stronger evidence: it named what it would do and
reported doing it, while the check is a single narrow question that may not be pointed at the
thing. Widen it, list what actually exists rather than indexing into it, and only then
conclude something is missing.

### The reading rule

| Conclusion | Counted as |
| --- | --- |
| `success`, `skipped`, `neutral` | passing |
| `failure` | real failure, output `failed` |
| `cancelled`, `timed_out`, `stale`, `action_required` | no verdict, output `cancelled`, re-run needed |
| anything unrecognised | `failed`, because an unknown conclusion is never assumed to be a pass |

A real `failure` outranks a no verdict, so a commit with one failed check and one cancelled
check reports `failed`. Checks still pending when `timeout-minutes` expires report `timeout`.
Every non `success` verdict fails the job, so a caller can simply depend on it, and the
`conclusion` output is there for a caller that wants to branch on which kind it was.

### Waiting on itself

If the gate runs inside a workflow that itself publishes a check run on the same sha, that
check run is `in_progress` for as long as the gate is polling, so the gate would wait for
itself until it timed out. Put those names in `ignore-checks`, newline or comma separated.
Ignored names are excluded from the count as well as the verdict, which is why
`require-minimum` counts non ignored checks only, after deduplication.

Set the two together with care. The floor you would pick by counting the checks you see on a
pull request includes the ones you are about to ignore, so carrying that number into
`require-minimum` sets it too high by exactly the number of ignored names, and the gate
reports `missing` on a commit whose checks all passed. The number is the only symptom, which
makes it read like a dropped event rather than a misconfigured floor.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `sha` | string | required | The commit to gate on. Never a branch or a pull request number. |
| `repository` | string | `${{ github.repository }}` | As `owner/repo`. |
| `timeout-minutes` | number | `30` | How long pending checks may take to settle. |
| `poll-seconds` | number | `30` | Interval between polls. |
| `ignore-checks` | string | `""` | Check run names to exclude, newline or comma separated. |
| `require-minimum` | number | `1` | Fewest non ignored check runs that count as verified. |
| `allow-no-checks` | boolean | `false` | Pass when nothing at all was triggered. Opt in per caller. |
| `runs-on` | string | `ubuntu-latest` | Runner label. |

| Output | Values |
| --- | --- |
| `conclusion` | `success`, `failed`, `cancelled`, `missing`, `timeout` |
| `summary` | One human readable line describing the verdict. |

The calling job needs `checks: read` to read the check runs and `actions: read` for the
workflow runs query that disambiguates an empty list.

```yaml
jobs:
  verify:
    permissions:
      checks: read
      contents: read
      actions: read
    uses: WebbPulse/.github/.github/workflows/check-runs-gate.yml@v3
    with:
      sha: ${{ github.event.pull_request.head.sha }}
      ignore-checks: |
        verify
      timeout-minutes: 20
```

Branching on the kind of verdict, for a caller that wants to retry a no verdict rather than
report it:

```yaml
  react:
    needs: [verify]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - name: Report
        env:
          CONCLUSION: ${{ needs.verify.outputs.conclusion }}
          SUMMARY: ${{ needs.verify.outputs.summary }}
        run: |
          set -euo pipefail
          echo "${CONCLUSION}: ${SUMMARY}"
```

---

## `workflow-lint.yml`

The PR-time gate for the CI standard. One job, `Lint workflows`, checks out the caller
and runs [`actions/workflow-lint`](../../actions/workflow-lint/action.yml), which:

1. Runs **actionlint 1.7.12**, downloaded from its release and verified against a pinned
   SHA-256, with shellcheck checking every `run:` script. A runner without shellcheck
   fails the step rather than silently skipping the scripts.
2. Runs [`workflow_lint.py`](../../actions/workflow-lint/workflow_lint.py) over every
   tracked file directly under `.github/workflows/` and every tracked `action.yml` or
   `action.yaml`, and fails on:
   - a `uses:` whose ref is not a full 40 character commit SHA, in a job, a step or a
     composite action step. Local `./` paths pass, a `docker://` image must be pinned by
     `@sha256:` digest, and repositories owned by a `trusted-owners` entry (`WebbPulse`
     by default), other than `WebbPulse/.github`, may use a tag or a branch;
   - a `uses:` of a `WebbPulse/.github` action or reusable workflow that is not a released
     commit, written `@<40 character SHA> # vX.Y.Z` (since 3.176.0, PLAT-934). The SHA must
     be on `WebbPulse/.github` `main` and the tag in the comment must name that exact
     commit, so a short SHA, an exact `v3.x.y` tag, an old major, a branch, a missing
     comment or an unreleased commit all fail. The action proves it against a fetch of
     `main` and the `v*` tags. The moving `@v3` still passes, with a warning. This applies
     whatever `trusted-owners` is set to;
   - a workflow with no top-level `permissions`, unless every job declares its own, or
     `workflow_call` is its only trigger (a reusable workflow never gets more than its
     caller grants, and the caller is checked in its own repository);
   - a job with `steps:` that declares no `timeout-minutes`. A job that calls a reusable
     workflow cannot carry one and is not checked.

   It warns, without failing the job, about a literal `tooling-ref` for a shared workflow
   that is not a commit on `WebbPulse/.github` `main`; the action's `enforce-shared-sha`
   input turns that warning and the one for `@v3` into errors.

   Since 3.177.0 (PLAT-949) it also warns about a job that holds `checks: write` or
   `statuses: write`, its own or inherited, without an entry in
   [`check-grant-allowlist.toml`](../../actions/workflow-lint/check-grant-allowlist.toml),
   and about a job or workflow named `all-checks-passed` or `e2e (staging)` outside its
   canonical place, since either could forge a required check. The action's
   `enforce-check-grants` input turns these into errors.

   It also warns, without failing the job, about what can put a credential in an artifact or
   a log (since 3.185.0, PLAT-1014): a step that calls `actions/upload-artifact` directly
   instead of [`actions/scanned-upload`](#actionsscanned-upload), unless
   [`upload-allowlist.toml`](../../actions/workflow-lint/upload-allowlist.toml) names the
   step and the reason; a script that traces its commands (`set -x`) or prints a variable
   that holds a secret; a pytest flag that shows local variables or long tracebacks; and,
   since 3.188.0 (PLAT-1023), a script that writes a `*PASSWORD*`, `*TOKEN*` or `*SECRET*`
   variable to `$GITHUB_ENV`, which would hand it to every later step of the job.
   The action's `enforce-artifact-uploads` input turns these into errors.

   `workflow-lint.yml` exposes none of the three `enforce-*` inputs, so through the
   reusable workflow these findings are always warnings.

3. Optionally, when `zizmor-audits` names any audits, runs **zizmor 1.33.1** (PLAT-228),
   installed with `pip --require-hashes` from
   [`zizmor-requirements.txt`](../../actions/workflow-lint/zizmor-requirements.txt), through
   [`zizmor_audit.py`](../../actions/workflow-lint/zizmor_audit.py). zizmor runs
   `--offline` at `--min-severity medium` over the tracked workflows, actions and
   `.github/dependabot.yml`. Its configuration can only disable audits, so the script
   writes a configuration that disables every audit in
   [`zizmor-audits.txt`](../../actions/workflow-lint/zizmor-audits.txt) (the pinned
   release's full list) except the chosen ones, and then keeps only findings from the
   chosen audits. From the caller's own `zizmor.yml` or `.github/zizmor.yml` it keeps
   only each audit's `ignore` list, so finding-scoped suppressions still apply; a
   caller's `disable` and `config` settings are dropped (PLAT-770), so a repository
   cannot switch off or loosen an audit the workflow selected. Inline
   `# zizmor: ignore[...]` comments still apply. An audit name not in that list fails the step,
   so a typo cannot silently audit nothing. A test checks the list against the pinned
   zizmor binary, so a version bump that adds or renames an audit fails CI until the list
   is updated.

   zizmor is **report-only** by default (PLAT-726: new gates stay report-only until
   calibrated in CI): findings print as warning annotations and a step summary table and
   the job passes. Set `zizmor-enforce: true` to make them error annotations that fail
   the job. Every annotation is escaped with the Actions toolkit's rules (since 3.139.0,
   PLAT-770): `%`, carriage returns and newlines in the message, plus `:` and `,` in the
   `file` and `title` properties, are percent-encoded, so a crafted file name or zizmor
   message cannot inject a workflow command.

The second and third checks run even when actionlint fails, so one run reports
everything. Inside Actions each `workflow_lint.py` finding is an error or warning
annotation on its line.

The workflow itself has `permissions: contents: read`, a 10 minute timeout, and a
`concurrency` group per caller workflow and ref that cancels superseded runs.

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `trusted-owners` | `WebbPulse` | Owners, comma or whitespace separated, whose actions and reusable workflows may be referenced by tag or branch. `WebbPulse/.github` is always held to the rule above. |
| `tooling-ref` | `""` | Ref of `WebbPulse/.github` whose `actions/workflow-lint` runs. Empty uses the commit this workflow was called at (`job.workflow_sha`), so the checker always matches the ref the caller pins in `uses:`; see [Check tooling follows the pinned commit](#check-tooling-follows-the-pinned-commit). Set it only to override that commit. Ignored on `WebbPulse/.github`, which uses the commit under test. |
| `zizmor-audits` | `""` | zizmor audits to run, comma or whitespace separated, such as `template-injection`. Empty skips zizmor. Since 3.136.0 (PLAT-228) |
| `zizmor-enforce` | `false` | Whether zizmor findings fail the job. False reports them as warnings and a step summary table and passes. Since 3.136.0 (PLAT-228) |

### The caller

```yaml
jobs:
  workflow-lint:
    name: Lint workflows
    uses: WebbPulse/.github/.github/workflows/workflow-lint.yml@v3
```

To audit for template injection as well, report-only at first:

```yaml
jobs:
  workflow-lint:
    name: Lint workflows
    uses: WebbPulse/.github/.github/workflows/workflow-lint.yml@v3
    with:
      zizmor-audits: template-injection
```

Add `workflow-lint` to the `needs:` of the repository's `all-checks-passed` job so the
required check covers it. To see what the gate will report before adopting it, run the
script locally from the repository root:

```bash
python -m pip install pyyaml==6.0.3
python path/to/.github/actions/workflow-lint/workflow_lint.py --repo-root . \
  --repository WebbPulse/<repository> \
  --shared-history path/to/.github/.git --shared-main-ref refs/remotes/origin/main
```

`--shared-history` names a git directory holding `WebbPulse/.github` `main` and its `v*`
tags, such as an up to date clone fetched with `--tags`. Without it every SHA pin of this
repository is reported, because the script cannot prove the commit is on `main`.

The workflow checks the action out of `WebbPulse/.github` at the commit it was called
at, or at `tooling-ref` when one is passed, into `.workflow-lint-tooling/`, which is untracked in the caller and so never linted. A step
`uses:` cannot be chosen at run time, and the runner resolves every step's action before
any `if:` is read, so a checkout is the only way to switch the version. On
`WebbPulse/.github` itself the checkout takes the commit under test, so a pull request
here is linted by the checker it changes. This repository's own `ci.yml` calls the
workflow by its local path.

## `dependency-pins.yml`

The PR-time gate for the hash-pin standard (PLAT-277): every dependency is installed from
a lockfile with hashes, every image is pinned by digest, and nothing floats to whatever
a registry serves on the day CI runs. One job, `Dependency pins`, checks out the caller
and runs [`actions/dependency-pins`](../../actions/dependency-pins/action.yml), which:

1. Runs [`dependency_pins.py`](../../actions/dependency-pins/dependency_pins.py) over
   every tracked file. Each rule is silent when its ecosystem is absent, so one caller
   snippet fits every repository. The rules are:

   | Rule | Fails on |
   | --- | --- |
   | `python-lock` | a `pyproject.toml` with dependencies and no `uv.lock` in its directory or above, or a registry package in `uv.lock` without a hash |
   | `python-install` | `uv sync` without `--locked` or `--frozen` (or `UV_FROZEN`/`UV_LOCKED` set in the file), `uv lock --upgrade`/`--upgrade-package`, `uv add`, and `pip install` or `uv pip install` of anything but a hashed requirements file (`--require-hashes`, or a tracked `-r` file carrying `--hash=`); a local project installed by pip must add `--no-deps`, unless `--no-index` is passed without `--index-url`, `--extra-index-url` or `--find-links`, so no dependency can be fetched |
   | `node-lock` | a `package.json` with dependencies and no committed lockfile, a `package-lock.json` entry without `integrity`, lockfile version 1, or a `pnpm-lock.yaml` resolution without `integrity` |
   | `node-install` | `npm install`, `npm update`, `pnpm install` without `--frozen-lockfile`, `pnpm add`, `pnpm update` |
   | `npx` | `npx`, `npm exec` or `pnpm dlx` of a package that is not a dependency or bin of the repository's own lockfile; an exact version such as `npx madge@8.0.0` still fails, because the package's own dependencies resolve with no lockfile. `npx --no` always passes, and `pnpm dlx` never does |
   | `image-digest` | a Dockerfile `FROM`, `COPY --from` image, `RUN --mount` `from` image or leading `# syntax=` parser directive, compose `image:`, job `container` or `services` image, string `*-image` input default, image a job passes to a reusable workflow under `with:` (an input named `image` or `*-image` whose value reads as an image reference, or any input whose value reads as `registry/name:tag`; since 3.77.0, SEC-14), Terraform `image`/`image_uri` literal, or image passed to `docker` or `podman` `run`, `create` or `pull` (including `docker container run` and `docker image pull`) in a script, without `@sha256:`; `scratch`, earlier stages by name or index, whole `${...}` interpolations, `with:` values that are expressions, booleans, numbers or not image shaped (`push-image: true`, `12:30`, a URL), a step's `with:` (which usually names an image the step builds), images given by a shell variable, and images the same file builds with `-t`/`--tag` or names with `docker tag` pass. Option values such as `-e X=Y`, `-p`, `--name` and `-v` are skipped to find the image |
   | `terraform-lock` | a Terraform root (a directory configuring a provider, backend or `cloud` block) or a tested module without `.terraform.lock.hcl`, or a provider in it with fewer than three `h1:` hashes or no `zh:` hash |
   | `terraform-module` | a git module source without `?ref=` set to a version tag or 40 character SHA, a registry module without an exact `version`, or an archive URL |
   | `go-sum`, `go-readonly` | a `go.mod` with requirements and no `go.sum`, or no workflow or action setting `GOFLAGS` to `-mod=readonly` |
   | `tooling` | `curl` or `wget` piped into a shell or interpreter that runs it, `go install`/`go get` of `@latest` or a branch, `uvx`, `uv tool` or `pipx` without an exact version, and any global `npm install -g` |
   | `tooling-ref` | a job that calls a `WebbPulse/.github` reusable workflow pinned to a 40 character SHA while passing a literal `tooling-ref` that is not one, such as `v3` or a short SHA, so the checker would float while the workflow is pinned. Leave `tooling-ref` out and the checker runs at the pinned SHA |
   | `allowlist` | an exception that is malformed, names no ticket, or has expired |

   Install commands are read from workflow and composite action `run:` steps, `*-command`
   inputs and defaults on `with:`, Dockerfile `RUN` instructions and tracked shell
   scripts, with continuations joined and heredoc bodies skipped. The `command` input
   defaults of a `workflow_call` workflow in this repository run against the caller's
   own lockfile, so they are checked where they run, in the caller.
2. When the repository tracks a `uv.lock`, runs `uv lock --check --offline` in each
   directory holding one, which fails when the lock no longer matches its
   `pyproject.toml`. It reads only the lock, so it needs no CodeArtifact token.
3. When the repository tracks a `go.mod`, runs `go mod verify` with
   `GOFLAGS=-mod=readonly` in each module directory.

The later steps run even when the first fails, so one run reports everything. Inside
Actions each finding is an error annotation on its line, and the step summary lists every
finding and every exception that allowed one.

The workflow has `permissions: contents: read`, a 15 minute timeout, and a `concurrency`
group per caller workflow and ref that cancels superseded runs. Action pins are enforced
by [`workflow-lint.yml`](#workflow-lintyml), not here.

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `allowlist` | `.github/dependency-pins.toml` | Path of the TOML file of exceptions. A missing file means no exceptions. |
| `tooling-ref` | `""` | Ref of `WebbPulse/.github` whose `actions/dependency-pins` runs. Empty uses the commit this workflow was called at (`job.workflow_sha`), so the checker always matches the ref the caller pins in `uses:`; see [Check tooling follows the pinned commit](#check-tooling-follows-the-pinned-commit). Set it only to override that commit. Ignored on `WebbPulse/.github`, which uses the commit under test. |

### The caller

```yaml
jobs:
  dependency-pins:
    name: Dependency pins
    uses: WebbPulse/.github/.github/workflows/dependency-pins.yml@v3
```

Add `dependency-pins` to the `needs:` of the repository's `all-checks-passed` job, so the
required check covers it without a new required status context.

### Exceptions

A finding that cannot be fixed yet is allowed by an entry in
`.github/dependency-pins.toml`. Every entry names the ticket that removes it and a date
after which it stops allowing anything and becomes a finding itself:

```toml
[[allow]]
rule = "terraform-module"
path = "terraform/*.tf"
contains = "terraform-aws-modules/vpc/aws"
ticket = "STUP-512"
expires = 2027-01-31
```

`rule` is one of the rule names above. `path` is a glob matched against the
repository-relative path; `contains`, when set, must appear in the finding's message, so
one entry can allow one module or one image rather than a whole file. An entry that
allows nothing is reported as a warning so it can be deleted.

### Running it locally

```bash
python -m pip install pyyaml==6.0.3
python path/to/.github/actions/dependency-pins/dependency_pins.py --repo-root .
```

## `terraform-lint.yml`

The Terraform lint gate (PLAT-167): `terraform fmt -check`, `terraform validate` and
`tflint` over every root and module directory, in one job named `Terraform lint`. It
replaces the inline `terraform fmt`/`terraform validate` jobs each Terraform repository
carries today, and adds tflint with an org preset.

The job checks out the caller, installs Terraform with `hashicorp/setup-terraform` and
tflint with `terraform-linters/setup-tflint` (both SHA pinned; the tflint archive is
verified against `tflint-checksums`), then runs
[`actions/terraform-lint`](../../actions/terraform-lint/action.yml). For each directory,
in this order:

1. **fmt.** `terraform fmt -check -recursive -diff`.
2. **tflint.** `tflint --init` once per config, then `tflint --chdir=<dir>`. The config
   is `tflint-config` when set, else the directory's own `.tflint.hcl`, else the org
   preset [`templates/tflint.hcl`](../../templates/tflint.hcl): the terraform ruleset's
   `recommended` preset plus documented and typed variables and outputs, snake_case
   naming (`terraform_naming_convention`), `#` comments (`terraform_comment_syntax`), no
   unused declarations or required providers, `required_version` and
   `required_providers` declared, and the aws ruleset pinned to an exact version. Module
   directories are also held to `terraform_standard_module_structure`
   (`--enable-rule`). Since 3.49.0 a directory linted with any other config is linted
   with the preset as well, so a local config can add rules but not drop them.
3. **tflint-disables.** Since 3.49.0 (PLAT-355), every `tflint-ignore` or
   `tflint-ignore-file` annotation in a directory's `.tf` files, and every `rule` or
   `plugin` block a local or `tflint-config` file sets to `enabled = false`, fails this
   gate unless the `allowlist` file has an unexpired entry for it. The allowlist has the
   same shape as `dependency-pins`': `rule` is the rule, `all`, or `plugin:<name>`;
   `path` is a glob over the file holding the disable; `ticket` names the ticket that
   removes it; `expires` is the last day it is honoured.

   ```toml
   [[allow]]
   rule = "terraform_unused_declarations"
   path = "terraform/main.tf"
   ticket = "PLAT-123"
   expires = 2027-01-31
   ```

   An invalid or expired entry fails the gate itself, and an entry that allows nothing
   prints a warning. An allowlisted config disable of a `terraform_` or `aws_` rule is
   passed to the preset run as `--disable-rule`.
4. **validate.** `terraform init -input=false`, with `-backend=false` unless the directory
   is a root and `init-backend` is true, and `-lockfile=readonly` when a
   `.terraform.lock.hcl` is committed; then `terraform validate`.

Every gate runs over every directory even after a failure, so one run reports
everything. Failures are error annotations, the step summary has a table per directory,
the summary lists every failure, and the `failed-gates` output lists the gates that
failed.

`terraform init` needs no registry token:

- **Registry modules.** A `terraform.webbpulse.com/<namespace>/<name>/<provider>` module
  is installed from `github.com/<namespace>/terraform-<provider>-<name>` at the newest tag
  satisfying its `version` constraint, read with `git ls-remote`. With
  `registry-modules: checkout` (for `terraform-aws-platform-modules` itself) the source
  points at the module's directory in the checkout instead. The `.tf` files are restored
  after init.
- **Private providers.** With `mirror-private-providers`, every `terraform.webbpulse.com`
  provider in a lock file is downloaded from its GitHub release, checked against the lock
  file's `zh:` hashes, and served from a filesystem mirror; everything else comes from
  the public registry.

Since 3.45.0 the job survives a registry.terraform.io outage (PLAT-343):

- **Provider cache.** `TF_PLUGIN_CACHE_DIR` points at `$RUNNER_TEMP/terraform-plugin-cache`,
  restored with `actions/cache/restore` before the lint step and saved with
  `actions/cache/save` after it (unless the run was cancelled or the key already hit).
  The key is the runner OS and architecture plus `hashFiles('**/.terraform.lock.hcl')`,
  with no `restore-keys`, so the cache holds exactly the locked providers. A locked
  public provider whose cached copy matches one of the lock file's `h1:` hashes is
  served from the cache as a filesystem mirror, so a warm run's `terraform init` never
  contacts its registry. Lock hash verification stays on: a cached copy the lock does
  not list is ignored and installed directly. A lock file needs an `h1:` hash for
  `linux_amd64` (`terraform providers lock -platform=linux_amd64`) for the cache to apply.
- **Init retry.** A `terraform init` that fails on a registry or network error
  (a request that failed after its attempts, a refused or reset connection, a DNS or
  TLS failure, a timeout, or a 429, 500, 502, 503 or 504) is retried after 10 then 30
  seconds, three attempts in all. A failure for any other reason, such as a bad
  provider source or a missing provider, fails on the first attempt.
- **tflint plugin retry.** Since 3.93.0 (PLAT-572), `tflint --init` gets the same
  retry. Installing the aws ruleset verifies its Sigstore signature, which fetches TUF
  metadata from `tuf-repo-cdn.sigstore.dev`; a 429 or 5xx from there, or any other
  network error above, is retried after 10 then 30 seconds. Verification is never
  skipped: every attempt verifies in full, a signature or checksum that does not
  verify fails on the first attempt, and an outage that outlasts the third attempt
  fails the `tflint` gate. The plugin directory is already cached by `setup-tflint`
  (`cache: true`), keyed on the tflint configs, so a warm run does not download it.

The workflow has `permissions: contents: read`, a 20 minute timeout, and a `concurrency`
group per caller workflow, ref, `working-directories`, `policy-checks` and `state-secrets` that cancels
superseded runs, so two calls from one workflow with different inputs do not cancel each
other.

### Policy checks

Since 3.91.0 (PLAT-260), `policy-checks: true` adds a `policy` gate after the lint gates:
[conftest](https://www.conftest.dev) evaluates Rego policies over every directory's `.tf`
files, parsed as HCL by conftest's `hcl2` parser. It is off by default, so no caller changes.

It checks the configuration, not a plan. Plans run on the WebbPulse Terraform plane and
this workflow holds no plane credential, so no plan JSON is reachable here; plan-time
evaluation is the plane's OPA stage (TF-130), which can load the same Rego. Values only
known at plan time, such as a policy built from variables, are invisible to these checks.

conftest is downloaded from its GitHub release at `conftest-version` and the archive must
match one of `conftest-checksums`. Then, in order:

1. **verify.** `conftest verify` runs the `*_test.rego` unit tests of each policy directory
   that has any.
2. **exceptions.** When the `policy-exceptions` file exists it is checked by
   [`policies/terraform-exceptions`](../../policies/terraform-exceptions): it must hold a
   `policy_exceptions` list whose entries each set `rule`, `resource` and `ticket`.
3. **test.** `conftest test --all-namespaces` over each directory's `.tf` files, with the
   exceptions file loaded as data. Every directory runs even after a failure, and
   violations are error annotations naming the file.

The org starter set, [`policies/terraform`](../../policies/terraform), has four rules. Each
violation message starts with the rule name and the resource address:

| Rule | Fails |
| --- | --- |
| `s3-public-acl` | an `aws_s3_bucket` or `aws_s3_bucket_acl` with a `public-read`, `public-read-write` or `authenticated-read` ACL, or a bucket or account public access block setting a protection to `false` |
| `iam-wildcard-action` | an allowing statement whose action is `*` or `*:*`, in an `aws_iam_policy_document`, a JSON `policy`, `assume_role_policy` or `inline_policy` string, or a `jsonencode` call |
| `ec2-instance` | an `aws_instance`, spot instance or fleet request, EC2 fleet, launch template or configuration, or Auto Scaling group |
| `variable-type-description` | a variable without a `type` or a non-blank `description` |

An exception is per resource and reviewed in the caller's repository. The address is the
one inside its module, so it applies to that address in every directory checked:

```yaml
policy_exceptions:
  - rule: ec2-instance
    resource: aws_instance.bastion
    ticket: PLAT-123
```

A caller's own policies go in `policy-directory`, evaluated alongside the starter set (or
alone with `org-policies: false`). Any package name works, since every namespace is
evaluated; a policy may import `data.terraform.lib` from the starter set to honour the same
exceptions file.

### State secrets

Since 3.99.0 (SEC-56), a `state-secrets` gate runs after the policy gate on every call,
whatever `policy-checks` says. Terraform writes every argument and computed attribute to
state in plain text, and `sensitive = true` only hides a value from CLI output, so anything
that can read a workspace's state can read the secret. The rule in
[`policies/terraform-state-secrets`](../../policies/terraform-state-secrets) runs through
conftest over each directory's `.tf` files and reports these, each with its fix:

| Address | Reported when | Passes with |
| --- | --- | --- |
| `aws_secretsmanager_secret_version` | `secret_string` or `secret_binary` is set | `secret_string_wo` and `secret_string_wo_version` |
| `aws_ssm_parameter` | `value` or `insecure_value` is set and `type` is not a literal `String` or `StringList` | `value_wo` and `value_wo_version` |
| `aws_db_instance`, `aws_rds_cluster` | `password` or `master_password` is set | the `_wo` argument, or `manage_master_user_password = true` |
| `github_actions_secret`, `github_actions_environment_secret`, `github_actions_organization_secret`, `github_dependabot_secret`, `github_dependabot_organization_secret` | `plaintext_value` is set | `encrypted_value`, sealed to the repository or organization public key |
| `random_password`, `tls_private_key` | always, as a resource | the `ephemeral` block of the same type, passed to a write-only argument |
| `aws_iam_access_key` | always: `pgp_key` does not cover `ses_smtp_password_v4` | an IAM role through OIDC, or a key created outside Terraform |
| `azuread_application_password` | always | a federated identity credential, or a password created outside Terraform |
| `google_service_account_key` | `public_key_data` is not set | `public_key_data` with a key generated outside Terraform |
| `aws_iam_user_login_profile` | `pgp_key` is not set | `pgp_key` |
| `data.aws_secretsmanager_secret_version`, `data.aws_secretsmanager_random_password` | always, as a data source | the `ephemeral` block of the same type |
| `data.aws_ssm_parameter` | `with_decryption` is not `false` | the `ephemeral` block, or `with_decryption = false` |
| `aws_docdb_cluster`, `aws_redshift_cluster` | `master_password` is set | the `_wo` argument, or the managed master password |
| `aws_redshiftserverless_namespace` | `admin_user_password` is set | `admin_user_password_wo`, or `manage_admin_password = true` |
| `aws_cognito_user` | `password` or `temporary_password` is set | leave both unset so Cognito generates the temporary password |
| `aws_kms_ciphertext` | `plaintext` is set | ciphertext produced outside Terraform |
| `azurerm_key_vault_secret`, `google_secret_manager_secret_version`, `google_sql_user` | `value`, `secret_data` or `password` is set | the `_wo` argument and its `_wo_version` |
| `azuread_service_principal_password`, `aws_iam_service_specific_credential` | always | a federated credential or IAM role, or a credential created outside Terraform |
| `random_bytes` | always, as a resource | the `ephemeral` block, passed to a write-only argument |
| `cloudflare_api_token`, `cloudflare_account_token`, `aws_api_gateway_api_key`, `aws_appsync_api_key` | always: the token or key value is an attribute | a token or key created outside Terraform, or OIDC or IAM authorization |
| `aws_cognito_user_pool_client` | `generate_secret = true` | a public client with PKCE (`generate_secret = false`) |
| `webbpulse_variable` | `sensitive = true` and `value` is set | the value set outside Terraform; `sensitive` only hides it from the API |
| `aws_dynamodb_table_item` | an `item` attribute name contains `password`, `passwd`, `secret`, `token`, `api_key`, `private_key`, `credential` or `hash` | the item written at runtime |
| `data.aws_kms_secrets`, `data.aws_cognito_user_pool_client`, `data.azurerm_key_vault_secret`, `data.google_secret_manager_secret_version` | always, as a data source | the `ephemeral` block where the provider has one, or a runtime read |
| `data.aws_ssm_parameters_by_path` | `with_decryption` is not `false` | `with_decryption = false`, or a runtime read |

Since 3.170.0 (PLAT-902) the rule also covers the types from `docdb` down. It reads
configuration only, so a secret that reaches state through a local, a `templatefile`, a
module input or a sensitive variable passed to a plain argument is not seen; plan-time
detection of those belongs to the control plane.

Since 3.171.0 (PLAT-902) the gate always enforces: a hit fails the `state-secrets` gate,
and with it the caller's required check. It ran as `warn` by default from 3.99.0 while
callers cleared their hits. `warn` and `off` are retired, and any `state-secrets` value
other than `enforce` fails the run, so no caller can opt out silently. A hit that must
stay takes an exceptions entry, below, reviewed in the caller's repository.
Write-only arguments need Terraform 1.11 or later and ephemeral blocks 1.10 or later, so a
module that adopts one raises its `required_version` floor to match.

An exception goes in the same `policy-exceptions` file, and a `state-secrets` entry must
also say why the secret may sit in state; one without a `reason` excepts nothing and fails
the exceptions check:

```yaml
policy_exceptions:
  - rule: state-secrets
    resource: aws_iam_access_key.smtp
    ticket: SEC-56
    reason: SES SMTP credentials have no role-based alternative.
```

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `working-directories` | `terraform` | Space or newline separated root directories or globs. Globs skip dot directories and directories without `.tf` files; `.` is the repository root and is checked (the policy and state-secrets gates skipped it before 3.170.0). |
| `module-directories` | empty | Module directories or globs, such as `modules/*`. Always initialised with `-backend=false`. |
| `terraform-version` | `.terraform-version`, else `1.16.4` | Terraform version to install. |
| `tflint-version` | `v0.66.0` | tflint release to install. |
| `tflint-checksums` | the v0.66.0 linux amd64 and arm64 archive SHA-256s | Newline separated checksums the tflint archive must match. Change with `tflint-version`. |
| `tflint-config` | empty | Path of a `.tflint.hcl` used for every directory. |
| `init-backend` | `false` | Initialise roots with their backend. Needs credentials the workflow does not have; leave off unless the caller provides them. |
| `run-tests` | `false` | Run `terraform test` as the `test` gate, after init and a passing validate, in each directory holding a `*.tftest.hcl` or `*.tftest.json` file or a `tests/` directory; others show `skip`. Tests get no credentials, so use mock providers or `command = plan`. Since 3.57.0. |
| `registry-modules` | `git` | `git`, `checkout` or `none`: how registry module sources are installed. |
| `mirror-private-providers` | `true` | Mirror `terraform.webbpulse.com` providers from their GitHub releases. |
| `allowlist` | `.github/terraform-lint.toml` | TOML allowlist of tflint disables. A missing file means none. Since 3.49.0. |
| `policy-checks` | `false` | Run the `policy` gate: conftest over every directory's `.tf` files. See [Policy checks](#policy-checks). Since 3.91.0. |
| `org-policies` | `true` | With `policy-checks`, evaluate the org starter set in `policies/terraform`. |
| `policy-directory` | `""` | With `policy-checks`, a directory of the caller's own Rego policies, evaluated alongside the starter set. |
| `policy-exceptions` | `.github/terraform-policy-exceptions.yaml` | With `policy-checks` or `state-secrets`, the YAML file of per-resource exceptions. A missing file means none. |
| `state-secrets` | `enforce` | The `state-secrets` gate's mode. `enforce` is the only value accepted since 3.171.0; anything else fails. See [State secrets](#state-secrets). Since 3.99.0. |
| `conftest-version` | `0.71.1` | conftest release to install. Change `conftest-checksums` with it. |
| `conftest-checksums` | the 0.71.1 Linux x86_64 and arm64 archive SHA-256s | Newline separated checksums the conftest archive must match. |
| `tooling-ref` | `""` | Ref of `WebbPulse/.github` whose `actions/terraform-lint` and preset run. Empty uses the commit this workflow was called at (`job.workflow_sha`), so the checker always matches the ref the caller pins in `uses:`; see [Check tooling follows the pinned commit](#check-tooling-follows-the-pinned-commit). Set it only to override that commit. Ignored on `WebbPulse/.github`, which uses the commit under test. |

### The caller

```yaml
jobs:
  terraform-lint:
    name: Terraform lint
    uses: WebbPulse/.github/.github/workflows/terraform-lint.yml@v3
    with:
      working-directories: terraform
```

A module repository:

```yaml
    with:
      working-directories: examples/*
      module-directories: modules/*
      registry-modules: checkout
```

With the policy gate; `state-secrets: enforce` is the default and may be left out:

```yaml
    with:
      working-directories: terraform
      policy-checks: true
      state-secrets: enforce
```

Add `terraform-lint` to the `needs:` of the repository's `all-checks-passed` job, and
delete the inline `terraform fmt` and `terraform validate` jobs it replaces.

### Running it locally

```bash
python path/to/.github/actions/terraform-lint/terraform_lint.py \
  --working-directories terraform \
  --default-tflint-config path/to/.github/templates/tflint.hcl
```

## `standards.yml`

Since 3.48.0. The PR-time gate for the machine-checkable code standards (PLAT-351). One
job, `Standards`, checks out the caller with full history and runs
[`actions/standards`](../../actions/standards/action.yml), which runs
[`standards.py`](../../actions/standards/standards.py). Every rule is silent when the
files it reads are absent, so one caller snippet fits every repository. The rules are:

| Rule | Scope | Fails on |
| --- | --- | --- |
| `markdown` | tree | a tracked `*.md` other than `README`, `CHANGELOG`, `CONTRIBUTING`, `SECURITY`, `CODE_OF_CONDUCT` or `LICENSE` at any depth, anything under `.github/`, `CLAUDE.md` at any depth, and `.claude/agents/**` or `.claude/skills/**`. Since 3.58.0, `*.md` at any depth under a `[markdown] content` directory of the standards file passes. Since 3.65.0, a repository that tracks `.changeset/config.json` may track pending Changesets entries, `.changeset/*.md` directly in that directory; nested paths still fail |
| `comment` | pull request | a comment on a line the pull request adds, in Python, JavaScript and TypeScript, Go, Terraform and HCL, shell, or YAML. Comments are found with a tokenizer per language, so `#` and `//` inside strings, URLs, regular expressions, template literals, heredocs and YAML block scalars are not comments. Docstrings, `/** */` TSDoc, Go doc comments, tool directives, a line-1 shebang, the declared license header, the `# vX.Y.Z` trailer after a SHA-pinned `uses:`, and an added line whose old counterpart in the same hunk already carried a comment all pass |
| `directive-scope` | pull request | an added directive that disables checks for a file, a block or every rule on a line: bare `noqa`, `ruff: noqa` or `flake8: noqa` without codes, bare `type: ignore` or `pyright: ignore`, block `eslint-disable`, `eslint-disable-next-line` without a rule, `@ts-nocheck`, `@ts-ignore`, a `shellcheck disable=` before a script's first command, `tflint-ignore-file`, bare `nolint`, a `nosec` without a bandit test ID, and a `checkov:skip=` without a check ID |
| `pr-title` | pull request | a title that is not `KEY-N: Capitalised sentence` or is over 100 characters. A `staging` to `main` release may use `Release YYYY-MM-DD: ...`; Dependabot and github-actions are exempt |
| `ai-attribution` | pull request | an AI `Co-Authored-By` trailer, a `Generated with Claude Code`-style footer or a `Claude-Session:` line in any commit message of the pull request or in its body |
| `floor` | tree | a config below the shared presets: a ruff config without `extend = ".webbpulse/ruff.toml"` or setting `select`; a pyright config without `"extends": ".webbpulse/pyrightconfig.json"` or with `typeCheckingMode` below `standard`; a vendored `.webbpulse/` preset that differs byte for byte from webbpulse-python's at the `[presets] python` version; an `eslint.config.*` that imports neither `@webbpulse/eslint-config` nor `@webbpulse/eslint-config/react`; a type-checking tsconfig that reaches none of `@webbpulse/tsconfig/{base,library,vite-app,node}.json` or sets `strict`, `noUncheckedIndexedAccess`, `noImplicitOverride` or `noFallthroughCasesInSwitch` to `false`; a `package.json` script running ESLint without `--max-warnings 0`; a `.tflint.hcl` disabling a rule or plugin `templates/tflint.hcl` enables, or setting `disabled_by_default`. A ruff ignore, pyright `report*` downgrade or ESLint rule turned off beyond the preset is also a finding, naming the rule so one exception can allow exactly it. Since 3.70.0 (PLAT-470), `src/webbpulse/presets/ruff.toml` and `src/webbpulse/presets/pyrightconfig.json`, the preset sources webbpulse-python publishes, are not consumer configs and are not checked |
| `shellcheck` | tree | any shellcheck diagnostic, at every severity, in a tracked `*.sh` or `*.bash` file or a file with a shell shebang |
| `pr-trigger` | tree | since 3.62.0, a `branches` or `branches-ignore` filter on the `pull_request` trigger of `.github/workflows/ci.yml` or `ci.yaml`, which skips CI on a stacked pull request whose base is a `tw/` branch. `push` triggers and other workflows are not checked |
| `allowlist` | tree | an exception that is malformed, names no ticket, expires more than 90 days out or has expired, a malformed `[presets]` or `[license]` table, and a `[markdown]` table whose `decision` is not a ticket key or whose `content` entry is a glob, the root, `.github` or `.claude` or under them, or not a tracked directory |

The pull request rules read the `pull_request` event and compare its head with the merge
base of its base branch; on any other event only the tree rules run. Inside Actions each
finding is an error annotation on its line, and the step summary lists every finding and
every exception that allowed one.

The workflow has `permissions: contents: read`, a 15 minute timeout, and a `concurrency`
group per caller workflow and ref that cancels superseded runs. shellcheck and PyYAML are
installed from the hash-locked `shellcheck-py` and `pyyaml` wheels.

### Org Semgrep rules on Terraform

Since 3.144.0 (PLAT-764). The estate's own Semgrep rules under
[`tools/semgrep/rules`](../../tools/semgrep/rules), today SEC-64's
`gcp-org-iam-authoritative` and `gcp-org-iam-member-organization-admin`, also run here,
because [`code-scanning.yml`](#code-scanningyml) skips private repositories and some of
them, such as WebbPulse-Platform, run only this workflow. After the standards check, a
step lists the caller's tracked `*.tf` files with `git ls-files`; a repository that tracks
none skips every Semgrep step and pays nothing. Otherwise the job:

- sets up uv with the SHA-pinned `astral-sh/setup-uv` and installs Semgrep with
  `--require-hashes --no-deps` from `tools/semgrep/requirements.txt` in the tooling checkout, from
  `$RUNNER_TEMP` with `UV_NO_CONFIG=1`, so the caller's uv settings cannot break it;
- runs `semgrep scan --metrics=off` with only the org rules over exactly those tracked
  files, so the default ignore list does not drop Terraform under `tests/`;
- runs `tools/semgrep/sarif_gate.py --fail-on none --annotate`, which prints each finding
  as a warning annotation on its file and line and writes a findings-per-level table to
  the step summary.

The run is report-only (PLAT-726): every Semgrep step has `continue-on-error: true` and its
own timeout, so neither a finding nor a failed install or scan changes the job's result.
There is no input to turn it off or to make it fail; to silence one finding, add a
`nosemgrep` directive on its line. Nothing is uploaded to code scanning and no permission
beyond `contents: read` is added.

CI proves it with the `standards-org-semgrep` job: it builds a caller repository from
[`tests/fixtures/standards-org-semgrep`](../../tests/fixtures/standards-org-semgrep),
runs the same step scripts, and expects one `gcp-org-iam-authoritative` annotation on the
`finding` fixture and none on `clean`, with the report step passing in both.

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `allowlist` | `.github/standards.toml` | Path of the TOML standards file. A missing file means no exceptions and no Python presets. Since 3.69.0 (PLAT-416), an absolute path inside the repository, such as `--allowlist` in a local run, is reported by its repository path, so findings on the standards file and the `[[allow]]` entries that match them are the same as for the relative path. |
| `tooling-ref` | `""` | Ref of `WebbPulse/.github` whose `actions/standards` runs. Empty uses the commit this workflow was called at (`job.workflow_sha`), so the checker always matches the ref the caller pins in `uses:`; see [Check tooling follows the pinned commit](#check-tooling-follows-the-pinned-commit). Set it only to override that commit. Ignored on `WebbPulse/.github`, which uses the commit under test. |
| `workflow-lint` | `false` | True also runs [`actions/workflow-lint`](../../actions/workflow-lint/action.yml) as a step of this job, in place of a separate [`workflow-lint.yml`](#workflow-lintyml) job. Since 3.197.0 (PLAT-1130). |
| `trusted-owners` / `zizmor-audits` / `zizmor-enforce` | `WebbPulse` / `""` / `false` | Passed to `actions/workflow-lint`, with the same meaning as in `workflow-lint.yml`. Since 3.197.0 (PLAT-1130). |
| `dependency-pins` | `false` | True also runs [`actions/dependency-pins`](../../actions/dependency-pins/action.yml) as a step of this job, in place of a separate [`dependency-pins.yml`](#dependency-pinsyml) job. Since 3.197.0 (PLAT-1130). |
| `dependency-pins-allowlist` | `.github/dependency-pins.toml` | Passed to `actions/dependency-pins` as its `allowlist`. Since 3.197.0 (PLAT-1130). |

Each of these checks runs even when an earlier one fails, and any failure fails the job.

### The caller

```yaml
jobs:
  standards:
    name: Standards
    uses: WebbPulse/.github/.github/workflows/standards.yml@v3
```

Add `standards` to the `needs:` of the repository's `all-checks-passed` job, so the
required check covers it without a new required status context.

### The standards file

```toml
[presets]
python = "0.126.0"

[license]
header = "Copyright WebbPulse.\nSPDX-License-Identifier: MIT"

[markdown]
content = ["content/posts"]
decision = "PLAT-411"

[[allow]]
rule = "floor"
path = "pyproject.toml"
contains = "ANN401"
ticket = "STUP-512"
expires = 2027-01-31
```

`[presets] python` is the webbpulse-python version whose `ruff.toml` and
`pyrightconfig.json` the repository vendors under `.webbpulse/`; it is required as soon as
a ruff or pyright config exists. Since PLAT-1088 the
checker reads those two presets from [`actions/standards/presets/`](../../actions/standards/presets)
in its own checkout and downloads nothing, so an outage of the raw file host cannot fail
it. A version it does not ship is a `floor` finding on the standards file, never a pass.
To ship a newer one, run `python3 actions/standards/sync_presets.py --write` here and
release; this repository's CI compares every shipped version with its webbpulse-python tag.
`[license] header` declares the comment lines a file may
open with. Each `[[allow]]` entry excuses one rule on a path glob, optionally only for
findings whose message contains `contains`, until `expires`, which is at most 90 days out.
`pr-title` and `ai-attribution` cannot be excused. An entry that allows nothing is
reported as a warning so it can be deleted. `[markdown] content` lists exact tracked
directories whose `*.md` files, at any depth, are product content rather than repository
documents, such as blog posts the product serves; `decision` names the ticket that
decided it. The table has no expiry, and no directory in it applies while `decision` is
not a ticket key.

### Fixtures

Every rule has passing and failing fixture repositories under
[`tests/fixtures/standards/`](../../tests/fixtures/standards), each a TOML file of base
files, head files, commit messages, the pull request event and the published presets.
[`test_standards_fixtures.py`](../../actions/standards/test_standards_fixtures.py) builds
each as a git repository and asserts its exact findings.

### Running the standards check locally

Since 3.67.0 (PLAT-424), one command from a consumer repository's root, given a clone of
`WebbPulse/.github`:

```bash
python -I path/to/.github/actions/standards/run_local.py . --pin v3.67.0
```

[`run_local.py`](../../actions/standards/run_local.py) builds a throwaway virtual
environment from the hashed `requirements.txt`, then runs `standards.py` with the
action's defaults: the `.github/standards.toml` allowlist (`--allowlist` overrides it),
the `templates/tflint.hcl` preset, and no pull request event, so only the tree rules run.
`--pin` takes the branch, tag or SHA the repository pins in `uses:` and runs the checker
from that commit, fetching it from `origin` when the clone does not have it; leave it out
to run the clone's working tree. The repository argument defaults to the current
directory. It exits with the checker's status.

To run the pull request rules against a saved event payload, call the checker directly
with its dependencies installed:

```bash
python -I path/to/.github/actions/standards/standards.py --repo-root . \
  --tflint-preset path/to/.github/templates/tflint.hcl \
  --event-name pull_request --event-path event.json
```

## Dependabot baseline

Dependabot configuration cannot be shared across repositories, so the baseline is a file
each repository copies: [`templates/dependabot.yml`](../../templates/dependabot.yml). Copy
it to `.github/dependabot.yml`, delete the entries for ecosystems the repository does not
use, and point each `directory` at the right place (`directories:` with a glob such as
`/actions/*` covers several). Keep the rest as it is:

- **Cooldown on every entry.** `default-days: 7` (since 3.106.0, PLAT-557; it was 5), plus `semver-major-days: 14` where
  the ecosystem supports semver cooldowns (uv, pip, npm, gomod). docker, docker-compose,
  terraform and github-actions support only `default-days`, per GitHub's cooldown
  reference. A version is not proposed until it has been public for that long, so
  a hijacked release is usually caught and yanked upstream before it reaches us.
  Seven days matches the [install-time cooldowns](#install-time-cooldowns), and Semgrep's
  `dependabot-missing-cooldown` rule fires on any `default-days` below 7.
  Cooldown applies to version updates only: **security updates ignore it** and open as
  soon as an advisory is published.
- **One `minor-patch` group per entry**, `applies-to: version-updates`, so a week of
  bumps arrives as one PR per ecosystem and directory, and majors stay separate PRs.
- **`WebbPulse/.github` bumps daily, grouped, with no cooldown** (PLAT-935). The
  `github-actions` entry runs `daily`, its `webbpulse-github` group comes before
  `minor-patch` and matches `WebbPulse/.github*`, and `cooldown.exclude` lists the same
  pattern. A repository pinned to a `.github` commit SHA gets one PR carrying every
  reusable workflow and composite action to the newest `vX.Y.Z` tag, the day it is
  tagged, majors included. Third-party actions keep the 7-day cooldown and their
  `minor-patch` group; they are checked daily because Dependabot refuses a second
  `github-actions` entry for the same directory and target branch, so the schedule is
  per entry. For an urgent deploy fix, bump the pin by hand in a PR instead of waiting.
- **`target-branch: "staging"`** for products. Libraries and infrastructure-only
  repositories that PR into `main` drop it.
- **CodeArtifact registries** for the `uv` and `npm` entries whose lockfiles hold
  `webbpulse` or `@webbpulse/*`. Dependabot assumes the shared
  `artifacts-shared-dependabot-reader` role, so internal packages are bumped by PR like
  everything else instead of floating in CI.

### What each ecosystem keeps pinned

| Ecosystem | What a Dependabot PR updates |
| --- | --- |
| `uv` | `uv.lock`, with hashes. Also hashed `requirements.txt` files compiled by `uv pip compile --generate-hashes` from a committed `requirements.in`; Dependabot reruns the command in the file's header, so keep the `.in` file next to it. Use `uv`, not `pip`, for both. |
| `npm` | `package-lock.json` or `pnpm-lock.yaml`, with `integrity` on every entry. |
| `docker`, `docker-compose` | A `name:tag@sha256:<digest>` reference gets both the tag and the digest bumped together. Always pin tag and digest. A tag with no digest is left without one, which `dependency-pins` fails. |
| `github-actions` | The commit SHA and its `# vX.Y.Z` comment together. Keep the comment: Dependabot reads it to know the version. |
| `terraform` | Provider versions in `.terraform.lock.hcl`. Dependabot re-locks for exactly the platforms whose `h1:` hashes the lock already holds, so a lock created with `-platform=linux_amd64 -platform=linux_arm64 -platform=darwin_arm64` stays three-platform. A lock with no matching hashes falls back to `linux_amd64` alone, which `dependency-pins` fails. |
| `gomod` | `go.mod` and `go.sum`. |

Every Dependabot PR runs the repository's CI, so `dependency-pins.yml` checks that the
update kept its pins and hashes before it can merge.

### Terraform is opt-in, and off until PLAT-182 ships

The baseline has no `terraform` entry. Dependabot cannot run it yet, for two reasons:

- The private module registry at `terraform.webbpulse.com` answers Dependabot with 403,
  because the baseline has no registry credential for it.
- Dependabot runs Terraform 1.17.2, newer than the `required_version` cap our
  repositories set, so its updater refuses to start.

Until PLAT-182 resolves both, bump module and provider versions by hand when a release
is announced, and do not add the entry. Once PLAT-182 ships, this is the entry to add:

```yaml
  - package-ecosystem: "terraform"
    directory: "/terraform"
    target-branch: "staging"
    schedule:
      interval: "weekly"
      day: "monday"
    open-pull-requests-limit: 5
    cooldown:
      default-days: 7
    groups:
      minor-patch:
        applies-to: version-updates
        patterns: ["*"]
        update-types: ["minor", "patch"]
```

## Install-time cooldowns

Dependabot's cooldown covers only the bumps it proposes. An agent or developer who runs
`uv lock`, `uv add`, `npm install` or `pnpm add` resolves whatever was published a minute
ago. Since 3.112.0 (PLAT-555) three templates close that gap with the same 7-day window as
the [Dependabot baseline](#dependabot-baseline), and exempt our own CodeArtifact packages so
a fresh `webbpulse` or `@webbpulse/*` release can be adopted the day it ships. Semgrep's
`uv-missing-dependency-cooldown` and `npm-missing-minimum-release-age` rules stop firing on
a repository that copies them.

| Template | Copy into | What it sets |
| --- | --- | --- |
| [`templates/pyproject.toml`](../../templates/pyproject.toml) | the `[tool.uv]` table of every `pyproject.toml` that has a `uv.lock` | `exclude-newer = "7 days"` and `exclude-newer-package = { webbpulse = false }`. Relative durations need uv 0.9.17 or later; `required-version = ">=0.13"` enforces it. uv records the window in `uv.lock` as `exclude-newer-span = "P7D"`, so `uv lock --check` fails until the first relock after adopting. |
| [`templates/.npmrc`](../../templates/.npmrc) | every `.npmrc` next to a `package.json` | `min-release-age=7` and `min-release-age-exclude[]=@webbpulse/*`, beside the `@webbpulse` CodeArtifact registry. npm 11.10 and later honour it; npm 10, which Node 22 ships, warns that the keys are unknown and ignores them. `npm ci` installs the lockfile as written either way, so the window applies when the lockfile is written, not when CI installs it. |
| [`templates/pnpm-workspace.yaml`](../../templates/pnpm-workspace.yaml) | `pnpm-workspace.yaml` in pnpm projects | `minimumReleaseAge: 10080` (pnpm counts minutes) and `minimumReleaseAgeExclude: ["@webbpulse/*"]`. Keep the `.npmrc` too: it carries the registry, and Semgrep reads it. |

Adopting can step back versions that Dependabot's old 5-day cooldown already locked: the
first relock moves anything younger than 7 days down, and a version floor raised to it has
to come down too. A security fix that must move inside the window goes through the
[fast path](#security-fixes-inside-the-window).

### Security fixes inside the window

A security fix that must move inside the window gets a per-package exemption, named in the
pull request. Since X.Y.Z (PLAT-1107) one command does that, and nothing beyond it. It is the
default way to take a security fix, and an agent with a ticket for the advisory may run it
without asking. It runs from a checkout of this repository, next to clones of the others, so no
workflow holds a credential that can write to every repository:

```
python3 tools/advisories/security_relock.py --advisory GHSA-xxxx-xxxx-xxxx --clones <dir>
```

That is a dry run over every clone. It reports and leaves nothing behind. Add
`--open --ticket <repository>=KEY-N` for each affected repository to push a branch and open a
pull request against `staging`, or `main` where there is no `staging`. It needs
`WEBBPULSE_AGENT_ID` in the environment, as `webbpulse-gh` does. `--only <repository>`
narrows the run. The pull request gets the normal review and checks; nothing is merged.

It runs only for a published advisory that affects a locked version, and no option widens
that. For each lockfile it moves the affected package to the lowest version the advisory lists
as fixed, pinned with the hash the registry publishes. A fix that is already 7 days old gets no
exemption. Nothing is installed and no package code runs: install scripts and source builds are
off. It refuses the repository, and opens nothing, when:

- the advisory names no fix, or the lowest one is unclear
- resolving would run package code: a package with no wheel, a git dependency in an npm or pnpm
  project, or pnpm hooks or config dependencies
- anything else that moved is younger than 7 days
- a package appears that was not in the lockfile, or one of our own packages moved
- a version is yanked, or runs code at install when the version before did not
- a version was published by an identity the version before did not trust, or lost its
  provenance
- the lockfile downloads from a new host
- the fixed version is missing afterwards, or has an advisory the old one did not
- the registry or OSV cannot be read

The pull request is marked SECURITY and lists every exemption with its version, age and
advisory, because uv and npm leave no trace of theirs in the diff. pnpm also checks ages when it
installs, so there the exact version, never the whole package, stays in
`minimumReleaseAgeExclude`, and the pull request says when to remove it. PyPI does not say who
uploaded a release without provenance, and the pull request says so where that applies. Someone
other than the author reviews it, including for security, before it reaches `staging`.

A refusal is a
decision for a person: put it on the ticket rather than exempting more packages by hand.

---

## `release-branch.yml`

Cuts a production release from one fixed staging commit. It takes a staging sha whose
`e2e (staging)` passed, creates `release/<YYYY-MM-DD>-<sha7>` at that sha, and opens the
`release/* → main` pull request. Merge that pull request as a **merge commit**.

Since PLAT-747 the picking and opening live in
[`tools/release-branch/release_branch.sh`](../../tools/release-branch/release_branch.sh),
which the job checks out from `WebbPulse/.github` at the commit the caller pinned, without
credentials. [`promote.yml`](#promoteyml) runs the same script with `GITHUB_TOKEN`.

### Why releases come from a branch, not from `staging`

A `staging → main` pull request has `staging` as its head, so every merge into staging
moves it. Each move restarts the checks and the wait on `e2e (staging)`, and on a busy
product the release never settles: Standupless #1018 sat for 17 hours with 44 commits
behind it. A `release/*` branch is created once at a commit that already passed and never
moves, so what the pull request validates is exactly what ships. Staging keeps taking
feature merges the whole time.

Nothing is merged back. Main only ever gains commits that are already ancestors of
staging, and the merge commit makes the released sha an ancestor of main, so the next
release from a later staging sha merges cleanly. That is the same property the merge
commit rule protects for `staging → main` releases, and it is why a squash is still wrong.

### The flow

1. The workflow picks the commit. With `sha` set it must be a full 40 character sha that
   `staging` contains, and its newest `e2e (staging)` check run from `github-actions` must
   be `success`; anything else fails the run. With `sha` empty it walks the newest
   `search-depth` staging commits and takes the first whose newest `e2e (staging)` run
   passed, skipping pending and failed ones.
2. If main already contains the commit, it stops with `nothing-to-release`.
3. If a `release/*` pull request into main is already open, it reports it as `existing`
   and leaves it alone, so a release that is validating is never moved. With
   `supersede: true` it opens the new release and then closes the older one with a
   pointer to its replacement and deletes its branch. A release of the same sha is never
   superseded.
4. Otherwise it creates the branch at the sha through the GitHub App, opens the pull
   request with the commit list, and the product's own `ci.yml` runs on it because the
   App, unlike `GITHUB_TOKEN`, triggers workflows.
5. `all-checks-passed` reports on the pull request; `e2e (staging)` is already on the
   head sha from the staging deploy. Merge as a merge commit. The push to main deploys
   production exactly as before, and `delete_branch_on_merge`, where a repository has it,
   now deletes the throwaway release branch rather than `staging`.

A still-open `staging → main` pull request draws a warning: close it once the first
release goes out this way.

### The GitHub App

`GITHUB_TOKEN` cannot do this job. The organisation does not let Actions create pull
requests, and a pull request opened by `GITHUB_TOKEN` would not trigger the product's
`pull_request` CI anyway, so `all-checks-passed` would never report and the release would
sit blocked. The workflow therefore mints an installation token with
`actions/create-github-app-token`, scoped to the calling repository with Contents and
Pull requests write and nothing else. The default token only reads: `contents`,
`checks` and `pull-requests`, all `read`.

### Where the App key lives

The key goes in a `release` GitHub Environment on the product repository, as the secret
`RELEASE_APP_PRIVATE_KEY`, never at repository or organisation level (SEC-30). A
repository secret is readable by a run from any branch, so anyone who can push a branch
could mint a write token. The Environment's deployment branch policy names `main` and
`staging` exactly, so only a dispatch from those branches can read it. A `uses:` caller
job cannot declare an Environment itself, so the caller passes `environment: release` and
the workflow binds its job to it. The caller must also pass `secrets: inherit`: GitHub
gives a called job its Environment's secrets only then, whether or not the called workflow
declares the name, and without it the key reads as empty (PLAT-433). Environment secret
names cannot contain hyphens, hence the underscore name.

The App's client id is not secret. It comes from the `app-client-id` input, or else from a
`RELEASE_APP_CLIENT_ID` variable on the repository or the Environment.

The first step checks both before any API call and fails with an error naming what is
missing and where to set it. Callers that still pass `app-private-key` keep working; when
both keys are present, the Environment's `RELEASE_APP_PRIVATE_KEY` wins.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `sha` | string | `""` | Full staging sha to release. Empty picks the newest green one. |
| `repository` | string | `""` | owner/name of the repository to release, in the caller's organisation. Empty is the caller. Since 3.73.0 (PLAT-378), for [`auto-release.yml`](#auto-releaseyml). |
| `app-client-id` | string | `""` | Client id of the App. Empty reads `vars.RELEASE_APP_CLIENT_ID`. |
| `environment` | string | `""` | Environment to bind the job to, `release` in practice. Its secrets supply the key when the caller passes `secrets: inherit`. |
| `staging-branch` | string | `staging` | The sha must be on it. |
| `production-branch` | string | `main` | The pull request's base. |
| `check-name` | string | `e2e (staging)` | Must have passed on the sha. |
| `check-app` | string | `github-actions` | Only check runs from this app count. |
| `search-depth` | number | `30` | Staging commits searched when `sha` is empty, 1 to 100. |
| `title` | string | `""` | Empty means `Release <YYYY-MM-DD> at <sha7>`. |
| `supersede` | boolean | `false` | Replace an open release of an older commit. |
| `notes` | string | `""` | Markdown appended to the pull request body. Since 3.79.0 (PLAT-505), for [`auto-release.yml`](#auto-releaseyml)'s promotion notes. |

| Secret | Notes |
| --- | --- |
| `RELEASE_APP_PRIVATE_KEY` | Optional. Normally not passed by name: the caller passes `secrets: inherit` and the key is read from the `environment` input's Environment. Since 3.59.0 the missing-key error names `secrets: inherit`. |
| `app-private-key` | Optional. The key passed by a caller that predates `environment`. |

| Output | Values |
| --- | --- |
| `result` | `opened`, `existing`, `nothing-to-release` |
| `sha` | The commit released or considered. |
| `branch` | The `release/*` branch opened or already open. |
| `pull-request` | Its pull request number. |

### The caller

Every input is optional, so the same caller serves a person releasing a chosen sha by
hand and a schedule releasing the newest green commit. It names no secrets but passes
`secrets: inherit`, without which the job cannot see the `release` Environment's key.

```yaml
name: Release

on:
  workflow_dispatch:
    inputs:
      sha:
        description: Staging sha to release. Empty releases the newest one whose e2e (staging) passed.
        required: false
        default: ""

permissions:
  contents: read

jobs:
  release:
    permissions:
      contents: read
      checks: read
      pull-requests: read
    uses: WebbPulse/.github/.github/workflows/release-branch.yml@v3
    with:
      sha: ${{ inputs.sha }}
      environment: release
    secrets: inherit
```

### What the repository must accept

- The `main-protection` ruleset targets the base branch only, so a `release/*` head
  needs no ruleset change. Its required checks, `all-checks-passed` and on some products
  `e2e (staging)`, are both read from the head sha.
- Product `ci.yml` filters `pull_request` on the base branch (`[main, staging]`), so it
  runs for a `release/*` head. Deploy and e2e workflows filter `push` on `main` and
  `staging`, so creating the branch deploys nothing, and the merge to main deploys as
  before.
- The App must be installed on the repository with Contents and Pull requests write.
- A `release` Environment must exist with `RELEASE_APP_PRIVATE_KEY` set and a deployment
  branch policy of exactly `main` and `staging`, and `RELEASE_APP_CLIENT_ID` must be set as
  a repository or Environment variable. WebbPulse-Platform declares the Environment and the
  variable; the key is set from 1Password on stdin and never enters Terraform.

---

## `release-tag.yml`

Cuts a library's `vX.Y.Z` tag and GitHub release as the **WebbPulse Release** GitHub App.
Since 3.71.0 (PLAT-141); prerelease tags such as `v1.2.0-rc.1` since 3.104.0 (PLAT-519). A
library calls it on every push to `main`; it does nothing unless the pushed commit is a
release commit.

### Why an App cuts the tags

Each library's `release-tags` ruleset blocks creating, moving and deleting `v*` tags for
everyone, and the WebbPulse Release App is its only bypass actor. Before this workflow a
release tag could only be pushed by an administrator bypassing that ruleset. Now nobody
bypasses anything: the tag is created through the API by the App, from a run on `main`,
for a commit that already landed through a pull request. A tag created with an App
installation token triggers `push: tags` workflows, which is intended: a library's
`publish.yml` runs on the new `v*` tag and publishes to CodeArtifact.

### The flow

1. The run must be a `push` (or a `workflow_dispatch`) on the repository's default
   branch; anything else fails.
2. The commit subject decides whether it is a release. A release pull request's title ends
   in `, release X.Y.Z` and the squash merge appends ` (#N)`, so the subject must match
   `, release (\d+\.\d+\.\d+(-PRERELEASE)?)( \(#\d+\))?$`, for example
   `PLAT-457: Version packages, release 0.51.0 (#157)`. `PRERELEASE` is a semver
   prerelease part: dot-separated identifiers of letters, digits and hyphens, as in
   `TF-300: Publish the provider, release 0.2.0-rc.8 (#50)`, which tags `v0.2.0-rc.8`.
   Build metadata (`+build.5`) is not accepted. Anything else is `not-a-release` and the
   run ends green without reading the App key or minting a token.
3. If `vX.Y.Z` already exists and points (peeled) at the commit, the result is
   `already-tagged` and the run only finishes what is missing: the major tag and the
   GitHub release. If it points anywhere else, the run fails: a release tag never moves.
4. Otherwise the App creates an annotated tag object, message `vX.Y.Z`, and the
   `refs/tags/vX.Y.Z` ref. Since 3.140.0 (PLAT-781) the tagging job first reads the
   default branch with the read-only token and fails with an error naming PLAT-781 when it
   has moved past the release commit: the App has no Workflows permission, so GitHub
   refuses a tag on a commit whose workflow files no longer match the branch. Cut the
   release again in a new release commit, or record the version as deliberately skipped.
   An `already-tagged` rerun skips this check.
5. With `major-tag: true` it also points `vMAJOR`, such as `v3`, at a new annotated tag
   object for the same commit, creating it or force-updating it. It only moves forward: a
   `vMAJOR` at a commit the release does not descend from is left alone with a warning, so
   a rerun of an old release cannot drag it back. A prerelease never moves `vMAJOR`, so
   callers pinned to `@v3` only ever get a final release.
6. With `create-release: true`, the default, it runs
   `gh release create vX.Y.Z --verify-tag --generate-notes` unless a release exists. A
   prerelease's GitHub release is created with `--prerelease --latest=false`, so it never
   becomes the repository's latest release.

The detection runs in its own job with only the default read token, outside any
Environment, so an ordinary push to `main` records no deployment and never exposes the key.
Every tag and release write uses the App token; the default token only reads. Since
3.140.0 (PLAT-781) the tagging job holds the `release-tag-OWNER/REPO` concurrency group with
`cancel-in-progress: false`, so release runs in one repository queue rather than overlap.
A caller's own concurrency group must not use that name, or the queued job waits on its own
caller.

### Where the App key lives

The key goes in a `release-tag` GitHub Environment on the library repository, as the secret
`RELEASE_TAG_APP_PRIVATE_KEY`. The Environment's only deployment branch is `main`, so no
other branch can mint a token that may write tags. The caller must pass `secrets: inherit`:
GitHub gives a called job its Environment's secrets only then. The App's client id is not
secret; it comes from the `app-client-id` input or a `RELEASE_TAG_APP_CLIENT_ID` variable on
the repository or the Environment. Before minting a token the job checks both and fails
with an error naming what is missing and where to set it.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `environment` | string | `release-tag` | Environment holding the key. Its secrets reach the job only with `secrets: inherit`. |
| `app-client-id` | string | `""` | Client id of the App. Empty reads `vars.RELEASE_TAG_APP_CLIENT_ID`. |
| `major-tag` | boolean | `false` | Also move `vMAJOR` forward to the release commit. Never for a prerelease. |
| `create-release` | boolean | `true` | Create a GitHub release with generated notes, unless one exists. |

| Secret | Notes |
| --- | --- |
| `RELEASE_TAG_APP_PRIVATE_KEY` | Optional. Normally not passed by name: the caller passes `secrets: inherit` and the key is read from the `environment` input's Environment. |

| Output | Values |
| --- | --- |
| `result` | `tagged`, `already-tagged`, `not-a-release` |
| `tag` | The `vX.Y.Z` or `vX.Y.Z-PRERELEASE` tag, empty when the commit is not a release. |
| `prerelease` | `true` for a prerelease tag, `false` for `vX.Y.Z`, empty when the commit is not a release. |

### The caller

```yaml
name: Release

on:
  push:
    branches: [main]

permissions:
  contents: read

concurrency:
  group: ${{ format('release-{0}', github.ref) }}
  cancel-in-progress: false

jobs:
  release-tag:
    name: Release tag
    permissions:
      contents: read
    uses: WebbPulse/.github/.github/workflows/release-tag.yml@v3
    secrets: inherit
```

This repository calls it from `.github/workflows/release.yml` with `major-tag: true`, so
merging a `, release X.Y.Z` pull request tags `vX.Y.Z` and moves `v3`.

### What the repository must accept

- The WebbPulse Release App is installed on the repository with Contents write and is the
  bypass actor on the `release-tags` ruleset.
- A `release-tag` Environment exists with `RELEASE_TAG_APP_PRIVATE_KEY` set and `main` as
  its only deployment branch, and `RELEASE_TAG_APP_CLIENT_ID` is set as a repository or
  Environment variable. WebbPulse-Platform declares the Environment and the variable; the
  key is set from 1Password on stdin and never enters Terraform.

---

## `major-tag-monitor.yml`

Not reusable: it runs only in this repository, hourly and on `workflow_dispatch`, and only
on `main`. It checks that `v3` points at the commit of the newest `release.yml` run on a push
to `main` whose `Move the major tag` step succeeded (SEC-77). A commit no release run tagged
fails it, and so does an older release that `v3` was moved back to.

It also fails when `major-tag-monitor.yml`, `auto-release.yml`, `promote-hub.yml`,
`release.yml` or `code-scanning-baseline.yml` is not `active` in the repository's workflow
listing (SEC-80). A disabled monitor does not run, so it cannot report itself.

A failure opens one issue in this repository, or comments on it when it says something the
issue does not. The `alert` job does that with `issues: write`, the only write scope here. The
issue is never closed automatically. It needs Issues enabled on this repository, and they
are off, so today the `alert` job fails too and the failure shows only in the Actions tab.

It is report-only. It is not a required check, nothing waits for it, and the check reads with
the repository's own token (`contents: read`, `actions: read`). A mismatch is read three times a
minute apart, so a release landing at that moment is not reported, then fails the job and
writes both commits and the release run to the step summary. It samples once an hour, so a
tag moved and put back between two runs is not seen.

## `advisory-watch.yml`

Not reusable: it runs only in this repository, every six hours and on `workflow_dispatch`, and
only on `main`. Since 3.206.0 (PLAT-1107). It finds a newly published advisory before an
unrelated pull request does, and gives it a ticket.

It reads every `uv.lock`, `package-lock.json` and `pnpm-lock.yaml` on the default branch and
on `staging` of every public repository in the organisation, and looks each package version
up in [OSV](https://osv.dev), which carries the GitHub advisories `npm audit` and `pnpm audit`
use and the PyPI ones `pip-audit` uses. It installs nothing. Packages from our own registry,
git or a path are left out. Three things are not covered, and the job summary says so: private
repositories, because the workflow's own token cannot read one, `go.sum`, and pinned
`requirements*.txt` files.

Every advisory is listed in the job summary. With `STANDUPLESS_API_KEY` set as a secret of the
`advisory-watch` Environment, whose only deployment branch is `main`, each one also gets a
ticket in the owning team's triage ([`teams.json`](../../tools/advisories/teams.json); a
repository that is not listed goes to PLAT): high priority for a high or critical advisory, medium for the rest. There is one ticket
for each repository, advisory and package, found again by the `advisory-watch ...` marker in
its description. Put that marker, in backticks, in an existing ticket to have the scan use it. A cancelled
ticket is not filed again, and a completed one is when the advisory is still there. One run
files at most 25 tickets and leaves the rest to the next.

| Exit status | Meaning |
| --- | --- |
| 0 | Every advisory has a ticket, or there are none. |
| 1 | An advisory has no ticket, which is every advisory while the secret is not set. |
| 2 | A repository or OSV could not be read, or a ticket could not be filed. |

It is report-only. It is not a required check, nothing waits for it, and it changes no check
in any repository: a pull request still fails on an advisory the way its own CI decides.

## `release-freeze.yml`

Since 3.141.0 (PLAT-726). Freezes `staging` while a release is in its final gates, and
only then. A release freeze exists only while a ready release pull request is open: a
non-draft pull request into `production-branch` whose head is `staging-branch` or a
`release/*` branch of the same repository. Opening it starts the freeze; merging or
closing it ends it. There is no hand-declared freeze.

The `freeze` job runs on a pull request into `staging-branch` and skips on any other
event. It makes one call to list the open pull requests into `production-branch`, and one
check runs call for each ready release among them, so it stays inside the REST budget
(PLAT-318). For each release it reads the newest `e2e (staging)` check run from GitHub
Actions on the release head:

| Release pull requests | `e2e (staging)` on the release head | Verdict |
| --- | --- | --- |
| None open, or only drafts, hotfixes or fork heads | not read | not frozen |
| One or more open | finished on every one, any conclusion | not frozen |
| One or more open | queued, in progress or missing on any one | frozen, naming it |

A release whose e2e went red is closed and reopened once fixed, never held open, so a
finished e2e lifts the freeze whatever its conclusion.

The check is **report-only by default**, as every new gate is until CI has calibrated it.
Report-only, a freeze is a warning annotation and a step summary line, and the job
passes; so does an API error. With `enforce: true` a freeze fails the job, and so does a
freeze that could not be read, so an enforced check never passes on a call it did not
make. The job uses the read-only `GITHUB_TOKEN`, so it runs on fork pull requests too.

Nothing re-triggers the check when the release pull request merges or closes, or when its
e2e finishes. The failure names the release and says to re-run the job then; a new push
to the pull request re-runs it too.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `enforce` | boolean | `false` | Fail on a freeze or an unreadable freeze. Off, only report. |
| `staging-branch` | string | `staging` | Pull requests into it are judged; release heads may be it. |
| `production-branch` | string | `main` | The branch release pull requests target. |
| `tooling-ref` | string | `""` | Ref of WebbPulse/.github whose `tools/release-freeze` runs. Empty uses `job.workflow_sha`. |
| `runs-on` | string | `ubuntu-latest` | |

The output `frozen` is `true` or `false`, and empty when the freeze could not be read.

### The caller

Call it from `ci.yml` and list it in `all-checks-passed`'s `needs:`. The job skips on
pull requests into `main`, and `all-needs-passed` treats a skipped job as passing. Grant
`pull-requests: read` and `checks: read`. Add `enforce: true` once the check has run
report-only long enough to trust.

```yaml
jobs:
  release-freeze:
    permissions:
      contents: read
      pull-requests: read
      checks: read
    uses: WebbPulse/.github/.github/workflows/release-freeze.yml@v3

  all-checks-passed:
    needs: [python-ci, release-freeze]
```

To enforce:

```yaml
    uses: WebbPulse/.github/.github/workflows/release-freeze.yml@v3
    with:
      enforce: true
```

---

## `main-review.yml`

Reports whether the code in a pull request into `production-branch` was reviewed (PLAT-980).
It passes in exactly two cases:

| Pull request head | Verdict |
| --- | --- |
| Contained in `staging-branch`: a pull request from it, or an auto-release `release/<date>-<sha>` snapshot | pass |
| A hotfix the WebbPulse Reviewer App approved at that exact head | pass |
| Anything else, including an approval at an older head | fail |
| GitHub could not be read | unknown, never a pass |

Containment is the compare API's answer about the commit; the branch name plays no part. A
hotfix is a branch of the same repository whose merge base with `staging-branch` is on
`production-branch`, so it carries no staging-only commits. The Reviewer App's newest
approval, change request or dismissal must be an approval at the head; comments do not
count.

The check is **report-only by default**: a `fail` or `unknown` verdict is a warning and the
job passes. With `enforce: true` anything but `pass` fails the job. It waits on no other
check, uses only the read-only `GITHUB_TOKEN`, and never checks out the pull request.

### Inputs

| Input | Type | Default | Notes |
| --- | --- | --- | --- |
| `enforce` | boolean | `false` | Fail unless the verdict is `pass`. |
| `staging-branch` | string | `staging` | Where code is reviewed. |
| `production-branch` | string | `main` | The only base branch that can pass. |
| `runs-on` | string | `ubuntu-latest` | |

The output `verdict` is `pass`, `fail` or `unknown`.

### The caller

Call it from its own workflow file on `pull_request_target`, which GitHub reads from the
default branch, so a pull request cannot change the check that judges it. The job fails on
any other event. Never add a step that checks out or runs the pull request's code to that
file. zizmor's `dangerous-triggers` audit flags the trigger and needs a one line ignore.

GitHub [blocks `pull_request_target`](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)
in public repositories by default since 2026-12-02. Until an Actions policy allows it,
every run ends in `startup_failure` with no job and no check run, and only the run page
says why. Allow it for this one file: an active Actions policy (Settings, Actions,
Policies) that targets the calling repositories and the workflow path
`.github/workflows/main-review.yml`, with an event rule that allows only
`pull_request_target`. Every other workflow keeps GitHub's default block. Never solve it by
calling on `pull_request`, where the pull request supplies the workflow that judges it.

```yaml
name: Main review

on:
  pull_request_target: # zizmor: ignore[dangerous-triggers]
    branches: [main]
    types: [opened, synchronize, reopened, ready_for_review, edited, auto_merge_enabled]

permissions: {}

jobs:
  main-review:
    permissions:
      contents: read
      pull-requests: read
    uses: WebbPulse/.github/.github/workflows/main-review.yml@v3
```

`edited` covers a pull request retargeted to `main`. No event read from the default branch
fires on a review, so after a hotfix is approved, re-run the job or arm auto-merge. For the
same reason a dismissed approval leaves an earlier pass in place until the job runs again.

To enforce:

```yaml
    uses: WebbPulse/.github/.github/workflows/main-review.yml@v3
    with:
      enforce: true
```

A required status check matches on the check's name and the GitHub Actions app, so a pull
request that adds its own job of the same name could satisfy it. Settle that before making
this check required.

---

## `auto-release.yml`

Since 3.73.0 (PLAT-378). Every night, promotes each product's last known good `staging`
commit to a release pull request, so no product sits on unreleased work until someone
remembers to cut a release. Since 3.79.0 (PLAT-505) it also merges the open release of
every product that opts in, once every gate is green. It is not a reusable workflow: it
runs here, in WebbPulse/.github, and needs nothing from the products.

Two runs a day do the work, a first pass and a second pass at least 90 minutes later.
`merge` runs before `plan`, so a release the first pass opens is merged by the second once
its gates are green, and production gets it in the morning.

GitHub starts scheduled runs late and drops many of them, so since 3.166.0 (PLAT-747) the
schedule fires many times a morning and a `gate` job picks the two runs that work. It is
`7,27,47 4-11 * * *` in `America/Los_Angeles`, through the schedule's `timezone` key: a
run every 20 minutes from 04:07 to 11:47 Pacific, off the hour and the half hour, where
GitHub drops fewer scheduled runs. Every slot is at or after 04:00, so a run that starts
on time can take the first pass, and 19 of the 24 slots are 90 minutes or more after the
first, so a second pass survives most of the slots being dropped. The gate reads this
workflow's scheduled runs with the default token and `actions: read`:

- The **first pass** is the earliest scheduled run created at or after 04:00 Pacific on
  the Pacific date the run was created.
- The **second pass** is the earliest scheduled run created at least 90 minutes after the
  first pass.
- Every other scheduled run, before 04:00 or after both passes, stops at the gate: its
  later jobs are skipped and the run succeeds. A run cancelled while it queued in the
  `auto-release` concurrency group is passed over.
- A dispatch always goes.

Runs are ordered by creation time, then by run id, so every run of a day agrees on the
same two. Each gate writes one line to its step summary: its role, and how many minutes
after 04:00 (first pass) or after the first pass plus 90 minutes (second pass) it started,
so the run list measures GitHub's delay. When the gate cannot read the runs it warns and
stops that run. It was `7,27,47 19-23 * * *` and `7,27,47 0-3 * * *` Pacific, whose
00:07 to 03:47 slots only qualified when GitHub started them past 04:00, and on 12-27
GitHub created 2 of its 22 slots; before that `7 4 * * *` and `37 5 * * *` Pacific, which
started 4.9 to 9.0 hours late, and `23 10 * * *` and `23 16 * * *` UTC.

### Jobs

| Job | What it does |
| --- | --- |
| `gate` | Decides whether this run is the day's first or second pass, or a dispatch, and outputs `go`. Every later job is skipped when it is `false`. Since PLAT-747. |
| `prepare` | Resolves the mode and lists the repositories whose `repos.json` entry sets `auto_merge`, each with its own mode: `live` only when the run is live and the entry is `true`. No API call. |
| `merge` | One job per opted-in repository, one at a time: judges its open `release/*` pull request and merges it when every gate holds. Since 3.79.0 (PLAT-505). |
| `plan` | Judges every repository and picks the commit to promote. Runs after `merge` even when a merge job failed, so a merged release is not cut again. |
| `release` | Hands each due promotion to [`release-branch.yml`](#release-branchyml). |
| `attention` | Named `Release needs attention`. Runs, and always fails, when a job failed or a release is held, so the release doorbell raises an alarm. Since 3.187.0. |

### What it promotes

[`tools/auto-release/auto_release.py`](../../tools/auto-release/auto_release.py) judges
each repository in [`tools/auto-release/repos.json`](../../tools/auto-release/repos.json),
reading with the run's default token (every product repository is public). It walks the
`staging` commits `main` lacks, newest first, and promotes the newest one that is **last
known good**. Since 3.79.0 (PLAT-505) that means:

- `all-checks-passed` passed on it. CI runs on pull requests, so for a squash-merged
  commit with no run of its own, the run on the head of the pull request that merged it
  into `staging` counts.
  Since 3.202.0 (PLAT-1136) a commit whose own push run of `ci.yml` on
  `staging` is queued or running is `pending`, and one whose run failed is a failure, even
  before that run has reported the check. A cancelled run still leaves it to the pull request.
- `e2e (staging)` from GitHub Actions passed on it. The newest run counts, not any green
  one.
- The plane's apply of the repository's `staging_workspace` on it did not fail. This reads
  the check runs the WebbPulse Terraform plane publishes on the pushed commit, the same
  signal `e2e.yml` waits on, so it needs no plane credential: the aggregate
  `webbpulse-terraform` check must exist, and `webbpulse-terraform/<staging_workspace>`,
  when the commit triggered a run, must be `success` or `neutral`. An apply held for
  confirmation or still running is not good yet. A repository with no `staging_workspace`
  skips this check.

Commits newer than the promoted one are **left behind** with the reasons each is not good,
and roll into a later night. The 12 hour wait of 3.73.0 is gone: a good commit is promoted
the night it is good.

| Outcome | Meaning |
| --- | --- |
| `up-to-date` | `main` already has every `staging` commit. |
| `no-green-commit` | None of the newest 30 `staging` commits `main` lacks is known good. Nothing is opened or commented. |
| `release-open` | A `staging` pull request into `main` is open, or an open `release/*` pull request already pins the chosen commit or a newer one. Since 3.189.0, also while an open `release/*` pull request of an older commit is still being checked: any check run on its head is unfinished, or it is under 10 minutes old. After 2 hours an unfinished check no longer protects it. |
| `due` | The chosen commit is released under the title `<KEY-N>: Release <YYYY-MM-DD>`. When an open release pins an older commit and its checks have finished, it is superseded. |
| `error`, `rate-limited` | A request failed. The run goes on with the other repositories and fails at the end. A rate limit refusal stops every later request at once, with no retry, so the run never spends the budget other workflows share. |

### Releasing

A due repository goes to [`release-branch.yml`](#release-branchyml) with its `repository`
input (added in 3.73.0), the chosen `sha`, the title, `supersede` and `notes`, bound to
this repository's `release` Environment with `secrets: inherit`. That flow re-verifies the
commit, pins a `release/<date>-<sha7>` branch at it and opens the pull request through the
release App, exactly as a product's own Release workflow does. The notes add three
sections to the body: the promoted sha and why it is good, the included pull requests and
ticket keys read from the squash-merge subjects, and the commits left behind with their
reasons. At most two repositories release at a time.

Repositories with nothing releasable, and releases a gate holds, are listed in the plan
job's log and summary. Since 3.187.0 this replaces the issue the plan job kept in this
repository, which never worked because Issues are off here.

### Merging

Since 3.79.0 (PLAT-505). A repository opts in with `"auto_merge": true` in `repos.json`;
the default is `false`. Since 3.97.0 (PLAT-505) `"auto_merge": "dry-run"` opts a
repository in as a dry run: its `merge` job runs every night with no App token, judges
every gate, reports what it would merge and writes nothing, whatever the run's mode.
`repos.json` holds each repository's current setting. For an opted-in repository's open
`release/*` pull request, the `merge` job:

1. Honours a release freeze. A `release-freeze` commit status in `failure` or `error` on
   the `staging` head or the release head holds the release, and the job then writes no
   status of its own. To freeze by hand, post a `release-freeze` status with
   `state=failure` and a description saying why to the `staging` head, and post `success`
   to lift it. A `pending` one is only ever this job's own, left by a run that died, and
   is taken over.
2. Sets a pending `release-freeze` commit status on the `staging` head, so nobody merges
   to staging while the release is validated, and sets it to `success` when the job ends,
   whatever the result, unless someone set it to `failure` meanwhile.
3. Judges the gates:

   | Gate | Passes when |
   | --- | --- |
   | `release-freeze` | No freeze is set, as in step 1. Since 3.97.0. |
   | `checks` | `all-checks-passed` and `e2e (staging)` passed on the pull request head. |
   | `known-good` | The head is on `staging`, and the plane's apply of the `staging_workspace` on it did not fail, as in [What it promotes](#what-it-promotes). A release pull request opened by hand at another commit is held. Since 3.97.0. |
   | `merge-state` | The pull request is not a draft and GitHub's `mergeable_state` is `clean`. A draft is always held, even when GitHub reports it `clean`. Since 3.97.0 every other state holds the release: `blocked`, `dirty`, `unknown`, `unstable`, `behind`, `draft` and `has_hooks`. A BLOCKED release is never merged around. |
   | `production-plan` | The plane's `webbpulse-terraform` check passed on the head (PLAT-365), and every resource the `webbpulse-terraform/<production_workspace>` plan destroys or replaces is of a type in `REPLACEABLE_TYPES` in `auto_release.py`, is a plain delete of a type in `DELETABLE_TYPES`, or matches the repository's `plan_allowlist`. The listed types are configuration Terraform puts back as it was: IAM policies, API routes, EventBridge rules and targets, alarms, Lambda permissions and similar. IAM roles, DNS records and KMS aliases may be deleted, but replacing one holds. Everything else holds, including tables, buckets, keys, secrets, parameters, user pools, log groups, queues, image repositories, hosted zones, email identities, functions, distributions and any type nobody has listed. A plan that does not name every removed address holds. Since 3.187.0. |
   | `workflow-changes` | Every commit in `main...<promoted sha>` that touches `.github/workflows/` (judged against its first parent, so a back-merge counts) is the merge commit of a pull request merged into `staging` that the WebbPulse Reviewer App (`webbpulse-reviewer[bot]`, App 6281094) approved at the exact head it merged. A later dismissal or request for changes from the App cancels the approval. A workflow commit with no such pull request, a missing or stale approval, incomplete pagination, a commit too large to list, or any API error holds the release. The nightly merger and [promote](#promoteyml) both apply it. |

4. When every gate holds, merges with `gh pr merge --merge --match-head-commit <sha>`:
   a merge commit, never a squash, never deleting the branch, and refused if the head
   moved after the gates were judged.
5. After the merge, asserts that the merge commit's parents are `main`'s old head and the
   released commit, and that `staging` still carries that commit, so `main` gained
   nothing `staging` lacks but the merge commit itself. A failure fails the job. It then
   prints that the owning orchestrator must verify the `main` rule suite for the merge
   commit. SEC-30 keeps Administration, which the rule suites API needs, off the release
   App, so the job does not read the suite; the App is no bypass actor on any ruleset, so
   its merge cannot be a bypass.

When a gate fails, the job comments the gate table on the pull request, editing its own
earlier comment rather than adding another, and leaves the pull request open for the next
night or a person.

### Tracking issues

Every title starts with a standing release-tracking issue in the owning team, one per
product (`STUP-960`, `CAR-102`, `PORT-75`, `WEB-35`, `TF-284`, `FLAG-44`, `UPTM-51`,
`AUDIT-37`, `OBS-61`), declared in `repos.json` next to the repository. The
workflow does not create issues: it has no Standupless credential, and a reused issue per
team gives the same `KEY-N:` link without one. The planner refuses a config entry whose
key is not in its own team.

### Dry run and live mode

| Trigger | Mode |
| --- | --- |
| `workflow_dispatch`, `dry-run` on (the default) | Dry run: the job summaries list each repository's outcome, what would be merged and the pull requests that would open. Nothing is written. |
| any, for a repository whose `auto_merge` is `"dry-run"` | Its `merge` job is a dry run, with no App token, even in a live run. Since 3.97.0. |
| `workflow_dispatch`, `dry-run` off | Live. Fails at once when `RELEASE_APP_CLIENT_ID` is not set. |
| `schedule` | Live once `RELEASE_APP_CLIENT_ID` is set on this repository, a dry run until then. |

The `repositories` dispatch input narrows a run to a comma separated list of names.

Live mode uses the `webbpulse-release-branch` App that product releases already use. It
needs, on WebbPulse/.github, the `RELEASE_APP_CLIENT_ID` repository variable and a
`release` Environment holding `RELEASE_APP_PRIVATE_KEY` with a deployment branch policy
of `main`, and the App installed on every product repository with Contents and Pull
requests write. Without the key, `release-branch.yml`'s first step fails naming it.

The `merge` job mints its token, scoped to the one repository, with Contents write, Pull
requests write, Commit statuses write (`release-freeze`) and Checks read (the check runs
and the plane's plans). Per SEC-30 it never requests Workflows, Administration or Secrets.
Until the App holds Commit statuses write and Checks read the token request fails and the
job fails without merging; the `plan` and `release` jobs still run.

---

## `promote.yml`

PLAT-747. Promotes green staging to `main` with no stored key: the product repository's
own `GITHUB_TOKEN` drives its release. Each pass checks out only `WebbPulse/.github`
tooling at the commit the caller pinned (`job.workflow_sha`), without credentials, and
runs [`auto_release.py`](../../tools/auto-release/auto_release.py) `--stage promote`
for the calling repository. Passes for one repository never overlap
(`promote-<owner/name>`, never cancelled).

| Job | Runs when | What it does |
|---|---|---|
| `promote` | always | Merges an open green `release/*` pull request into `main` through the existing gates, as a merge commit and never a bypass, then plans the next release. Writes one summary line for every verdict; a pass that promotes nothing says why, and an `error` verdict fails the job. |
| `release` | the stage's `open` output is `true` and its `mode` is `live` | Opens the release pull request with [`tools/release-branch/release_branch.sh`](../../tools/release-branch/release_branch.sh), the same script [`release-branch.yml`](#release-branchyml) runs: the same `release/<date>-<sha7>` branch, title, notes and superseding of an older open release. The branch is a ref created at the staging commit itself, with no new commit, so the pull request's head already carries that commit's push-suite `all-checks-passed`, `Standards / Standards` and `e2e (staging)`. The pass ends there; a later pass merges it once its gates are green. A release that changes `.github/workflows/` is opened like any other, but the `promote` job merges it only when the `workflow-changes` gate in [Merging](#merging) holds: the Reviewer App approved each workflow change before it reached staging. `GITHUB_TOKEN` can merge it even without the Workflows permission. If GitHub refuses to create the branch or open the pull request, the job fails with GitHub's error in its log. |
| `production` | `merged-sha` is set | Dispatches each `production-workflows` entry on `main` in order and waits for each run to succeed, then dispatches `e2e-workflow` with `sha` set to the merged commit and links its run. A merge by `GITHUB_TOKEN` starts no push workflow, so this is what deploys it. Each dispatch is tried three times with backoff; a dispatch that still fails, or a deploy that does not succeed, fails the job naming it, and e2e is not dispatched over an old build. It keys on `merged-sha`, not `result`, because a pass can merge and then find the next release due. Use **Re-run failed jobs**: it re-dispatches with the same `merged-sha`, while a full re-run finds nothing to merge. If `main` has moved past `merged-sha`, it dispatches nothing. |

The product's `ci.yml` must run on `push` to `staging`, so the staging commit carries
its required checks in a push suite: a check from a `workflow_dispatch` run lands in a
dispatch suite that rulesets do not count.

| Input | Type | Default | Meaning |
|---|---|---|---|
| `production-workflows` | string | required | Newline separated workflow files to dispatch on `main` after a merge, such as `deploy-site.yml`. |
| `e2e-workflow` | string | `e2e.yml` | Workflow dispatched on `main` with `-f sha=<merged-sha>` after every deploy passed. Empty dispatches none. |
| `dry-run` | boolean | `false` | Judge and summarise only: nothing is merged, opened or dispatched. |

Outputs: `result`, `merged-sha` and `pull-request`.

`statuses: write` is for the `release-freeze` status the merger holds on the staging head
while it validates a release. The caller must not set a `concurrency` group of its own: this
workflow already holds `promote-<owner/name>`, GitHub cancels a run whose caller holds the
same group as a deadlock, and a caller-level group would let an event the caller's `if`
skips replace a pass that is waiting its turn.

```yaml
jobs:
  promote:
    permissions:
      contents: write
      pull-requests: write
      actions: write
      checks: read
      statuses: write
    uses: WebbPulse/.github/.github/workflows/promote.yml@v3
    with:
      production-workflows: |
        deploy-site.yml
```

---

## `auto-release-enrollment.yml`

Since 3.167.0 (PLAT-894). Reports every product that should be in auto-release and is
not. It runs on each push to `main` and on dispatch, is report-only, and never fails for
a product it flags. Only a malformed `repos.json` fails it.

A product is a public, unarchived repository, not a fork, with both a `staging` and a
`production` GitHub Environment, which WebbPulse-Platform vends. Each one belongs in
`repositories` in [`tools/auto-release/repos.json`](../../tools/auto-release/repos.json),
or in `excluded` with a `reason`. Only this check reads `excluded`: listing a configured
repository there hides it from the report and changes nothing about how the other stages
treat it. The check refuses an exclusion with no reason, or one listed twice.

Each product gets a line in the job summary and an annotation:

| Status | Meaning |
| --- | --- |
| `live` | Configured with `auto_merge` on, both workspace names seen, and a workflow on `main` calls `promote.yml@v3`. |
| `not-enrolled` | Has both Environments and a `staging` branch, but no `repos.json` entry. |
| `not-live` | Configured with `auto_merge` off or `"dry-run"`. |
| `unknown-workspace` | A workspace is not named, or has not planned on the last 30 commits of `main` (production) or `staging`. The production plan gate passes when the named workspace did not plan, so a misspelled name goes unnoticed there. |
| `no-promote-caller` | No workflow on `main` calls `promote.yml@v3`. |
| `missing-environments` | Configured, but missing an Environment or the `staging` branch. |
| `no-staging-branch` | Has both Environments but no `staging` branch, and no `repos.json` entry. |
| `excluded` | Kept out on purpose, with its reason. |
| `discovery-failed` | A GitHub read failed for this repository, or for the list of them (`<owner>/*`). The others are still judged, but a rate limit refusal stops the run's reads. |

The workflow reads with its own read-only `GITHUB_TOKEN` and holds no secret; the job
summary and the annotations are the whole report.

---

## `sdk-release-tags.yml`

Creates Flagvane's SDK release tags, `v-py-<version>` and `v-ts-<version>`, which start
Flagvane's SDK publish workflows. It runs here and not in Flagvane, so Flagvane holds no
Release App key: the key stays in this repository's main-only `release-tag` Environment.
It is not a reusable workflow and takes no inputs; the repository, the manifests and the
tag prefixes are fixed in `tools/sdk-release-tags/sdk_release_tags.py`.

It runs on a schedule at 17, 37 and 57 minutes past each hour, and on dispatch from
`main`. The `plan` job reads with `GITHUB_TOKEN` and stops when every SDK version on
Flagvane `main` is tagged. The `tag` job mints a Release App token scoped to Flagvane with
`contents: write` only, recomputes every check itself, and creates each missing tag with
one `POST git/refs` at `main`'s head. A tag is created only when:

- the commit is the head of Flagvane `main`, read again before each create;
- it is the merge commit of a merged release pull request into `main` from Flagvane, whose
  head is the commit's second parent;
- that pull request's branch is `staging`, or the `release/<UTC date>-<short sha>` snapshot
  auto-release cuts, named for its own head, and that head is contained in `staging`;
- `all-checks-passed` from GitHub Actions succeeded on that pull request's head;
- the manifest version is a strict `MAJOR.MINOR.PATCH`;
- no ref of that name exists. It never moves or deletes a tag.

Flagvane's `release-tags` ruleset must let the Release App create `v*` tags, and the App
must be installed on Flagvane. Until both are true the `tag` job fails at the mint or the
create, and nothing is tagged.

---

## `promote-hub.yml`

PLAT-747. Promotes one enrolled product as soon as its staging is green, with no agent
and no clock. The release doorbell in WebbPulse-Artifacts dispatches it on `main` when a
product's `all-checks-passed` or `e2e (staging)` check passes on `staging`; a person can
dispatch it the same way. Its only input is `repository`, so a caller can ask for a look
at a product but never choose a commit, a ref or a verdict.

| Job | What it does |
|---|---|
| `validate` | Refuses a run off `main`, and any value that is not exactly an `owner/name` in [`repos.json`](../../tools/auto-release/repos.json) with `auto_merge: true`. |
| `promote` | Runs [`auto_release.py`](../../tools/auto-release/auto_release.py) `--stage promote --mode live` with the Release App, scoped to that repository: merges the open release if every gate holds, then plans the next one. |
| `release` | When a release is due, opens it through [`release-branch.yml`](#release-branchyml). |
| `settle` | Waits for the new pull request's checks: two polls in a row, two minutes apart, with nothing still running. It gives up after 50 minutes with a warning. |
| `finish` | Runs the `promote` job's steps again. It is handed nothing but the repository name, so it re-reads all state and keeps every gate. |

The second pass exists because the checks on a release pull request run on its
`release/*` branch, which the doorbell ignores, so nothing would ring when they finish.
A release still held after it waits for the next doorbell or the `auto-release.yml`
schedule.

Since 3.187.0 a hold or a failed job also fails a last job, `Release needs attention`, and
`auto-release.yml` has the same job. The release doorbell raises an alarm when a check of
that name fails on `main`, so a hold reaches someone without anyone watching the run. A
release held only for being a draft is a chosen hold, so neither workflow fails for it. A
draft that another gate also holds still raises the alarm.

Runs queue per repository (`promote-<owner/name>`) and are never cancelled while running.
GitHub keeps only the newest waiting run, which loses nothing because each run reads
everything afresh.

`settle` polls with this repository's own `GITHUB_TOKEN`, which reads other repositories
only while they are public. Enrolling a private product needs a read-only token for that
job first.

## Merging: auto-merge on green

Every product and library repository has `allow_auto_merge` turned on, and none turns on
`delete_branch_on_merge`, because it deletes `staging` on every release. The intended flow is
to queue the merge when the pull request is opened and let CI decide. The merge method depends
on the pull request:

```bash
# Feature pull requests into staging, and library pull requests into main: squash
gh pr merge <number> --auto --squash --delete-branch

# Release pull requests, staging into main: a merge commit, never deleting staging
gh pr merge <number> --auto --merge
```

GitHub then merges the pull request by itself the moment every required check is green and
the branch is mergeable. With `--delete-branch` it deletes the feature branch afterwards.

In a repository with a `staging` branch, the `main` ruleset allows only merge commits
(PLAT-488), so `--squash` on a release pull request is refused; a squashed release would
leave `staging` and `main` diverged anyway.

**Auto-merge is only as safe as the required checks.** With none required, "mergeable" means
nothing more than the absence of a conflict, so auto-merge would merge a pull request whose
tests had not finished, or had failed. That is why each repository's `main-protection` (and
`staging-protection`, where it exists) ruleset requires this status check:

```
all-checks-passed
```

Some products' `main` rulesets also require `e2e (staging)`, and infrastructure
repositories also require the `webbpulse-terraform` plan check.

`all-checks-passed` is reported by a final job in the reusable CI workflows, which `needs` every other
job, runs with `if: always()`, and fails when any needed job's result is `failure` or
`cancelled`.

**`skipped` counts as success, deliberately.** A job skipped by its `if` is a job nobody asked
for: a caller that passes no `typecheck-command`, or a docs-only pull request whose path
filter skipped the build. Failing on `skipped` would block those pull requests on a check that
never had anything to do. Cancellation is a failure, because a cancelled job has proven
nothing and treating it as success would let a run cancelled mid-flight satisfy the ruleset.

**One gate per repository, not per workflow.** A required context must be reported on *every*
pull request or the pull request waits for it forever. Two shapes satisfy that:

1. **One `ci.yml`** on `pull_request` with no workflow-level `paths:` filter, calling each
   reusable workflow as a job and ending with the repository's own `all-checks-passed`. Path
   filtering moves inside, as a `dorny/paths-filter` step or a changed-files check, so the
   jobs skip but the gate still reports. This is the shape to prefer.
2. **Separate workflows**, each of which must then run on every pull request with no
   workflow-level `paths:` filter, for the same reason. Only one may own the
   `all-checks-passed` name, or the context becomes ambiguous.

The failure mode of getting this wrong is quiet and total: a pull request that touches only
`docs/` never triggers the workflow, the required context is never reported, and the pull
request sits pending forever with auto-merge armed and nothing to tell you why.

### What the split actually bought

Measured on the pull requests that adopted it, comparing the whole pull request check suite
before and after:

| Repository | Before | After | Longest job after |
| --- | --- | --- | --- |
| [CarModPicker](https://github.com/WebbPulse/CarModPicker/actions/runs/34571241652) | 10m21s ([run](https://github.com/WebbPulse/CarModPicker/actions/runs/34566322487)) | **3m59s** | `Tests (identity)` 3m19s |
| [WebbPulse-Portfolio](https://github.com/WebbPulse/WebbPulse-Portfolio/actions/runs/34570889902) | 7m37s ([run](https://github.com/WebbPulse/WebbPulse-Portfolio/actions/runs/34565617050)) | **3m18s** | `Tests (identity)` 2m43s |

Both "before" figures are the backend CI workflow alone, while "after" is the whole
consolidated `ci.yml` including frontend and, for CarModPicker, the Chrome extension. The
comparison is conservative for that reason: the new number covers strictly more work.

The shape of the win matters more than the number. Wall clock now tracks the *largest* domain
rather than the sum of all of them, so a tenth domain costs nothing as long as it is not the
slowest one. CarModPicker's ten test jobs spend about 26 minutes of runner time between them
and finish in under four.

Total compute goes up, not down. This trades runner minutes for wall clock, which is the right
trade for a check a person is waiting on and the wrong one for a nightly batch.

**Verify the split did not lose tests.** The count before and after must match exactly:
CarModPicker's was 2055 passed and 10 skipped in both. A domain path that matches nothing is
not an error - the job passes, having run zero tests - so a typo in `pyproject.toml` shows up
as a suspiciously fast job and a falling total rather than as a failure.

### Adding a domain does not touch the ruleset

The required context is `all-checks-passed`, not the matrix job names. Those carry a domain
and change whenever one is added or removed; a required context naming a job that no longer
exists blocks every pull request until someone edits the ruleset. The gate is what makes
adding a domain a one-line change to `pyproject.toml`.

---

## Releasing and what callers pin to

Callers must pin to a **tag or a commit SHA of this repository**, never to `@main`.
A reusable workflow referenced by a branch changes underneath every caller the moment
this repository is pushed to, and in this estate every push to `main` reaches
production through the callers.

The release approach is a moving major tag:

- Every change lands on `main` behind a pull request.
- A release is cut as an immutable `vMAJOR.MINOR.PATCH` tag, for example `v3.4.0`.
- The `v3` major tag is then **moved** to that commit. Callers pin `@v3` and pick up
  backward compatible fixes without editing anything.
- A breaking change to any input, secret or output means a new major tag (`v4`), and
  `v3` stops moving. Callers migrate deliberately.

Since 3.71.0 (PLAT-141) nobody pushes these tags by hand. Merging a pull request whose
squash commit subject ends in `, release X.Y.Z` runs `.github/workflows/release.yml`, which calls
[`release-tag.yml`](#release-tagyml) to create `vX.Y.Z` and move `v3` as the WebbPulse
Release App, the only bypass actor on the `release-tags` ruleset. The workflow reads the
squash commit, and every WebbPulse repository squashes with the pull request title as the
subject (PLAT-472), so the suffix belongs in the pull request title.

`v3` is the moving major for every workflow in this repository and for the composite
actions. `v2` and `v1` are frozen and no longer move. A caller pins one of two refs:

- `@<40 character SHA> # vX.Y.Z`, a released commit with its tag in the comment. Each
  update is then a reviewed change, and the caller gets no new shared check until it bumps.
- `@v3`, which follows every release. [`workflow-lint.yml`](#workflow-lintyml) accepts it
  with a warning asking for the SHA form.

`workflow-lint.yml` fails on any other ref, an exact `vX.Y.Z` tag included. Since 3.176.0
(PLAT-934); before that only `@v3` passed (PLAT-644).

### Check tooling follows the pinned commit

Every reusable workflow with a `tooling-ref` input checks a second copy of this
repository out to run its own code (`actions/*`, `tools/*`, `policies/*`,
`templates/tflint.hcl`), because a step `uses:` cannot
be chosen at run time. Since 3.56.0 that checkout defaults to `job.workflow_sha`, the
commit of this repository the caller's `uses:` resolved to, so a caller that pins a SHA
runs the checker from that same SHA and a caller on `@v3` runs it from the commit `v3`
points at. Before 3.56.0 the checkout defaulted to the moving `v3` tag, so a SHA-pinned
caller silently picked up new rules the moment `v3` moved.

Since 3.175.0 (PLAT-933) these workflows call each other by local path, so a
SHA-pinned caller runs that one commit at every level.

Leave `tooling-ref` out, whether the call is at `@v3` or at a SHA:

```yaml
jobs:
  standards:
    name: Standards
    uses: WebbPulse/.github/.github/workflows/standards.yml@v3
```

`tooling-ref` remains as an override, for example to run a newer checker against an older
workflow. A caller that pins `uses:` by SHA but passes a tag or a short SHA as
`tooling-ref` fails the `tooling-ref` rule of [`dependency-pins.yml`](#dependency-pinsyml).
If the runner ever leaves `job.workflow_sha` empty, the checkout step fails and asks for
an explicit `tooling-ref` rather than falling back to the default branch.

### v2 to v3 (Python workflows)

`v3` moves `python-ci.yml` and `codeartifact-publish-python.yml` to **uv**. What a caller
must change:

- Commit a `uv.lock` and give `pyproject.toml` a `[dependency-groups] dev` list, a
  `[[tool.uv.index]]` named `codeartifact` with `explicit = true`, and a `[tool.uv.sources]`
  binding for the private package. Requirements files are no longer read by anything.
- Drop the `cache-dependency-path` and `codeartifact-repository` inputs from the `python-ci`
  call. Both were removed. Caching keys off `<working-directory>/uv.lock` automatically, and
  the repository is part of the index URL in `pyproject.toml` rather than a workflow input.
- Replace `install-command` with a uv command. The default is `uv sync --locked`.
- Replace any `pip-audit -r requirements.txt` in `security-commands` with the `uv export`
  pipeline shown above.
- Delete `[tool.webbpulse.ci.domains]` and move each domain's tests under
  `tests/domains/<domain>/`. The table is now a hard error, not a warning. Set `entrypoints`
  to have discovery enforce that every domain directory has a deployable module.

`codeartifact-publish-python.yml` keeps every input, secret and output, so that call needs
only `@v2` changed to `@v3`.

`v2` stops moving for the Python workflows and remains available. The TypeScript, container
and deploy workflows are untouched by `v3`.

### v1 to v2

`v2` split `python-ci.yml` from one `python-ci` job into `discover`, `lint`, `typecheck`,
`security`, a `Tests (<domain>)` matrix, `Tests (shared)` and `all-checks-passed`, and added
`all-checks-passed` to `typescript-ci.yml`. Every input `v1` accepted still means the same
thing, so most callers migrate by changing `@v1` to `@v2` and nothing else.

It is a major bump because the **job names changed**. A ruleset or branch protection naming
`python-ci` as a required context, or a workflow whose `needs:` referenced that job, has to
move to `all-checks-passed`. `v1` stops moving and remains available for a caller that is not
ready.

Two things are worth doing at the same time as the bump, though neither is required:

- Declare `[tool.webbpulse.ci.domains]` in the caller's `pyproject.toml`. Without it the
  whole suite runs in `Tests (shared)`, exactly as it did under `v1`.
- Move a `typecheck` or `bandit`/`pip-audit` step out of a hand written job and into
  `typecheck-command` and `security-commands`, so they run in parallel with the tests rather
  than in series before them.

---

## Adopting in an existing repo

What a caller repository has to provide before these workflows will run.

**Repository content**

- A **ruff** configuration for `python-ci.yml`, in `pyproject.toml` (`[tool.ruff]`) or
  `ruff.toml`, and `ruff` in the `[dependency-groups] dev` list that `uv sync` installs. The workflow runs `ruff check` and `ruff format --check`, so a repository
  that has never run the formatter should run `ruff format` once and commit first.
- `lint`, `type-check` and `build` scripts in `package.json` for `typescript-ci.yml`,
  or the matching `*-command` inputs set to `""` to skip them.
- A `Dockerfile` that builds for a single architecture for `container-image.yml`.

**GitHub configuration**

- An Environment per stage (`staging`, `production`) holding the `vars` the snippets
  above read, and the deploy role ARN as an Environment secret.
- A `staging` Environment whose deployment branch policy, when it is restricted at all,
  allows the default branch as well as `staging`, because the `workflow_run` caller of
  `e2e.yml` executes from the default branch. Without it the staging suite is rejected in
  about a second with "Branch main is not allowed to deploy to staging due to environment
  protection rules" and no `e2e (staging)` check is published. See
  [`e2e.yml`](#the-caller).

  ```bash
  gh api repos/<owner>/<repo>/environments/staging/deployment-branch-policies -f name=main -f type=branch
  ```
- Nothing estate specific committed to this repository. Bucket names, distribution
  ids, function names, ECR repositories and regions live in caller `vars`.

**OIDC trust**

Each role trusts `token.actions.githubusercontent.com`, with `sub` scoped to the
calling repository and ideally to the environment, and audience `sts.amazonaws.com`.
Roles are assumed by `aws-actions/configure-aws-credentials`, which needs
`id-token: write` on the job. **Every job that calls one of these workflows must
grant `contents: read` and `id-token: write` on the calling job itself:**

```yaml
jobs:
  backend-ci:
    permissions:
      contents: read
      id-token: write
```

A called workflow can only hold permissions equal to or narrower than the grant on
the job that calls it. The reusable workflows do request `id-token: write` on their
own jobs, but that request cannot widen what the caller gave them: a caller job
running under a top level `permissions: contents: read` hands down a token with
`id-token: none`, and the run fails at startup before any step executes, with an
error naming the requested permission rather than the missing credential. This is
what broke the first CI run of `webbpulse-python`.

Setting the permissions at the top level of the caller does not work on its own
either. A job that declares its own `permissions:` block replaces the top level
grant rather than merging with it, so the block above belongs on each calling job.

**IAM permissions, per workflow**

| Workflow | Actions the role needs |
| --- | --- |
| `base-image-cache.yml` | `ecr:GetAuthorizationToken` (on `*`), plus `ecr:BatchGetImage` and `ecr:GetDownloadUrlForLayer` on the base image repository. Read only, no push. With `ecr-public-login`, also `ecr-public:GetAuthorizationToken` and `sts:GetServiceBearerToken` (both on `*`). |
| `container-image.yml` | `ecr:GetAuthorizationToken` (on `*`), plus on the repository: `ecr:BatchCheckLayerAvailability`, `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload`, `ecr:PutImage`, `ecr:BatchGetImage` (the manifest assertion). With `ecr-public-login`, also `ecr-public:GetAuthorizationToken` and `sts:GetServiceBearerToken` (both on `*`). |
| `lambda-image-deploy.yml` | `lambda:UpdateFunctionCode`, `lambda:GetFunction` (the waiter polls it), and `lambda:PublishVersion` when `publish-version` is true |
| `spa-deploy.yml` | `s3:ListBucket` on the bucket; `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject` on `bucket/*` (`DeleteObject` is needed by the prune pass); `cloudfront:CreateInvalidation` and `cloudfront:GetInvalidation` on the distribution, only when `invalidate-cloudfront` is true |
| `codeartifact-publish-*.yml` | `sts:GetServiceBearerToken` (on `*`), `codeartifact:GetAuthorizationToken` on the domain, and on the repository `codeartifact:PublishPackageVersion`, `codeartifact:PutPackageMetadata`, `codeartifact:ReadFromRepository`, `codeartifact:DescribePackageVersion` |
| `python-ci.yml` / `typescript-ci.yml` | Only when the CodeArtifact login is enabled: `sts:GetServiceBearerToken`, `codeartifact:GetAuthorizationToken`, `codeartifact:ReadFromRepository`. Read only, no publish. |

`sts:GetServiceBearerToken` is the one that is easy to miss. Without it the
CodeArtifact login fails with an access denied that names no CodeArtifact action.

---

## Pinning and updates

Actions are pinned to full commit SHAs resolved from the release tag with
`gh api repos/<owner>/<repo>/git/ref/tags/<tag>`, dereferencing annotated tags
through `gh api repos/<owner>/<repo>/git/tags/<sha>`. The trailing comment records
the human readable version. When bumping an action, re-resolve the SHA the same way
rather than trusting the comment.

Dependabot bumps the pins. To list the current ones:

```bash
git grep -hoE 'uses: [^ ]+@[0-9a-f]{40} # v[0-9.]+' -- '.github/workflows/*.yml' actions | sort | uniq -c
```
