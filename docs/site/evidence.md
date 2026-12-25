# Evidence

> Checked on 2026-12-25 against commit [`ca09eb3`](https://github.com/agenticcodingops/software-factory/commit/ca09eb3). For current status, see the [README status table](../../README.md#status).

This page is a record of dated events. It holds only what this repository, its pull requests, issues and workflow runs record. All dates are UTC. Older entries describe the state on their date, not today.

## Merged pull requests

The repository was created on 2026-11-26 ([initial commit `a860f0e`](https://github.com/agenticcodingops/software-factory/commit/a860f0e)). Size figures come from the GitHub pull request API unless marked as merge diffs. This first table is complete up to 2026-11-30.

| PR | Merged | Work package | Change size |
| --- | --- | --- | --- |
| [14](https://github.com/agenticcodingops/software-factory/pull/14) | 2026-11-26 | Claude review and mention workflows | 2 files, +458 / −0, 2 commits |
| [13](https://github.com/agenticcodingops/software-factory/pull/13) | 2026-11-26 | WP2: import the Compose kit | 36 files, +5,029 / −0, 1 commit |
| [1](https://github.com/agenticcodingops/software-factory/pull/1) | 2026-11-26 | ADR 0001 | 1 file, +682 / −0, 4 commits |
| [16](https://github.com/agenticcodingops/software-factory/pull/16) | 2026-11-26 | WP1: scaffold, CI, deny-list, release automation, ruleset payloads | 35 files, +13,345 / −6, 4 commits |
| [18](https://github.com/agenticcodingops/software-factory/pull/18) | 2026-11-26 | WP4: Terraform modules, stacks and guards | 83 files, +5,663 / −22, 5 commits |
| [19](https://github.com/agenticcodingops/software-factory/pull/19) | 2026-11-26 | WP5: operator bootstrap, OIDC probe, recovery helpers | 23 files, +4,225 / −10, 3 commits |
| [17](https://github.com/agenticcodingops/software-factory/pull/17) | 2026-11-26 | WP3: host upgrade, recovery and hardening | 33 files, +4,622 / −293, 10 commits |
| [20](https://github.com/agenticcodingops/software-factory/pull/20) | 2026-11-28 | WP7: Renovate presets and release-notes gate | 39 files, +7,845 / −5,058, 60 commits |
| [26](https://github.com/agenticcodingops/software-factory/pull/26) | 2026-11-29 | Factory adoption research and its adversarial review | 4 files, +1,906 / −0 |
| [24](https://github.com/agenticcodingops/software-factory/pull/24) | 2026-11-29 | WP6 part: `id-sf-mint`, per-file federation allowlist | 19 files, +3,648 / −160, 35 commits |
| [25](https://github.com/agenticcodingops/software-factory/pull/25) | 2026-11-29 | WP6 part: `sf-host-agent` and fail-closed cloud-init | 16 files, +3,918 / −25, 20 commits |
| [30](https://github.com/agenticcodingops/software-factory/pull/30) | 2026-11-30 | WP6 part: run-command rights on the drill resource group | 8 files, +416 / −23, 3 commits |
| [31](https://github.com/agenticcodingops/software-factory/pull/31) | 2026-11-30 | WP6 part: shared workflow runtime, self-checkout, workflow policy and host-tool installer | 46 files, +6,643 / −0 (merge diff, [`e7e4cc1`](https://github.com/agenticcodingops/software-factory/commit/e7e4cc1)) |
| [45](https://github.com/agenticcodingops/software-factory/pull/45) | 2026-11-30 | Tool docs: global/nonlocal handling and Rule H path-binding residual | 1 file, +6 / −1 (merge diff, [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577)) |
| [47](https://github.com/agenticcodingops/software-factory/pull/47) | 2026-11-30 | Branch coverage report for the kit and the tools | 6 files, +87 / −4, 1 commit |

Later pull requests that changed what a user can do or trust. This list is a selection. The [list of merged pull requests](https://github.com/agenticcodingops/software-factory/pulls?q=is%3Apr+is%3Amerged) is complete. The [changelog](../../CHANGELOG.md) has the features and fixes of each release.

| PR | Merged | What it added |
| --- | --- | --- |
| [46](https://github.com/agenticcodingops/software-factory/pull/46), [49](https://github.com/agenticcodingops/software-factory/pull/49) | 2026-12-05 | Vulnerability scan of images and dependencies; mutation testing of the plan guard |
| [53](https://github.com/agenticcodingops/software-factory/pull/53) | 2026-12-05 | Instance merge gate |
| [54](https://github.com/agenticcodingops/software-factory/pull/54), [64](https://github.com/agenticcodingops/software-factory/pull/64) | 2026-12-06 | Ops workflows; `ph-plan`, `ph-tailnet-import` and `ph-host-monitor` |
| [85](https://github.com/agenticcodingops/software-factory/pull/85) | 2026-12-07 | `ph-deploy`, `ph-selftest` and `ph-rotate-age` |
| [89](https://github.com/agenticcodingops/software-factory/pull/89) | 2026-12-07 | `ph-restore` and `ph-teardown` |
| [92](https://github.com/agenticcodingops/software-factory/pull/92), [96](https://github.com/agenticcodingops/software-factory/pull/96) | 2026-12-13, 2026-12-14 | `ph-vault-move`; `ph-move` |
| [103](https://github.com/agenticcodingops/software-factory/pull/103) | 2026-12-14 | Instance repository template |
| [121](https://github.com/agenticcodingops/software-factory/pull/121) | 2026-12-18 | Staged fetch, re-authorization of a restored VM and device delete, all switched off |
| [132](https://github.com/agenticcodingops/software-factory/pull/132), [148](https://github.com/agenticcodingops/software-factory/pull/148) | 2026-12-23, 2026-12-24 | First-install guide with live checks; alert drills |
| [146](https://github.com/agenticcodingops/software-factory/pull/146), [147](https://github.com/agenticcodingops/software-factory/pull/147) | 2026-12-24 | `kit-e2e` is part of the required `checks`; a release is published only after CI on `main` passes |
| [152](https://github.com/agenticcodingops/software-factory/pull/152), [158](https://github.com/agenticcodingops/software-factory/pull/158) | 2026-12-24 | Fixes for defects that stopped every first install; a first install in two runs |
| [161](https://github.com/agenticcodingops/software-factory/pull/161) | 2026-12-24 | Build provenance attestation, for releases after v0.9.0 |
| [163](https://github.com/agenticcodingops/software-factory/pull/163) | 2026-12-24 | Option for an operator who works alone |
| [162](https://github.com/agenticcodingops/software-factory/pull/162), [167](https://github.com/agenticcodingops/software-factory/pull/167), [174](https://github.com/agenticcodingops/software-factory/pull/174) | 2026-12-24 | Generated tests for the guards; a suite that runs too few tests fails; coverage floors |
| [173](https://github.com/agenticcodingops/software-factory/pull/173), [175](https://github.com/agenticcodingops/software-factory/pull/175) | 2026-12-24 | The kit can come from a fork; timed backup and restore, and a weekly soak run |
| [179](https://github.com/agenticcodingops/software-factory/pull/179), [180](https://github.com/agenticcodingops/software-factory/pull/180) | 2026-12-25 | [ADR 0002](../adr/0002-change-risk-tiers.md) on change risk tiers, accepted on 2026-12-24; a risk map that reports the tier of a change and blocks no merge |

Work packages: WP1 to WP5 and WP7 were closed by 2026-11-28, and WP8 on 2026-12-24. WP6, WP9 and WP11 were still open then ([issue 12](https://github.com/agenticcodingops/software-factory/issues/12)).

## Releases

Each release was published on the date shown. No record exists of any of them being installed on Azure.

| Release | Published | Note |
| --- | --- | --- |
| [v0.1.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.1.0) | 2026-12-06 | First release |
| [v0.2.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.2.0), [v0.3.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.3.0), [v0.4.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.4.0) | 2026-12-07 | |
| [v0.5.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.5.0) | 2026-12-13 | |
| [v0.5.1](https://github.com/agenticcodingops/software-factory/releases/tag/v0.5.1), [v0.6.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.6.0), [v0.7.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.7.0) | 2026-12-14 | Immutable releases were turned on after v0.7.0 |
| [v0.7.1](https://github.com/agenticcodingops/software-factory/releases/tag/v0.7.1) | 2026-12-15 | First immutable release. It has no kit archive ([issue 117](https://github.com/agenticcodingops/software-factory/issues/117)) |
| [v0.8.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.8.0) | 2026-12-18 | |
| [v0.9.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.9.0) | 2026-12-23 | Cannot complete a first install |

For later releases, see the [releases page](https://github.com/agenticcodingops/software-factory/releases).

## Review activity

From the pull request reviews API, for pull requests 16 to 30. Later ones were not counted. Bots also post reviews as issue comments, which this count leaves out.

| PR | Review records by account |
| --- | --- |
| 16 | orchestrator machine user 7, claude[bot] 1, coderabbitai[bot] 2 |
| 17 | orchestrator machine user 41, chatgpt-codex-connector[bot] 3, claude[bot] 3, coderabbitai[bot] 5 |
| 18 | orchestrator machine user 26, chatgpt-codex-connector[bot] 3, claude[bot] 2, coderabbitai[bot] 4 |
| 19 | orchestrator machine user 4, chatgpt-codex-connector[bot] 1, claude[bot] 1 |
| 20 | orchestrator machine user 19, chatgpt-codex-connector[bot] 2, claude[bot] 1, coderabbitai[bot] 8 |
| 24 | orchestrator machine user 9, coderabbitai[bot] 1 |
| 25 | orchestrator machine user 19, coderabbitai[bot] 5 |
| 26 | orchestrator machine user 9, chatgpt-codex-connector[bot] 1, coderabbitai[bot] 5 |
| 30 | coderabbitai[bot] 1 |

On PR 30 the Claude review was an issue comment naming head `186f264` with "No issues found" ([PR 30 comments](https://github.com/agenticcodingops/software-factory/pull/30)). On the same PR the orchestrator declined one CodeRabbit finding with a stated reason ([PR 30 comments](https://github.com/agenticcodingops/software-factory/pull/30)).

## Measured CI numbers on `main`

Two runs show how the tests grew. Both are CI runs for a push to `main`:

- Run [46358009102](https://github.com/agenticcodingops/software-factory/actions/runs/46358009102), at `dcb7555`, 2026-11-30, about 16 minutes (05:12 to 05:28).
- Run [51684328340](https://github.com/agenticcodingops/software-factory/actions/runs/51684328340), at [`d4e2802`](https://github.com/agenticcodingops/software-factory/commit/d4e2802), 2026-12-24, about 33 minutes (23:12 to 23:46).

| Check | 2026-11-30 | 2026-12-24 |
| --- | --- | --- |
| Tool unit tests (`hosting/paperclip-hermes/tools/tests`) | Ran 275 tests in 211.730s | Ran 1406 tests in 1470.210s |
| Kit unit tests (`hosting/paperclip-hermes/kit/tests`) | 372 passed in 9.26s | 648 passed in 53.63s |
| Bats, `ci/tests` | 1..6 | 1..14 |
| Bats, bootstrap tests | 1..104 | 1..194 |
| Checkov | 22 passed, 0 failed, 18 skipped | 22 passed, 0 failed, 18 skipped |
| `terraform test`, stack `host` | 24 passed, 0 failed | 26 passed, 0 failed |
| `terraform test`, stack `tailnet` | 10 passed, 0 failed | 13 passed, 0 failed |
| `terraform test`, stack `trust` | 30 passed, 0 failed | 32 passed, 0 failed |
| Renovate Python tests (`ci/renovate`) | 99 tests | 106 tests |
| Container suite `kit-e2e` | 8 passed in 603.09s ([run 46358009199](https://github.com/agenticcodingops/software-factory/actions/runs/46358009199)) | 10 passed in 698.28s |
| End | All repository checks passed. | All repository checks passed. |

The stack order follows `ci/check-terraform.sh`, which walks the stacks in sorted order ([ci/check-terraform.sh](../../ci/check-terraform.sh)). On 2026-11-30 `kit-e2e` was a separate workflow; since PR 146 it is a job of CI.

CI on `main` passed for every merge commit from `7f52ef0` (2026-11-26) to `dcb7555` (2026-11-30), except `2acf438`. Its run, [46323747243](https://github.com/agenticcodingops/software-factory/actions/runs/46323747243) on `2acf438`, was cancelled after 20 seconds. The next push started run [46323761591](https://github.com/agenticcodingops/software-factory/actions/runs/46323761591), which passed. At that time a new push cancelled the run in progress on the same branch. Since [PR 146](https://github.com/agenticcodingops/software-factory/pull/146), a push to `main` no longer cancels an older run ([ci.yml](../../.github/workflows/ci.yml)).

CI also passed for the two merges that followed: run [46480362425](https://github.com/agenticcodingops/software-factory/actions/runs/46480362425) at `e7e4cc1` and run [46483860943](https://github.com/agenticcodingops/software-factory/actions/runs/46483860943) at `f8a6577`.

## Failures and fixes

### WP3 container suite failed twice, then passed (2026-11-26)

- Run [45850153135](https://github.com/agenticcodingops/software-factory/actions/runs/45850153135), commit `c6f8902`: `test_upgrade_rollback` failed. Log: "ops-alert: rollback failed; use the off-site blob in last-backup.json for approved ph-restore".
- Run [45859491748](https://github.com/agenticcodingops/software-factory/actions/runs/45859491748), commit `8f2b364`: `test_dump_failure_keeps_old_stack_healthy` failed. Log: "ops-alert: previous stack restart failed after rollback-point failure". Two tests passed.
- Causes, as the pull request records them. The first failure: PostgreSQL ran out of locks during a restore in a single transaction ([comment](https://github.com/agenticcodingops/software-factory/pull/17#issuecomment-7197754366)). The second: the runner's Docker Compose 2.38.2 rejected `compose start --wait`, and that failed restart hid the injected dump error ([comment](https://github.com/agenticcodingops/software-factory/pull/17#issuecomment-7199720741)).
- Commit `bb2d6c7`, "fix(kit): make backup and upgrade recovery reliable", fixed the second. Run [45870907916](https://github.com/agenticcodingops/software-factory/actions/runs/45870907916) on it passed.

### Release workflow fails on every push to `main`

**Fixed on 2026-12-06.** From 2026-11-26 to that day, all 22 `Release` runs on `main` failed, from [45846021571](https://github.com/agenticcodingops/software-factory/actions/runs/45846021571) to [47629610089](https://github.com/agenticcodingops/software-factory/actions/runs/47629610089). The log of run [46358009135](https://github.com/agenticcodingops/software-factory/actions/runs/46358009135) shows the cause: the first step, `test -n "$RELEASE_TOKEN"`, had an empty value, because the machine-user secret `RELEASE_PLEASE_TOKEN` was not set. The workflow is built to fail visibly in that case. The first green run was [47629618369](https://github.com/agenticcodingops/software-factory/actions/runs/47629618369) on 2026-12-06, and v0.1.0 followed on the same day.

### The kit archive of v0.7.1 could not be attached (2026-12-15)

Run [49460460719](https://github.com/agenticcodingops/software-factory/actions/runs/49460460719) failed with `HTTP 422: Cannot upload assets to an immutable release`. Immutable releases had just been turned on, and the workflow still published a release before it uploaded the files ([issue 117](https://github.com/agenticcodingops/software-factory/issues/117)). [PR 119](https://github.com/agenticcodingops/software-factory/pull/119) changed the order: the files go on a draft first. v0.7.1 stays without a kit archive ([Releases and protection](../ci.md#releases-and-protection)).

### CI on `main` was red for five days, and two releases were published in that time (2026-12-18 to 2026-12-23)

From run [50360917606](https://github.com/agenticcodingops/software-factory/actions/runs/50360917606) (2026-12-18) to run [51356014598](https://github.com/agenticcodingops/software-factory/actions/runs/51356014598) (2026-12-23), no CI run on `main` was green. The vulnerability scan failed in each of these ten runs, and one run also failed `Repository checks`. The Release workflow did not look at CI then, so it published v0.8.0 and v0.9.0 seconds after their CI runs on `main` had started. Both runs failed later: [50404560554](https://github.com/agenticcodingops/software-factory/actions/runs/50404560554) for v0.8.0 and [51326380572](https://github.com/agenticcodingops/software-factory/actions/runs/51326380572) for v0.9.0. [PR 143](https://github.com/agenticcodingops/software-factory/pull/143) moved Paperclip to a newer version and renewed the documented exceptions, and run [51459294023](https://github.com/agenticcodingops/software-factory/actions/runs/51459294023) was green again. [PR 147](https://github.com/agenticcodingops/software-factory/pull/147) then made green CI on `main` a condition for every release.

### Releases up to v0.9.0 could not complete a first install (found 2026-12-24)

The offline tests did not catch this, and no real host had been built. Among the defects: the workflows used a wrong path for the kit on the host, the kit's scripts were not executable, and the host had no account to sign in with ([PR 152](https://github.com/agenticcodingops/software-factory/pull/152)). The secrets that an operator must supply also had no way to reach the host during the install ([PR 158](https://github.com/agenticcodingops/software-factory/pull/158)). The fixes are tested offline. A live install has not confirmed them.

### Review findings recorded in the tree

- WP4: an independent pre-push review on 2026-11-26. Sixteen findings were accepted as valid. One claim within a finding, an apply-only failure, was declined with a source ([terraform review-audit](../../hosting/paperclip-hermes/terraform/review-audit.md#independent-pre-push-review-wp4fix4)).
- WP5: an independent security review. "Every finding is valid." The table lists 17 resolutions with regression tests ([bootstrap review-audit](../../hosting/paperclip-hermes/bootstrap/review-audit.md)).
- WP3: 17 findings fixed beyond the supplied review, each with regression coverage in the kit tests ([WP3 recovery audit](../wp3-recovery-audit.md)).
- Research: a review from "a different model family than the plan's author" on 2026-11-29 rejected A01, A06 and A07, left A03 to the operator, and accepted A02, A04, A05 and A08 with changes ([adversarial review](../research/factory-adoption-review.md)). ADR 0002 later reopened A01, A03 and one part of A04 ([ADR 0002](../adr/0002-change-risk-tiers.md)).

### A measured gap in test discovery

On Python 3.11, `python -m unittest discover` over an empty directory prints "Ran 0 tests" and "OK" and exits 0 ([issue 27](https://github.com/agenticcodingops/software-factory/issues/27); [adversarial review, Method](../research/factory-adoption-review.md#method)). CI pins Python 3.11. Since [PR 167](https://github.com/agenticcodingops/software-factory/pull/167) on 2026-12-24, CI fails a suite that runs no tests or too few ([test counts](../ci.md#test-counts)).

## Scheduled jobs

- `Renovate Paperclip index` is scheduled every day. Every run from 2026-11-28 to 2026-12-24 succeeded; the first was [46164180561](https://github.com/agenticcodingops/software-factory/actions/runs/46164180561).
- CI runs every week, Monday 06:17, with `kit-e2e` as one of its jobs ([ci.yml](../../.github/workflows/ci.yml)).
- `Guard mutation testing` runs every week ([guard-mutation.yml](../../.github/workflows/guard-mutation.yml)). Run [50730830384](https://github.com/agenticcodingops/software-factory/actions/runs/50730830384) on 2026-12-21 succeeded.
- `Kit soak` runs the nightly backup 30 times in a row, every Sunday ([Weekly soak run](../ci.md#weekly-soak-run)). Its first run on `main`, started by hand on 2026-12-24, passed ([51684331548](https://github.com/agenticcodingops/software-factory/actions/runs/51684331548)).

## Pinned upstream versions

Image digests were resolved on 25 November 2026 for Hermes `v0.23.4`, `postgres:17` and `caddy:2-alpine`, and on 23 December 2026 for Paperclip `2026.1214.0` ([kit README](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins)). Provider versions were resolved on 2026-11-26: AzureRM 4.81.0, AzAPI 2.14.0, Tailscale 0.30.0 ([terraform README](../../hosting/paperclip-hermes/terraform/README.md#version-decisions)).

## What is not evidence

No live deployment, restore, token exchange or cloud authorization is recorded. A green CI run proves the kit in containers and the rest offline, not on Azure. The bootstrap README calls its checks "offline implementation checks" ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md#acceptance-evidence)). The WP4 audit says Azure RBAC propagation, feature registration, BillingMonth support and live Logic Apps execution "remain instance acceptance gates" ([terraform review-audit](../../hosting/paperclip-hermes/terraform/review-audit.md#independent-pre-push-review-wp4fix4)).
