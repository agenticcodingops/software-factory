# How it works

> Compared with the code on 2026-12-28, at commit [`5037355`](https://github.com/agenticcodingops/software-factory/commit/50373551), after release v0.12.0. For current status, see the [README status table](../../README.md#status).

This page describes what the code does. The kit runs in CI in real containers. Nothing on this page has run on a real Azure subscription, a live instance repository or a tailnet yet. The design is [ADR 0001](../adr/0001-azure-deployment.md), whose status is Proposed until a real deployment exists. Steps where a person must decide or approve are marked **[HUMAN]**.

## Current flow

The kit is the Build stage. `bash ci/check.sh` is the Test stage and includes the mock Terraform plans: `ci/check-terraform.sh` runs `terraform test`, and `check-mock-plans.py` inspects that output. `kit-e2e` is a separate Test job in the same CI workflow, and `checks` requires it unless a pull request changes only prose. It does not feed those plans. A release is published only after CI on `main`, `kit-e2e` included, is green for that commit. The Azure stacks are a Platform pilot and are tested only offline. The deploy job of `ph-deploy` names the `production` environment, where a person must approve it. That approval has not run against a live subscription. The arrows below group those stages. They are not job dependencies.

```mermaid
flowchart LR
  kit["Build: Compose kit"] --> ci["Test: ci/check.sh, including mock Terraform plans"]
  kit --> e2e["Test: kit-e2e, separate from the mock plans"]
  ci --> rel["Release: kit archive, checksum, attestation"]
  e2e --> rel
  rel --> setup["Setup: operator bootstrap, several steps run by a person"]
  setup --> azure["Platform: trust, host and tailnet stacks, tested offline only"]
  azure --> approve["Deploy: ph-deploy, approved by a person in the production environment, never run live"]
```

Sources: [README status](../../README.md#status), [kit image pins](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins), [CI](../ci.md#local-checks), [CI jobs](../../.github/workflows/ci.yml), [release gate](../ci.md#releases-and-protection), [mock-plan inspector](../../hosting/paperclip-hermes/tools/check-mock-plans.py), [ph-deploy](../../.github/workflows/ph-deploy.yml).

## Two repositories

- A public repository (this one) holds the modules, stacks, kit, reusable workflows, bootstrap, Renovate preset, merge gate and docs ([ADR 0001, decision 1](../adr/0001-azure-deployment.md#decisions)).
- Each adopter has a private instance repository. The bootstrap mode `init` creates it from [templates/instance/](../../templates/instance/README.md). It holds settings, the tailnet policy and thin caller workflows. Each caller names one release of the public repository by its full commit SHA.

The template holds a README, an `AGENTS.md`, JSON Schemas for the settings, ten caller workflows, `renovate.json` and an optional bot-review workflow. Bootstrap writes the verified release into the callers, and later adds the four ops callers for each host. Which files `init` adds is in [What init stages](../../templates/instance/README.md#what-init-stages).

## Three failure boundaries

- The *target* subscription runs the VM.
- The *vault* holds backups, Terraform state, the Key Vault and the identities.
- The *tailnet* is the third boundary.

Source: [ADR 0001, decision 2](../adr/0001-azure-deployment.md#decisions). By default the vault has its own subscription. One subscription for both also works, with less protection ([first install, A8](../operator/first-install.md#a8-create-the-vault-and-identities-trust)).

## Components on `main`

| Component | Path | What it does |
| --- | --- | --- |
| CI entry point | [ci/check.sh](../../ci/check.sh) | One script for local and CI checks: tree hygiene, workflow policy, deny-list, unit tests, actionlint, zizmor, gitleaks, Markdown, ShellCheck, Bats, Terraform and Renovate checks |
| Compose kit | [hosting/paperclip-hermes/kit/](../../hosting/paperclip-hermes/kit/README.md) | Runs Paperclip, PostgreSQL 17, Hermes, Caddy and an SSH sandbox on one Ubuntu 24.04 host. Provides `sfctl`, `backup.sh`, `restore.sh`, `upgrade.sh` and `health.sh` |
| Terraform | [hosting/paperclip-hermes/terraform/](../../hosting/paperclip-hermes/terraform/README.md) | Stacks `trust`, `host` and `tailnet`, plus modules `guardrails`, `workload-rg` and others. Checked with mock providers only |
| Deployment guards | [plan-guard.py](../../hosting/paperclip-hermes/tools/plan-guard.py), [policy-lint.py](../../hosting/paperclip-hermes/tools/policy-lint.py) | Reject destructive or unknown plans and unsafe tailnet policy |
| Mock-plan check in CI | [check-mock-plans.py](../../hosting/paperclip-hermes/tools/check-mock-plans.py) | Inspects the mocked Terraform plans in CI, for secrets among other things. It is not a step of a deployment |
| Operator bootstrap | [hosting/paperclip-hermes/bootstrap/](../../hosting/paperclip-hermes/bootstrap/README.md) | `sf-bootstrap.sh` and `sf`. Dry-run by default; `--apply` mutates |
| Host bootstrap agent | [modules/host/bootstrap/](../../hosting/paperclip-hermes/terraform/modules/host/bootstrap/README.md) | `sf-host-agent`, installed by cloud-init. Prepares storage and the delivery key, and fetches the kit only when a workflow asks for it |
| Deployment workflows | [ph-deploy](../../.github/workflows/ph-deploy.yml), [ph-selftest](../../.github/workflows/ph-selftest.yml), [ph-rotate-age](../../.github/workflows/ph-rotate-age.yml) | Install, upgrade and roll back a host, run the live self-tests, and change the backup key |
| Plan and monitor workflows | [ph-plan](../../.github/workflows/ph-plan.yml), [ph-tailnet-import](../../.github/workflows/ph-tailnet-import.yml), [ph-host-monitor](../../.github/workflows/ph-host-monitor.yml) | Show the Terraform plan of a pull request, read the current tailnet policy, and watch the runs that hold host rights |
| Ops workflows | [ph-ops](../../.github/workflows/ph-ops.yml), [ph-power](../../.github/workflows/ph-power.yml), [ph-backup-verify](../../.github/workflows/ph-backup-verify.yml), [ph-cost-guard](../../.github/workflows/ph-cost-guard.yml) | Check, start and stop the host, check the backups, and watch the cost |
| Removal, restore and move workflows | [ph-teardown](../../.github/workflows/ph-teardown.yml), [ph-restore](../../.github/workflows/ph-restore.yml), [ph-vault-move](../../.github/workflows/ph-vault-move.yml), [ph-move](../../.github/workflows/ph-move.yml) | Remove a host. The restore of a backup and the move of a host stop with a refusal today, and a vault move cannot finish, because parts of them are switched off ([Limits](limits.md#what-it-does-not-do-yet)) |
| Instance merge gate | [sf-merge-gate.yml](../../.github/workflows/sf-merge-gate.yml) | Checks a pull request in the instance repository before it may move a caller to another release |
| Shared workflow runtime | [tools/README.md](../../hosting/paperclip-hermes/tools/README.md), [tools/sfwf/](../../hosting/paperclip-hermes/tools/sfwf) | Standard-library Python code behind every `ph-*` workflow: context checks, host operations, Terraform, receipts and notifications |
| Self-checkout fragment | [workflows/self-checkout.yml](../../hosting/paperclip-hermes/workflows/self-checkout.yml) | Validates job workflow context, checks out that repository and SHA, then verifies the checkout |
| Host-workflow tool installer | [ci/install-host-tools.sh](../../ci/install-host-tools.sh) | Installs age, Terraform or nmap only when requested, with pinned verification |
| Update automation | [renovate/](../../renovate/README.md), [release-notes-gate.yml](../../.github/workflows/release-notes-gate.yml) | Shared presets, merge labels, and a gate that flags upstream notes |
| Release | [release.yml](../../.github/workflows/release.yml) | Release Please tag, kit archive, SHA-256 and provenance attestation. Publishes only after CI on `main` is green for the commit ([Releases and protection](../ci.md#releases-and-protection)) |
| Risk map and `sf-required` | [risk-map/](../../risk-map/README.md), [gates/required/](../../gates/required/README.md) | The risk map gives each changed path a risk tier. CI fails when a file has no tier, but the tier itself blocks nothing. `sf-required` is a reusable check that fails when a required job was skipped or is missing. This repository does not use it for its own `checks` yet |
| Reusable checks for pull requests | [test-count-guard](../test-count-guard.md), [sf-red-green](../../hosting/paperclip-hermes/tools/README.md#red-then-green), [sf-diff-mutation](../../ci/diff-mutation.md) | Fail a test suite that ran too few tests, a change whose tests also pass on the old code, or tests that miss changed Python, JavaScript or TypeScript code (StrykerJS uses `node:test` on Node 24). Any repository can use them. Here, `sf-red-green` only advises on pull requests |
| OIDC probe | [sf-oidc-probe.yml](../../.github/workflows/sf-oidc-probe.yml) | Records the public claims of a real environment token, never the token |
| Ruleset payloads | [rulesets/](../../hosting/paperclip-hermes/rulesets/README.md) | Request bodies for branch, tag and required-workflow rules. Committing them changes no setting; bootstrap `rulesets --apply` sends them |

## The main flow: an upstream upgrade

The fixed order is: off-site backup, then Terraform apply, then kit upgrade with a local rollback point, then health check, then automatic rollback on failure ([ADR 0001, decision 10](../adr/0001-azure-deployment.md#decisions)). The automatic rollback belongs to the health check that the kit does during its own upgrade. `ph-deploy` checks the health once more afterwards; if only that later check fails, the run stops with an alert and nothing is rolled back. Solid arrows are steps in this repository. Dashed arrows are steps in an instance repository or on a host: the code exists and is tested offline, but these steps have never run live.

```mermaid
flowchart TD
  R[Renovate opens a PR in this repo] --> G{release-notes gate<br/>breaking / migration / rollback floor?}
  G -- flagged --> H1[[HUMAN: needs-operator label]]
  G -- clean --> C[CI with kit-e2e green,<br/>two bots review the head]
  H1 --> C
  C --> M[Merge to main]
  M --> T[Release Please tag vX.Y.Z<br/>kit tarball + SHA-256 + attestation]
  T -.-> B[Renovate bumps the instance caller ref]
  B -.-> MG[sf-merge-gate checks the ref]
  MG -.-> A[[HUMAN: approve ph-deploy<br/>in the production environment]]
  A -.-> P[policy-lint enforcing + plan-guard]
  P -.-> BK[backup.sh --reason pre-upgrade]
  BK -.-> TF[Terraform apply: tailnet, then host]
  TF -.-> U[upgrade.sh: stop writers, pg_dump,<br/>stop PostgreSQL, archive volumes]
  U -.-> HC{health.sh passes?}
  HC -. no .-> RB[Check out previous kit,<br/>restore rollback point]
  HC -. yes .-> HO[Port scan, publish approval tags,<br/>print the ops handoff manifest]
  HO -.-> O[[HUMAN: Owner authorizes the four ops refs<br/>within 24 h, and merges the ops caller PR]]
  O -.-> F[[HUMAN: approve ph-deploy<br/>finalize_handoff=true]]
```

Sources for each step: Renovate and the gate ([renovate/README.md](../../renovate/README.md); [release-notes-gate.yml](../../.github/workflows/release-notes-gate.yml)); merge conditions ([ADR 0001, Upgrades step 4](../adr/0001-azure-deployment.md#upgrades)); release ([release.yml](../../.github/workflows/release.yml)); instance merge and deploy steps ([ADR 0001, Upgrades step 5](../adr/0001-azure-deployment.md#upgrades); [deploy.py](../../hosting/paperclip-hermes/tools/sfwf/deploy.py)); the handoff and its last run ([bootstrap README, Deploy handoff](../../hosting/paperclip-hermes/bootstrap/README.md#deploy-handoff)).

**A first install is different.** It takes two `ph-deploy` runs, each with its own approval. Run 1 creates the host and joins it to the tailnet. Then it stops on purpose and ends red, because only you may enter the two secrets on the host. Run 2 starts the applications and takes the first backup ([Create the server](../operator/first-deploy.md)).

## What calls what on the host

- The kit's commands share one lock, `/run/paperclip-hermes/op.lock`. Contention refuses the operation ([kit README, Upgrade recovery](../../hosting/paperclip-hermes/kit/README.md#upgrade-recovery)).
- `upgrade.sh` takes an approved workflow SHA and a run ID. The deployment workflow must finish the off-site backup and Terraform apply first ([kit README, Upgrade recovery](../../hosting/paperclip-hermes/kit/README.md#upgrade-recovery)).
- Shell entry points delegate to locked Python commands in `kit-control.py` and `backup-restore.py` ([WP3 recovery audit](../wp3-recovery-audit.md)).
- Workflows reach the VM through managed run command. There is no public inbound port. Machine secrets travel only as ciphertext encrypted to a host delivery key ([ADR 0001, decision 9](../adr/0001-azure-deployment.md#decisions)).
- Traffic paths: operator on tailnet to Tailscale Serve on 443 and 9443; Paperclip to Caddy to Hermes; Hermes tools to the SSH sandbox ([kit README, Connections](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins)).

## Identities

The `trust` stack creates five user-assigned identities: `id-sf-plan`, `id-sf-deploy`, `id-sf-ops`, `id-sf-mint` and `id-sf-restore`. Each has its own rights, and it works only in the GitHub environments that its credentials name. Deploy has no rights on backups, the Key Vault or other identities ([ADR 0001, Identities](../adr/0001-azure-deployment.md#architecture)). Only the operator's Owner login applies the `trust` stack. No workflow identity can apply it ([ADR 0001, decision 3](../adr/0001-azure-deployment.md#decisions)).

## Where a person must decide or approve

Agents may dispatch some workflows. "Agents never approve" ([ADR 0001, Workflows](../adr/0001-azure-deployment.md#workflows)). "Code" in the last column means that the code is on `main` and is tested offline. Step 14 belongs to this repository and is done. No other step has a record of a live run.

| # | Decision or approval | Who | Source | On `main` today? |
| --- | --- | --- | --- | --- |
| 1 | **[HUMAN]** Run the bootstrap (`init`, `oidc-probe`, `trust`, `age-key`, `tailscale`, `rulesets`, vault-move copies) | Operator, own Owner login | [Prepare a first install, Part A](../operator/first-install.md#part-a-bootstrap) | Code |
| 2 | **[HUMAN]** Approve `production` and `restore` runs | A login in the reviewer list | [Who approves a review](../operator/first-install.md#who-approves-a-review) | Code |
| 3 | **[HUMAN]** Approve the harmless probe run, then collect its claims | A login in the reviewer list | [Prepare a first install, A6](../operator/first-install.md#a6-probe-the-workflow-refs-oidc-probe) | Code |
| 4 | **[HUMAN]** Merge Renovate PRs labelled `needs-operator`: provider bumps, AVM 0.x minor bumps, majors, notes the gate flags | Operator | [renovate/README.md](../../renovate/README.md); [ADR 0001, Upgrades step 4](../adr/0001-azure-deployment.md#upgrades) | Code |
| 5 | **[HUMAN]** CODEOWNER review of instance `.github/**`, `config/**` and every caller change. A person who works alone can opt in to merging their own pull requests | Operator or second person | [Who approves a review](../operator/first-install.md#who-approves-a-review); [Working alone](../../hosting/paperclip-hermes/rulesets/README.md#working-alone) | Code |
| 6 | **[HUMAN]** Authorize the four ops refs of each release within the 24-hour recovery window | Owner | [Create the server, B6](../operator/first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) | Code |
| 7 | **[HUMAN]** Review and merge the tailnet hardening PR before any host joins | Operator | [Prepare a first install, A13](../operator/first-install.md#a13-tailnet-baseline-and-hardening) | Code |
| 8 | **[HUMAN]** Type `DESTROY <target>` before a host and its data disk are removed. The run takes a fresh verified backup first, or needs the receipt of one. Only a first install whose applications never started needs no backup | Operator | [Remove the server](../operator/teardown.md#destroy-the-host) | Code |
| 9 | **[HUMAN]** Keep the backup key (an `age` private key) in a password manager; run `sf restore-assist` during a restore | Operator | [Prepare a first install, A9](../operator/first-install.md#a9-create-the-backup-key-age-key); [ADR 0001, decision 8](../adr/0001-azure-deployment.md#decisions) | Code; the restore of a backup by workflow is switched off |
| 10 | **[HUMAN]** Opt-in overrides: `--accept-vault-risk`, `override_cost`, `override_replace`, `allow_stale_backup`, `accept_runner_exposure` | Operator | [ADR 0001, decisions 2, 8, 13; Upgrades](../adr/0001-azure-deployment.md#decisions) | Code |
| 11 | **[HUMAN]** Apply rulesets and install the Renovate app (GitHub settings) | Operator | [Prepare a first install, A11](../operator/first-install.md#a11-rulesets-and-the-merge-gate-rulesets); [rulesets README](../../hosting/paperclip-hermes/rulesets/README.md) | Code for the rulesets; the app is installed by hand |
| 12 | **[HUMAN]** Enter the GitHub token and the API key of Hermes on the host over Tailscale SSH; claim Paperclip; Codex device-code sign-in | Operator | [Create the server, B3a](../operator/first-deploy.md#b3a-set-the-two-secrets-and-start-run-2); [First sign-in](../operator/first-deploy.md#first-sign-in) | Code |
| 13 | **[HUMAN]** Close the pilot: lock WORM retention at `pilot_end_date` | Operator | [terraform README](../../hosting/paperclip-hermes/terraform/README.md#pilot-closure-operator-at-pilot_end_date) | Code |
| 14 | **[HUMAN]** Provision the `RELEASE_PLEASE_TOKEN` machine-user secret | Operator | [Release token and rulesets](../ci.md#release-token-and-rulesets) | Yes; releases work since 2026-12-06 ([evidence](evidence.md#releases)) |
| 15 | **[HUMAN]** Merge `ph-*.yml` changes when the org cannot enforce the required workflow | Operator | [ADR 0001, decision 11](../adr/0001-azure-deployment.md#decisions) | Code |

**Next:** [Limits](limits.md)
