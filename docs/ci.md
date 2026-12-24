# CI, local checks and releases

This page holds the detail that used to sit in the root [README](../README.md). The text is
unchanged apart from relative links and one corrected exception expiry date. The README keeps a short summary and links here.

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
`gh workflow run ci.yml --ref <branch>`. It checks line endings and JSON, immutable action refs with
version comments, job permissions, [the deny-list](../deny-list/README.md) and its planted-value tests,
the kit's unit tests, actionlint (including both existing Claude workflows), zizmor, gitleaks,
Markdown, every shell script, Bats, Terraform formatting, TFLint, Checkov, the strict Renovate validator,
and the offline Renovate/release-please acceptance fixtures.
CI splits this run into two parallel jobs so neither nears its 45-minute timeout:
`Repository checks` runs `bash ci/check.sh --repository` (everything except the bootstrap Bats
suite) and `Bootstrap tests` runs `bash ci/check.sh --bootstrap-tests`. The required `checks`
aggregate fails unless both pass. With no argument, `ci/check.sh` runs both, as above.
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
`npm audit --omit=dev`. Trivy 0.76.2 scans every image digest in the kit's Compose
file and every Compose build target in `Dockerfile.hermes`, including `runtime`
and `sandbox`. Only `linux/amd64` is scanned: the kit's Azure host and CI runner
use that architecture, and other architectures can contain different packages.
The job summary lists every finding, and the step log names each one that fails the job. Critical findings with a fix fail the job;
npm critical advisories also fail when its package-wide fix flag cannot establish
that the individual advisory is unfixable.

The required `checks` status includes the vulnerability result on main pushes,
merge groups, manual dispatches, and pull requests changing a scanned input:
Compose, `Dockerfile.hermes`, files it copies (including directories and globs),
Docker ignore files, Python requirement files, root npm manifests/lockfiles, or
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
`Dockerfile.hermes:<target>`, `ci/requirements.txt`, or `package-lock.json`.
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

WP4 adds the [Terraform modules and three stacks](../hosting/paperclip-hermes/terraform/README.md), mock-provider
invariants, policy-lint and plan-guard fixtures. WP7 adds the [Renovate presets and acceptance
proofs](../renovate/README.md). For each stack, CI requires a tracked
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
weekly scheduled CI run runs it too.
Azure and GitHub settings checks require later packages and operator infrastructure.
Install Docker Compose v2.33.1 or later for the unit-test profile matrix (no daemon needed).
The kit unit tests use sudo when needed to exercise root-only ownership protections.
WP5 Bats tests replace every cloud CLI with a fail-closed local stub and exercise reviewer gates,
observed OIDC claims, custody, migration, secret handling and temporary-role cleanup.

The **Guard mutation testing** workflow runs weekly and on manual dispatch. To reproduce its
plan guard score locally with Python 3.11, install `ci/requirements-mutation.txt` in a virtual
environment and run `bash ci/check.sh --mutation`. The mutation run uses the plan guard unit
and regression tests under `hosting/paperclip-hermes/tools/tests` in an isolated directory.
The score counts killed mutants against all generated mutants, including equivalent survivors.
See the [plan guard mutation notes](../ci/plan-guard-mutation.md) for the equivalent mutants.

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
green, then run `gh workflow run release.yml -f tag=<tag>`. The gate refuses a draft whose commit is
from before `kit-e2e` was part of CI. Re-running CI cannot help there: cut a new release.

The workflow has three jobs, so the job that can publish never runs code from the archive:

1. `release` checks out the tag, builds the kit tarball and its SHA-256 checksum file, and uploads both to
   the draft. The tarball carries the commit's own time, so anyone can rebuild its contents byte for byte.
   The job downloads both again and compares the archive with the tagged commit.
2. `test-archive` has a read-only token, which cannot read a draft. It rebuilds the archive from the same
   commit, requires the digest of the uploaded one, unpacks it and runs the kit's tests from it. Two tests
   that read the repository around the kit are left out; the job summary names them.
3. `publish` runs the CI gate again, because a newer CI run may have failed since. It reads the draft by id
   and requires both assets with the GitHub `sha256:` digests of the files that were built. The tag on GitHub
   and the draft's target must still name the tested commit; Release Please sets the target. Only then does it
   publish the draft, by its id.

It reads the release and the tag back again to confirm that the release is
published, is not a prerelease, still carries both assets, and that the tag still names that commit.
It does this even when the publish request reports an error, because GitHub may have applied it.
A failure before publishing leaves an unpublished draft, which consumers cannot see: bootstrap,
`trust` and `ref-bump-check` accept only a published, non-draft, non-prerelease `vX.Y.Z` release.

One gap remains: someone who can push tags could move the tag in the moment between the last check
and publishing. The workflow then fails, but the release is already public, so do not use it until
you have checked the tag. Only a tag ruleset on `v*` prevents this. The repository has a
[template for it](../hosting/paperclip-hermes/rulesets/README.md), `public-release-tags.json`. The
release workflow does not create or check that ruleset; an administrator applies it.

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

Release Please requires an operator-provisioned **machine-user** `RELEASE_PLEASE_TOKEN` with repository contents
and pull-request write access. A machine-user token lets the release PR trigger CI, as required by
the ADR; no release PR is opened with `GITHUB_TOKEN`. Configure this secret before the first main push
that runs Release Please. The workflow fails visibly if it is missing. Never put token values in the repository.

Review the [ruleset payloads and apply/readback procedure](../hosting/paperclip-hermes/rulesets/README.md).
Only the public payload is ready for operator application. The instance and org templates remain
disabled until the trusted, release-pinned merge gate exists. WP5 supplies
`sf-bootstrap.sh rulesets [--apply]`; WP1 does not modify repository or organization settings.
