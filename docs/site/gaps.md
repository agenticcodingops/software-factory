# Gaps

> **This page is not a guide.** It is a note for people who write about this project. If you want to use the product, read [Limits](limits.md).
> The questions were collected on 2026-12-25. For current status, see the [README status table](../../README.md#status).

These are questions that this repository cannot answer. They go to the author of the project. None is answered here by guesswork. Questions that the repository answers now were removed: the answers are in [Evidence](evidence.md), [Limits](limits.md) and [How it works](how-it-works.md).

## Deployment and use

1. When will the first real installation run, and what will it show? The repository records none. [Issue 12](https://github.com/agenticcodingops/software-factory/issues/12) says that WP12 to WP16, "configuring and running one private instance", are tracked outside this repository.
2. Does anyone other than the author use this repository or plan to adopt it? On 2026-12-24 it had no forks and no stars.
3. What happened to the private copy of the kit (WP10)? [PROVENANCE.md](../../PROVENANCE.md) says where the kit came from. The repository says only that retiring the private copy is tracked elsewhere ([issue 12](https://github.com/agenticcodingops/software-factory/issues/12)).
4. What do Paperclip and Hermes do for the author day to day? The repository defines them only as "an agent control plane" and "an agent gateway" ([ADR 0001](../adr/0001-azure-deployment.md#context)).
5. Which other components of the "software factory" are planned, and when? The README lists them as "Not started" and names none ([README](../../README.md#status)).

## Release and settings

1. When will the committed ruleset payloads be applied to this repository and its organization? On 2026-12-24 `main` had an active ruleset, but not the one from the payloads, which is stricter. The [rulesets README](../../hosting/paperclip-hermes/rulesets/README.md#rollout) has the steps, and each one is the operator's. A smaller rule, only for green checks, is in [Require green checks before a merge](../ci.md#require-green-checks-before-a-merge).
2. Is the Mend Renovate app installed? No pull request from Renovate was found on 2026-12-24.

## Measurements the repository does not hold

1. What does a running instance cost per month? The ADR's figures are UK retail estimates ([ADR 0001, Cost guardrails](../adr/0001-azure-deployment.md#cost-guardrails)).
2. How long does a restore take on a real host, and how much recent work does it lose? CI times a backup and a restore of a small test dataset on a runner ([Backup and restore times](../ci.md#backup-and-restore-times)). The kit asks the operator to record both values for pilot check 8 ([kit README](../../hosting/paperclip-hermes/kit/README.md#what-is-not-recovered)). No record is in the repository.
3. How long does a first install take? The guide says that nobody has measured one, and gives a cautious allowance ([Create the server](../operator/first-deploy.md)).
4. What are the results of the ADR's live self-tests 1 to 9 and of the P1 denial test? None has run ([ADR 0001, Workflows](../adr/0001-azure-deployment.md#workflows)).
5. How much did the automated reviews cost, in money or subscription usage?
6. How long did each work package take in human time, and how much of it was review and approval?
7. How many operator approvals does one upstream release need in practice? The ADR names approval fatigue as a risk ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)), but there is no measurement.
8. Does the stated minimum of Docker Compose v2.33.1 work? The [README](../../README.md#local-checks) states it. CI runs the kit's unit tests with the version on the GitHub runner (2.38.2 on 2026-12-24) and the container test with the newest one, 5.8.1 on 2026-12-25 ([ci.md](../ci.md)). No run uses 2.33.1.

## Who wrote what

[PROVENANCE.md](../../PROVENANCE.md#authorship) answers the main question: most commits come from an AI coding agent that works under the author's direction. These questions stay open:

1. Which models wrote each pull request? The commits show the agent account, not the model or tool behind it.
2. Which parts did the author write or edit by hand?
3. The research review was by "a different model family than the plan's author" ([adversarial review](../research/factory-adoption-review.md)). Which families were they?
4. Who ran the WP4 "independent pre-push review" and the WP5 "independent security review"? The audit files do not name the reviewer ([terraform review-audit](../../hosting/paperclip-hermes/terraform/review-audit.md); [bootstrap review-audit](../../hosting/paperclip-hermes/bootstrap/review-audit.md)).
5. Two accounts merge pull requests: the operator's own account and the orchestrator machine user. What decides which one merges?

## Failures and their causes

1. Has any security incident or leaked secret occurred? The repository records none, and the deny-list cannot prove absence ([SECURITY.md](../../SECURITY.md)).

## Documentation conflicts

1. ADR 0001 names a second ADR, on the pilot security model, in its planned layout ([ADR 0001, Repository layout](../adr/0001-azure-deployment.md#repository-layout)). That ADR is not written, and its planned number, 0002, now belongs to [another ADR, on change risk tiers](../adr/0002-change-risk-tiers.md). Will it be written?

[All documentation](../README.md)
