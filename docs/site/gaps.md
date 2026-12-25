# Gaps

> **Snapshot, not current status.** This page records the repository at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577) on 2026-11-30. Some statements are now out of date. For example, release [v0.1.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.1.0) was published on 2026-12-06, and quotes attributed to the README come from its earlier text. For current status, see the [README status table](../../README.md#status).

Questions an article would need answered that this repository cannot answer. They go to the author. None is answered here by guesswork.

## Deployment and use

1. Has Paperclip or Hermes been deployed to Azure with this code, in any form? The repository records no live run. [Issue 12](https://github.com/agenticcodingops/software-factory/issues/12) says WP12–16, "configuring and running one private instance", are tracked outside this repository. What is their status?
2. Does anyone other than the author use this repository or plan to adopt it?
3. What happened to the private kit source and its retirement (WP10)? The repository says only that WP10 is tracked elsewhere ([issue 12](https://github.com/agenticcodingops/software-factory/issues/12)).
4. What do Paperclip and Hermes do for the author day to day? The repository defines them only as "an agent control plane" and "an agent gateway" ([ADR 0001](../adr/0001-azure-deployment.md#context)).
5. How does this repository relate to the wider "software factory" name? The README speaks of agents that plan, develop, test and release, but the only component is the Paperclip and Hermes deployment. Which other components are planned, and when?
6. When is WP6 expected to finish, and when is v0.1.0 expected?

## Release and settings

1. Why is `RELEASE_PLEASE_TOKEN` not set? Every `Release` run on `main` has failed on it ([evidence](evidence.md#release-workflow-fails-on-every-push-to-main)). Is this deliberate until v0.1.0?
2. Which ruleset payloads, if any, are applied and active on the live repository and organization? The repository holds payloads but records no readback ([rulesets README](../../hosting/paperclip-hermes/rulesets/README.md)).
3. Has the immutable-releases setting been turned on? The operator accepted it for v0.1.0 on 2026-11-29 and noted it is a repository setting the operator applies ([adversarial review, Operator decisions](../research/factory-adoption-review.md#operator-decisions-2026-11-29)).
4. Is the Mend Renovate app installed? Has Renovate opened any PR here? The repository records none.
5. PRs 24 and 25 were merged by the operator's account; the others by the orchestrator machine user. What decided who merged?

## Measurements the repository does not hold

1. What does a running instance actually cost per month? The ADR's figures are UK retail estimates ([ADR 0001, Cost guardrails](../adr/0001-azure-deployment.md#cost-guardrails)).
2. How long does a restore take, and what recovery point does it achieve? The kit asks the operator to record both for pilot check 8 ([kit README](../../hosting/paperclip-hermes/kit/README.md#what-is-not-recovered)); no record is in the repository.
3. What were the results of the ADR's live self-tests 1–9 and the P1 denial test? None has run here ([ADR 0001, Workflows](../adr/0001-azure-deployment.md#workflows)).
4. How much did the automated reviews cost, in money or subscription usage?
5. How long did each work package take in human time, and how much of it was review and approval?
6. How many operator approvals does one upstream release need in practice? The ADR names approval fatigue as a risk ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)) but there is no measurement.
7. The README states a minimum of Docker Compose v2.33.1; CI only runs 5.8.1 ([README](../../README.md#local-checks); [ci/install-tools.sh](../../ci/install-tools.sh)). Has the stated minimum been tested?

## Who wrote what

1. Which agents or models authored each PR? Commits and PRs show the orchestrator machine user, not the model or tool behind it.
2. Which parts did the author write or edit by hand?
3. The research review was by "a different model family than the plan's author" ([adversarial review](../research/factory-adoption-review.md)). Which families were they?
4. Who ran the WP4 "independent pre-push review" and the WP5 "independent security review"? The audit files do not name the reviewer ([terraform review-audit](../../hosting/paperclip-hermes/terraform/review-audit.md); [bootstrap review-audit](../../hosting/paperclip-hermes/bootstrap/review-audit.md)).

## Failures and their causes

1. What was the root cause of the two `kit-e2e` failures on 2026-11-26? The repository shows the failing tests and the next commit's message, "fix(kit): make backup and upgrade recovery reliable", but not the diagnosis ([evidence](evidence.md#wp3-container-suite-failed-twice-then-passed-2026-11-26)).
2. Has any security incident or leaked secret occurred? The repository records none, and the deny-list cannot prove absence ([SECURITY.md](../../SECURITY.md)).

## Documentation conflicts

1. ADR 0001's header still says `hosting/paperclip-hermes/` and its implementation "are absent at this revision", while the code exists. The research plan calls that prose stale ([factory adoption plan](../research/factory-adoption-plan.md#current-state-and-target)). Will the ADR be revised, and when?
2. The ADR names ADR 0002, the pilot security model, in its planned layout ([ADR 0001, Repository layout](../adr/0001-azure-deployment.md#repository-layout)). It is not in this repository. Does it exist, and may an article cite it? The number 0002 now belongs to [another ADR, on change risk tiers](../adr/0002-change-risk-tiers.md).
