# software-factory

Run AI agents on a server that you control. A person approves each deployment of that server.

It is for people and teams who can look after an Azure subscription and GitHub Enterprise, and who do not want a hosted
service. The agents work on code in one GitHub repository that you choose.

This repository puts two programs from other projects on one Ubuntu server:
[Paperclip](https://github.com/paperclipai/paperclip), which manages coding agents, and
[Hermes](https://github.com/NousResearch/hermes-agent), a separate AI agent. It adds the server setup, private access,
approvals, encrypted backups and the tests.

> [!WARNING]
> **This is a pilot. Do not use it for production, or with data that you cannot lose.** CI starts the containers with test
> settings, and calls no AI provider. The Azure deployment is tested only offline, with mock providers and stubbed cloud
> CLIs. This repository contains no evidence of a live Azure deployment.

## Know the limits first

- **You need GitHub Enterprise.** Your settings are in a private repository, and only with Enterprise can a deployment from a private
  repository wait for your approval.
- **No workflow can restore a backup yet.** A server that you park cannot come back, and a destroy is final.
- The AI providers that you connect receive the prompts of their agents. The contract with each provider decides where the
  prompts are processed and whether they are used for training.
- **A misled agent can send out everything that its container holds,** because outbound traffic to the internet is open. The
  coding agents of Paperclip run in its own container, not in the sandbox. Let the agents work only in one GitHub repository,
  with nothing that you cannot lose.
- This project does not make you compliant with GDPR. You choose the region of the database, the files and the backups. Read
  [Company data and AI providers](docs/site/company-data.md) before company or personal data reaches the agents.

[Limits](docs/site/limits.md) has the full list. The [threat model](docs/threat-model.md) says what is not defended against.

## How it fits together

![A person approves each deployment of the server in GitHub. GitHub Actions then deploys to one Ubuntu server in your Azure subscription. The server runs Paperclip with its PostgreSQL database, and Hermes with a sandbox for its commands. You open Paperclip and Hermes through Tailscale, a private network. The server sends prompts to your AI provider, code changes to one GitHub repository and encrypted backups to your Azure storage. Other traffic to the internet is not blocked. This is a pilot: it has never run on a real Azure server.](docs/images/overview.svg)

[How it works](docs/site/how-it-works.md) has the details.

## What you get

| Part | What it does for you | Status |
| --- | --- | --- |
| Containers | They run Paperclip, its database, Hermes and a separate sandbox for the commands of Hermes. In CI, Hermes starts with fake keys and its sandbox is idle | Implemented |
| Private access | You open the applications through Tailscale. The design has no public inbound port | Pilot |
| Approval | Each deployment of the server waits in GitHub until a person approves it | Pilot |
| Azure sign-in | GitHub Actions uses short-lived tokens (OIDC). The design stores no cloud secret | Pilot |
| Backups | A normal stop of the server first tries to send an encrypted backup to your own Azure storage. Another one runs at night if the server is on then | Implemented. The restore by workflow is switched off |
| Cost checks | By default the server stops every day, and a budget can stop it too | Pilot |

Implemented means that the code is here and CI exercises it. Pilot means tested only offline, never on a real server.
The [status table](#status) lists every part.

## Choose how to host it

The agents always run in containers. You choose who operates the machine that runs them. None of the options is ready for
production.

| Option | Choose it when | What works today |
| --- | --- | --- |
| **A. Azure VM, operated by this project.** Terraform and GitHub Actions create, back up, stop and remove one VM | **The recommended way.** You have Azure and GitHub Enterprise, and you want approvals, scheduled backups and cost checks | Pilot: tested offline only, never run on a real subscription |
| **B. Your own machine, with only the kit.** One dedicated Ubuntu 24.04 machine at home, at a provider or in any cloud | You have such a machine and accept doing upgrades, backups and monitoring by hand | Not supported yet, and planned for later. The kit is Implemented, but the guide, an install on a real machine and a scheduled backup without Azure are missing |
| **C. Managed containers,** such as Azure Container Apps | Your rules forbid virtual machines | Not started, and not planned now. A one-day test comes after option A works |

[ADR 0003](docs/adr/0003-hosting-options.md) has the reasons, the [cost of each option](docs/adr/0003-hosting-options.md#cost)
and [how to sign in to the AI providers](docs/adr/0003-hosting-options.md#ai-sign-in), with a plan or with an API key. No sign-in
has been recorded on a real host yet. Azure is the only cloud with automation today.

## Install it on Azure

You need:

- GitHub Enterprise, with an organisation where you are an owner.
- Azure: a subscription where you have the Owner role. Two are recommended.
- Microsoft Entra ID: the Application Administrator role. You can
  [do without it](docs/operator/first-install.md#install-without-the-budget-webhook), with less protection against costs.
- Tailscale: a network that you administer.
- A second GitHub account for the agents, and an API key if you use Hermes.
- A Linux shell, such as WSL.

The install has these parts. [See all the steps](docs/operator/README.md) has a picture of them.

1. [Choose your budget](docs/operator/cost.md#check-your-budget-before-the-first-month): step A2 asks for these numbers. That page
   also says what Azure charges while the server is off.
2. Set up the accounts and tools in [Prerequisites](docs/operator/first-install.md#prerequisites), which has the exact list.
3. [Get the release](#first-step-get-the-release), below. Write down the SHA, stay in the `software-factory` folder and go on with
   [step A2](docs/operator/first-install.md#a2-create-the-instance-directory).
4. Step A2 ends with a check of your GitHub organisation and Azure subscriptions. It changes nothing, and lists the usual
   problems that would stop an install. It does not look at Tailscale or at your Entra role. It has offline tests only.
5. Do the other steps of [Prepare a first install](docs/operator/first-install.md), then [create the server](docs/operator/first-deploy.md) and
   [prove that it works](docs/operator/live-checks.md).

## First step: get the release

This is step A1 of the install. It downloads the latest release and checks that it is the one that GitHub recorded. It creates nothing in Azure or on
GitHub. Use a Linux shell, such as WSL, with Git and [GitHub CLI](https://cli.github.com/) 2.81 or later, signed in with
`gh auth login`.

```sh
RELEASE="$(gh release view --repo agenticcodingops/software-factory --json tagName --jq .tagName)" &&
git -c advice.detachedHead=false clone --branch "$RELEASE" https://github.com/agenticcodingops/software-factory.git &&
cd software-factory &&
git rev-parse HEAD &&
gh release verify "$RELEASE" --repo agenticcodingops/software-factory
```

**What you see:** a commit SHA, the same SHA again after `sha1:`, and `Release vX.Y.Z verified!` with the number of the release.
The files of the release follow. If the two SHAs differ, or the command fails, stop.

**Next:** read [Security around the agents](docs/threat-model.md) before you go on with step A2.

## Where to go next

| You want to | Read |
| --- | --- |
| Find any page | [Documentation index](docs/README.md) |
| Install it on Azure | [See all the steps](docs/operator/README.md) |
| Fix a problem, or understand a message | [Fix a server problem](docs/operator/troubleshooting.md) |
| See how the parts fit together | [How it works](docs/site/how-it-works.md) |
| See how the server is built | [Paperclip and Hermes Compose kit](hosting/paperclip-hermes/kit/README.md). An install with only the kit is not supported yet |
| Use only the pull request checks, in your own repository | [Which check does what](docs/README.md#use-only-the-checks-for-pull-requests). You do not have to install the product |
| Change this repository | [Contributing](CONTRIBUTING.md) and [local checks](#local-checks) |
| Report a vulnerability | [Security policy](SECURITY.md). Do not open an issue for it |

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
| CI: unit tests, ShellCheck, Bats, actionlint, zizmor, gitleaks, Markdown lint, Terraform validate and test, TFLint, Checkov and vulnerability scans, and a weekly check that the rules for `main` and the release tags are on | Implemented | [.github/workflows/ci.yml](.github/workflows/ci.yml), [.github/workflows/rules-watch.yml](.github/workflows/rules-watch.yml), [ci/check.sh](ci/check.sh), [docs/ci.md](docs/ci.md) |
| Release automation (Release Please, kit tarball, SHA-256 checksum and provenance attestation) | Implemented; see the [releases](https://github.com/agenticcodingops/software-factory/releases). v0.9.0 and earlier cannot complete a first install on Azure | [.github/workflows/release.yml](.github/workflows/release.yml), [CHANGELOG.md](CHANGELOG.md) |
| Deny-list of identifiers that must not appear in the public tree | Implemented | [deny-list/](deny-list/README.md) |
| Risk map: the risk tier of each path, and a checker that classes a change. It reports and blocks no merge | Implemented | [risk-map/](risk-map/README.md), [risk-map.json](risk-map.json) |
| Reusable check `sf-required`: one required status that a skipped or missing job cannot satisfy. Tested by a self-test workflow; this repository still uses its own `checks` status | Implemented | [gates/required/](gates/required/README.md), [.github/workflows/sf-required.yml](.github/workflows/sf-required.yml) |
| Reusable check `test-count-guard`: fails a test suite that ran no tests, too few tests, or skipped a must-run test. Unit-tested here; no other repository has used it yet | Implemented | [docs/test-count-guard.md](docs/test-count-guard.md), [ci/count_tests.py](ci/count_tests.py) |
| Reusable check `sf-red-green`: at least one changed test must fail on the old code, and all must pass on the new code. This repository runs it on its own pull requests as advice; it blocks no merge | Implemented | [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md#red-then-green), [.github/workflows/sf-red-green.yml](.github/workflows/sf-red-green.yml) |
| Reusable check `sf-diff-mutation`: measures how well the tests check changed Python, JavaScript and TypeScript code. Tested by a self-test workflow; this repository does not run it on its own changes yet | Implemented | [ci/diff-mutation.md](ci/diff-mutation.md), [.github/workflows/sf-diff-mutation.yml](.github/workflows/sf-diff-mutation.yml) |
| Reusable workflow `sf-post-deploy`: checks a deployment, rolls it back once when the check fails, and opens an alert. Tested by a self-test workflow with a planted broken deployment; no real deployment has used it yet | Implemented | [docs/post-deploy.md](docs/post-deploy.md), [.github/workflows/sf-post-deploy.yml](.github/workflows/sf-post-deploy.yml) |
| Consumer template: one caller workflow, risk maps and a ruleset that connect these checks to another repository. Tested offline; no other repository has used it yet | Implemented | [templates/consumer/](templates/consumer/README.md) |
| Gate result: a file with the verdict, the risk tier and the test totals for each tested commit of this repository. No merge rule needs it yet | Implemented | [docs/gate-result.md](docs/gate-result.md) |
| Renovate presets and the upstream release-notes gate | Implemented | [renovate/](renovate/README.md), [.github/workflows/release-notes-gate.yml](.github/workflows/release-notes-gate.yml) |
| Terraform modules (using Azure Verified Modules) and the `trust`, `host` and `tailnet` stacks | Pilot: mock-provider tests only, never applied from this repository | [hosting/paperclip-hermes/terraform/](hosting/paperclip-hermes/terraform/README.md) |
| Operator bootstrap and OIDC probe | Pilot: Bats tests with fail-closed cloud CLI stubs | [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md) |
| Reusable ops workflows (`ph-plan`, `ph-ops`, `ph-power`, `ph-backup-verify`, `ph-cost-guard`, `ph-host-monitor`, `ph-tailnet-import`) and the instance merge gate | Pilot: unit-tested; live token-exchange and controller acceptance outstanding | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Ruleset payloads, which the bootstrap applies to an instance | Pilot: tested against a fake GitHub; committing a payload changes no setting. A person who works alone can opt in to merging their own pull requests | [hosting/paperclip-hermes/rulesets/](hosting/paperclip-hermes/rulesets/README.md) |
| Private instance repository template | Pilot: ten thin callers, `AGENTS.md`, JSON Schemas for the settings, `renovate.json` and an optional bot-review workflow; bootstrap writes the verified release into the callers; no live instance has run them | [templates/instance/](templates/instance/README.md) |
| Deployment workflows `ph-deploy`, `ph-selftest` and `ph-rotate-age` | Pilot: unit-tested offline against a fake Azure and GitHub. A first install takes two approved runs, with a planned stop between them for the secrets that you enter on the host. The [live checks](docs/operator/live-checks.md) are outstanding | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Day-2 workflows `ph-restore` and `ph-teardown` | Pilot: unit-tested offline against a fake Azure and GitHub. A teardown removes the host; you delete its tailnet device by hand ([#125](https://github.com/agenticcodingops/software-factory/issues/125)). The restore of a backup is switched off and stops with a named refusal ([#123](https://github.com/agenticcodingops/software-factory/issues/123), [#124](https://github.com/agenticcodingops/software-factory/issues/124)), so a parked host cannot be brought back yet | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/tools/](hosting/paperclip-hermes/tools/README.md) |
| Vault move `ph-vault-move` and the bootstrap's vault-move phases | Pilot: unit-tested offline against a fake Azure and GitHub; moves within one Entra tenant only. A move cannot finish yet: its verify job stops with a named refusal while the restore step is switched off ([#123](https://github.com/agenticcodingops/software-factory/issues/123)) | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md) |
| Day-2 workflow `ph-move` and the bootstrap's config-only drill targets | Pilot: unit-tested offline against a fake Azure, GitHub and Tailscale. Switched off: a drill and a real move both stop with a named refusal at their first phase ([#139](https://github.com/agenticcodingops/software-factory/issues/139)) | [.github/workflows/](.github/workflows/), [hosting/paperclip-hermes/bootstrap/](hosting/paperclip-hermes/bootstrap/README.md#moving-a-target) |
| A supported install of the kit on your own machine, without Azure (option B) | Proposed: planned for later. The kit exists, but the guide, an install on a real machine and a scheduled backup without Azure are missing | [ADR 0003](docs/adr/0003-hosting-options.md) |
| Components other than the Paperclip and Hermes deployment | Not started | none |

The words "alpha" and "beta" are not statuses in this table. The kit and its CI are Implemented. The Azure deployment is Pilot: the code is here and is tested offline, and this repository has no evidence of a live Azure deployment.

## Design of the Azure deployment

[ADR 0001](docs/adr/0001-azure-deployment.md) (status: Proposed, until a real deployment exists) sets out an automated, reusable
Azure deployment. An adopter connects GitHub to an Azure subscription, sets it up by running one bootstrap
script in several steps, then runs workflows. The design uses Terraform with Azure Verified Modules and GitHub Actions
over OIDC, with no stored cloud secrets. It also covers automated upgrades, backups, credential
rotation, cost guards and subscription moves. The table above shows which parts have code. No part
of that deployment has been run against a live subscription from this repository.

[ADR 0002](docs/adr/0002-change-risk-tiers.md) (status: Accepted) sets out change risk tiers and the test evidence each tier needs. Its checks are only partly built; the ADR lists [what exists here](docs/adr/0002-change-risk-tiers.md#adoption-in-this-repository).

## Local checks

The [gate result](docs/gate-result.md) records the evidence for each tested head.

CI runs `bash ci/check.sh` on every pull request and push to `main`, with read-only repository access and
no secrets. You can run the same entry point locally.
The kit unit tests need Docker Compose v2.33.1 or later to render the profile matrix (no daemon needed). For prerequisites, the vulnerability scan, mutation
testing and exceptions, see [CI, local checks and releases](docs/ci.md#local-checks).
Other repositories can call the check [Measure the tests of a change](ci/diff-mutation.md).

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
