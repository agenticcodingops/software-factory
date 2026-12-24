# How it works

> **Snapshot below.** Everything after [Current flow](#current-flow) is a frozen record of the repository at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577) on 2026-11-30. It is not a description of this tree. Statements in it that no `ph-*` workflow is on `main`, that `sf-merge-gate.yml` is not on `main`, that no release exists, and that every Release run has failed were about that snapshot. For current status, see the [README status table](../../README.md#status) and the diagram in this section.

## Current flow

The kit is the Build stage. `bash ci/check.sh` is the Test stage and includes the mock Terraform plans: `ci/check-terraform.sh` runs `terraform test`, and `check-mock-plans.py` inspects that output. `kit-e2e` is a separate Test job in the same CI workflow, and `checks` requires it unless a pull request changes only prose. It does not feed those plans. The Azure stacks are a Platform pilot and are tested only offline. A live deploy is not evidenced here. `ph-deploy`'s deploy job names the `production` environment. ADR 0001 proposes that an operator approves that environment before a production apply. This repository has not run that approval. The arrows below group those stages. They are not job dependencies.

```mermaid
flowchart LR
  kit["Build: Compose kit"] --> ci["Test: ci/check.sh, including mock Terraform plans"]
  kit --> e2e["Test: kit-e2e, separate from the mock plans"]
  ci --> azure["Platform: trust, host and tailnet stacks, offline only"]
  azure --> approve["Deploy: production environment on ph-deploy, approval proposed in ADR 0001"]
```

Sources: [README status](../../README.md#status), [kit image pins](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins), [CI](../ci.md#local-checks), [kit-e2e job](../../.github/workflows/ci.yml), [mock-plan inspector](../../hosting/paperclip-hermes/tools/check-mock-plans.py), [ph-deploy production environment](../../.github/workflows/ph-deploy.yml), [ADR 0001](../adr/0001-azure-deployment.md).

As of 2026-11-30 21:00 UTC. Components were checked against `main` at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577).

This page separates what exists on `main` from what [ADR 0001](../adr/0001-azure-deployment.md) only specifies. ADR 0001 (revision 3) is "Proposed, 2026-11-26" ([ADR 0001](../adr/0001-azure-deployment.md)). Places where a person must decide or approve are marked **[HUMAN]**.

## Two repositories

- A public repository (this one) holds the modules, stacks, kit, reusable workflows, bootstrap, Renovate preset, merge gate and docs ([ADR 0001, decision 1](../adr/0001-azure-deployment.md#decisions)).
- Each adopter creates a private instance repository from `templates/instance/`. It holds settings, the tailnet policy and thin caller workflows ([ADR 0001, decision 1](../adr/0001-azure-deployment.md#decisions)). Update after this snapshot (WP6 PR13): the template holds a README, one settings file, the ten non-ops caller workflows, `renovate.json` and an inactive optional bot-review workflow; bootstrap substitutes the verified release into the callers and stages the ops callers per target ([templates/instance/](../../templates/instance/README.md); [issue 9](https://github.com/agenticcodingops/software-factory/issues/9)).

## Three failure boundaries

- The *target* subscription runs the VM.
- The *vault* holds backups, Terraform state, the Key Vault and the identities.
- The *tailnet* is the third boundary.

Source: [ADR 0001, decision 2](../adr/0001-azure-deployment.md#decisions).

## Components on `main`

| Component | Path | What it does |
| --- | --- | --- |
| CI entry point | [ci/check.sh](../../ci/check.sh) | One script for local and CI checks: tree hygiene, workflow policy, deny-list, unit tests, actionlint, zizmor, gitleaks, Markdown, ShellCheck, Bats, Terraform and Renovate checks |
| Compose kit | [hosting/paperclip-hermes/kit/](../../hosting/paperclip-hermes/kit/README.md) | Runs Paperclip, PostgreSQL 17, Hermes, Caddy and an SSH sandbox on one Ubuntu 24.04 host. Provides `sfctl`, `backup.sh`, `restore.sh`, `upgrade.sh` and `health.sh` |
| Terraform | [hosting/paperclip-hermes/terraform/](../../hosting/paperclip-hermes/terraform/README.md) | Stacks `trust`, `host` and `tailnet`, plus modules `guardrails`, `workload-rg` and others. Checked with mock providers only |
| Deployment guards | [plan-guard.py](../../hosting/paperclip-hermes/tools/plan-guard.py), [policy-lint.py](../../hosting/paperclip-hermes/tools/policy-lint.py), [check-mock-plans.py](../../hosting/paperclip-hermes/tools/check-mock-plans.py) | Reject destructive or unknown plans, unsafe tailnet policy, and secrets in mock plans |
| Operator bootstrap | [hosting/paperclip-hermes/bootstrap/](../../hosting/paperclip-hermes/bootstrap/README.md) | `sf-bootstrap.sh` and `sf`. Dry-run by default; `--apply` mutates |
| Host bootstrap agent | [modules/host/bootstrap/](../../hosting/paperclip-hermes/terraform/modules/host/bootstrap/README.md) | `sf-host-agent`, installed by cloud-init. Prepares storage and the delivery key without fetching a release |
| Shared workflow runtime | [tools/README.md](https://github.com/agenticcodingops/software-factory/blob/f8a6577/hosting/paperclip-hermes/tools/README.md), [tools/sfwf/](https://github.com/agenticcodingops/software-factory/tree/f8a6577/hosting/paperclip-hermes/tools/sfwf) | Standard-library Python runtime for workflow context, host operations, Terraform, receipts and notifications |
| Self-checkout fragment | [workflows/self-checkout.yml](https://github.com/agenticcodingops/software-factory/blob/f8a6577/hosting/paperclip-hermes/workflows/self-checkout.yml) | Validates job workflow context, checks out that repository and SHA, then verifies the checkout |
| Host-workflow tool installer | [ci/install-host-tools.sh](https://github.com/agenticcodingops/software-factory/blob/f8a6577/ci/install-host-tools.sh) | Installs age, Terraform or nmap only when requested, with pinned verification |
| Scoped workflow lint exception | [.github/actionlint.yaml](https://github.com/agenticcodingops/software-factory/blob/f8a6577/.github/actionlint.yaml) | Ignores actionlint's unsupported concurrency `queue` key only for `ph-*` workflows |
| Update automation | [renovate/](../../renovate/README.md), [release-notes-gate.yml](../../.github/workflows/release-notes-gate.yml) | Shared presets, merge labels, and a gate that flags upstream notes |
| Release | [release.yml](../../.github/workflows/release.yml) | Configured for a Release Please tag, then a kit tarball and SHA-256. Every run has failed; no release exists ([evidence](evidence.md#release-workflow-fails-on-every-push-to-main)) |
| OIDC probe | [sf-oidc-probe.yml](../../.github/workflows/sf-oidc-probe.yml) | Records the public claims of a real environment token, never the token |
| Ruleset payloads | [rulesets/](../../hosting/paperclip-hermes/rulesets/README.md) | Request bodies for branch, tag and required-workflow rules. Committing them changes no setting |

The `ph-*` deployment workflows and `sf-merge-gate.yml` are not on `main`. They belong to WP6 ([issue 7](https://github.com/agenticcodingops/software-factory/issues/7)). [PR 31](https://github.com/agenticcodingops/software-factory/pull/31) merged on 2026-11-30 at 18:04:54 UTC as [`e7e4cc1`](https://github.com/agenticcodingops/software-factory/commit/e7e4cc1). It added the shared runtime and supporting files above, but no `ph-*` workflow.

## The main flow: an upstream upgrade

The ADR's fixed order is: off-site backup, then Terraform apply, then kit upgrade with a local rollback point, then health check, then automatic rollback on failure ([ADR 0001, decision 10](../adr/0001-azure-deployment.md#decisions)). Dashed boxes below are specified but not yet on `main`.

```mermaid
flowchart TD
  R[Renovate opens a PR in this repo] --> G{release-notes gate<br/>breaking / migration / rollback floor?}
  G -- flagged --> H1[[HUMAN: needs-operator label]]
  G -- clean --> C[CI + kit-e2e green,<br/>two bots review the head]
  H1 --> C
  C --> M[Merge to main]
  M --> T[Release Please tag vX.Y.Z<br/>kit tarball + SHA-256]
  T -.-> B[Renovate bumps the instance caller ref]
  B -.-> MG[sf-merge-gate checks the ref<br/>not yet shipped]
  MG -.-> A[[HUMAN: approve ph-deploy<br/>in the production environment]]
  A -.-> P[policy-lint enforcing + plan-guard]
  P -.-> BK[backup.sh --reason pre-upgrade]
  BK -.-> TF[Terraform apply: tailnet, then host]
  TF -.-> U[upgrade.sh: stop writers, pg_dump,<br/>stop PostgreSQL, archive volumes]
  U -.-> HC{health.sh passes?}
  HC -. no .-> RB[Check out previous kit,<br/>restore rollback point]
  HC -. yes .-> HO[Port scan, publish approval tags,<br/>push ops caller branch]
  HO -.-> O[[HUMAN: Owner authorizes the four ops refs<br/>within 24 h]]
```

Sources for each step: Renovate and the gate ([renovate/README.md](../../renovate/README.md); [release-notes-gate.yml](../../.github/workflows/release-notes-gate.yml)); merge conditions ([ADR 0001, Upgrades step 4](../adr/0001-azure-deployment.md#upgrades)); release ([release.yml](../../.github/workflows/release.yml)); instance merge and deploy steps ([ADR 0001, Upgrades step 5](../adr/0001-azure-deployment.md#upgrades)); Owner authorization of ops refs ([ADR 0001, WP6 amendment](../adr/0001-azure-deployment.md#architecture); [bootstrap README, step 3](../../hosting/paperclip-hermes/bootstrap/README.md#configuration-and-modes)).

The solid release step is configured on `main` but is failing. All 11 Release runs through [46483860892](https://github.com/agenticcodingops/software-factory/actions/runs/46483860892) failed; no release exists ([evidence](evidence.md#release-workflow-fails-on-every-push-to-main)).

## What calls what on the host

- The kit's commands share one lock, `/run/paperclip-hermes/op.lock`. Contention refuses the operation ([kit README, Upgrade recovery](../../hosting/paperclip-hermes/kit/README.md#upgrade-recovery)).
- `upgrade.sh` takes an approved workflow SHA and a run ID. The deployment workflow must finish the off-site backup and Terraform apply first ([kit README, Upgrade recovery](../../hosting/paperclip-hermes/kit/README.md#upgrade-recovery)).
- Shell entry points delegate to locked Python commands in `kit-control.py` and `backup-restore.py` ([WP3 recovery audit](../wp3-recovery-audit.md)).
- Workflows reach the VM through managed run command. Machine secrets travel only as ciphertext encrypted to a host delivery key ([ADR 0001, decision 9](../adr/0001-azure-deployment.md#decisions)).
- Traffic paths: operator on tailnet to Tailscale Serve on 443 and 9443; Paperclip to Caddy to Hermes; Hermes tools to the SSH sandbox ([kit README, Connections](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins)).

## Identities

The ADR defines five user-assigned identities: `id-sf-plan`, `id-sf-deploy`, `id-sf-ops`, `id-sf-mint` and `id-sf-restore`. Each has its own environment and rights. Deploy has no rights on backups, the Key Vault or other identities ([ADR 0001, Identities](../adr/0001-azure-deployment.md#architecture)). Only the operator's Owner login applies the `trust` stack. No workflow identity can apply it ([ADR 0001, decision 3](../adr/0001-azure-deployment.md#decisions)).

## Where a person must decide or approve

Agents may dispatch some workflows. "Agents never approve" ([ADR 0001, Workflows](../adr/0001-azure-deployment.md#workflows)).

| # | Decision or approval | Who | Source | On `main` today? |
| --- | --- | --- | --- | --- |
| 1 | **[HUMAN]** Run the bootstrap (`init`, `trust`, `age-key`, `tailscale`, `rulesets`, vault-move copies) | Operator, own Owner login | [ADR 0001, What stays manual](../adr/0001-azure-deployment.md#what-stays-manual) | Bootstrap code yes; live use not recorded |
| 2 | **[HUMAN]** Approve `production` and `restore` runs | Operator | [ADR 0001, decision 11](../adr/0001-azure-deployment.md#decisions) | Workflows not yet |
| 3 | **[HUMAN]** Approve the harmless probe run during `init`, then collect its claims | Operator | [bootstrap README, steps 1–2](../../hosting/paperclip-hermes/bootstrap/README.md#configuration-and-modes) | Yes (code) |
| 4 | **[HUMAN]** Merge Renovate PRs labelled `needs-operator`: provider bumps, AVM 0.x minor bumps, majors, notes the gate flags | Operator | [renovate/README.md](../../renovate/README.md); [ADR 0001, Upgrades step 4](../adr/0001-azure-deployment.md#upgrades) | Yes |
| 5 | **[HUMAN]** CODEOWNER review of instance `.github/**`, `config/**` and every caller change | Operator | [ADR 0001, decision 11](../adr/0001-azure-deployment.md#decisions); [bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md#configuration-and-modes) | Payloads only |
| 6 | **[HUMAN]** Authorize the four ops refs of each release within the 24-hour recovery window | Owner | [ADR 0001, WP6 amendment](../adr/0001-azure-deployment.md#architecture) | Bootstrap check yes |
| 7 | **[HUMAN]** Review and merge the tailnet hardening PR before any host joins | Operator | [ADR 0001, Tailscale](../adr/0001-azure-deployment.md#tailscale) | Lint yes |
| 8 | **[HUMAN]** Type `DESTROY <target>` and supply a fresh verified backup before disk protection is removed | Operator | [ADR 0001, Teardown](../adr/0001-azure-deployment.md#teardown) | Workflows not yet |
| 9 | **[HUMAN]** Keep the `age` private key in a password manager; run `sf restore-assist` during a restore | Operator | [ADR 0001, decision 8](../adr/0001-azure-deployment.md#decisions) | Yes (code) |
| 10 | **[HUMAN]** Opt-in overrides: `--accept-vault-risk`, `override_cost`, `override_replace`, `allow_stale_backup`, `accept_runner_exposure` | Operator | [ADR 0001, decisions 2, 8, 13; Upgrades](../adr/0001-azure-deployment.md#decisions) | Partly |
| 11 | **[HUMAN]** Apply rulesets and install the Renovate app (GitHub settings) | Operator | [ADR 0001, What stays manual](../adr/0001-azure-deployment.md#what-stays-manual); [rulesets README](../../hosting/paperclip-hermes/rulesets/README.md) | Payloads only |
| 12 | **[HUMAN]** Deliver human secrets over Tailscale SSH; claim Paperclip; Codex device-code sign-in; create the OpenAI key and worker token | Operator | [ADR 0001, decision 12; Secrets](../adr/0001-azure-deployment.md#secrets-and-the-manual-sign-ins) | `sfctl` yes |
| 13 | **[HUMAN]** Close the pilot: lock WORM retention at `pilot_end_date` | Operator | [ADR 0001, Backups](../adr/0001-azure-deployment.md#backups-and-key-custody); [terraform README](../../hosting/paperclip-hermes/terraform/README.md#pilot-closure-operator-at-pilot_end_date) | Tool yes |
| 14 | **[HUMAN]** Provision the `RELEASE_PLEASE_TOKEN` machine-user secret | Operator | [README](../../README.md#releases-and-protection) | Not set (see [evidence](evidence.md)) |
| 15 | **[HUMAN]** Merge `ph-*.yml` changes when the org cannot enforce the required workflow | Operator | [ADR 0001, decision 11](../adr/0001-azure-deployment.md#decisions) | Gate not shipped |
