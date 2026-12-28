# Overview

> Compared with the code on 2026-12-28, at commit [`5037355`](https://github.com/agenticcodingops/software-factory/commit/50373551), after release v0.12.0. For current status, see the [README status table](../../README.md#status).

## The problem

Paperclip is an agent control plane. Hermes is an agent gateway ([ADR 0001, Context](../adr/0001-azure-deployment.md#context)). Running them on Azure by hand means portal steps, stored cloud secrets and manual upgrades. Upstream releases arrive every week or two for Paperclip and once or twice a week for Hermes. One Paperclip release is a "rollback floor": after its migrations, an older image cannot run against the database ([ADR 0001, Context: Constraints](../adr/0001-azure-deployment.md#context)). So an upgrade needs a data rollback, not only an image swap.

## Who has it

The design is for adopters whose private GitHub repositories can enforce required environment reviewers. That needs GitHub Enterprise ([GitHub: required reviewers](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)). The bootstrap refuses Free, Pro and Team ([ADR 0001, decision 1](../adr/0001-azure-deployment.md#decisions); [first install, Accounts and permissions](../operator/first-install.md#accounts-and-permissions)).

One person can run it alone. That person then gives up the second pair of eyes on their own pull requests ([Who approves a review](../operator/first-install.md#who-approves-a-review)). The research plan assumes one operator and, at first, one host ([factory adoption plan](../research/factory-adoption-plan.md#current-state-and-target)).

## What this repository does

It puts Paperclip and Hermes on one Ubuntu server, and adds the server setup, private access, approvals, encrypted backups and the tests ([README](../../README.md)). This deployment is its only component today. It contains:

- a Docker Compose kit for one Ubuntu host;
- Terraform modules and three stacks, which use Azure Verified Modules;
- an operator bootstrap that connects GitHub, Azure and Tailscale;
- reusable GitHub Actions workflows to deploy, upgrade, back up, stop and remove a host. They sign in with OIDC, so no cloud secret is stored;
- a template for the private repository that each adopter owns;
- Renovate presets, ruleset payloads, a [risk map](../../risk-map/README.md) and one CI entry point;
- checks for pull requests that any repository can use, for example [one that fails when tests did not run](../test-count-guard.md).

[How it works](how-it-works.md) shows how these parts fit together.

**What is proven and what is not.** CI tests the kit in real containers. The Azure part is tested only offline, with mock providers and stubbed command-line tools. Nobody has installed it on a real Azure subscription yet ([README](../../README.md#status)). Restoring a backup by workflow and moving a host to another subscription have code, but they are switched off and refuse to run ([Limits](limits.md#what-it-does-not-do-yet)).

To install it, follow the [first-install guide](../operator/first-install.md). It needs a release later than v0.9.0.

## Where it sits in the lifecycle

Build, Test, Harden, Release and Deploy.

- **Test.** CI runs the same checks on every pull request and every push to `main` ([ci.yml](../../.github/workflows/ci.yml)). The `kit-e2e` job tests an upgrade rollback and a restore from an older version in containers.
- **Release.** Release Please cuts tagged releases with a kit archive, a checksum and, after v0.9.0, a signed provenance attestation ([Releases and protection](../ci.md#releases-and-protection)). One release, v0.7.1, has no kit archive. The first release, v0.1.0, is from 2026-12-06 ([evidence](evidence.md#releases)).
- **Deploy.** The `ph-deploy` workflow waits for a person's approval in the `production` environment ([ph-deploy.yml](../../.github/workflows/ph-deploy.yml)). It has never run against a real subscription.

**Next:** [How it works](how-it-works.md), or [Limits](limits.md) · [All documentation](../README.md)
