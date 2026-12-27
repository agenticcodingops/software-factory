# software-factory

Software Factory is infrastructure to run, operate and govern AI agents in an environment that you control. The aim is
that you decide who can reach the agents, which credentials they hold, which changes need an approval, and where the
data and the backups are stored. The AI providers that you connect still receive the prompts of their agents. It is for
people and teams who can look after a Linux server, or an Azure subscription with GitHub Enterprise, and who do not
want to use a hosted service for this. It is a pilot: do not use it for production yet.

This repository holds tooling and instructions for running Paperclip (an agent control plane) and
Hermes (an agent gateway) with strict quality and security controls. Today it contains a hardened
Docker Compose kit for one Ubuntu host. Its CI runs the kit's unit tests and a container end-to-end
test. Alongside it are Terraform modules, an operator bootstrap and GitHub Actions workflows for an
Azure deployment. That Azure code is tested only offline, with mock providers and stubbed
cloud CLIs, and this repository contains no evidence of a live Azure deployment.

**What you need** to install it on Azure: an organization on GitHub Enterprise where you are an owner (your settings are in a private repository, and with a smaller
plan GitHub does not make a deployment from a private repository wait for an approval),
an Azure subscription where you have the Owner role (two are recommended), the Application Administrator role
in Microsoft Entra ID (after v0.11.0 you can [do without it](docs/operator/first-install.md#install-without-the-budget-webhook),
with less protection against costs), a Tailscale network that you administer, a second GitHub account for the agents, and a Linux
shell such as WSL. Hermes also needs an API key. The exact list is in
[Prerequisites](docs/operator/first-install.md#prerequisites).

**Start here:** [Paperclip and Hermes Compose kit](hosting/paperclip-hermes/kit/README.md).

**First Azure install:** [step-by-step operator guide with live checks](docs/operator/first-install.md). It needs a release
later than v0.9.0. Read the [limits](docs/site/limits.md) first.

## Choose how to host it

The agents always run in containers. You choose who operates the machine that runs them. None of the options is ready for
production.

| Option | Choose it when | Cost of the host | What works today |
| --- | --- | --- | --- |
| **A. Azure VM, operated by this project.** Terraform and GitHub Actions create, back up, stop and remove one VM | **The recommended way.** You have Azure and GitHub Enterprise, and you want approvals, scheduled backups and cost checks | About £40 a month at 8 hours a day, plus GitHub Enterprise at $21 a user | Pilot: tested offline only, never run on a real subscription |
| **B. Your own machine, with only the kit.** One dedicated Ubuntu 24.04 machine at home, at a provider or in any cloud | You have such a machine and accept doing upgrades, backups and monitoring by hand | What your machine costs | Not supported yet, and planned for later. The kit is Implemented, but the guide, the test of the installer and a scheduled backup without Azure are missing |
| **C. Managed containers,** such as Azure Container Apps | Your rules forbid virtual machines | About 3 to 4 times option A while the applications run | Not started, and not planned now. A one-day test comes after option A works |

The cost is our calculation from list prices for both applications in UK South, read on 2026-12-25. It is not a bill.

**Pay for the AI with a plan or with an API key.** This choice does not depend on the host:

- **Heavy coding work:** Codex in Paperclip, on your own ChatGPT plan. OpenAI documents this for trusted private automation, one run at a time and not on public repositories. It still prefers an API key for automation.
- **Claude Code in Paperclip:** on your own Claude plan, only for runs that you start and watch. For work without a person, use an API key or Anthropic's own scheduled tasks. In the UK, the EEA and Switzerland, Claude Pro, Max and Ultra are not for business use: take Claude Team, Claude Enterprise or an API key.
- **Hermes:** an OpenAI API key. ChatGPT Pro and Business include a monthly API credit that can pay for it. After v0.10.1, also Azure OpenAI or an Anthropic API key, which the monthly API credit of a Claude plan can pay for. Both have offline tests only. Heavy work through Codex on a ChatGPT plan is decided, not built. We found no way that Anthropic allows for a Claude plan in Hermes.
- One plan serves one person. No sign-in has been recorded on a real host yet.

**Company data:** you choose the region of the database, the files and the backups. The contract with the AI provider decides
where the prompts are processed and whether they are used for training. This project does not make you compliant with GDPR.
[Company data and AI providers](docs/site/company-data.md) compares the providers and lists the weak points and your own tasks.

[ADR 0003](docs/adr/0003-hosting-options.md) has the recommendation, the calculations, the terms with their sources, and what
is decided and what is only proposed. Azure is the only cloud with automation today. There is no date for AWS.

## Status

Status of this tree, including commits after the last release. [version.txt](version.txt) names the last release, and the [changelog](CHANGELOG.md) says what is in it. The four labels mean:

- **Implemented**: the code is in this repository, and CI exercises it.
- **Pilot**: the code is in this repository and is tested only offline. It has never run on a real server, and the live acceptance it needs is outstanding.
- **Proposed**: designed in an ADR, such as [ADR 0001](docs/adr/0001-azure-deployment.md), and not built, or not complete, yet.
- **Not started**: neither designed nor built.

| Component | Status | Path |
| --- | --- | --- |
| Compose kit: Paperclip, PostgreSQL, Hermes, Caddy and an isolated tool sandbox, with Tailscale-only ingress, metadata-service firewalling, encrypted backups to Azure Blob and fenced restore | Implemented | [hosting/paperclip-hermes/kit/](hosting/paperclip-hermes/kit/README.md) |
| Kit end-to-end test (container upgrade rollback and cross-version restore), and a weekly soak run of the nightly backup | Implemented | [.github/workflows/ci.yml](.github/workflows/ci.yml) (`kit-e2e` job), [.github/workflows/kit-soak.yml](.github/workflows/kit-soak.yml), [ci/kit-e2e.sh](ci/kit-e2e.sh) |
| CI: unit tests, ShellCheck, Bats, actionlint, zizmor, gitleaks, Markdown lint, Terraform validate and test, TFLint, Checkov and vulnerability scans | Implemented | [.github/workflows/ci.yml](.github/workflows/ci.yml), [ci/check.sh](ci/check.sh), [docs/ci.md](docs/ci.md) |
| Release automation (Release Please, kit tarball, SHA-256 checksum and provenance attestation) | Implemented; see the [releases](https://github.com/agenticcodingops/software-factory/releases). v0.9.0 and earlier cannot complete a first install on Azure | [.github/workflows/release.yml](.github/workflows/release.yml), [CHANGELOG.md](CHANGELOG.md) |
| Deny-list of identifiers that must not appear in the public tree | Implemented | [deny-list/](deny-list/README.md) |
| Risk map: the risk tier of each path, and a checker that classes a change. It reports and blocks no merge | Implemented | [risk-map/](risk-map/README.md), [risk-map.json](risk-map.json) |
| Reusable check `sf-required`: one required status that a skipped or missing job cannot satisfy. Tested by a self-test workflow; this repository still uses its own `checks` status | Implemented | [gates/required/](gates/required/README.md), [.github/workflows/sf-required.yml](.github/workflows/sf-required.yml) |
| Reusable check `test-count-guard`: fails a test suite that ran no tests, too few tests, or skipped a must-run test. Unit-tested here; no other repository has used it yet | Implemented | [docs/test-count-guard.md](docs/test-count-guard.md), [ci/count_tests.py](ci/count_tests.py) |
| Renovate presets and the upstream release-notes gate | Implemented | [renovate/](renovate/README.md), [.github/workflows/release-notes-gate.yml](.github/workflows/release-notes-gate.yml) |
| Terraform modules (using Azure Verified Modules) and the `trust`, `host` and `tailnet` stacks | Pilot: mock-provider tests only, never applied from this repository | [hosting/paperclip-hermes/terraform/](hosting/paperclip-hermes/terraform/README.md) |
| Operator bootstrap and OIDC probe | Pilot: Bats tests with fail-closed cloud CLI stubs | [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md) |
| Reusable ops workflows (`ph-plan`, `ph-ops`, `ph-power`, `ph-backup-verify`, `ph-cost-guard`, `ph-host-monitor`, `ph-tailnet-import`) and the instance merge gate | Pilot: unit-tested; live token-exchange and controller acceptance outstanding | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Ruleset payloads, which the bootstrap applies to an instance | Pilot: tested against a fake GitHub; committing a payload changes no setting. A person who works alone can opt in to merging their own pull requests | [hosting/paperclip-hermes/rulesets/](hosting/paperclip-hermes/rulesets/README.md) |
| Private instance repository template | Pilot: ten thin callers, `AGENTS.md`, JSON Schemas for the settings, `renovate.json` and an optional bot-review workflow; bootstrap writes the verified release into the callers; no live instance has run them | [templates/instance/](templates/instance/README.md) |
| Deployment workflows `ph-deploy`, `ph-selftest` and `ph-rotate-age` | Pilot: unit-tested offline against a fake Azure and GitHub. A first install takes two approved runs, with a planned stop between them for the secrets that you enter on the host. The [live checks](docs/operator/live-checks.md) are outstanding | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Day-2 workflows `ph-restore` and `ph-teardown` | Pilot: unit-tested offline against a fake Azure and GitHub. A teardown removes the host; you delete its tailnet device by hand ([#125](https://github.com/agenticcodingops/software-factory/issues/125)). The restore of a backup is switched off and stops with a named refusal ([#123](https://github.com/agenticcodingops/software-factory/issues/123), [#124](https://github.com/agenticcodingops/software-factory/issues/124)), so a parked host cannot be brought back yet | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Vault move `ph-vault-move` and the bootstrap's vault-move phases | Pilot: unit-tested offline against a fake Azure and GitHub; moves within one Entra tenant only. A move cannot finish yet: its verify job stops with a named refusal while the restore step is switched off ([#123](https://github.com/agenticcodingops/software-factory/issues/123)) | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md) |
| Day-2 workflow `ph-move` and the bootstrap's config-only drill targets | Pilot: unit-tested offline against a fake Azure, GitHub and Tailscale. Switched off: a drill and a real move both stop with a named refusal at their first phase ([#97](https://github.com/agenticcodingops/software-factory/issues/97), [#139](https://github.com/agenticcodingops/software-factory/issues/139)) | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md#moving-a-target) |
| A supported install of the kit on your own machine, without Azure (option B) | Proposed: planned for later. The kit exists, but the guide, the test of the installer and a scheduled backup without Azure are missing | [ADR 0003](docs/adr/0003-hosting-options.md) |
| Components other than the Paperclip and Hermes deployment | Not started | none |

The words "alpha" and "beta" are not statuses in this table. The kit and its CI are Implemented. The Azure deployment is Pilot: the code is here and is tested offline, and this repository has no evidence of a live Azure deployment. Site claims for that table are in [docs/site/facts.md](docs/site/facts.md).

## Design of the Azure deployment

[ADR 0001](docs/adr/0001-azure-deployment.md) (status: Proposed, until a real deployment exists) sets out an automated, reusable
Azure deployment. An adopter connects GitHub to an Azure subscription, sets it up by running one bootstrap
script in several steps, then runs workflows. The design uses Terraform with Azure Verified Modules and GitHub Actions
over OIDC, with no stored cloud secrets. It also covers automated upgrades, backups, credential
rotation, cost guards and subscription moves. The table above shows which parts have code. No part
of that deployment has been run against a live subscription from this repository.

[ADR 0002](docs/adr/0002-change-risk-tiers.md) (status: Accepted) sets out change risk tiers and the test evidence each tier needs. Its checks are only partly built; the ADR lists [what exists here](docs/adr/0002-change-risk-tiers.md#adoption-in-this-repository).

## Local checks

CI runs `bash ci/check.sh` on every pull request and push to `main`, with read-only repository access and
no secrets. You can run the same entry point locally.
The kit unit tests need Docker Compose v2.33.1 or later to render the profile matrix (no daemon needed). For prerequisites, the vulnerability scan, mutation
testing and exceptions, see [CI, local checks and releases](docs/ci.md#local-checks).
Other repositories can call the [diff mutation gate](ci/diff-mutation.md), which checks how well the tests of a pull request cover its changed code.

## Releases and protection

Releases use conventional commits and Release Please. Each `vX.Y.Z` release carries a kit tarball and
its SHA-256 checksum, attached while the release is a draft and before it is published as an immutable
release; v0.7.1 is the one exception and has no kit asset. Releases after v0.9.0 also have a signed build
provenance attestation: see [Verify a kit archive](docs/ci.md#verify-a-kit-archive). For the token, recovery and ruleset details, see
[CI, local checks and releases](docs/ci.md#releases-and-protection).

To report a problem or suggest a change, read [CONTRIBUTING.md](CONTRIBUTING.md) first: a pull request needs an agreed issue.
The [code of conduct](CODE_OF_CONDUCT.md) applies to everyone who takes part.

See [SECURITY.md](SECURITY.md) for private vulnerability reporting and public-tree identifier rules,
and [PROVENANCE.md](PROVENANCE.md) for where the code came from.

Licensed under the MIT License (see [LICENSE](LICENSE)).
