# Limits

> **Snapshot, not current status.** This page records the repository at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577) on 2026-11-30. Some statements are now out of date. For example, release [v0.1.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.1.0) was published on 2026-12-06, and quotes attributed to the README come from its earlier text. For current status, see the [README status table](../../README.md#status).

As of 2026-11-30 21:00 UTC. Components were checked against `main` at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577).

## What it does not do yet

- It does not deploy. "Automated Azure deployment and the instance merge gate remain future work; this scaffold is not deployable" ([README](../../README.md)).
- No production deployment is supported ([SECURITY.md](../../SECURITY.md)).
- The `ph-*` workflows and `sf-merge-gate.yml` are not on `main` ([issue 7](https://github.com/agenticcodingops/software-factory/issues/7)). [PR 31](https://github.com/agenticcodingops/software-factory/pull/31) merged on 2026-11-30 at 18:04:54 UTC as [`e7e4cc1`](https://github.com/agenticcodingops/software-factory/commit/e7e4cc1). It added their shared runtime and supporting files, but no deployment workflow ([components](how-it-works.md#components-on-main)).
- There is no release. The manifest is at `0.0.0` ([.release-please-manifest.json](../../.release-please-manifest.json)), and every `Release` run on `main` has failed for lack of the machine-user token ([evidence](evidence.md#release-workflow-fails-on-every-push-to-main)). v0.1.0 is [issue 11](https://github.com/agenticcodingops/software-factory/issues/11), open.
- The ruleset payloads change no setting when committed. The instance, org merge-gate and release-tag payloads are disabled templates ([rulesets README](../../hosting/paperclip-hermes/rulesets/README.md)).
- Update after this snapshot (WP6 PR13): the instance template's callers are proven only by an offline caller-fixture dry run; no live instance has run them yet ([templates/instance/](../../templates/instance/README.md); [issue 9](https://github.com/agenticcodingops/software-factory/issues/9)).
- The ref-bump check tool remains future work ([README](../../README.md)).
- Release attestations and an SBOM are absent ([factory adoption plan, Product inventory](../research/factory-adoption-plan.md#product-inventory)). Update after this snapshot: releases after v0.9.0 get a build provenance attestation ([Verify a kit archive](../ci.md#verify-a-kit-archive)); there is still no SBOM.
- The Claude review workflow is "not a complete deterministic two-reviewer merge evaluator" ([factory adoption plan](../research/factory-adoption-plan.md#product-inventory)). A numeric review count cannot enforce two distinct reviewing bots ([rulesets README](../../hosting/paperclip-hermes/rulesets/README.md)).

## Controls that remain open

- ADR 0001 lists six kit controls as Open until this repository's tests and `kit-e2e` supply passing evidence: pinned image digests, no public inbound ports, containers blocked from IMDS and WireServer, no VM managed identity, encrypted nightly backup with a write-only credential, and fenced restore ([ADR 0001, Context](../adr/0001-azure-deployment.md#context)).
- The ADR's risk 13: the initial-install path, per-target recovery handoff, stop-correlated backup check, gated disk destruction and vault migration remain Open. "This ADR alone supplies no operational protection" ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- The live candidate-token and run-command denial test (P1) is release-blocking and cannot be waived by offline success ([ADR 0001, WP6 amendment](../adr/0001-azure-deployment.md#architecture)).
- Tailscale: minting keys for an owned tag through a federated identity, creating federated identities through the API, and the read-only and settings scopes are unverified ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- Budgets: whether forecast alerts drive action groups, and whether `BillingMonth` works for the offer, are unverified ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- Paperclip image provenance and tag immutability are unconfirmed ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).

## Known constraints in the design

- Private instances need GitHub Enterprise with required environment reviewers ([ADR 0001, decision 1](../adr/0001-azure-deployment.md#decisions)).
- Local checks target Linux amd64 ([README](../../README.md#local-checks)).
- Cost data lags 8–24 hours, up to about 72. A budget alert is "a coarse guard, not a precise one" ([ADR 0001, Context](../adr/0001-azure-deployment.md#context)). The ADR's cost table is UK retail estimates, not measured bills ([ADR 0001, Cost guardrails](../adr/0001-azure-deployment.md#cost-guardrails)).
- The Logic App deallocator narrows a read-then-deallocate race but gives no atomic exclusion ([ADR 0001, Cost guardrails](../adr/0001-azure-deployment.md#cost-guardrails)).
- Terraform changes cannot be rolled back automatically, so destructive plans are refused before apply ([ADR 0001, decision 10](../adr/0001-azure-deployment.md#decisions)).
- `ops` has unattended root on each VM through run command at that target's approved SHA ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- Vault custody puts the long-term `age` key in runner memory during a restore. It is opt-in ([ADR 0001, decision 8](../adr/0001-azure-deployment.md#decisions)).
- A flawed host agent is fixed in `custom_data` for the VM's lifetime. Until a replacement step exists, a fix needs a rebuild ([host bootstrap README](../../hosting/paperclip-hermes/terraform/modules/host/bootstrap/README.md#release-provenance-and-follow-ups)).
- The deny-list "does not prove that a tree is free of secrets" ([SECURITY.md](../../SECURITY.md)).

## Known exposure in the kit

- Hermes binds its API (8642) and dashboard (9119) to `0.0.0.0`. Code in the SSH sandbox can reach both over plain HTTP, bypassing Caddy. The kit says to treat code in this pilot as trusted and confine it to the fixture repository ([kit README, Connections](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins)).
- A restore does not bring back OAuth logins, unpushed sandbox worktrees, browser profiles, host packages, tailnet enrolment or cloud resources ([kit README, What is not recovered](../../hosting/paperclip-hermes/kit/README.md#what-is-not-recovered)).
- Hermes-only and combined profile sequencing are covered by unit tests only. Live Hermes and cloud probes remain release gates ([kit README](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).
- The legacy combined backup and restore drill cannot run until its fixture is migrated ([kit README](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).

## Open issues that matter to a user

| Issue | What it means |
| --- | --- |
| [7](https://github.com/agenticcodingops/software-factory/issues/7) | WP6: reusable workflows and the merge gate. Without it there is no deployment |
| [9](https://github.com/agenticcodingops/software-factory/issues/9) | WP8: instance template and `init` |
| [10](https://github.com/agenticcodingops/software-factory/issues/10) | WP9: documentation, quickstart and runbooks |
| [11](https://github.com/agenticcodingops/software-factory/issues/11) | WP11: release v0.1.0 |
| [21](https://github.com/agenticcodingops/software-factory/issues/21) | Bootstrap does not yet apply the release-notes gate and release-tag rulesets; they are applied by hand |
| [22](https://github.com/agenticcodingops/software-factory/issues/22) | The kit source repository is hard-coded in two places; a fork must change both |
| [27](https://github.com/agenticcodingops/software-factory/issues/27) | A test discovery that finds zero tests passes on Python 3.11 |
| [28](https://github.com/agenticcodingops/software-factory/issues/28) | Reordering the federation allowlist's environments would rename credentials; CI catches it, the key derivation is still order-dependent |
| [29](https://github.com/agenticcodingops/software-factory/issues/29) | Two disks labelled `sf-data` make the host initializer refuse with `mount-failed`; not yet documented |
| [12](https://github.com/agenticcodingops/software-factory/issues/12) | Tracking issue. WP10 and WP12–16 are tracked outside this repository |

## Licence

MIT License, copyright 2026 Syed Hassan Abbas ([LICENSE](../../LICENSE)).
