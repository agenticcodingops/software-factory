# Fix a server problem

Use this page when a run is red, a command stops, an issue opens or the server does not answer. It tells you where the
answer is, what is safe to do, and how to report a problem without private names.

**Nobody has installed this product on a real server yet.** The messages on this page come from the code and its tests. The words in
`<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use).

## Do these three things first

1. **Do not repair anything by hand.** Do not delete a VM, a disk, a backup, a lock or a Terraform state, and do not start the VM with
   `az vm start`, unless a page here gives you that command for your case. A workflow that stops has a reason, and mostly
   you can go on from there.
2. **Find the message.** The [next part](#find-the-message) shows how.
3. **Look it up** in [Where to look](#where-to-look). If a page says "dispatch again once", start the workflow again one time. If the same message
   comes back, stop and [report it](#report-a-problem).

Reading is always safe: a run, its summary, the `Status` issue and the alert issues.

## Find the message

**A workflow is red.** List the runs, then print the log of the steps that failed:

```sh
gh run list --repo <org>/<instance-repo> --limit 10
gh run view <run-id> --repo <org>/<instance-repo> --log-failed | grep -E 'refused|fail|invalid|missing|recipient-|unavailable|incomplete|retry-later|error|untrusted'
```

Expected: one or more lines. Each begins with the job, the step and the time. After them comes the message, for example
`refused: refused: schedule-mismatch: ...`. The last name before the explanation is the **reason**, here `schedule-mismatch`.
The word `refused` can be there twice. If the command prints nothing, open
the run in the browser and read the last lines of the red step.

**`ph-ops`, `ph-power`, `ph-cost-guard` or `ph-backup-verify` is red**, and the log says only `ops-failed: one or more duties failed; see Status`. Then the
details are in the issue `Status` of your instance repository. [Print it](#print-the-status-issue), and find the part of
the workflow and the server. The line of a check that failed gives its name and the cause, for example
`stop: failed: stop-failed: deallocation not confirmed`. The cause can also be `HTTP <status>`, the answer of a service such as Azure or
GitHub, or the name of an error in the code, for example `KeyError`. Look for the check in
[Checks in the Status issue](#checks-in-the-status-issue).

**In v0.12.0 and older** the line gives no cause: it ends with `failed; inspect the private run journal`. That journal does not exist, and the
log does not have the cause either. Use the name of the check.

**A bootstrap command stops.** The last line starts with `REFUSED:`. Every command without `--apply` is a dry run and safe to repeat.

### Print the Status issue

Each part of this issue belongs to one workflow and one server. GitHub hides the names of the parts on the web page, so print the text:

```sh
gh issue list --repo <org>/<instance-repo> --state open --limit 200 --json title,body \
  --jq '.[] | select(.title == "Status") | .body'
```

A part starts with a line such as `<!-- sf-status writer=ph-ops.yml target=<target> -->`. `writer=` names the workflow. The lines below it
are the result of its last run.

## Where to look

| What you see | Read |
| --- | --- |
| `REFUSED: ...` from `sf-bootstrap.sh` (`"$B"`) | The step of [Prepare a first install](first-install.md) that you are in. For `trust`: [When `trust` stops](first-install.md#when-trust-stops). For `age-key`: the end of [A9](first-install.md#a9-create-the-backup-key-age-key) |
| `ph-deploy` is red | [Reasons of a stopped run](first-deploy.md#reasons-of-a-stopped-run). At the end of the first run of an install, `operator-secrets-required` is expected |
| `ph-deploy` is red with `resize-failed` | [If the run stops with `resize-failed`](change-size.md#if-the-run-stops-with-resize-failed). **The server can be off** |
| `terraform-failed` | [Find the reason that Azure gave](first-deploy.md#find-the-reason-that-azure-gave) |
| `ph-teardown` is red | [Destroy](teardown.md#destroy-the-host) or [park](teardown.md#park-instead-of-destroy), the table after the steps. With `NOTICE URGENT`: [After an unprotected-disk notice](teardown.md#after-an-unprotected-disk-notice), and nothing else before that |
| `ph-selftest` is red | [Run the self-tests](live-checks.md#run-the-self-tests), the table at its end |
| `ph-restore`, `ph-move` or `ph-vault-move` is red | Parts of these are [switched off](../site/limits.md#what-it-does-not-do-yet). To get data back: [Get a working server back](restore.md) |
| An issue with the label `ops-alert` | [Understand an alert](alerts.md): what each one means, and whether it closes by itself |
| A mail or an issue about cost | [What each cost alert means](cost.md#what-each-alert-means-and-what-to-do) |
| The server is off | Normally it stops every day: [start it again](start-and-stop.md#start-it). With `always_on`, read [the issue `host-off`](cost.md#the-issue-host-off-target) first |
| The server is on, but no page opens, or you cannot sign in | [You are locked out](break-glass.md#first-look-for-a-simple-cause): begin with the simple causes |
| The server or its data is gone or bad | [Which case is yours](restore.md#which-case-is-yours) |
| A reason that none of these pages has | [Other reasons](#other-reasons), below |

## Other reasons

| Message | Meaning | What to do |
| --- | --- | --- |
| `login-failed`, in a step that runs `sf-workflow.py login` | Azure did not accept the sign-in of the workflow. Azure trusts only the exact release that you authorized | First install: check that [A8](first-install.md#a8-create-the-vault-and-identities-trust) ended well with `--apply`. After an upgrade: [step 2](upgrade.md#2-let-azure-and-tailscale-trust-the-new-release) is not complete, or for `ph-ops`, `ph-power`, `ph-cost-guard` and `ph-backup-verify` [step 6](upgrade.md#6-hand-off-the-ops-workflows). Then dispatch again once |
| `untrusted-context: default branch required` | the run did not start from `main` | dispatch it with `--ref main` |
| `untrusted-context: merge-gate-missing` | the rules that protect `main` are not as they were set | [A11](first-install.md#a11-rulesets-and-the-merge-gate-rulesets) |
| `not-before` | `not_before` in `config/instance.tfvars.json` is a time in the future, or not a valid time. `ph-deploy` refuses until then | wait, or change or remove the setting in a pull request |
| `callers-unreadable` | the run could not read or understand the files `ph-ops.yml`, `ph-power.yml`, `ph-cost-guard.yml` and `ph-backup-verify.yml` in `.github/workflows/` of your instance repository | look at the last changes to these files. If somebody edited one by hand, put it back in a pull request. If nobody did, GitHub may not have answered: dispatch again once |
| `release-tag-unavailable` | the line `uses:` in `ph-deploy.yml` of your instance repository does not end with the SHA and then `# <release-tag>`, or GitHub does not confirm that the tag has this SHA | compare the line with [step 3 of an upgrade](upgrade.md#3-move-the-workflows-to-the-new-release) |
| `target-not-active`, `target-fenced` | the `status` in `config/targets/<target>.json` does not allow this run | do what the text of the message says. A fenced server must stay off |
| `invalid-request: no VM`, from `ph-power` | Azure has no VM for this target. It was never created, or a teardown removed it | nothing to start. To install: [Create the server](first-deploy.md) |
| `stop-failed`, from `ph-teardown` | Azure did not confirm that the server is off. Nothing was deleted. **The server can be on, and you pay for it** | read the lines after it: the run can try once more. Then dispatch the teardown again |
| `VM size: stop-failed ...` or `VM size: start-failed ...`, from `ph-deploy` | Azure did not confirm the stop or the start during a size change | the run ends with `resize-failed`: [the steps](change-size.md#if-the-run-stops-with-resize-failed) |
| `host-status-unavailable`, from `ph-teardown` | the run could not read the state of the server. Nothing was planned or deleted | dispatch again once. If it comes back, report it |
| `urgent-marker-unavailable`, from `ph-teardown` | the run could not open its warning issue on GitHub. Nothing was deleted, but the server, if there still is one, is off: **the applications are away**. In v0.12.0 and older the message says `nothing was changed`, but the server is off there too | dispatch the teardown again |
| `fingerprint-missing`, from `ph-rotate-age` | `age_recipient` or `age_fingerprint` is missing in `config/instance.tfvars.json` on `main` | [A9](first-install.md#a9-create-the-backup-key-age-key) writes both, and [A12](first-install.md#a12-commit-the-instance-configuration) brings them to `main` |
| `unexpected-failure` or `workflow request failed` | an error that the code does not know. Its text is left out on purpose, because it could contain a secret | after `ph-teardown` or `ph-restore`, change nothing and report it with the lines before it. After any other workflow, dispatch again once |

## Checks in the Status issue

A check that failed stands in the `Status` issue as `<check>: failed: <cause>`, or in v0.12.0 and older as `<check>: failed; ...`. The usual ones:

| Check | What to do |
| --- | --- |
| `start` | Azure did not show the server as running within ten minutes. Start [`ph-power`](start-and-stop.md#start-it) again once. If it fails again, look for the [reason that Azure gave](first-deploy.md#find-the-reason-that-azure-gave) |
| `host services` | the server is on, but its applications did not start. Run the same `ph-power` command again: it also works on a running server. If it fails again, report it |
| `stop` | the server may still be on. Do what [`stop-outstanding`](alerts.md) says |
| `re-mint` | the server did not get a new credential for its backups. The next `ph-ops` run tries again. If it stays for a day, report it |
| `cost forecast`, or the text `Azure has no cost forecast for this subscription.` | [The issue `cost-forecast`](cost.md#the-issue-cost-forecast-target). In the first week of a subscription this is normal |

For any other check, wait for the next scheduled run. If the check fails again, report the line.

## Report a problem

**If it is a weakness that somebody could attack, do not open an issue.** Follow the [security policy](../../SECURITY.md).

For everything else, [open an issue](https://github.com/agenticcodingops/software-factory/issues/new/choose) at `<source-repo>`. **It is public.**
The rules for what you may write are in [How to report](README.md#how-to-report). This table shows the most important ones:

| Write | Leave out |
| --- | --- |
| the release that you installed, for example `v0.12.0` | the names of your organization, your private repository and your server |
| the step of the guide, or the name of the workflow with its date and time | the URL of a run, an issue or a pull request, because it contains these names |
| the line with the message, with `<...>` in place of each private value | IDs of Azure, addresses, logins and mail addresses |
| what you expected, and what you did after it | every secret, key and token, and the content of your data |

Do not paste a whole log, and do not attach a screenshot that shows your names. One line with the reason helps more.

**Next:** [Understand an alert](alerts.md)
