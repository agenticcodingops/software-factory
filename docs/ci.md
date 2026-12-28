# CI, local checks and releases

This page is for people who change this repository or publish its releases. It explains the local checks, the CI jobs and the release
process. One part is for everybody who installs the product: [Verify a kit archive](#verify-a-kit-archive).

## Local checks

On Linux amd64, install Python 3.11, Node 24.22.3, Terraform at the version in
[.terraform-version](../.terraform-version), ShellCheck, Bats, jq, curl, unzip and Git. Then:

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r ci/requirements.txt
npm ci --ignore-scripts --no-audit --no-fund
bash ci/install-tools.sh /tmp/software-factory-bin
export PATH="/tmp/software-factory-bin:$PATH"
bash ci/check.sh
```

The same entry point runs in CI on every PR, including fork PRs, and on every push to `main`, with
read-only repository access and no secrets. A branch without a PR has no CI run; start one by hand with
`gh workflow run ci.yml --ref <branch>`. It checks line endings, JSON and the relative links in Markdown, immutable action refs with
version comments, job permissions, [the deny-list](../deny-list/README.md) and its planted-value tests,
the kit's unit tests, actionlint (including both existing Claude workflows), zizmor, gitleaks,
Markdown, every shell script, Bats, Terraform formatting, TFLint, Checkov, the strict Renovate validator,
and the offline Renovate/release-please acceptance fixtures.
CI splits this run into two parallel jobs so neither nears its 45-minute timeout:
`Repository checks` runs `bash ci/check.sh --repository` (everything except the bootstrap Bats
suite) and `Bootstrap tests` runs `bash ci/check.sh --bootstrap-tests`. The required `checks`
aggregate fails unless both pass. With no argument, `ci/check.sh` runs both, as above.
Both jobs [run their tests in parallel](#parallel-tests).
Gitleaks excludes downloaded `.terraform`, `.venv` and `node_modules` dependencies through
[.gitleaks.toml](../.gitleaks.toml); committed deployment source and fixtures are scanned.
The mention workflow exception is documented in [zizmor.yml](../zizmor.yml). The release-notes gate
locally suppresses `dangerous-triggers`: it uses `pull_request_target` to label PRs and publish a
status on their exact head, runs only trusted base code, and reads PR files as API data. No workflow
is excluded from actionlint or zizmor.
Markdown line length is off; the config documents compatibility settings for the existing docs.
After regenerating the npm lock file, run `python3 ci/normalize-npm-lock.py` to remove optional
registry deprecation messages that include upstream maintainers' personal e-mail addresses.
Package versions, integrity hashes and dependency resolution are preserved.

The `vulnerabilities` CI job audits `ci/requirements.txt` with pip-audit and runs
`npm audit --omit=dev` on the root and StrykerJS lock files. Trivy 0.76.2 scans every image digest in the kit's Compose
file and every Compose build target in `Dockerfile.hermes`, including `runtime`
and `sandbox`. Only `linux/amd64` is scanned: the kit's Azure host and CI runner
use that architecture, and other architectures can contain different packages.
The job summary lists every finding, and the step log names each one that fails the job. Critical findings with a fix fail the job;
npm critical advisories also fail when its package-wide fix flag cannot establish
that the individual advisory is unfixable.

The required `checks` status includes the vulnerability result on main pushes,
merge groups, manual dispatches, and pull requests changing a scanned input:
Compose, `Dockerfile.hermes`, files it copies (including directories and globs),
Docker ignore files, Python requirement files, root or StrykerJS npm manifests and lock files, or
scanner/policy code and their tests and ignores under `ci/`. The stdlib policy
script uses the PR merge tree's diff against the merge commit's first parent (the base tip it
was merged onto; the event's `base.sha` goes stale when main moves) with a two-commit checkout;
it includes deleted files and both sides of renames. Other PRs skip the scan so
an overnight advisory cannot block unrelated work. A weekly Monday 06:17 UTC
scan reports new findings independently of the required status. Repository
checks and the policy job must always pass.

Exceptions live in [ci/vulnerability-ignores.json](../ci/vulnerability-ignores.json).
Each entry requires `id`, `scope`, `reason`, `expires` (ISO date) and an HTTPS
`upstream` link. The scope's `target` is the exact image reference, or
`Dockerfile.hermes:<target>`, `ci/requirements.txt`, or the path of an npm lock file (`package-lock.json` or `ci/diff_mutation/stryker/package-lock.json`).
Its `package` is the exact summary package cell, including installed version
and, for language packages, the report's package-file target. This prevents an
exception from covering another image, version or embedded binary. Ignored
findings remain visible as `Ignored until <date>: <reason>`. Expired, malformed,
duplicate or unmatched entries fail the job. Expiry dates are inclusive in UTC;
remove exceptions when upgrading images. The current upstream exceptions expire
by 2027-02-21 and explain why a fix requires an upstream image rebuild.

To run the scan locally, install that Trivy version, start Docker, install
`ci/requirements-audit.txt` with pip and run `bash ci/check.sh --vulnerabilities`.
Builds scan their own immutable image IDs, so simultaneous local scans do not
share a mutable tag. The default `bash ci/check.sh` also runs the offline scanner
and policy unit tests; those tests use fixture dates and never inspect git history.

The checks also cover the [Terraform modules and three stacks](../hosting/paperclip-hermes/terraform/README.md) with mock providers,
the fixtures of policy-lint and plan-guard, and the [Renovate presets](../renovate/README.md). For each stack, CI requires a tracked
`.terraform.lock.hcl`, initializes without a backend or lock changes, validates and runs `terraform test`,
then regenerates provider checksums for **linux_amd64 and windows_amd64** and rejects drift.
Root providers and registry modules must use exact version pins; Git modules must pin a full commit.
Reusable modules follow the ADR's bounded provider-range convention. CI inspects every verbose mock
plan for secret resources, private key material and network/storage controls. The
[ref-bump tool](../hosting/paperclip-hermes/tools/ref-bump-check.py) verifies instance caller changes.
Without organization required workflows, retain `merge_mode: operator-only`: the operator
merges every caller change. Ops credentials require owner-authorized exact workflow identities; environment-only
federation is unavailable. Live token-exchange and controller acceptance still block deployment release.
The `kit-e2e` job exercises container upgrade rollback and cross-version restore. It is part of the
required `checks` status on `main`, in the merge queue, on dispatch and on every pull request, except
one that changes only `docs/` or top-level Markdown files ([policy](../ci/kit_e2e_scope.py)). The
weekly scheduled CI run runs it too. It first installs the Docker packages that a new host gets
([install-host-docker.sh](../ci/install-host-docker.sh)), because the runner has its own, older ones. The host takes the
newest packages, so a new Docker or Compose release can turn this job red without a change here. A new host would then have
the same problem: fix the kit, or hold the package back in its `bootstrap.sh`. The job also reports [how long a backup and a restore take](#backup-and-restore-times),
and a separate workflow repeats the backup [many times each week](#weekly-soak-run).
The `kit-bootstrap` job runs the installer of the kit [on a new host](#kit-installation-on-a-new-host). It is required in the same cases.
Azure and GitHub settings checks require later packages and operator infrastructure.
Property tests (`test_guard_properties.py` in the tools tests and `test_restore_fuzz.py` in the kit tests)
give generated input to the plan guard, the deny-list and the restore code. They use a fixed seed and a
bounded number of examples. For a longer run, set `SF_HYPOTHESIS_EXAMPLES` to a number, or dispatch **CI**
with its `hypothesis_examples` input.
Install Docker Compose v2.33.1 or later for the unit-test profile matrix (no daemon needed).
The kit unit tests use sudo when needed to exercise root-only ownership protections.
The Bats tests of the bootstrap replace every cloud CLI with a fail-closed local stub and exercise reviewer gates,
observed OIDC claims, custody, migration, secret handling and temporary-role cleanup.

The **Guard mutation testing** workflow runs weekly and on manual dispatch. It tests the plan guard,
`policy-lint.py`, `deny-list.py` and `check-mock-plans.py`, and writes one score for each to the job summary. To reproduce the
scores locally with Python 3.11, install `ci/requirements-mutation.txt` in a virtual
environment and run `bash ci/check.sh --mutation`. It runs the selected unit
and regression tests under `hosting/paperclip-hermes/tools/tests` in an isolated directory for each guard.
A score counts killed mutants against all generated mutants, including equivalent survivors.
See the [guard mutation notes](../ci/guard-mutation.md) for the equivalent mutants and for what is not covered.

The reusable workflow **sf-diff-mutation** uses mutmut or StrykerJS with `node:test` on Node 24. It mutates Python, JavaScript and TypeScript code that a pull request changes in risk tiers T2 and T3, and
fails below the floor of the tier or when changed code cannot be checked. This repository does not run it on its own changes yet; its self-test runs when the gate changes. See the
[diff mutation gate](../ci/diff-mutation.md).

### Parallel tests

The tools tests and the Bats suites run one job for each CPU. To run one test after another, for example to
read a failure or to look for a test that fails only under load, use `SF_CHECK_JOBS=1 bash ci/check.sh`. Another
number sets that number of jobs.

- **Tools tests.** [ci/count_tests.py](../ci/count_tests.py) starts one process for each test file, the largest
  files first. It prints the log of each file in one piece and the failed files last. The run fails when a file
  fails, crashes, ends early, gives no tests, or runs for more than 20 minutes (2 hours outside CI). It also
  compares the names of the tests that started with one discovery of the whole suite, in a process of its own:
  each test must start exactly once. Every process writes its own coverage data, and `coverage combine` joins all
  of it before the report and the floors.
- **Bats suites.** Bats runs the tests of one file in parallel with its own `--jobs` option. It prints the results
  in the order of the file, with the whole output of a failed test in one piece, and fails when a test has no result.
  This needs `flock` from util-linux, but not GNU parallel, which Bats uses only to run several files at once.
  Without `flock`, the suites run one test after another and `ci/check.sh` says so.

A test must therefore not depend on the order of the tests, or share a file, a port or a directory with another
test. Use a temporary directory, and port 0 for a server.

### Test counts

A suite that runs no tests can still pass: before Python 3.12, `unittest` exits 0 when it finds none.
So CI runs each test suite through [ci/count_tests.py](../ci/count_tests.py), which prints a line such as
`kit: 619 ran, 0 skipped (floor 619)`. It fails the run when a suite:

- ran no tests,
- ran fewer tests than its `floor`, where a skipped test does not count,
- wrote a TAP report without an `ok` line for each test of its plan, whatever the name of a failed test holds, or
  with a `not ok` line,
- wrote a JUnit report with a failure, an error or a DOCTYPE, with fewer tests or skipped tests than it declares, or with
  more tests than a suite without nested suites declares, or
- skipped or no longer has a test on its `must_run` list.

The rules are in [ci/test-counts.json](../ci/test-counts.json). A new test needs no change there. If you
remove tests and the count falls below the floor, lower the floor in the same pull request, so that a
reviewer sees it. Raise the floors from time to time, with the counts from the CI log. A `must_run` entry
is a test id, or a class or module whose tests must all run. It holds tests that a wrong setup would skip,
such as the kit tests that need root.

An entry can also hold `"ignore_totals": true`, which accepts a JUnit report whose `tests` and `skipped` totals do not
match its test cases. It is needed when a suite that is read from pytest's JUnit report, such as `kit`, moves to pytest 9
and uses `subTest` or the `subtests` fixture: pytest 9 counts each passed subtest in `tests`, but writes no `testcase`
for it. Retried tests and todo tests need it too. It does not switch off the other checks.

The script reads JUnit XML and the reports of `bats --tap`, and runs `unittest` itself. Each Terraform stack is a suite of its own.
It does not cover the `kit-e2e` and `kit-bootstrap` jobs, the archive test of the release workflow or `ci/renovate/check.cjs`.
Other repositories can use the same rules through an action: see [Fail when tests did not run](test-count-guard.md).

### Red-green check

On a pull request, the `red-green` job runs the changed tests against the base commit and against the head. It is red only when it
found something about a test:

- `fail`: none of them fails on the base, so they do not show that the change does anything, or one does not pass on the head.
- `unproven`: a selected test did not run, or could not start. Tests with one shared reason are one line in the summary.

It is green for `pass`, for `not-applicable`, and for `not-judged`: the change has no test that the job can run. `not-judged`
is no proof. The summary names the test files that the job has no runner for, such as the container tests in `kit/e2e`, and the
tests that the change deletes, moves or renames. A change with a good test and a test file without a runner is `pass`.
The job is advice: `checks` does not need it, and a red result blocks no merge. The operator decides whether it becomes
required. That takes four changes in [ci.yml](../.github/workflows/ci.yml): remove the `if:` of the `red-green` job, set its
input `fail-on-not-judged: true`, add the job to `needs` of `checks`, and test its result there, as for `bootstrap-tests`. With the `if:`, the job is skipped on other
events, and `checks` would then fail on `main`. Without it, the job reports `not-applicable` there and succeeds. See [Red,
then green](../hosting/paperclip-hermes/tools/README.md#red-then-green) for the verdicts, the limits and [what to do about
each result](../hosting/paperclip-hermes/tools/README.md#what-to-do-about-a-result).

`fail-on-not-judged` is off here. When it is on, the job is red for a change without a test that it can run, and for a changed test
file without a runner, as ADR 0002 asks. `checks` sees only whether a job passed, so without the input it could not refuse them. See
[strict mode](../hosting/paperclip-hermes/tools/README.md#strict-mode).

### Coverage floors

CI prints a table with the line and branch coverage of every kit and tools script. Five guard scripts also have
floors: the plan guard, `policy-lint.py`, `deny-list.py`, `check-mock-plans.py` and `backup-restore.py`.
[ci/coverage_floors.py](../ci/coverage_floors.py) prints both numbers for each of them, such as
`hosting/paperclip-hermes/kit/backup-restore.py: 93.12% lines (floor 92%)`. It fails the run when a number is
below its floor, or when a listed file or its number is missing.

The floors are in [ci/coverage-floors.json](../ci/coverage-floors.json), each about one or two points below the
measured value. If your change takes a guard below its floor, add tests for the new lines: the `python-coverage`
artifact of the run shows which lines are not covered. To raise a floor, take the number from the table in the
`Repository checks` log of the newest green run on `main`, and write a whole number about one point lower.
Do not take it from a local run that skips the kit tests that need root. Lower a floor only when you remove
covered code, and say so in the pull request.

### Risk map

[risk-map.json](../risk-map.json) gives every tracked file a risk tier. CI fails when a file has no rule or a rule matches
no file, and the log says what to add or remove. A new file in a folder that has a rule needs no change. See
[Change the map of this repository](../risk-map/README.md#change-the-map-of-this-repository). The tier of a change is not
part of a required status yet.

### Backup and restore times

A backup stops the applications while it reads their data, and the restore time decides how long a recovery
takes. So the cross-version restore test of the `kit-e2e` job writes the same dataset in every run (50 MiB of files
and a table of 400,000 rows), and measures one backup and one restore. The job summary shows both times.

The usual times are in [ci/kit-e2e-baseline.json](../ci/kit-e2e-baseline.json). A time that is more than 50 percent
and more than 10 seconds above its baseline gives a warning on the run. A slow time never fails the job, because
hosted runners are noisy. The job does fail if the times or the baseline file are missing or malformed.

A baseline of `null` means that nobody has recorded one yet: the summary then shows the time and says `none yet`.
To record it, take the middle value of about five green runs on `main`. Change it again in the pull request that
makes a backup or a restore slower for a good reason, or when you change the dataset.

### Kit installation on a new host

The `kit-bootstrap` job runs the whole [bootstrap.sh](../hosting/paperclip-hermes/kit/bootstrap.sh) of the kit, with test settings and
without any real secret. The runner already has a Docker of its own, version 28, and `bootstrap.sh` refuses a version below 29. So
[ci/kit-bootstrap-e2e.sh](../ci/kit-bootstrap-e2e.sh) first removes Docker, its data and its firewall rules. It then makes a disk image with
an ext4 file system and mounts it at `/data`. The [test](../hosting/paperclip-hermes/kit/e2e/new_host.py) does this:

1. It runs `bootstrap.sh` and checks the Docker data folder, the firewall rules, the link `/opt/software-factory/current` and the health
   of the containers. A container also tries to reach the addresses that the firewall blocks.
2. It runs `bootstrap.sh` again. Files, packages, daemons, containers, networks, volumes and firewall rules must stay as they are.
3. It removes a firewall rule, stops a container and changes the link. The checks must report each of these faults. A third run repairs
   the first two, and must not change the link.

The job does not cover:

- the host agent, cloud-init and a real data disk of Azure, and `bootstrap.sh --prepare-only`,
- a restart of the machine, so also not the order in which the disk, the firewall and Docker start,
- Hermes: the test installs only Paperclip, PostgreSQL and Caddy,
- Tailscale, the backup timer (it stays off without a storage account) and a real GitHub token,
- a move of existing Docker data to the data disk, and an upgrade of the kit.

`bootstrap.sh` takes the newest Docker packages, so a new Docker release can turn this job red without a change here, as with `kit-e2e`.
To run it yourself, use an Ubuntu 24.04 machine that you throw away afterwards, because it **deletes Docker with all its data**:
`sudo env "PATH=$PATH" bash ci/kit-bootstrap-e2e.sh --remove-docker`.

### Weekly soak run

The **Kit soak** workflow ([kit-soak.yml](../.github/workflows/kit-soak.yml)) finds what builds up over many
nights, such as files that nobody deletes, growing logs or a memory leak. Every Sunday it starts the kit on a runner
and runs the nightly backup 30 times. You can also start it by hand and choose the number of cycles, at least 11:
`gh workflow run kit-soak.yml -f cycles=30`. The run fails when:

- a cycle writes no new receipt, or its archive is not the one that the receipt names,
- a service is not healthy after a cycle,
- a cycle leaves a file, a staging directory, a container, a volume or a network behind, or
- disk or memory use grows more than its bound. The bounds, and how growth is measured, are in
  [ci/kit_e2e_report.py](../ci/kit_e2e_report.py).

The job summary shows the numbers of each cycle. When a run on `main` fails, the workflow opens an issue with the label
`ops-alert` in this repository, and the next run that passes closes it. A run by hand with fewer than 30 cycles does
neither, because it proves less than the weekly run. The issue is needed because GitHub
[mails a failed scheduled run](https://docs.github.com/en/actions/concepts/workflows-and-actions/notifications-for-workflow-runs)
only to the account that created the workflow or last changed its schedule. Watch the repository to get a message about the issue.

The run has limits. It starts the backup command directly, so it does not test the systemd timer. It writes the
backup to a local directory, not to Azure. Its stack has Paperclip, PostgreSQL and Caddy, but not Hermes.
As on a host, each backup restarts Paperclip and Caddy, so a memory leak in them does not add up over the cycles.
The workflow is separate from CI, so a failed soak run does not block a release.

To run it yourself, use a disposable Linux host as root: `sudo env "PATH=$PATH" bash ci/kit-e2e.sh --soak`. The
variable `SF_SOAK_CYCLES` sets the number of cycles.

## Releases and protection

Use conventional commits such as `feat(ci): add checks` and `fix(deps): update a provider`.
Release Please starts at `v0.1.0`, maintains a release PR and changelog, and creates `vX.Y.Z` tags
when a release PR merges to `main`. The repository uses GitHub immutable releases (enabled 2026-12-14,
for new releases only): once a release is published, no asset can be added or replaced. So
`release-please-config.json` sets `"draft": true`, and Release Please creates the release as a
**draft**. It also sets `"force-tag-creation": true`, which makes Release Please create the `vX.Y.Z`
tag with its machine-user token at once; GitHub creates no tag for a draft until it is published, and
without the tag later release PRs cannot find the previous release. `force-tag-creation` needs
release-please 17.2.0 or later, so the action is pinned at v4.4.1, which bundles 17.3.0 (v4.4.0
bundled 17.1.3).

The release workflow then finds the draft through the releases list (drafts are listed only to a
token with push access, here `GITHUB_TOKEN` with `contents: write`) and runs the
[release gate](../ci/release_assets.py). The newest CI run **on `main`** for the tagged commit must
succeed, and so must its `checks` and `kit-e2e` jobs. The gate waits up to 60 minutes for a run that
has not finished. A newer run that failed or was cancelled, the weekly one
included, replaces an older green one. The CI run for the
tag itself never counts, because it does not require the vulnerability scan or `kit-e2e`; v0.9.0 was
published while its `main` run was red. If the gate refuses, re-run CI for that commit until it is
green, then run `gh run rerun <run-id> --failed` for the refused Release run, or, if that is no longer
possible, `gh workflow run release.yml -f tag=<tag>`. The gate refuses a draft whose commit is
from before `kit-e2e` was part of CI. Re-running CI cannot help there: cut a new release.

The workflow has four jobs, so the jobs that can sign or publish never run code from the archive:

1. `release` checks out the tag, builds the kit tarball and its SHA-256 checksum file, and uploads both to
   the draft. The tarball carries the commit's own time, so anyone can rebuild its contents byte for byte.
   The job downloads both again and compares the archive with the tagged commit.
2. `test-archive` has a read-only token, which cannot read a draft. It rebuilds the archive from the same
   commit, requires the digest of the uploaded one, unpacks it and runs the kit's tests from it. Two tests
   that read the repository around the kit are left out; the job summary names them. Every CI run rehearses
   this step with the archive of its own commit, because a test can pass in the repository and fail there.
3. `attest` signs a [build provenance attestation](https://docs.github.com/en/actions/concepts/security/artifact-attestations)
   for the digest of that archive with [actions/attest](https://github.com/actions/attest). It is the only job with
   `id-token: write` and `attestations: write`. It has no other permission, checks nothing out and reads no secret.
4. `publish` runs the CI gate again, because a newer CI run may have failed since. It reads the draft by id
   and requires both assets with the GitHub `sha256:` digests of the files that were built. The tag on GitHub
   and the draft's target must still name the tested commit; Release Please sets the target. Only then does it
   publish the draft, by its id.

It reads the release and the tag back again to confirm that the release is
published, is not a prerelease, still carries both assets, and that the tag still names that commit.
It does this even when the publish request reports an error, because GitHub may have applied it.
A failure before publishing leaves an unpublished draft, which consumers cannot see: bootstrap,
`trust` and `ref-bump-check` accept only a published, non-draft, non-prerelease `vX.Y.Z` release.

`publish` needs `attest`, so a failed attestation also leaves only the draft, and the run is red. Repeat it
with `gh run rerun <run-id> --failed`, which runs `attest` and then `publish` again. GitHub allows this for
30 days, and [a re-run keeps the commit of the first run](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs).
Prefer it to a new dispatch: the attestation names the commit that the run started from, so only the original
run, or a run started while `main` is still at the release commit, names the release commit. Any other run
that finishes the draft signs its own commit instead, and the `attest` job says so in a warning.
An attestation can exist for a draft that was never published. It proves who built a file, not that the
file was released.

One gap remains: someone who can push tags could move the tag in the moment between the last check
and publishing. The workflow then fails, but the release is already public, so do not use it until
you have checked the tag. Only a tag ruleset on `v*` prevents this:
[Block moving and deleting release tags](#block-moving-and-deleting-release-tags) has the command. The
release workflow does not create or check that ruleset; an administrator applies it, and
[a weekly job](#watch-the-rules) reports when it is missing.

A re-run does not hide a moved tag: while that version is the current one, each later run compares
the tag with the release's target commit again, and fails if they differ. It checks only the tag. If
the failed run said that the release is a prerelease or lacks a verified asset, a green re-run does
not clear that.

Push runs also finish a draft left for the current manifest version by an earlier failed run. To
finish a draft by hand, dispatch **Release** on `main`, optionally supplying its `vX.Y.Z` tag; the
default is the current manifest version. Recovery replaces both assets on the draft with `--clobber`
and publishes it, without invoking Release Please or requiring its machine-user token. A published
release cannot be repaired: the workflow refuses a published release, and names an immutable one, rather
than failing on GitHub's upload error. A dispatch or a new release fails with that message. For a
release published without its assets, an ordinary push run only warns, so `main` stays green until the
next release.

**v0.7.1 has no kit asset.** Immutable releases were enabled after v0.7.0, while the workflow still
published the release before uploading its assets, so the upload for v0.7.1 failed with
`HTTP 422: Cannot upload assets to an immutable release` and
`paperclip-hermes-kit-v0.7.1.tar.gz` and its checksum can never be attached. Use the next release's
kit, or build the archive from the `v0.7.1` tag with the same `git archive` command.

### Verify a kit archive

You do not need the archive to install the product: the install uses a checkout of the release commit
([first install, step A1](operator/first-install.md#a1-check-out-the-release)). Use these checks when you
download the archive. They need Linux, a current GitHub CLI that is signed in (`gh auth login`), and a clone
of this repository with its tags. Run them in that clone.

1. Download the archive and its checksum, and compare them:

   ```sh
   tag=<release-tag>
   repo=agenticcodingops/software-factory
   kit="paperclip-hermes-kit-$tag.tar.gz"
   gh release download "$tag" --repo "$repo" --pattern "$kit" --pattern "$kit.sha256"
   sha256sum --check --strict "$kit.sha256"
   ```

   Expected: `<file>: OK`. Both files come from the same place, so this finds a damaged download, not a
   replaced archive.

2. Check that GitHub recorded this file in the immutable release
   ([gh release verify-asset](https://cli.github.com/manual/gh_release_verify-asset)):

   ```sh
   gh release verify-asset "$tag" "$kit" --repo "$repo"
   ```

   Expected: `Verification succeeded!`. v0.8.0 is the first immutable release with an archive, so this finds
   nothing for older ones.

3. Check who built it, and from which commit
   ([gh attestation verify](https://cli.github.com/manual/gh_attestation_verify)):

   ```sh
   sha=$(git rev-parse --verify "refs/tags/$tag^{commit}")
   gh attestation verify "$kit" --repo "$repo" \
     --signer-workflow "$repo/.github/workflows/release.yml" \
     --source-ref refs/heads/main --source-digest "${sha:?}" --deny-self-hosted-runners
   ```

   Expected: exit code 0 and, in a terminal, `Verification succeeded!`. The command refuses a changed file,
   another workflow, another branch and another commit. `--repo` alone would accept any workflow of the
   repository. If your clone does not have the tag, `${sha:?}` stops the command: `gh` would accept an empty
   commit and then not check it. The source ref is `refs/heads/main`, because the release workflow runs on
   `main`, not on the tag.

4. Rebuild the content from the release commit, and compare the two hashes:

   ```sh
   gzip -dc "$kit" | sha256sum
   git -C hosting/paperclip-hermes/kit archive --format=tar --prefix=paperclip-hermes-kit/ "$sha" | sha256sum
   ```

   Expected: the same hash twice, and no error message. This compares the tar inside the archive, because
   another version of the compression library can give other compressed bytes for the same content.

If step 3 stops with `expected SourceRepositoryDigest to be <release commit>, got <another commit>`, a later
run finished the draft (see above). Then run step 3 without `--source-digest "${sha:?}"`, and rely on step 4 for
the commit. Do not use the archive if either of them fails.

Steps 3 and 4 work for releases after v0.9.0. v0.9.0 and earlier have no attestation, so step 3 finds none,
and their archives carry the time of the build, so step 4 gives two different hashes.

### Release token and rulesets

Release Please requires an operator-provisioned **machine-user** `RELEASE_PLEASE_TOKEN` with repository contents
and pull-request write access. A machine-user token lets the release PR trigger CI, as required by
the ADR; no release PR is opened with `GITHUB_TOKEN`. Configure this secret before the first main push
that runs Release Please. The workflow fails visibly if it is missing. Never put token values in the repository.

The two rules that fit this repository today are in the next two sections: green checks before a merge, and release tags that
stay in place. The rest of this section is about the stricter, managed payloads.

Review the [ruleset payloads and apply/readback procedure](../hosting/paperclip-hermes/rulesets/README.md).
The files in this repository change no setting. An operator applies them with `sf-bootstrap.sh rulesets --apply`,
or by hand with the commands on that page. Four of the five payloads are committed as `disabled` templates with values
to fill in, for example a repository ID. The bootstrap fills them in and turns them on.
Without a release team (`--release-team <slug>`) it skips the one that protects the release tags, prints `SKIPPED public-release-tags`, and
that payload does not protect the tags. This repository uses the smaller rule in
[Block moving and deleting release tags](#block-moving-and-deleting-release-tags) instead. The one for the instance merge gate pins the commit of a release
that contains [sf-merge-gate.yml](../.github/workflows/sf-merge-gate.yml).

### Require green checks before a merge

Until this rule is on, GitHub lets anyone with write access merge a pull request whose tests failed.
The rule below asks for one thing: the `checks` status from GitHub Actions must be green. It asks for no
human approval, so a person who works alone, or an agent, can still merge.

It is not one of the managed [ruleset payloads](../hosting/paperclip-hermes/rulesets/README.md).
`public-repo.json` there is stricter: it also needs an approving review of a second person, but organization
administrators can bypass both the review and the checks through a pull request. It requires `checks` too. Both rules
can be on together; keep this one if administrators must not merge red tests either.

An administrator of the repository runs this once, in a Linux, macOS or WSL shell:

```bash
gh api --method POST repos/agenticcodingops/software-factory/rulesets --input - --jq '.id' <<'JSON'
{
  "name": "software-factory-checks",
  "target": "branch",
  "enforcement": "active",
  "bypass_actors": [],
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "rules": [
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": false,
        "required_status_checks": [{"context": "checks", "integration_id": 15368}]
      }
    }
  ]
}
JSON
```

It prints the number of the new rule. Put that number in the first line below, and check that this rule is active. The
output must be `checks`; no output means that the rule is not active:

```bash
RULE=<number>
gh api repos/agenticcodingops/software-factory/rules/branches/main \
  --jq ".[] | select(.ruleset_id == $RULE and .type == \"required_status_checks\") | .parameters.required_status_checks[].context"
```

To find the number again later:
`gh api repos/agenticcodingops/software-factory/rulesets --jq '.[] | [.id, .name] | @tsv'`.

Nobody can bypass the rule, administrators included. If it ever blocks a repair, turn it off and on again under
**Settings > Rules > Rulesets > software-factory-checks**, or delete it with the number from the first command:
`gh api --method DELETE repos/agenticcodingops/software-factory/rulesets/<number>`.

The rule does not ask that a branch is up to date with `main` first. Two pull requests that are green alone can
therefore fail together. CI runs again on `main` after each merge and shows that.

### Block moving and deleting release tags

Until this rule is on, anyone who can push to the repository can move or delete a `vX.Y.Z` tag. GitHub itself locks a tag only
when its release is published and immutable. So it does not protect the tag of a draft, a tag without a release, or the tags up
to v0.7.0, whose releases are older than that setting.

The rule below blocks moving and deleting a `v*` tag for everyone, administrators included. It does not block creating one, so
Release Please keeps working with the token that it has now.

It is not the managed payload [`public-release-tags.json`](../hosting/paperclip-hermes/rulesets/README.md). That one also blocks
creating a tag, and lets only a release team and the organization administrators do all three. It needs a team that holds
only the account of the release token. This repository has no such team, so with that payload Release Please could not create its next
tag. The payload stays a disabled template for an organization that has such a team. Both rules can be on together. Then nobody
can move or delete a tag, because this rule has no bypass.

An administrator of the repository runs this once, in a Linux, macOS or WSL shell:

```bash
gh api --method POST repos/agenticcodingops/software-factory/rulesets --input - --jq '.id' <<'JSON'
{
  "name": "software-factory-tags",
  "target": "tag",
  "enforcement": "active",
  "bypass_actors": [],
  "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
  "rules": [{"type": "update"}, {"type": "deletion"}]
}
JSON
```

It prints the number of the new rule. Put that number in the first line below, and read the rule back:

```bash
RULE=<number>
gh api "repos/agenticcodingops/software-factory/rulesets/$RULE" --jq '.enforcement, .conditions.ref_name.include[],
  (.rules | map(.type) | sort | join(" ")), (.bypass_actors // "hidden" | tojson)'
```

The output must be these four lines. The last one is the empty list of accounts that may bypass the rule. If it is `"hidden"`, the
account that you use cannot change the rule, so GitHub does not show it the list:

```text
active
refs/tags/v*
deletion update
[]
```

Do not test the rule on a real tag: if the rule does not work, the test moves or deletes it.

To find the number again later:
`gh api repos/agenticcodingops/software-factory/rulesets --jq '.[] | [.id, .name] | @tsv'`.

**What it does not stop:**

- Someone who can push can still create a new `v*` tag, on any commit. An instance looks at more than the tag: `trust`, the bootstrap
  and `ref-bump-check` accept only a published release.
- An administrator can turn the rule off. The [weekly job](#watch-the-rules) sees that only if the rule is still off when it runs.

**What it blocks for you.** Nothing in this repository moves or deletes a `v*` tag, so no workflow needs an exception (checked
2026-12-28):

- Release Please 17.3.0 only creates the tag, and goes on when the tag exists already. It force-updates only its own branch.
- `release.yml` reads tags, replaces the two files of a draft with `--clobber`, and publishes the draft. No step deletes a
  release or a tag. A draft that a run left behind keeps its tag, and publishing the draft later uses the same tag.
- Renovate and the other workflows write no `v*` tag.

By hand, three things fail while the rule is on: `git push --force` of a `v*` tag, `git push --delete` of one, and
the option `--cleanup-tag` of `gh release delete`. If a new tag is on the wrong commit and its release is still a draft, prefer a new
version. If you must repair the tag, turn the rule off, repair it, and turn the rule on again at once.

To turn it off and on, use **Settings > Rules > Rulesets > software-factory-tags**. To delete it, use the number from the first
command: `gh api --method DELETE repos/agenticcodingops/software-factory/rulesets/<number>`.

### Watch the rules

The **Rules watch** workflow ([rules-watch.yml](../.github/workflows/rules-watch.yml)) reads the live rules every Monday and
compares them with what this repository expects. It changes no rule. You can also start it by hand:
`gh workflow run rules-watch.yml --repo agenticcodingops/software-factory`.

| Expected rule | Where it comes from |
| --- | --- |
| `main` requires the status `checks` from GitHub Actions (app 15368) | [Require green checks before a merge](#require-green-checks-before-a-merge) |
| `main` requires a pull request, and cannot be deleted or force-pushed | The ruleset `Branch Protection`, under **Settings > Rules > Rulesets** |
| `v*` tags cannot be moved or deleted | [Block moving and deleting release tags](#block-moving-and-deleting-release-tags) |

When a rule is missing, the run is red and one issue with the label `ops-alert` opens. It names each missing rule and where to turn it on. Later runs update the same issue, and the next good run closes it. After you turn a rule on, start the
workflow by hand to close the issue at once. **Until an administrator turns the rule for tags on, the job reports it every week.**

An answer of GitHub that is refused, missing or not understood is not a good result. The same issue then says `could not be read`
instead of `not active`, and the run is red. If GitHub also refuses the issue, only the run is red.

**What the job cannot see:**

- Who may bypass a rule. GitHub [shows `bypass_actors` only](https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset) to
  an account that can change the ruleset, and `GITHUB_TOKEN` cannot. So a rule with a new bypass still looks fine. An
  administrator can look. `[]` means nobody, and `"hidden"` means that your account cannot change that rule either:

  ```bash
  for rule in $(gh api repos/agenticcodingops/software-factory/rulesets --jq '.[].id'); do
    gh api "repos/agenticcodingops/software-factory/rulesets/$rule" --jq '[.name, (.bypass_actors // "hidden" | tojson)] | @tsv'
  done
  ```

- A rule that was off between two runs.
- Its own absence. In a public repository, GitHub
  [turns scheduled workflows off](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
  after 60 days without activity. It also runs only in `agenticcodingops/software-factory`: a fork or a copy skips the
  job, and so would this repository after a rename, until the name in the workflow changes.

A tag ruleset counts only when it is active, includes `refs/tags/v*` or all tags, and excludes nothing. The expected rules are in
[ci/rules_watch.py](../ci/rules_watch.py). The workflow is separate from CI, so a missing rule does not block a release.

[All documentation](README.md)
