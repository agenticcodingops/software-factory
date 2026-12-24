# Evidence

> **Snapshot, not current status.** This page records the repository at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577) on 2026-11-30. Some statements are now out of date. For example, release [v0.1.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.1.0) was published on 2026-12-06, and quotes attributed to the README come from its earlier text. For current status, see the [README status table](../../README.md#status).

Only what this repository, its pull requests, issues and workflow runs record. All dates are UTC. Base URL: `https://github.com/agenticcodingops/software-factory`.

As of 2026-11-30 21:00 UTC. The tree was checked against `main` at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577). Workflow measurements below name their run or coverage range.

## Merged pull requests

The repository was created on 2026-11-26 ([initial commit `a860f0e`](https://github.com/agenticcodingops/software-factory/commit/a860f0e)). Size figures come from the GitHub pull request API unless marked as merge diffs.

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

Work-package issues closed: WP1–WP5 and WP7 ([issues 2–6 and 8](https://github.com/agenticcodingops/software-factory/issues/12)). WP6, WP8, WP9 and WP11 are open ([issue 12](https://github.com/agenticcodingops/software-factory/issues/12)).

## Review activity

From the pull request reviews API. Bots also post reviews as issue comments, which this count leaves out.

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

Run [46358009102](https://github.com/agenticcodingops/software-factory/actions/runs/46358009102), CI, push to `main` at `dcb7555`, 2026-11-30, about 16 minutes (05:12 to 05:28):

| Check | Result in the log |
| --- | --- |
| Tool unit tests (`hosting/paperclip-hermes/tools/tests`) | Ran 275 tests in 211.730s |
| Kit unit tests (`hosting/paperclip-hermes/kit/tests`) | 372 passed in 9.26s |
| Bats, `ci/tests` | 1..6 |
| Bats, bootstrap tests | 1..104 |
| Checkov | Passed checks: 22, Failed checks: 0, Skipped checks: 18 |
| `terraform test`, stack `host` | 24 passed, 0 failed |
| `terraform test`, stack `tailnet` | 10 passed, 0 failed |
| `terraform test`, stack `trust` | 30 passed, 0 failed |
| Renovate Python tests (`ci/renovate`) | Ran 99 tests in 32.126s |
| End | All repository checks passed. |

The stack order follows `ci/check-terraform.sh`, which walks the stacks in sorted order ([ci/check-terraform.sh](../../ci/check-terraform.sh)).

Run [46358009199](https://github.com/agenticcodingops/software-factory/actions/runs/46358009199), `kit-e2e`, same commit: "8 passed in 603.09s". The suite has eight test functions ([e2e/test_containers.py](../../hosting/paperclip-hermes/kit/e2e/test_containers.py)).

CI on `main` passed for every merge commit from `7f52ef0` (2026-11-26) to `dcb7555` (2026-11-30), except `2acf438`. Its run, [46323747243](https://github.com/agenticcodingops/software-factory/actions/runs/46323747243) on `2acf438`, was cancelled after 20 seconds. The next push started run [46323761591](https://github.com/agenticcodingops/software-factory/actions/runs/46323761591), which passed. The CI concurrency group cancels in-progress runs on the same ref ([ci.yml](../../.github/workflows/ci.yml)).

That measured range ends before PRs [31](https://github.com/agenticcodingops/software-factory/pull/31) and [45](https://github.com/agenticcodingops/software-factory/pull/45). Their merge commits are on `main` at `f8a6577`; CI results for those commits are not verified here.

## Failures and fixes

### WP3 container suite failed twice, then passed (2026-11-26)

- Run [45850153135](https://github.com/agenticcodingops/software-factory/actions/runs/45850153135), commit `c6f8902`: `test_upgrade_rollback` failed. Log: "ops-alert: rollback failed; use the off-site blob in last-backup.json for approved ph-restore".
- Run [45859491748](https://github.com/agenticcodingops/software-factory/actions/runs/45859491748), commit `8f2b364`: `test_dump_failure_keeps_old_stack_healthy` failed. Log: "ops-alert: previous stack restart failed after rollback-point failure". Two tests passed.
- Commit `bb2d6c7`, "fix(kit): make backup and upgrade recovery reliable". Run [45870907916](https://github.com/agenticcodingops/software-factory/actions/runs/45870907916) on it passed. Every later `kit-e2e` run listed for PR 17 and `main` passed.

### Release workflow fails on every push to `main`

All 11 `Release` runs on `main` failed, from [45846021571](https://github.com/agenticcodingops/software-factory/actions/runs/45846021571) (2026-11-26) through [46483860892](https://github.com/agenticcodingops/software-factory/actions/runs/46483860892) (2026-11-30 at 18:24:02 UTC). The log of run [46358009135](https://github.com/agenticcodingops/software-factory/actions/runs/46358009135) shows the first step, `test -n "$RELEASE_TOKEN"`, with an empty value and exit code 1. The README says the workflow "fails visibly" if the machine-user secret is missing ([README](../../README.md#releases-and-protection)). No release exists. The manifest version is `0.0.0` ([.release-please-manifest.json](../../.release-please-manifest.json)).

### Review findings recorded in the tree

- WP4: an independent pre-push review on 2026-11-26. Sixteen findings were accepted as valid. One claim within a finding, an apply-only failure, was declined with a source ([terraform review-audit](../../hosting/paperclip-hermes/terraform/review-audit.md#independent-pre-push-review-wp4fix4)).
- WP5: an independent security review. "Every finding is valid." The table lists 17 resolutions with regression tests ([bootstrap review-audit](../../hosting/paperclip-hermes/bootstrap/review-audit.md)).
- WP3: 17 findings fixed beyond the supplied review, each with regression coverage in the kit tests ([WP3 recovery audit](../wp3-recovery-audit.md)).
- Research: a review from "a different model family than the plan's author" on 2026-11-29 rejected A01, A06 and A07, deferred A03, and accepted A02, A04, A05 and A08 with changes ([adversarial review](../research/factory-adoption-review.md)).

### A measured gap in test discovery

On Python 3.11, `python -m unittest discover` over an empty directory prints "Ran 0 tests" and "OK" and exits 0 ([issue 27](https://github.com/agenticcodingops/software-factory/issues/27); [adversarial review, Method](../research/factory-adoption-review.md#method)). CI pins Python 3.11. CI now fails a suite that runs no tests ([test counts](../ci.md#test-counts)).

## Scheduled jobs

- `Renovate Paperclip index` ran on schedule three times, all successful: [46164180561](https://github.com/agenticcodingops/software-factory/actions/runs/46164180561) (2026-11-28), [46283551743](https://github.com/agenticcodingops/software-factory/actions/runs/46283551743) (2026-11-29), and a third run on 2026-11-30 at 20:20:32 UTC.
- `kit-e2e` has a weekly schedule as a job of CI, Monday 06:17 ([ci.yml](../../.github/workflows/ci.yml)). When it was a separate workflow, a scheduled run on 2026-11-30 at 15:56:02 UTC succeeded.

## Pinned upstream versions

Image digests were resolved on 25 November 2026 for Hermes `v0.23.4`, `postgres:17` and `caddy:2-alpine`, and on 23 December 2026 for Paperclip `2026.1214.0` ([kit README](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins)). Provider versions were resolved on 2026-11-26: AzureRM 4.81.0, AzAPI 2.14.0, Tailscale 0.30.0 ([terraform README](../../hosting/paperclip-hermes/terraform/README.md#version-decisions)).

## What is not evidence

No live deployment, restore, token exchange or cloud authorization is recorded. The bootstrap README calls its checks "offline implementation checks" ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md#acceptance-evidence)). The WP4 audit says Azure RBAC propagation, feature registration, BillingMonth support and live Logic Apps execution "remain instance acceptance gates" ([terraform review-audit](../../hosting/paperclip-hermes/terraform/review-audit.md#independent-pre-push-review-wp4fix4)).
