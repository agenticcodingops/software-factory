# Overview

> **Snapshot, not current status.** This page records the repository at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577) on 2026-11-30. Some statements are now out of date. For example, release [v0.1.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.1.0) was published on 2026-12-06, and quotes attributed to the README come from its earlier text. For current status, see the [README status table](../../README.md#status).

## The problem

Paperclip is an agent control plane. Hermes is an agent gateway ([ADR 0001, Context](../adr/0001-azure-deployment.md#context)). Running them on Azure by hand means portal steps, stored cloud secrets and manual upgrades. Upstream releases arrive every week or two for Paperclip and once or twice a week for Hermes. One Paperclip release is a "rollback floor": after its migrations, an older image cannot run against the database ([ADR 0001, Context: Constraints](../adr/0001-azure-deployment.md#context)). So an upgrade needs a data rollback, not only an image swap.

## Who has it

The ADR targets adopters whose private GitHub repositories can enforce required environment reviewers. That needs GitHub Enterprise. Free, Pro and Team are unsupported ([ADR 0001, decision 1](../adr/0001-azure-deployment.md#decisions)). The design assumes one operator and, at first, one host ([factory adoption plan](../research/factory-adoption-plan.md#current-state-and-target)).

## What this repository does

The [README](../../README.md) describes it as tooling and instructions for AI agents to plan, develop, test and release under quality controls. Its first component is a reusable deployment of Paperclip and Hermes to Azure. It uses Terraform with Azure Verified Modules, GitHub Actions over OIDC, automated upgrades, backups and subscription moves ([README](../../README.md)).

Today it holds a Compose host kit, Terraform modules and three stacks, an operator bootstrap, Renovate presets, deployment guards and one CI entry point ([README](../../README.md); [tracking issue 12](https://github.com/agenticcodingops/software-factory/issues/12)). The README states that the scaffold is not deployable. The deployment workflows and the instance merge gate are future work ([README](../../README.md); [issue 7](https://github.com/agenticcodingops/software-factory/issues/7)).

## Where it sits in the lifecycle

Build, Test, Harden and Release. CI runs the same checks on every push and PR ([ci.yml](../../.github/workflows/ci.yml)). `kit-e2e` exercises upgrade rollback and cross-version restore ([kit-e2e.yml](../../.github/workflows/kit-e2e.yml)). Release Please is configured to cut tagged releases with a kit archive and checksum ([release.yml](../../.github/workflows/release.yml)). As of 2026-11-30 21:00 UTC, every Release run on `main` has failed because `RELEASE_PLEASE_TOKEN` is empty, and no release exists ([evidence](evidence.md#release-workflow-fails-on-every-push-to-main)).
