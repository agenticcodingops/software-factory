# First deploy: the first install run

This page continues the [bootstrap](first-install.md). Placeholders are the ones in
[Values you will use](first-install.md#values-you-will-use).

## B1. Before you dispatch

1. Confirm no VM exists in `<target-rg>`:
   `az vm list --resource-group <target-rg> --subscription <target-subscription-id> -o table`
   prints nothing.
2. Confirm the subscription can create the VM. `<vm-size>` is `vm_size` in
   `config/host-<target>.tfvars.json`; without it, `Standard_B4as_v2` (4 vCPUs) when `apps` has both
   apps and `Standard_B2as_v2` (2 vCPUs) with one. In the `vCPU headroom:` line that `trust` printed
   ([A8](first-install.md#a8-create-the-vault-and-identities-trust)), both `cores` (the regional
   total) and the family of the VM size must have at least as many vCPUs available as the size
   needs. Other deployments may have used some since, so read the numbers again now and subtract
   `Used` from `Limit`:
   `az vm list-usage --location <region> --subscription <target-subscription-id> -o table`.
   Check that the size is offered to you in the region:
   `az vm list-skus --location <region> --size <vm-size> --subscription <target-subscription-id> -o table`
   must list it with `None` under **Restrictions**. If Azure refuses the VM anyway, see
   "Only a disk exists" [below](#b4-when-the-run-stops).
3. Confirm it is more than 150 minutes before `shutdown_time` in `timezone`, and that you can
   approve within 60 minutes (the default `approval_hold_minutes`).

## B2. Dispatch and approve

1. Dispatch:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   ```

   Leave `stacks` at its default `tailnet,host`; a first install refuses anything else.

2. Open the run (`gh run list --repo <org>/<instance-repo> --workflow ph-deploy.yml --limit 1`).
   The `resolve` job finishes, then the `deploy` job waits for `production`.
3. An eligible reviewer ([Who approves a review](first-install.md#who-approves-a-review)) selects
   **Review deployments**, ticks **production** and selects **Approve and deploy**.

## B3. Read the log

Open the `deploy` job and expand the step that runs `sf-workflow.py deploy`. The same lines are
appended to the run's job summary and to the instance's `Status` issue. A first install prints
these lines in this order:

| Line | Meaning |
| --- | --- |
| `policy-lint: enforcing passed` | the committed policy passed enforcing lint |
| `host plan: plan-guard passed` | a non-applying host plan passed the plan guard |
| `<target>: headroom <n>` and `<target>: projected spending-limit date <date>` | the cost guard |
| `first install: fresh; VM absent` | the first-install path was chosen |
| `tailnet applied` | the hardened tailnet policy was applied |
| `tailnet policy verified (bytes)` | live check Q-D, first read-back ([Live checks](live-checks.md#q-d-tailnet-policy-read-back)); a release that sets `ACL_READBACK = "noop-and-committed-hash"` prints `tailnet policy verified (noop-and-committed-hash)` instead |
| `step-3 receipt recorded` | the VM exists and its creation record is stored |
| `recipient pin: <outcome>` | the host's delivery key is pinned |
| `tailnet policy verified (bytes)` | Q-D again, just before the join (same mode as the first line) |
| `join-tailnet policy receipt written` | the host wrote its join receipt |
| `tailnet node: recorded` or `tailnet node: unrecorded` | the host's tailnet node was or was not recorded (both are allowed) |
| `health: healthy` | the kit started and passed its health check |
| `port scan: no open port` | no public port answers |
| `installation complete` | `sf-approved-sha` is on the VM |
| `SF_HANDOFF_MANIFEST={...}` then `handoff manifest emitted; owner-trust-step raised` | the four ops caller refs to hand off |
| `maintenance cleared (60-second lapse)` | the run released its maintenance hold |

The run takes up to an hour. Expected end: the job succeeds, an issue titled
`owner-trust-step: <target>` (label `ops-alert`) is open, and the VM has the tag
`sf-approved-sha` equal to `<release-sha>`:

```sh
az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].tags" -o json
```

## B4. When the run stops

A stopped run prints `refused: <outcome>: <reason>: <guidance>` and, for most reasons, opens an
issue titled `deploy-failed: <target>`. The install is resumable: after fixing the cause,
dispatch the same command again; it continues at the recorded phase. A resumed run skips the steps
of the phases already recorded, so it prints fewer lines than the table in B3: for example, after
the join it prints only the first `tailnet policy verified` line.

Resuming needs the same release. If the fix is in a later release:

- **No VM and no disk exists in `<target-rg>`** (`az vm list` and `az disk list` with
  `--resource-group <target-rg>` print nothing): there is nothing to remove. Move the instance to
  the later release as below, then dispatch again.
- **The VM exists**: remove the stopped host first:
  [Remove a first install that stopped](teardown.md#remove-a-first-install-that-stopped).
- **Only a disk exists**: Azure refused the VM after the data disk was created, for example for
  quota or capacity. Fix the cause, then dispatch the same command again. The run prints
  `first install: continuing after a host apply that created no VM`, and uses the empty disk. It
  does this only if no VM ever attached that disk and it is the data disk in the Terraform state; otherwise it refuses with `restore-required`,
  and you must stop and report. To change the region or the release first, delete the disk: check
  that `az disk list --resource-group <target-rg> -o table` shows exactly one disk, and that
  `az disk show --ids <disk-id> --query "[diskState, lastOwnershipUpdateTime, LastOwnershipUpdateTime]"`
  prints `Unattached` and no time, then run `az disk delete --ids <disk-id>`.

To move the instance to a later release, do steps 1 to 3 of
[C2](live-checks.md#c2-upgrade-to-r2), with the later release as R2. Changing the caller alone is
not enough: Azure and Tailscale trust only the exact release you authorized, so the run would be
refused. From then on, `<release-tag>` and `<release-sha>` mean the later release in every step,
B6 included.

| Reason | What to do |
| --- | --- |
| `tailnet-policy-unverified` | follow [Q-D](live-checks.md#q-d-tailnet-policy-read-back) step 4: check the admin console for policy edits, retry the same release **once**, and stop and report if it fails again |
| `tailnet-not-hardened` | [A13](first-install.md#a13-tailnet-baseline-and-hardening) is not merged: `mode` must be `hardening` and `hardening_applied` `true` |
| `policy-lint-failed` | fix `config/tailnet/policy.hujson` on `main` |
| `headroom` or `cost-authz` | forecast headroom too low or unreadable; check `headroom`, `monthly_credit`, `billing_period_start_day` |
| `shutdown-window` | wait until more than 150 minutes before shutdown, or set `timezone` |
| `instance-setting-missing` | the named key is missing from `bootstrap.json` or the config, or `tailnet_operator_login` is not `name@domain` ([A12](first-install.md#a12-commit-the-instance-configuration)) |
| `merge-gate-missing` | [A11](first-install.md#a11-rulesets-and-the-merge-gate-rulesets) is not complete |
| `restore-required` | the target has old data, records or a disk: a first install never runs over them; report it |
| `tailnet-join-receipt-unavailable` | the host's receipt writer failed; dispatch again |
| `retry-later` | the new VM was still starting; dispatch again |
| `port-scan-open` | a public port answers: stop and report the ports |
| `deploy-failed` | read the reason after it (for example `host apply: ...`); report it |

> **Report back after B3:** the run URL, the result, every `refused:` line, every
> `tailnet policy verified` line, the `tailnet node:` line and the `recipient pin:` line.

## B5. Live check Q-D

Do [Q-D](live-checks.md#q-d-tailnet-policy-read-back) now, from the log of this run.

## B6. Hand off the ops callers (owner trust step)

The open `owner-trust-step: <target>` issue lists the four ops refs at `<release-sha>`. Within
24 hours:

1. In `<instance-dir>`, start from the current `main` on a new branch (A13 left you on another one):

   ```sh
   git switch main && git pull
   git switch -c chore/ops-callers
   ```

   Then add the four refs to `workflow_refs` in `config/instance.tfvars.json`, under a new `"ops"`
   key:

   ```json
   "ops": {
     "phOpsR1": "<source-repo>/.github/workflows/ph-ops.yml@<release-sha>",
     "phPowerR1": "<source-repo>/.github/workflows/ph-power.yml@<release-sha>",
     "phCostGuardR1": "<source-repo>/.github/workflows/ph-cost-guard.yml@<release-sha>",
     "phBackupVerifyR1": "<source-repo>/.github/workflows/ph-backup-verify.yml@<release-sha>"
   }
   ```

2. Repeat [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe) (probe, merge, approve, collect).
3. Rerun the [A8](first-install.md#a8-create-the-vault-and-identities-trust) `trust` command with `--apply`.

   Expected: besides the usual output,
   `Static caller changes staged in the private instance directory; submit them for CODEOWNER review.`
   It writes `.github/workflows/ph-ops.yml`, `ph-power.yml`, `ph-cost-guard.yml` and
   `ph-backup-verify.yml` with a `target-<target>` job pinned to `<release-sha>`.

4. Commit the configuration and the four callers on the branch from step 1, in one PR:

   ```sh
   cd <instance-dir>
   git add -A
   git status
   git commit -m "chore: ops callers"
   git push origin chore/ops-callers
   gh pr create --repo <org>/<instance-repo> --base main --head chore/ops-callers --fill
   ```

   Before committing, check that `git status` lists no ledger file from
   [A4](first-install.md#a4-make-the-instance-directory-a-working-copy). Get CODEOWNER approval and
   merge.
5. Confirm the handoff tool agrees, from the public checkout:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <deploy-run-id>
   python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo <org>/<instance-repo> --target <target>
   ```

   Expected: `CHECK ... ok` lines, then `already handed off: <target> callers are at <release-tag>`
   and `ph-host-monitor already at <release-tag>`. If either proposes a change, rerun it with
   `--apply`; it opens a PR that another account must approve (see the bootstrap README,
   "Deploy handoff", step 3).

From now on `ph-ops` runs on schedule for this target, including its nightly stop.

## B7. Finalize

Continue with [live test (c)](live-checks.md#live-test-c-install-finalize-upgrade-rollback): its
first step is the finalize of this install.
