# software-factory

Tooling and instructions for AI agents to plan, develop, test and release with extreme quality controls.

The first component under way is an automated, reusable deployment of Paperclip and Hermes to Azure:
Terraform with Azure Verified Modules, GitHub Actions over OIDC, automated upgrades, backups and
subscription moves. See [ADR 0001](docs/adr/0001-azure-deployment.md).

WP1 provides the repository scaffold, CI, release automation and ruleset payloads. The
[Compose kit](hosting/paperclip-hermes/kit/README.md) is already imported. WP5 adds the
[operator bootstrap and acceptance matrix](hosting/paperclip-hermes/bootstrap/README.md).
Automated Azure deployment and the instance merge gate remain future work; this scaffold is not deployable.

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

WP4 adds the [Terraform modules and three stacks](hosting/paperclip-hermes/terraform/README.md), mock-provider
invariants, policy-lint and plan-guard fixtures. WP7 adds the [Renovate presets and acceptance
proofs](renovate/README.md). For each stack, CI requires a tracked
`.terraform.lock.hcl`, initializes without a backend or lock changes, validates and runs `terraform test`,
then regenerates provider checksums for **linux_amd64 and windows_amd64** and rejects drift.
Root providers and registry modules must use exact version pins; Git modules must pin a full commit.
Reusable modules follow the ADR's bounded provider-range convention. CI inspects every verbose mock
plan for secret resources, private key material and network/storage controls. The ref-bump tool remains
future work. Ops credentials require owner-authorized exact workflow identities; environment-only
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
