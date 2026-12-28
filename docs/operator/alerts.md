# Understand an alert

The workflows tell you about a problem with an issue in `<org>/<instance-repo>`. Each has the label `ops-alert`. List the open ones:

```sh
gh issue list --repo <org>/<instance-repo> --label ops-alert --state open --limit 200
```

The issue text starts with a hidden line `<!-- sf-alert kind=... target=... key=... -->`. The table uses the name after `kind=`. Mostly it
is also the start of the title, for example `expires: <target>`. Some titles are different, and the table shows them.

How to read the last column:

- **Yes**: a workflow closes the issue when its check is good again. Do not close it yourself: while the problem is there, the
  next run opens it again.
- **By hand**: no workflow closes it. Close it when you have done what the table says.

When a table says "report", send the name of the alert and the `refused:` or status line, and read
[How to report](README.md#how-to-report) first: that repository is public.

**If the server is fenced, do not start it**, whatever the tables say: read [An old server that is fenced](#an-old-server-that-is-fenced) first.

## Do something soon

| Alert | Meaning | What to do | Closes by itself |
| --- | --- | --- | --- |
| `dead-man` | the server was stopped without a backup, a stop has no backup, the server has run too long without a backup, or the backup records cannot be read | start the server with `ph-power`, then stop it with `ph-power` ([how](start-and-stop.md)). With `always_on`, do not stop it: run `ph-power` with `action=start`, also if the server is on. This takes a backup, and the next `ph-ops` run closes the issue. If only a nightly backup was missed, you can also wait: `ph-ops` takes one by day. If the text is about reading records, wait for the next `ph-ops` run. If it stays, report it. Between an upgrade and its finalize this is expected: [finish the upgrade](upgrade.md) first | Yes, by `ph-ops` |
| `backup-failed` | a backup failed. If it was the backup before a stop, the server was stopped all the same. With `always_on` it can also be the backup that `ph-ops` takes after a missed nightly one: then the server still runs | start the server with `ph-power`: this takes a new backup. If the run is not green, report it. Between an upgrade and its finalize this is expected: [finish the upgrade](upgrade.md) first | Yes, by the next `ph-ops` run after a later good backup of the same server. By hand if the server was removed or made new after the failure, or if the text has no `Failed at` time (from v0.11.0 or earlier). The one with `vault fence pending` closes when the vault move is past that step |
| `host-off` | a server with `always_on` is off, but it should run 24 hours a day. The usual reasons: the expiry date has passed, the cost forecast is too high, an Azure budget stopped it, a person stopped it, or Azure had a problem | find the reason, solve it, then start the server with `ph-power` ([the steps](cost.md#the-issue-host-off-target)). No workflow starts it for you | Yes, by the next `ph-ops` run after the server runs, `always_on` is off, or the VM is gone |
| `memory-kill` | in the last 7 days, Linux stopped processes on the server because they needed too much memory. The text says how many, and where. In an application: a job was stopped, for example a build. If only one application has a number, the other one kept running. `outside the two applications`: the whole server ran out of memory. In the first 7 days after the upgrade that brought the memory limits, this number can also contain processes of the two applications from before the upgrade | check that the applications open, and start the stopped job again. If it happens again, run fewer jobs at the same time, or [change the size](change-size.md) of the server. The limits of the applications are in [Memory limits](../../hosting/paperclip-hermes/kit/README.md#memory-limits) | Yes, by a `ph-ops` run while the server is on, when nothing was stopped for 7 days, or when the VM is gone (a parked target). If you destroy the target, or go back to a release that does not count this, close it by hand |
| `host-update` | the server updates Docker and Tailscale by itself, and that went wrong: the update failed or was cut off, the apps are not healthy since the update, or no update worked for 14 days, also when the update does not run any more | [the steps](automatic-updates.md#if-an-update-of-docker-or-tailscale-fails) | Yes, by a `ph-ops` run after a good update, or when the VM is gone. If you go back to a release that does not report this, close it by hand when the apps are well |
| `backup-verify-failed` | the weekly check found a backup that is missing, cannot be read, or is more than 20 percent smaller than the one before it | read the text. If you deleted much data, a smaller backup is right. Otherwise start the server with `ph-power` for a new backup, and report it | Yes, when the next weekly check is good, or when the backup, the day or the stop is too old for the check (45 to 47 days). With `always_on`, a missed nightly backup opens no issue if `ph-ops` took a new one soon after it |
| `stop-outstanding` | a workflow had to stop the server, and the stop is not confirmed. **You may still pay for it** | run `ph-power` with `action=stop`. If that fails, stop the VM in the Azure portal | Yes |
| `fenced-running` | a server whose status is `fenced` must stay off, but it is not off. Another server does its work or will do it, so two servers can do the same jobs, and you pay for both | stop it with `ph-power` and `action=stop`. If that is red and the VM has a lock, delete the lock and stop it again. Then lock it: [Make a replacement server](restore.md#cases-1-and-2-make-a-replacement-server), step 2. `ph-ops` does not stop it for you | Yes, by the next `ph-ops` run after the server is off or gone, or after the status is `active` again |
| `port-scan-open` | a public port of the server answers. `ph-deploy` and `ph-selftest` look for this, and `ph-ops` about once a week while the server is on | stop the server with `ph-power` and report the ports | Yes for the one from `ph-ops`: by a later `ph-ops` run that scans the server and finds no open port, by the next `ph-deploy` run that finds no open port, or when the server is gone. One from `ph-deploy` or `ph-selftest`: by hand |
| `disk-unprotected` | a teardown stopped while the data disk had no protection | do nothing else with this target. Follow [After an unprotected-disk notice](teardown.md#after-an-unprotected-disk-notice) | Yes, when the destroy is complete |
| `recipient-mismatch`, `recipient-unproven` | the workflow cannot prove that it talks to the right server, so it sent no secret | on a first install, see [B4](first-deploy.md#b4-when-the-run-stops). Later: report it | By hand |
| `merge-gate-missing` (from `ph-plan` the title is `Merge gate missing`) | the rules that protect `main` are not as they were set | repeat [A11](first-install.md#a11-rulesets-and-the-merge-gate-rulesets). If you did not change them, find out who did | Yes, by `ph-host-monitor` |
| `latch-write-failed` | the merge gate could not store its result | merge nothing, and report it | By hand |
| `group-squat-suspect` (from `ph-plan` the title is `Workflow shape suspect`) | a workflow file in your repository is not one that the product knows, or it was changed | look at the file and who changed it. If you did it on purpose, close the issue. If nobody knows it, remove the file and look for a stranger with write access | By hand |

## Cost and dates

| Alert | Meaning | What to do | Closes by itself |
| --- | --- | --- | --- |
| `cost-forecast` (the title can be `Park dispatch failed`) | the forecast is too high, or there is none yet | [The issue `cost-forecast`](cost.md#the-issue-cost-forecast-target) | Yes, also when the VM is gone |
| `cost-authz` | Azure did not let the workflow read the cost | [The issue `cost-authz`](cost.md#the-issue-cost-authz-target) | Yes, also when the VM is gone |
| `expires` | the expiry date of the server is near or has passed | [Renew the server's expiry date](renewals.md#renew-the-servers-expiry-date) | Yes |
| `token-expiry` | the GitHub token on the server expires within seven days, or its date is not known | [Renew the GitHub token](renewals.md#renew-the-github-token) | Yes, by the next `ph-ops` run |
| `worm-unlocked` | the pilot end date in the configuration has passed, and the pilot was not closed | see [Plan identities and pilot closure](../../hosting/paperclip-hermes/bootstrap/README.md#plan-identities-and-pilot-closure) | Yes |

## Deploy, upgrade and configuration

| Alert | Meaning | What to do | Closes by itself |
| --- | --- | --- | --- |
| `post-deploy-failed` | Verification rolled back the deploy, rejected the inputs or left no result | Open the linked run. If the result is missing, inspect the target now. See [post-deploy verification](../post-deploy.md) | By hand after checking the target |
| `deploy-failed` | a `ph-deploy` run stopped. With `resize-failed` in the text, a size change did not work. **If the text says `THE HOST IS OFF`, the apps are away until you act** | [When the run stops](first-deploy.md#b4-when-the-run-stops). For `resize-failed`: [the steps](change-size.md#if-the-run-stops-with-resize-failed) | By hand, when a later run ends well. A few close themselves |
| `push-target-ambiguous` | a merge started a `ph-deploy` run that did not know its target. Nothing was deployed | with `default-target-missing`, nothing: this is normal after a merge | By hand |
| `owner-trust-step` | a deploy ended well. You must now hand off the ops workflows | first install: [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step), then [C1](live-checks.md#c1-finalize-the-first-install). Upgrade: [steps 5 to 7](upgrade.md#5-check-the-applications) | Yes, by the finalize |
| `handoff-pending`, `handoff-expiring`, `handoff-expired` | the handoff after an upgrade is open, has less than two hours left, or is late | [step 6 of the upgrade](upgrade.md#6-hand-off-the-ops-workflows) | Yes, after the handoff |
| `sha-mismatch` | an ops workflow runs at another release than the server | during an upgrade, [finish the handoff](upgrade.md#6-hand-off-the-ops-workflows). Otherwise report it | Yes |
| `monitor-report-only` | `ph-host-monitor` is at another release than the ops workflows, so it only watches | [step 6 of the upgrade](upgrade.md#6-hand-off-the-ops-workflows), item 5 | Yes |
| `rollback-failed` with the title `Post-deploy verification for <target>` | The deployment check failed and its rollback command failed or timed out | Open the linked run and inspect the target now | By hand after recovery |
| `rollback-failed` | going back to the old release did not give a healthy server | do nothing else on the server, and report it | Only when a later rollback ends well |
| `rollback-failed` with the title `Host kit requires operator attention` | the software on the server reported a problem. It is not always a rollback: for example, the applications did not start again after a backup | after an upgrade or a rollback, do nothing else on the server. Otherwise start it with `ph-power` and check that the applications open. Report it in both cases | By hand |
| `trust-drift` (the title is `Trust drift`) | Azure differs from the trust configuration on `main` | if a pull request that changes `config/instance.tfvars.json` is open after a trust run, merge it first. Otherwise run the `trust` command of [A8](first-install.md#a8-create-the-vault-and-identities-trust) with `--apply` | Yes, after the next daily run without a change |
| `agent-unavailable` | the server did not answer the workflow | `ph-ops` tries again. If it stays for a day, start the server with `ph-power`. On a first install, see [B4](first-deploy.md#b4-when-the-run-stops) | Yes for the one from `ph-ops`. One from another workflow: by hand |
| `host-uninitialized` | the server has no complete install and no backup yet | finish the install ([B4](first-deploy.md#b4-when-the-run-stops)) | Yes for the one from `ph-ops`. One from another workflow: by hand |
| `selftest-failed` | a `ph-selftest` run found a fault. The text names the test | [Run the self-tests](live-checks.md#run-the-self-tests), the table at its end | By hand |

## Queue and cancelled runs

| Alert | Meaning | What to do | Closes by itself |
| --- | --- | --- | --- |
| `host-run-cancelled` | somebody or something cancelled a run while it used the server | look at the run. If you did not cancel it, find out who did. Dispatch it again if you still need it ([D3](alert-drills.md#d3-cancelled-run)). **After a cancelled `ph-deploy`, always check in Azure whether the server is on**, also when the text says nothing about it. If the run was changing the VM size, the server can be off: [what to do](change-size.md#if-the-run-stops-with-resize-failed) | By hand. It can open again until the run is 48 hours old |
| `approval-hold-cancelled` | a run waited too long for your approval and blocked a stop, so it was cancelled | dispatch it again, and approve it at once | By hand |
| `queue-overflow` | too many runs wait for this server | cancel the runs that you do not need | Yes |

## Restore, teardown and moves

| Alert | Meaning | What to do | Closes by itself |
| --- | --- | --- | --- |
| `restore-failed` | a restore run stopped. The applications stay stopped | [Get a working server back](restore.md), and report it | By hand |
| `restore-pending` | a restored server waits for the next step | do what the text says | Yes, when a later run approves the restored server. This release cannot do that, so by hand. Always by hand when the text is about a cutover, or when that server was removed or built again |
| `host-first-backup-failed` | a restored server has no first backup yet | report it | By hand |
| `teardown-failed` | a teardown stopped, or you must still delete the Tailscale device by hand | [Remove the server](teardown.md) | By hand |
| `decommission-unreachable` (the title is `Decommission requires approval`) | a server that you are removing cannot be reached | do what the text says | By hand |
| `old-trust-destroy` | after a move of the vault, the old one is not needed any more, but this release cannot remove it | do what the text says, and leave the issue open | Yes, but not in this release |
| `barrier-leak` | a move of the vault found files that it did not expect | stop the move and report it | By hand |

## An old server that is fenced

Another server does the work of a fenced one (`"status": "fenced"` in `config/targets/<target>.json`). **Do not start it**, whatever the tables above say.
`dead-man`, `backup-failed` and `host-first-backup-failed` then stay open on purpose: the newest data can be only on the disk of that
server. `backup-verify-failed` with `No successful data backup receipts found` stays open too, if that server
never had a good backup. Before you delete that disk, read them and check that you have all the data that you need. `ph-ops`
closes the other issues that ask for a server in use.

If the VM was gone before you fenced it, there can also be one `backup-verify-failed` issue for each day from the loss of the VM to the next
`ph-ops` run after the fence. The check cannot know on which day the VM went away. These issues close when the day is too old for the check.

If the whole resource group of that server is gone, `ph-ops` cannot see that the VM is gone. Its runs stay red with
`VM observation: failed`, and there is one more issue for each day, until the last start of the server is too old for the check (about 47 days).

## When the weekly port scan does not run

`ph-ops` scans the public address of the server about once a week, and only while the server is on. The Status issue shows the
result in the line that starts with `port scan:`. Only `no open port` means that the scan was complete. After `did not run` or
`NOT complete`, the next run tries again. `not due` shows the date of the last complete scan, which can be one of `ph-deploy`.

`did not run` has a reason: the server is off, a stop or the end of the job is near, or the address is not known. So a later run does
not always scan. If a scan is due and there is no record of a complete scan in the last 14 days, the `ph-ops` run is red. While the
server is off, or while an upgrade waits for its finalize, the run stays green without a scan. So a green run does not prove a scan:
look at the date.

If the line says that the address is not known, there is no weekly scan. The address is stored when the upgrade is finalized, or by a
`ph-deploy` run at the approved release. So [finalize the upgrade](upgrade.md#7-finalize). If it is finalized already, dispatch
`ph-deploy` again.

## Names that you do not get

- `disk`: no workflow of this release opens it.
- `kit-soak-failed` and `repository-rules`: only in the public repository of the product.

If the alert points to a problem that this page does not solve, see [Fix a server problem](troubleshooting.md).
