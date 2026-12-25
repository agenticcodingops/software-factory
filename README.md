# software-factory

This repository holds tooling and instructions for running Paperclip (an agent control plane) and
Hermes (an agent gateway) with strict quality and security controls. Today it contains a hardened
Docker Compose kit for one Ubuntu host. Its CI runs the kit's unit tests and a container end-to-end
test. Alongside it are Terraform modules, an operator bootstrap and GitHub Actions workflows for a
proposed Azure deployment. That Azure code is tested only offline, with mock providers and stubbed
cloud CLIs, and this repository contains no evidence of a live Azure deployment.

**Start here:** [Paperclip and Hermes Compose kit](hosting/paperclip-hermes/kit/README.md).

**First Azure install:** [step-by-step operator guide with live checks](docs/operator/first-install.md).

## Status

Status of this tree. [version.txt](version.txt) is `0.9.0`, and the changelog's latest release is 0.9.0 on 2026-12-23. Commits after that release are already on `main` and are included below. The four labels mean:

- **Implemented**: the code is in this repository, and CI exercises it.
- **Pilot**: the code is in this repository and is tested only offline. The live acceptance it needs is outstanding.
- **Proposed**: designed in [ADR 0001](docs/adr/0001-azure-deployment.md), with no code yet.
- **Not started**: neither designed nor built.

| Component | Status | Path |
| --- | --- | --- |
| Compose kit: Paperclip, PostgreSQL, Hermes, Caddy and an isolated tool sandbox, with Tailscale-only ingress, metadata-service firewalling, encrypted backups to Azure Blob and fenced restore | Implemented | [hosting/paperclip-hermes/kit/](hosting/paperclip-hermes/kit/README.md) |
| Kit end-to-end test (container upgrade rollback and cross-version restore) | Implemented | [.github/workflows/ci.yml](.github/workflows/ci.yml) (`kit-e2e` job), [ci/kit-e2e.sh](ci/kit-e2e.sh) |
| CI: unit tests, ShellCheck, Bats, actionlint, zizmor, gitleaks, Markdown lint, Terraform validate and test, TFLint, Checkov and vulnerability scans | Implemented | [.github/workflows/ci.yml](.github/workflows/ci.yml), [ci/check.sh](ci/check.sh), [docs/ci.md](docs/ci.md) |
| Release automation (Release Please, kit tarball, SHA-256 checksum and provenance attestation) | Implemented; v0.1.0 published | [.github/workflows/release.yml](.github/workflows/release.yml), [CHANGELOG.md](CHANGELOG.md) |
| Deny-list of identifiers that must not appear in the public tree | Implemented | [deny-list/](deny-list/README.md) |
| Risk map: the risk tier of each path, and a checker that classes a change. It reports and blocks no merge | Implemented | [risk-map/](risk-map/README.md), [risk-map.json](risk-map.json) |
| Reusable check `sf-required`: one required status that a skipped or missing job cannot satisfy. Tested by a self-test workflow; this repository still uses its own `checks` status | Implemented | [gates/required/](gates/required/README.md), [.github/workflows/sf-required.yml](.github/workflows/sf-required.yml) |
| Renovate presets and the upstream release-notes gate | Implemented | [renovate/](renovate/README.md), [.github/workflows/release-notes-gate.yml](.github/workflows/release-notes-gate.yml) |
| Terraform modules (using Azure Verified Modules) and the `trust`, `host` and `tailnet` stacks | Pilot: mock-provider tests only, never applied from this repository | [hosting/paperclip-hermes/terraform/](hosting/paperclip-hermes/terraform/README.md) |
| Operator bootstrap and OIDC probe | Pilot: Bats tests with fail-closed cloud CLI stubs | [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md) |
| Reusable ops workflows (`ph-plan`, `ph-ops`, `ph-power`, `ph-backup-verify`, `ph-cost-guard`, `ph-host-monitor`, `ph-tailnet-import`) and the instance merge gate | Pilot: unit-tested; live token-exchange and controller acceptance outstanding | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Ruleset payloads | Pilot: the public payload is ready to apply; the others are disabled templates | [hosting/paperclip-hermes/rulesets/](hosting/paperclip-hermes/rulesets/README.md) |
| Private instance repository template | Pilot: ten thin callers, renovate.json and an optional bot-review workflow; bootstrap substitutes the verified release; offline caller-fixture dry run only | [templates/instance/](templates/instance/README.md) |
| Deployment workflows `ph-deploy`, `ph-selftest` and `ph-rotate-age` | Pilot: unit-tested offline against a fake Azure and GitHub; a first install joins the tailnet through the host's policy receipt, and `finalize_handoff` removes the recovery tags and completes the upgrade journal (issue #83 P-E, P-F, P-L); the live probes of the tag removal and the tailnet policy readback are outstanding | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Day-2 workflows `ph-restore` and `ph-teardown` | Pilot: unit-tested offline against a fake Azure and GitHub; a rebuild rejoins the tailnet through the host's policy receipt; a restore still stops with a named refusal: the staged fetch, the re-authorization of a restored VM and the recorded tailnet device delete of issue #83 are implemented but disabled until their operator steps | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Vault move `ph-vault-move` and the bootstrap's vault-move phases | Pilot: unit-tested offline against a fake Azure and GitHub; moves within one Entra tenant only; the verify job stops with a named refusal while issue #83's staged fetch is disabled (implemented, waiting on its operator step) | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md) |
| Day-2 workflow `ph-move` and the bootstrap's config-only drill targets | Pilot: unit-tested offline against a fake Azure, GitHub and Tailscale; a drill and a real move both stop with named refusals: the kit's join receipt and journal completion exist, but the move is not wired to them while its flags stay off (issues #97, #98, #99), so the drill stops at prepare's join-receipt and restore's staged-fetch refusals, and a real move also needs a Tailscale device helper and a node rename | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md#moving-a-target) |
| Components other than the Paperclip and Hermes deployment | Not started | — |

The words "alpha" and "beta" are not statuses in this table. The kit and its CI are Implemented. The Azure deployment is Pilot: the code is here and is tested offline, and this repository has no evidence of a live Azure deployment. Site claims for that table are in [docs/site/facts.md](docs/site/facts.md).

## Roadmap (proposed, not implemented)

[ADR 0001](docs/adr/0001-azure-deployment.md) (status: Proposed) sets out an automated, reusable
Azure deployment. An adopter connects GitHub to an Azure subscription, runs one bootstrap script
once, then runs workflows. The design uses Terraform with Azure Verified Modules and GitHub Actions
over OIDC, with no stored cloud secrets. It also covers automated upgrades, backups, credential
rotation, cost guards and subscription moves. The table above shows which parts have code. No part
of that deployment has been run against a live subscription from this repository.

[ADR 0002](docs/adr/0002-change-risk-tiers.md) (status: Accepted) sets out change risk tiers and the test evidence each tier needs. Its checks are only partly built; the ADR lists [what exists here](docs/adr/0002-change-risk-tiers.md#adoption-in-this-repository).

## Local checks

CI runs `bash ci/check.sh` on every pull request and push to `main`, with read-only repository access and
no secrets. You can run the same entry point locally.
The kit unit tests need Docker Compose v2.33.1 or later to render the profile matrix (no daemon needed). For prerequisites, the vulnerability scan, mutation
testing and exceptions, see [CI, local checks and releases](docs/ci.md#local-checks).

## Releases and protection

Releases use conventional commits and Release Please. Each `vX.Y.Z` release carries a kit tarball and
its SHA-256 checksum, attached while the release is a draft and before it is published as an immutable
release; v0.7.1 is the one exception and has no kit asset. Releases after v0.9.0 also have a signed build
provenance attestation: see [Verify a kit archive](docs/ci.md#verify-a-kit-archive). For the token, recovery and ruleset details, see
[CI, local checks and releases](docs/ci.md#releases-and-protection).

See [SECURITY.md](SECURITY.md) for private vulnerability reporting and public-tree identifier rules,
and [PROVENANCE.md](PROVENANCE.md) for where the code came from.

Licensed under the MIT License (see [LICENSE](LICENSE)).
