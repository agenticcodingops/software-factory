# ADR 0002: Change risk tiers and required test evidence

- **Status:** Accepted, 2026-12-24. The operator accepted all eight recommended answers with the proposed numbers, and recorded a delegation for this repository: [decision on issue #23](https://github.com/agenticcodingops/software-factory/issues/23#issuecomment-8048778284).
- **Numbers:** the percentages, days and reviewer counts are first estimates. Nobody has measured them yet ([Risks and open questions](#risks-and-open-questions)).
- **Applies to:** this repository, and every repository that uses the factory's reusable checks (a "consumer").
- **Reopens:** A01, A03 and A04 item 2 of the [2026-11-29 adoption review](../research/factory-adoption-review.md). Decision 6 says why.
- **Notation:** "Operator" is the person accountable for a repository, as in [ADR 0001](0001-azure-deployment.md). "CI" is a workflow run that GitHub started for a commit, never a run on an agent's machine.
- **Numbering:** this ADR keeps the number 0002. ADR 0001 (layout) and issue #10 also use 0002 for a planned pilot security model ADR. That ADR is not written; it takes the next free number.

This ADR gives every change a risk tier, T0 to T3, computed by CI from the paths it touches. The tier says who may merge and release the change, and which test evidence CI must produce first. The checks described here do not exist yet, except where [Adoption in this repository](#adoption-in-this-repository) says so. Nothing in this repository has been tested on real Azure.

## What the operator decided

| # | Question | Decision |
| --- | --- | --- |
| 1 | May agents merge T0, T1 and T2 changes without asking? | Yes, when CI has produced all the evidence the tier requires. |
| 2 | Who merges T3 changes? | The operator, unless the operator has recorded a standing delegation for that repository. The delegation is in writing, names the T3 change kinds it covers, says when it ends, and can never cover the steps [Decision 2](#decision-2-who-may-merge-release-and-promote) reserves. This repository [has one](#delegation-for-this-repository). |
| 3 | How far may a T2 change release itself? | To a non-production stage that can be rolled back. Production needs the operator. |
| 4 | What are the mutation score floors for changed code? | T2: 70%. T3: 85%, and no survivor outside the reviewed list. A mutant that times out counts as detected, but a run fails when timeouts are more than 20% of the detected mutants. |
| 5 | How old may a scheduled signal be before it blocks releases? | 14 days. Weekly jobs can then miss one run. |
| 6 | How many reviewers must cover the exact head commit? | T2 and T3: 2 different reviewers. If quotas leave fewer, stop and ask the operator. |
| 7 | When does an evidence item start to block? | Per repository, once its risk map is merged and the item's check is part of the required status. Until then the repository's current merge rules apply. Once it blocks, changed code in a language or test runner that its check does not support fails, unless the base commit's risk map excludes that path with a reason. |
| 8 | Which ADR keeps the number 0002? | This one, because the follow-up issues already cite it. |

## Context

An agent that merges or releases its own work needs a written bar. Before this ADR there was none, and four gaps followed:

- **The agent judges its own risk.** Which changes need the operator is prose, so two agents can read it differently. No file maps a path to a risk, and no tool computes one.
- **Suites can be advisory.** A suite outside the required status can be red while the change merges. Here, one status named `checks` collects the suites, but no active ruleset requires it.
- **A pass can be empty.** On Python 3.11, `unittest discover` exits 0 when it finds no tests ([review, M1](../research/factory-adoption-review.md)). A skipped test does not fail a run either, and a test that never fails looks the same as a good one. This repository now fails most of its suites when they run no tests or skip a test marked as must-run (item b).
- **The released file is not what was tested.** v0.9.0 was published while CI on `main` was red ([CI and releases](../ci.md#releases-and-protection)), and nothing downloaded or tested its archive. [release.yml](../../.github/workflows/release.yml) now checks both before it publishes (item h).

The answer combines ideas that others already use. [DeadInternetStudios/100x-engineer-skill](https://github.com/DeadInternetStudios/100x-engineer-skill/tree/cba11d163f6c686bb22614e674d85e1d02f9e23b) (MIT licence) was the inspiration for these; no code or text is copied:

- one aggregate that always runs: `.github/workflows/ci.yml`, `scripts/ci-green.mjs`;
- tests proved against a planted defect: `verify/red/`;
- mutation testing with a floor: `lib/commands/verify.mjs`, `lib/mutate.mjs`;
- property tests with a seed: `skills/100x/assets/money-checks.test.mjs`;
- reviews bound to the exact head commit: `scripts/coderabbit-gate.mjs`;
- scheduled signals kept apart from hard gates: `.github/workflows/audit-status.yml`.

## Decision 1: four tiers, computed from paths

| Tier | What it covers | Examples |
| --- | --- | --- |
| **T0** | Prose that nothing executes and no agent or gate obeys | `docs/research/**`, a README that no test or gate reads |
| **T1** | Tooling, tests, CI helper scripts that are not gates, dependency patch updates | test files, a report formatter, a linter patch update |
| **T2** | Application behaviour | runtime code, kit scripts, APIs, user interfaces, plugin logic, dependency minor and major updates |
| **T3** | Anything that can change infrastructure, trust or the rules themselves, or cannot be undone | see the list below |

T3 covers:

- infrastructure code that is applied, and deploy or operations workflows;
- authentication, authorisation, secrets handling and data migrations;
- merge and release gates, their settings, floors, allowlists and planted-failure fixtures, and rulesets;
- the risk map and its checker, whatever tier the map gives them;
- agent rules and instructions (`AGENTS.md`, `CLAUDE.md`, routing rules), `CODEOWNERS`, and ADRs that set these rules, this one included;
- irreversible actions: tags, immutable releases, restore and destroy.

Rules:

1. **CI computes the tier.** The agent never chooses it, and cannot lower it with a label, a title or a comment.
2. **The highest tier wins.** A change takes the highest tier of any path it touches. A path that matches several rules takes the highest of them.
3. **No rule means T3.** A changed path that matches no rule in the risk map is T3 and is reported as `NO RULE`.
4. **Deleted files count, and so do both sides of a rename.** An empty list of changed paths is an error, not T0.
5. **Policy and gates never come from the change.** CI reads the map, floors and exemptions from the base commit. The gate workflow and its checker code come from a reviewed commit pinned by its full SHA: either a workflow that a ruleset requires, or a reusable workflow. On a pull request, GitHub runs the workflow files as the change has them, so without the pin a change could write its own result.
6. **Generated files take the tier of their generator.**
7. **Doubt goes up.** A comment in a code file has the tier of that file. A dependency update is T2 unless CI itself proves from the lock file that every version change is a patch. Rule 2 still applies: an update in a T3 file, such as an action pin in a gate workflow, stays T3.

In this repository, every workflow, Terraform stack or module, bootstrap script and ADR is T3, because the operator's [delegation](#delegation-for-this-repository) lists them as T3 kinds. The risk map (issue #69) has to say the same.

## Decision 2: who may merge, release and promote

"With evidence" means that CI reports every item the change owes as passed, or as not applicable with a computed reason or the risk-map rule that says so.

| Tier | May auto-merge | May auto-release (non-production) | May promote to production | Who decides otherwise |
| --- | --- | --- | --- | --- |
| **T0** | Yes, with evidence | Nothing to release | Nothing to promote | Operator |
| **T1** | Yes, with evidence | Yes, with evidence | No | Operator |
| **T2** | Yes, with evidence | Yes, with evidence, and it stops at a non-production stage | No | Operator |
| **T3** | No, unless a recorded delegation covers it | No, unless a recorded delegation covers it | No | Operator |

- **Reserved at every tier, with or without a delegation:** production deploys, changes to Azure, Cloudflare or GitHub settings, and the steps [ADR 0001](0001-azure-deployment.md#what-stays-manual) keeps manual or puts behind an approval. These include applying the `trust` stack, production deploy, restore and teardown. So is merging a change to a gate that no required gate from a reviewed commit has checked ([Decision 6](#decision-6-evidence-is-a-ci-artifact)).
- **Publishing an immutable release is T3,** even when every change in it is T0 to T2, because it cannot be undone. A delegation covers it only if it says so.
- **No tier weakens an existing control.** `CODEOWNERS`, rulesets, required environment reviewers and ADR 0001's approval gates still apply. A stricter repository rule wins.
- **Approval does not replace evidence.** A T3 change still owes its evidence. Only a written waiver with a reason and an expiry date removes an item, and adding a waiver is itself a T3 change.

### Delegation for this repository

The operator [recorded this standing delegation](https://github.com/agenticcodingops/software-factory/issues/23#issuecomment-8048778284) for this repository on 2026-12-24. The orchestrator is the agent that plans the work here and merges it.

- **What it covers.** The orchestrator may merge T3 pull requests here: workflows, Terraform, bootstrap, gates and their settings, agent rules and ADRs.
- **What each merge still needs.** The current merge rules apply to each one: green checks, a clean pass on the current head, two different review bots on it, and every comment answered.
- **When it ends.** When real data is on the server, or earlier when the operator says so. The orchestrator then records the end on issue #23.
- **Extended three times.** The delegation first ended with the first release that an operator can install. That was [v0.10.1](https://github.com/agenticcodingops/software-factory/releases/tag/v0.10.1), published on 2026-12-25. On the same day the operator [extended it to the next release](https://github.com/agenticcodingops/software-factory/issues/23#issuecomment-8079844285), because the server is only used for tests until then. On 2026-12-26, before v0.11.0, the operator [extended it again](https://github.com/agenticcodingops/software-factory/issues/23#issuecomment-8097124458), to the next release after v0.11.0. On 2026-12-27, before v0.12.0, the operator [replaced that end](https://github.com/agenticcodingops/software-factory/issues/23#issuecomment-8122485364): the delegation goes on until real data is on the server.
- **What it does not cover.** Publishing a release, production deploys, or changes to Azure, Cloudflare or GitHub settings.

**Changes to gates.** The question that the operator answered named gate changes among the merges that a delegation would cover, and so does the recorded comment. Neither mentions the reserved rule above. This is how this ADR reads them together. The rule reserves a gate change for the operator when no required gate from a reviewed commit has checked it. No such gate exists here yet. Until then the current merge rules apply, so the delegation also covers changes to gates. The reserved rule applies, even under the delegation, once an active ruleset requires a gate workflow of this ADR from a pinned, reviewed commit (Decision 1, rule 5). Gate settings here means files in this repository, such as a floor. A live GitHub setting stays with the operator.

## Decision 3: evidence items

The ids below are fixed. The risk map, the gate result and the checks use exactly these names. "Owed by" says how a change comes to owe the item: by its **tier**, or because a risk-map rule names the item for a **path**.

| Item | Evidence id | Starts at | Owed by | Proved |
| --- | --- | --- | --- | --- |
| a | `required-aggregate` | T0 | tier | before merge |
| b | `zero-test-guard` | T1 | tier | before merge |
| c | `red-green` | T2 | tier | before merge |
| d | `diff-mutation` | T2 | tier | before merge |
| e | `property-tests` | T2 | path | before merge |
| f | `contract-tests` | T2 | path | before merge |
| g | `iac-plan` | T2 | path | before merge, and again before apply |
| h | `artifact-verify` | T1 | path | at release |
| i | `post-deploy-smoke` | T2 | path | after deploy |
| j | `review-coverage` | T2 | tier | before merge |
| k | `gate-self-test` | T3 | path | before merge |

**a) `required-aggregate`.** Each repository has one required status. It always runs and always finishes. A needed job that failed, was cancelled, was skipped or is missing makes it fail. A suite that does not apply reports `not applicable` with a reason computed from the risk map, and it never stays pending. A path with no rule makes every suite apply.

**b) `zero-test-guard`.** Every required suite reports passed, failed, skipped and total counts. The suite fails if it ran no tests, ran fewer tests than its committed floor, or skipped a test marked as must-run. Security-critical tests are marked as must-run.

**c) `red-green`.** CI runs the tests that the change adds or edits against the base commit's source. At least one must fail there by assertion, and all of them must pass on the head. The item applies when a changed T2 or T3 path is not covered by [When c) and d) do not apply](#when-c-and-d-do-not-apply).

- When the item applies and the change adds or edits no test, it fails.
- An import error, a timeout or an unknown test runner is `unproven`, which counts as failed.
- A refactor that the base commit's risk map allows must pass on both commits instead.
- Only a CI run counts. A log or statement from an agent or a local machine does not.

**d) `diff-mutation`.** CI mutates only the changed code in T2 and T3 paths and compares the score with the tier's floor: T2 70%, T3 85%.

- Score = (killed + timed out) / (total - listed equivalents - mutants that failed to build or run). A mutant that no test covers counts as survived. A listed equivalent is a survivor on the reviewed list below.
- The report gives every count in that formula, the total, the score and the seed. It shows timeouts apart from kills, and the check fails when timeouts are more than 20% of the detected mutants (killed + timed out).
- Survivors that do not change behaviour go on a reviewed list with a one-line reason each. A listed survivor that no longer survives fails the check. At T3, any survivor that is not listed fails it too.
- Changed code that produces no mutants, or that no tool supports, fails, unless [When c) and d) do not apply](#when-c-and-d-do-not-apply) covers it.

**Note, 2026-12-26: how the first gate applies item d).** The orchestrator took these decisions while building [the gate](../../ci/diff-mutation.md) (issue #72). They sharpen the text above, and the last one relaxes it.

- **A kill needs a control.** A mutant counts as killed only if the same tests, in the same order, pass without a mutant just before and just after it. If they do not, the check fails.
- **The reviewed list comes from the base commit,** like every other exemption (Decision 1, rule 5). An entry that the change adds takes effect later. A T3 change with a true equivalent therefore needs two pull requests.
- **"Changed code that produces no mutants" is judged for each function, not for each file.** A changed function that the tool cannot mutate fails at T2 and T3, also when it stands inside another function. So does a change that produces no mutants at all.
- **Each changed line of a function is judged too** (added with issue #255), also in a function without any mutant. It matters when no mutant touches the line, or when the tool skips the code that changed on it: `isinstance()` or `len()` with their arguments, a default that is not a plain value, or a decorator inside a function. At T3, such a line fails when no test runs it, or when the tool skips the code that changed. Any other such line is listed, and at T2 all of them are. An `isinstance()` or `len()` call that is removed from a function that still exists also fails at T3 and is listed at T2, whether or not a mutant touches its line. The first version of this rule failed every such line at T3. That failed about two in three functions of this repository, also well-tested ones, and the only way out was an entry for the whole function, which then hid later gaps. An entry for lines now covers only those lines, and an entry for a removed call only that removal. A line without a readable record of the test run counts as not run. The guide names the lines that do not count and what still cannot be seen.
- **Every run starts from the files of the head commit** (added with issue #255). A test cannot detect a mutant with a file that an earlier run wrote in the repository.
- **Removed code is named.** A method removed from a class that still exists fails at T3, because the class then behaves like its parent.
- **What is only listed.** Next to code with mutants, these do not fail: code outside functions at T2, and at both tiers imports, the first line of a new class, a function with nothing to mutate, and other removed code. At T3, code outside functions fails, and so do the lines above.
- **The way out** for changed or removed code without mutants is an entry with a reason in the base commit's gate config. It is an exclusion for one function, or for some lines of it, instead of a whole path.

**e) `property-tests`.** Code that handles money, quotas, state machines or untrusted input has tests over generated inputs. The inputs include zero, negative, fractional, maximum and out-of-range values. The seed is printed, and running again with it repeats the run.

**f) `contract-tests`.** Each boundary between a client and an interface has a schema taken from the running service, or from the real definition when there is no service. The client's fixtures are checked against it. CI fails when either side changes alone.

**g) `iac-plan`.** Infrastructure changes have tests with mock providers, a policy scan and a saved plan. A check rejects any delete or replace in that plan. A destroy needs an explicit waiver from the operator, and only the saved plan may be applied.

**h) `artifact-verify`.** The artifact is built once. That exact file is tested, attested and given a checksum. After publishing, CI downloads it, checks its digest and attestation, and runs a test from it.

**i) `post-deploy-smoke`.** After a deploy, CI runs a smoke test against the artifact named by its digest. A failed, empty or cancelled smoke test rolls back to the last good artifact automatically and raises an alert.

**j) `review-coverage`.** At T2 and T3, at least 2 different reviewers have each reviewed the exact head commit, and every finding is fixed or answered.

- The author does not count as a reviewer. A review of an older commit does not count.
- A rate-limit notice, a quota notice or a skipped run is not a review, even if its status is green. A finished review does not prove that its findings were addressed.
- **If quotas or outages leave fewer reviewers, the agent stops and asks the operator.** It does not merge, and it does not count one reviewer twice.
- This ADR sets no minimum for T0 and T1.

**k) `gate-self-test`.** Every gate script and required job has a fixture with a planted failure. CI runs it and passes only if the gate rejects it.

### When c) and d) do not apply

Some T2 and T3 changes cannot make a test fail on the base commit, or have no code to mutate. CI decides this for each changed path, never the agent. CI decides each item on its own: it is `not applicable` only when every changed T2 or T3 path fits a row below for that item. The gate result names the row and quotes the risk-map rule or the computed reason.

| Case | How CI decides | What the change still owes |
| --- | --- | --- |
| Excluded path: prose, agent rules, workflow files, or code that no tool supports | A rule in the base commit's risk map excludes the path from the named item, with a reason | Every other item of its tier, and `gate-self-test` for a gate |
| Dependency update | Only dependency versions and digests changed, in files that the base map marks as dependency files | Every suite that the updated package can affect, run on the head, and `review-coverage` |
| Comment-only edit in a code file | A parser reads the same program from both commits, and no comment that steers a tool changed, such as a lint or type suppression | Every suite that the file can affect, run on the head, and `review-coverage` |

- If CI cannot decide, both items apply. A path with no rule always owes both.
- **Note, 2026-12-26 (item d):** "the same program" includes the order of its parts, so a moved function is not a comment-only edit. A changed docstring is one, although a program can read its docstrings. A change that only removes whole functions, classes or files has nothing to mutate, so item d) reports it as `not applicable` with the reason "code removed" and the names.
- Adding or widening an exclusion is a T3 change, and it takes effect only for later changes.
- An exclusion says that an item does not fit a path. A waiver ([Decision 2](#decision-2-who-may-merge-release-and-promote)) removes an item that does fit, so it needs an expiry date.

### Evidence levels

A result states how much it covered:

- **Exhaustive:** every case in a finite set was checked.
- **Bounded:** every case up to a stated limit was checked.
- **Sampled:** some cases were checked. The report gives the seed and "N of M".

A report quotes counts from CI artifacts, such as "412 passed, 0 failed, 3 skipped, 415 total". It never says only "tests pass".

## Decision 4: evidence by application type

In both tables, **T0** to **T3** means required from that tier upwards. **Advisory** means it runs on a schedule and never blocks a pull request. **N/A** is followed by the number of its reason in the list below. A repository with several types owes the evidence of each type for that type's paths. Where a tier here differs from "Starts at" in Decision 3, the tier here applies to that type.

Items owed by every change of the tier, plus the gate self-test:

| Application type | a `required-aggregate` | b `zero-test-guard` | c `red-green` | d `diff-mutation` | j `review-coverage` | k `gate-self-test` |
| --- | --- | --- | --- | --- | --- | --- |
| IaC module library | T0 | T1 | T2 | N/A (1) | T2 | T3 |
| IaC consumer or ops repository | T0 | T1 | T2 | N/A (1) | T2 | T3 |
| CMS theme or plugin | T0 | T1 | T2 | T2 | T2 | T3 |
| API service | T0 | T1 | T2 | T2 | T2 | T3 |
| Mobile app | T0 | T1 | T2 | T2 | T2 | T3 |
| CLI, plugin or developer tooling | T0 | T1 | T2 | T2 | T2 | T3 |
| Reusable workflow kit | T0 | T1 | T2 | T2 | T2 | T3 |
| Process or docs repository | T0 | N/A (2) | N/A (2) | N/A (2) | T2 | T3 |

Items owed only where a risk-map rule names them:

| Application type | e `property-tests` | f `contract-tests` | g `iac-plan` | h `artifact-verify` | i `post-deploy-smoke` |
| --- | --- | --- | --- | --- | --- |
| IaC module library | Advisory | T2 | T2 | T1 | N/A (3) |
| IaC consumer or ops repository | N/A (4) | N/A (5) | T2 | T3 (6) | T3 |
| CMS theme or plugin | T2 | T2 | N/A (7) | T1 | T2 |
| API service | T2 | T2 | N/A (7) | T1 | T2 |
| Mobile app | T2 | T2 | N/A (7) | T1 | T2 (8) |
| CLI, plugin or developer tooling | T2 | T2 | N/A (7) | T1 | N/A (3) |
| Reusable workflow kit | T2 | T2 | N/A (7) | T1 | N/A (3) |
| Process or docs repository | N/A (2) | N/A (2) | N/A (7) | N/A (9) | N/A (9) |

1. The planned mutation tools do not cover Terraform; mock-provider tests and `iac-plan` stand in. Scripts in the same repository count as developer tooling.
2. It has no code to test. If it gains scripts, they count as developer tooling.
3. It is not deployed on its own. `artifact-verify` tests the published version, and the consumer tests its deployment.
4. It holds settings, not calculations or parsers. Scripts in it count as developer tooling.
5. The plan already checks its inputs against the module's interface.
6. The saved plan is the artifact here: the plan that was checked is the plan that is applied. Every applied plan is T3, so the item starts there.
7. It contains no infrastructure code. If it does, those paths follow an IaC row.
8. A store build cannot always be replaced by the previous one. Release in stages, and stop the rollout when the smoke test fails.
9. It publishes and deploys nothing.

## Decision 5: hard gates and scheduled signals

- **A hard gate** runs on the change and decides whether it can merge or release. Items a) to k) are hard gates wherever Decision 4 requires them.
- **A scheduled signal** looks at the default branch over time: full mutation runs, drift plans, the age of pinned versions, readiness probes and advisory items. It opens or updates an issue. It never blocks a pull request.
- **A stale signal blocks releases, not merges.** A signal is stale when its last completed run on the default branch is older than 14 days. A run that was cancelled or did not finish does not count.

## Decision 6: evidence is a CI artifact

CI writes one gate result for each head commit. It holds the tier, each suite with its counts and evidence level, the red-green result, the mutation result and the review coverage. Merge tools and worker reports read that file, and no agent writes any part of it.

A reader trusts the file only after checking three things through the GitHub API: the expected workflow path, the pinned commit of the gate workflow (Decision 1, rule 5), and the exact head commit. A copy in the change, a comment or a report is not evidence.

A change that touches a gate, or the workflow that calls it, cannot rely on a result from its own version of them. Only a gate that a ruleset requires from a reviewed commit counts for it. If there is none, the operator decides, even under a delegation. The one exception is this repository until its checks block: see [Delegation for this repository](#delegation-for-this-repository).

What this does to the three reviewed items:

- **A01** was deferred until something consumed gate results. Merge tools and worker reports are now that consumer. Its open question was how to trust the file. This ADR's answer is the pinned gate of rule 5 together with the three checks above. This repository's CI now writes the [gate result](../gate-result.md). No merge rule requires the artifact yet. Its producer runs from the change, so rule 5 is still unmet. The artifact has no red-green, mutation or review coverage evidence.
- **A03** asked for a stage and profile contract. The risk map and the tier table take over the part that is needed now. A general description of stages stays deferred, because nothing would execute it.
- **A04 item 2** dropped a per-repository file with a `tier` and `protected_paths`, because a second policy source can drift. The risk map differs in two ways. CI enforces it, and it decides only what this ADR leaves to it: the tier of a path, extra items, and exclusions with a reason. It never replaces or relaxes `CODEOWNERS`, rulesets or environment reviewers.

## Adoption in this repository

State of `main` at commit `dd0d631`, 2026-12-24; rows d and h: 2026-12-27; rows a and i: 2026-12-28. This ADR fixes none of it.

| Item | Current state | Open work |
| --- | --- | --- |
| a `required-aggregate` | **Partial.** `checks` in [ci.yml](../../.github/workflows/ci.yml) always runs and needs `repository`, `bootstrap-tests`, `vulnerability-scope`, `vulnerabilities`, `journal-compat`, `kit-e2e-scope`, `kit-e2e` and, since issue #237, `kit-bootstrap`. A skipped scan, `kit-e2e` or `kit-bootstrap` passes only when its scope job says it is not needed. An active ruleset blocks deletion and force pushes on `main` and requires a pull request. Since 2026-12-27 a second one, `software-factory-checks`, requires `checks`, so a red `checks` stops a merge ([rules for `main`](../ci.md)). The workflow and its scripts run from the change itself, so rule 5 is not met. | Rule 5: a gate that runs from a reviewed commit. The stricter [public-repo.json](../../hosting/paperclip-hermes/rulesets/public-repo.json) is still an [operator step](../../hosting/paperclip-hermes/rulesets/README.md). Issue #70 is the reusable version. |
| b `zero-test-guard` | **Partial**, since #167. [ci/count_tests.py](../../ci/count_tests.py) fails a suite that ran no tests, ran fewer than its [floor](../../ci/test-counts.json), or skipped or lost a must-run test. It covers the CI, tools, kit, `journal-compat`, Renovate, Bats and Terraform suites. It does not cover `kit-e2e`, `kit-bootstrap`, the archive test at release or `ci/renovate/check.cjs`. For these suites it prints how many tests ran and were skipped, not passed and failed counts. The [action for other repositories](../test-count-guard.md) reports all four. The script and the floors come from the change itself, so rule 5 is not met. For another repository, the guide shows how to take the floors from the base commit. | The suites that are not covered. Floors from the base commit. |
| c `red-green` | **Advice only**, since #73. The `red-green` job of [ci.yml](../../.github/workflows/ci.yml) runs the changed unittest, pytest and Bats tests on both commits. `checks` does not need it, and on a pull request here it runs from the change itself, so rule 5 is not met. An exception in the test body also counts as red, and is labelled. It does not recognise dependency updates and comment-only edits. Since #263, its default does not enforce two rules of Decision 3. A change without a test that the job can run is `not-judged` and green. A changed test file without a runner is only listed, and the job is green when the other tests are good. The input `fail-on-not-judged` of [sf-red-green.yml](../../.github/workflows/sf-red-green.yml) makes both `unproven` and red. It is off by default, and it is off here. The default does enforce the rest: a selected test that did not run or could not start is `unproven` and red, and so is a file that `adapters` gives to an unknown runner. In both modes, a deleted or renamed test is only listed when another test is a proof. | Whether to require it is an operator decision. Requiring it also needs `fail-on-not-judged: true`. |
| d `diff-mutation` | **Partial**, since #245. The [reusable gate](../../ci/diff-mutation.md) supports Python with mutmut and JavaScript and TypeScript with StrykerJS and `node:test` on Node 24. It has a self-test. It does not run on the pull requests of this repository. Separately, [guard-mutation.yml](../../.github/workflows/guard-mutation.yml) runs weekly and by hand, and [covers `plan-guard.py`, `policy-lint.py`, `deny-list.py` and `check-mock-plans.py`](../../ci/mutation.toml). It fails on an unlisted survivor but has no score floor. It is a scheduled signal. | Jest, Vitest, JSX and C# remain open. |
| e `property-tests` | **Partial**, since #162. Generated tests cover the [plan guard and the deny-list](../../hosting/paperclip-hermes/tools/tests/test_guard_properties.py) and the [restore input](../../hosting/paperclip-hermes/kit/tests/test_restore_fuzz.py). They run in `checks` with a fixed seed and a bounded number of examples, and a manual CI run can ask for more. The seed is not printed, and no rule says which other paths need such tests. | Issues #36 and #37 are still open. Issue #69 is for the rule. |
| f `contract-tests` | **Partial.** The `journal-compat` job makes the previous release's kit read and recover from new upgrade journals. Offline tests check the instance template's callers, and since #166 they check the template's [JSON Schemas](../../templates/instance/schemas) against the code that reads the same files. There is no general rule. | Issue #69 for the rule |
| g `iac-plan` | **Partial.** CI runs mock-provider tests, TFLint, Checkov and tests of [plan-guard.py](../../hosting/paperclip-hermes/tools/plan-guard.py), which rejects unsafe plans. No live plan has been run from this repository. | First install |
| h `artifact-verify` | **Partial**, since #147 and #161. Before it publishes, [release.yml](../../.github/workflows/release.yml) requires a green CI run on `main` for the release commit, downloads the uploaded archive and compares it with that commit, runs the kit's tests from an archive with the same digest, and attests that digest. After publishing it compares only the digests that GitHub reports. It does not download the published archive, check its attestation or run a test from it. v0.10.1 and v0.11.0 were published this way. | The steps after publishing: download the published archive, check its attestation and run a test from it. For v0.10.1, the checksum, the content and the attestation of the published archive were checked separately (issue #11). |
| i `post-deploy-smoke` | **Offline only.** The kit's upgrade rollback runs against containers in `kit-e2e`, and `ph-selftest` is tested against a fake Azure. No host exists. The reusable version for other repositories is [sf-post-deploy.yml](../../.github/workflows/sf-post-deploy.yml), since #76 ([guide](../post-deploy.md)). Its self-test runs on GitHub with a planted good and a planted broken deployment; no real deployment has used it. | A first real use |
| j `review-coverage` | **Missing as a check.** Bot reviews run, but no tool checks who reviewed the head commit. The active ruleset sets the number of required approvals to 0, and a count in a ruleset cannot tell two bots apart. | None yet |
| k `gate-self-test` | **Partial.** Several gates have planted-failure tests, such as the [deny-list](../../deny-list/README.md), the [release-notes gate](../../ci/renovate/test_release_notes_gate.py) and the [test-count guard](../../ci/tests/count-tests.bats). Nothing checks that every gate has one. | Issue #70 |

The [risk map](../../risk-map/README.md) reports the tier of a change and blocks nothing yet. The [consumer template](../../templates/consumer/README.md) wires the gates together for another repository. No repository uses it yet. Coverage has a floor for [five guard scripts](../../ci/coverage-floors.json) only.

## Consequences

- An agent can merge most changes without asking, and the reason is a CI result that anyone can read.
- T3 changes wait for the operator unless a delegation covers them. In this repository T3 is a large share, because workflows, Terraform, bootstrap and gates are all T3. When the [delegation](#delegation-for-this-repository) ends, those merges wait for the operator.
- Each repository has to maintain a risk map. A new folder without a rule is T3, so forgetting one costs time, not safety.
- CI takes longer at T2 and T3, mainly for mutation testing and the second test run.
- Until the follow-up work lands, agents have no computed tier to rely on, and current merge rules stay in force.

## Alternatives considered

- **Keep risk judgement in prose.** It costs nothing to build, but it is the present state: nobody can check it, and the agent that wants to merge does the judging.
- **A per-repository contract file, as in A04.** It would list tiers, protected paths and allowed effects as statements that nothing enforces. The risk map keeps the useful part, and CI enforces it.
- **A ledger of properties for all code, with a content hash on each entry.** It gives the strongest link between code and proof, but every edit changes the ledger. That costs too much across many repositories. Property tests cover only the code that needs them.
- **One bar for every change.** It is simpler, but either typo fixes wait for mutation tests or workflow changes merge without the operator.

## Risks and open questions

1. **The numbers are first estimates.** The mutation floors (70% for T2 and 85% for T3) and the timeout limit (20%) have not been measured on a consumer's code. They must be measured: record real scores, then confirm or change the numbers.
2. **The T2 release limit** depends on a non-production stage that can be rolled back. A repository without one cannot release T2 changes automatically.
3. **The review minimum** (2 different reviewers) can stop work when bot quotas run out. That is intended, but if it happens often the operator has to add a reviewer or change the number.
4. **The stale limit** (14 days) blocks an urgent release if a scheduled job has been broken for two weeks. The operator can waive it for one release.
5. **A weaker test is only T1.** The count floor catches deleted tests, but not a test whose assertion was softened. Mutation testing sees that only when the code changes too. The scheduled full run is the backstop.
6. **Tools do not cover every language.** The first red-green and mutation tools will not support every test runner, Terraform tests included. Unsupported code fails unless the base commit's risk map excludes its path with a reason, so a repository should add those exclusions before an item starts to block. Each exclusion is a gap that the operator accepts in writing.
7. **The issue drafts differ in three places.** The implementation should follow this ADR.
   - Issue #69: its risk-map format has no field for an exclusion or for dependency files.
   - Issue #73: it fails every T2 or T3 change that selects no test, unless it is an allowed refactor. This ADR also accepts the cases in [When c) and d) do not apply](#when-c-and-d-do-not-apply).
   - Issue #74: it never allows `not applicable` on a T3 change. This ADR allows it for those cases, and when a risk-map rule shows that a suite cannot be affected. It never allows it for a path without a rule.

## Follow-ups

- Issue #69 (see sibling issue: Risk-map schema and checker)
- Issue #70 (see sibling issue: Reusable fail-closed aggregate check)
- Issue #71 (see sibling issue: Reusable zero-test and skip guard)
- Issue #72 (see sibling issue: Reusable diff-scoped mutation gate with tier floors)
- Issue #73 (see sibling issue: Red-then-green CI job)
- Issue #74 (see sibling issue: Gate-result contract)
- Issue #75 (see sibling issue: Consumer template)
- Issue #76 (see sibling issue: Reusable post-deploy verification and rollback contract)
