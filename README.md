# software-factory

Tooling and instructions for AI agents to plan, develop, test and release with extreme quality controls.

The first component under way is an automated, reusable deployment of Paperclip and Hermes to Azure:
Terraform with Azure Verified Modules, GitHub Actions over OIDC, automated upgrades, backups and
subscription moves. See [ADR 0001](docs/adr/0001-azure-deployment.md).

WP1 provides the repository scaffold, CI, release automation and ruleset payloads. The
[Compose kit](hosting/paperclip-hermes/kit/README.md) is already imported. WP5 adds the
[operator bootstrap and acceptance matrix](hosting/paperclip-hermes/bootstrap/README.md).
The instance merge gate and ref-bump checker are implemented. Automated Azure deployment
remains incomplete; live enforcement needs the operator's ruleset apply and the
[merge-gate probes](hosting/paperclip-hermes/rulesets/README.md#instance-merge-gate).

Repository paths follow the ADR: kit, Terraform, tools, bootstrap and rulesets live under
`hosting/paperclip-hermes/`; reusable workflows live directly in `.github/workflows/`.

## Local checks

On Linux amd64, install Python 3.11, Node 24.22.3, Terraform at the version in
[.terraform-version](.terraform-version), ShellCheck, Bats, jq, curl, unzip and Git. Then:

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r ci/requirements.txt
npm ci --ignore-scripts --no-audit --no-fund
bash ci/install-tools.sh /tmp/software-factory-bin
export PATH="/tmp/software-factory-bin:$PATH"
bash ci/check.sh
```

The same entry point runs in CI on every push and PR, including fork PRs, with read-only
repository access and no secrets. It checks line endings and JSON, immutable action refs with
version comments, job permissions, [the deny-list](deny-list/README.md) and its planted-value tests,
the kit's unit tests, actionlint (including both existing Claude workflows), zizmor, gitleaks,
Markdown, every shell script, Bats, Terraform formatting, TFLint, Checkov, the strict Renovate validator,
and the offline Renovate/release-please acceptance fixtures.
Gitleaks excludes downloaded `.terraform`, `.venv` and `node_modules` dependencies through
[.gitleaks.toml](.gitleaks.toml); committed deployment source and fixtures are scanned.
The mention workflow exception is documented in [zizmor.yml](zizmor.yml). The release-notes gate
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
The job summary lists every finding. Critical findings with a fix fail the job;
npm critical advisories also fail when its package-wide fix flag cannot establish
that the individual advisory is unfixable.

The required `checks` status includes the vulnerability result on main pushes,
merge groups, manual dispatches, and pull requests changing a scanned input:
Compose, `Dockerfile.hermes`, files it copies (including directories and globs),
Docker ignore files, Python requirement files, root npm manifests/lockfiles, or
scanner/policy code and their tests and ignores under `ci/`. The stdlib policy
script uses the PR merge tree's diff against the event's base with a two-commit checkout;
it includes deleted files and both sides of renames. Other PRs skip the scan so
an overnight advisory cannot block unrelated work. A weekly Monday 06:17 UTC
scan reports new findings independently of the required status. Repository
checks and the policy job must always pass.

Exceptions live in [ci/vulnerability-ignores.json](ci/vulnerability-ignores.json).
Each entry requires `id`, `scope`, `reason`, `expires` (ISO date) and an HTTPS
`upstream` link. The scope's `target` is the exact image reference, or
`Dockerfile.hermes:<target>`, `ci/requirements.txt`, or `package-lock.json`.
Its `package` is the exact summary package cell, including installed version
and, for language packages, the report's package-file target. This prevents an
exception from covering another image, version or embedded binary. Ignored
findings remain visible as `Ignored until <date>: <reason>`. Expired, malformed,
duplicate or unmatched entries fail the job. Expiry dates are inclusive in UTC;
remove exceptions when upgrading images. The initial upstream exceptions expire
by 2026-12-30 and explain why a fix requires an upstream image rebuild.

To run the scan locally, install that Trivy version, start Docker, install
`ci/requirements-audit.txt` with pip and run `bash ci/check.sh --vulnerabilities`.
Builds scan their own immutable image IDs, so simultaneous local scans do not
share a mutable tag. The default `bash ci/check.sh` also runs the offline scanner
and policy unit tests; those tests use fixture dates and never inspect git history.

WP4 adds the [Terraform modules and three stacks](hosting/paperclip-hermes/terraform/README.md), mock-provider
invariants, policy-lint and plan-guard fixtures. WP7 adds the [Renovate presets and acceptance
proofs](renovate/README.md). For each stack, CI requires a tracked
`.terraform.lock.hcl`, initializes without a backend or lock changes, validates and runs `terraform test`,
then regenerates provider checksums for **linux_amd64 and windows_amd64** and rejects drift.
Root providers and registry modules must use exact version pins; Git modules must pin a full commit.
Reusable modules follow the ADR's bounded provider-range convention. CI inspects every verbose mock
plan for secret resources, private key material and network/storage controls. The
[ref-bump tool](hosting/paperclip-hermes/tools/ref-bump-check.py) verifies instance caller changes.
Without organization required workflows, retain `merge_mode: operator-only`: the operator
merges every caller change. Ops credentials require owner-authorized exact workflow identities; environment-only
federation is unavailable. Live token-exchange and controller acceptance still block deployment release.
The `kit-e2e` workflow exercises container upgrade rollback and cross-version restore.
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
See the [plan guard mutation notes](ci/plan-guard-mutation.md) for the equivalent mutants.

## Releases and protection

Use conventional commits such as `feat(ci): add checks` and `fix(deps): update a provider`.
Release Please starts at `v0.1.0`, maintains a release PR and changelog, and creates `vX.Y.Z` tags
when a release PR merges to `main`. The release workflow attaches a kit tarball and SHA-256 checksum.
Push runs also repair missing archive or checksum assets on the current version's existing release.
To rebuild both assets, dispatch **Release** on `main`, optionally supplying an existing `vX.Y.Z` tag;
the default is the current manifest version. Recovery checks out that tag and replaces both assets
with `--clobber`, without invoking Release Please or requiring its machine-user token.

Release Please requires an operator-provisioned **machine-user** `RELEASE_PLEASE_TOKEN` with repository contents
and pull-request write access. A machine-user token lets the release PR trigger CI, as required by
the ADR; no release PR is opened with `GITHUB_TOKEN`. Configure this secret before the first main push
that runs Release Please. The workflow fails visibly if it is missing. Never put token values in the repository.

Review the [ruleset payloads and apply/readback procedure](hosting/paperclip-hermes/rulesets/README.md).
Only the public payload is ready for operator application. The instance and org templates remain
disabled until the trusted, release-pinned merge gate exists. WP5 supplies
`sf-bootstrap.sh rulesets [--apply]`; WP1 does not modify repository or organization settings.

See [SECURITY.md](SECURITY.md) for private vulnerability reporting and public-tree identifier rules.

Licensed under the MIT License (see `LICENSE`).
