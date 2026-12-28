# Documentation

This page lists every page of the documentation. The first part is for people who evaluate, install or run the
product. The second part is for people who change this repository.

**This is a pilot.** No live install on Azure is recorded, so the guides come from the code and its offline tests. The
[status table](../README.md#status) says what works today.

## For users

### Decide if it fits

| You want to know | Read |
| --- | --- |
| What it is, and what you need for it | [README](../README.md) |
| Which problem it solves, and for whom | [Overview](site/overview.md) |
| What it does not do yet, and which risks stay | [Limits](site/limits.md) |
| What it costs in Azure | [Choose your budget](operator/cost.md) |
| Who can see your data, and which AI provider allows what | [Company data and AI providers](site/company-data.md) |
| How the parts work together, and where a person must approve | [How it works](site/how-it-works.md) |
| What it protects against, and what not | [Security around the agents](threat-model.md) |
| What was tested, with dates and links | [Evidence](site/evidence.md) |

### Install it

Start with [First step: get the release](../README.md#first-step-get-the-release) in the README. Then use these pages in this order:

1. [Choose your budget](operator/cost.md): the preparation asks for these numbers
2. [Prepare a first install](operator/first-install.md): accounts, tools, and the setup of GitHub, Azure and Tailscale
3. [Create the server](operator/first-deploy.md), and sign in
4. [Start and stop the server](operator/start-and-stop.md): from now on it stops every day
5. [Prove that it works](operator/live-checks.md), before you put real data on it
6. [Prove that the alerts work](operator/alert-drills.md)
7. [Prepare for a lost login](operator/break-glass.md#prepare-now-before-you-need-this-page)

[See all the steps](operator/README.md) has a picture of them, and the words that these pages use.

If you want to check the kit archive of a release yourself, see [Verify a kit archive](ci.md#verify-a-kit-archive).

### Run it

| You want to | Read |
| --- | --- |
| Start or stop the server | [Start and stop the server](operator/start-and-stop.md) |
| Change the time zone, the stop time, or the model or provider of Hermes | [Change a setting](operator/change-settings.md) |
| Make the server bigger or smaller | [Change the server size](operator/change-size.md) |
| Run the server 24 hours a day (not supported yet) | [Run it 24 hours a day](operator/always-on.md) |
| Know what the server updates by itself, and when it reboots | [Updates and restarts](operator/automatic-updates.md) |
| Renew the GitHub token or the expiry date | [Renew what expires](operator/renewals.md) |
| Find the page for any other event | [See all the steps](operator/README.md#later) |
| Fix a problem, or understand a message | [Fix a server problem](operator/troubleshooting.md) |
| Understand an issue that a workflow opened | [Understand an alert](operator/alerts.md) |
| Install a later release | [Install a later release](operator/upgrade.md) |
| Get data or a server back | [Get a working server back](operator/restore.md) |
| Get in again after a lost login | [You are locked out](operator/break-glass.md) |
| Remove the server | [Remove the server](operator/teardown.md) |
| Remove everything, also the backups | [Remove everything](operator/remove-everything.md) |

### Use only the checks for pull requests

These work in any repository. You do not have to install the product. The [consumer template](../templates/consumer/README.md)
sets up most of them together. No other repository has used it yet.

| The check fails when | Read |
| --- | --- |
| a test suite ran no tests, or too few | [Fail when tests did not run](test-count-guard.md) |
| no changed test fails on the old code | [Red then green](../hosting/paperclip-hermes/tools/README.md#red-then-green) |
| a required job was skipped or is missing | [One required status](../gates/required/README.md) |
| the tests do not notice a fault in changed Python, JavaScript or TypeScript code | [Measure the tests of a change](../ci/diff-mutation.md) |
| a new deployment does not work: it also rolls it back once | [Post-deploy verification](post-deploy.md) |

The [risk map](../risk-map/README.md) blocks nothing: it says how risky a change is, by the paths that it touches.

## For maintainers

### Change this repository

| Page | What it is for |
| --- | --- |
| [Contributing](../CONTRIBUTING.md) | The rules for issues and pull requests |
| [Setup](site/setup.md) | Prepare a computer to run the checks and the container tests |
| [CI, local checks and releases](ci.md) | Each check, how a release is made, and the settings of this repository |
| [Gate result](gate-result.md) | Read the suite counts and verify which CI run produced them |
| [Features that are switched off](operator/before-flags.md) | The live checks that a switched-off feature still needs |

### Decisions

| Page | Decision |
| --- | --- |
| [ADR 0001](adr/0001-azure-deployment.md) | How Paperclip and Hermes are deployed to Azure |
| [ADR 0002](adr/0002-change-risk-tiers.md) | The risk tiers of a change, and the tests that each tier needs |
| [ADR 0003](adr/0003-hosting-options.md) | Where the agents can run, and how they sign in to the AI providers |

### Reference, next to the code

| Page | Part |
| --- | --- |
| [Kit](../hosting/paperclip-hermes/kit/README.md) | The containers on the server, and their commands |
| [Bootstrap](../hosting/paperclip-hermes/bootstrap/README.md) | The script that connects GitHub, Azure and Tailscale |
| [Workflow tools](../hosting/paperclip-hermes/tools/README.md) | The Python code behind every workflow |
| [Terraform](../hosting/paperclip-hermes/terraform/README.md) and the [host agent](../hosting/paperclip-hermes/terraform/modules/host/bootstrap/README.md) | The Azure and Tailscale resources, and the first start of a server |
| [Instance template](../templates/instance/README.md) | The private repository that each user gets |
| [Rulesets](../hosting/paperclip-hermes/rulesets/README.md) and [Actions policies](../hosting/paperclip-hermes/actions-policies/README.md) | GitHub settings that protect a branch and limit workflows |
| [Renovate](../renovate/README.md) | Automatic updates of versions |
| [Deny-list](../deny-list/README.md) | Names and IDs that must not appear in this repository |
| [Guard mutation](../ci/guard-mutation.md) | How the tests of the guards are tested |

### Records and research

These pages describe the state on their date. They are not guides.

| Page | What it holds |
| --- | --- |
| [Site facts](site/facts.md) | For people who write about the project: the claims that a file in this repository supports |
| [Gaps](site/gaps.md) | For people who write about the project: questions that this repository cannot answer |
| [Recovery audit of the kit](wp3-recovery-audit.md) | Findings about upgrade and recovery, and their fixes |
| [Software factory landscape](research/software-factory-landscape.md) | Other open-source projects of this kind, on 28 November 2026 |
| [Adoption plan](research/factory-adoption-plan.md) and its [review](research/factory-adoption-review.md) | Ideas from those projects, and which ones were accepted |

Something is missing or wrong on a page? [Open an issue](https://github.com/agenticcodingops/software-factory/issues/new/choose).
It is public, so leave out names, IDs and secrets.
