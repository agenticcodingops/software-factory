# Create the server

You come from [Prepare a first install](first-install.md) with steps A1 to A13 done. At the end of this page the server runs, you are
signed in, and it stops by itself every day.

**Nobody has done these steps on a real server yet.** They come from the code and its tests. When a step behaves differently, stop and
report it.

![Seven steps from top to bottom. 1, on your computer: prepare with steps A1 to A13. 2, on GitHub: approve run 1. It ends red, and this is expected. 3, on the server: enter two secrets. 4, on GitHub: approve run 2. It ends green. 5, in your browser: sign in. 6, on GitHub: allow the ops workflows within 24 hours after run 2. 7: do the live checks, and only then use real data.](../images/first-install.svg)

The install takes **two runs of the same workflow, each with its own approval**:

1. Run 1 creates the server, writes its settings and joins it to your tailnet. Then it stops on purpose,
   because the server needs two secrets that only you may enter. **This run ends red. That is expected.**
2. You enter the secrets on the server, over Tailscale SSH.
3. Run 2 starts the applications, takes the first backup and ends green.

Begin early in the day. **Approve** each run more than 150 minutes before `shutdown_time`: the run looks at the clock
after your approval, not when you start it. Nobody has measured the times: allow up to two hours for run 1 and one hour for run 2.

The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use). "Host" and "server" are the
same: see [Words that all pages use](README.md#words-that-all-pages-use). If a run stops with another reason than this page expects, go to
[When the run stops](#b4-when-the-run-stops).

## B1. Before you dispatch

"Dispatch" means: start a workflow by hand, with a `gh workflow run` command.

1. Check that no VM exists in `<target-rg>`:
   `az vm list --resource-group <target-rg> --subscription <target-subscription-id> -o table`
   prints nothing.
2. Check that the subscription can create the VM. `<vm-size>` is `vm_size` in
   `config/host-<target>.tfvars.json`; without it, `Standard_B4as_v2` (4 vCPUs) when `apps` has both
   apps and `Standard_B2as_v2` (2 vCPUs) with one.
   - Enough vCPUs: `az vm list-usage --location <region> --subscription <target-subscription-id> -o table`.
     Subtract `CurrentValue` from `Limit`. Both `cores` (the regional total) and the family of the VM size must have at least as many
     vCPUs available as the size needs. `trust` printed the same numbers in its `vCPU headroom:` line
     ([A8](first-install.md#a8-create-the-vault-and-identities-trust)), but other deployments may have used some since.
   - The size is offered to you in the region:
     `az vm list-skus --location <region> --size <vm-size> --subscription <target-subscription-id> -o table`
     must list it with `None` under **Restrictions**. A restriction with `type: Zone` is fine too, because the server uses no
     availability zone.

   If Azure refuses the VM anyway, see "Only a disk exists" [below](#b4-when-the-run-stops). `vm_size` accepts only some families, and you can
   [change the size](change-size.md) after the install.
3. Check that it is more than 150 minutes before `shutdown_time` in `timezone`, and that you can
   approve within 60 minutes (the default `approval_hold_minutes`).
4. Check that you have the GitHub token of `<machine-user>`, not one of your own account, and the API key for Hermes if you install it, from
   [Application accounts](first-install.md#application-accounts), and that `fixture_repository` and
   `hermes_model` are in `config/instance.tfvars.json` on `main`. If an organization must approve the
   GitHub token, wait for the approval. Once run 1 has created the host, only the same release can finish the
   install. To use another release, you must remove the host first ([B4](#b4-when-the-run-stops)).
5. On your computer in the tailnet, run `tailscale status`. It must list this computer with
   `<tailnet-login>`.

## B2. Dispatch and approve

1. Start run 1:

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
appended to the run's job summary and to the instance's `Status` issue. Run 1 prints these lines in
this order:

| Line | Meaning |
| --- | --- |
| `policy-lint: enforcing passed` | the committed policy passed enforcing lint |
| `host plan: plan-guard passed` | a non-applying host plan passed the plan guard |
| `<target>: headroom <n>` and `<target>: projected spending-limit date <date>` | the cost guard. While Azure has no cost forecast and you use `override_cost=true`, you see one line instead: `<target>: headroom/projected spending-limit date unavailable: ...`. That is expected |
| `<target>: override_cost=true ...` | only with `override_cost=true`. `skipped the refusal cost-authz: ...`: there was no usable forecast, or the setting `headroom` is missing or wrong. `skipped the refusal headroom: ...`: there is a forecast, and without the input the run would have stopped, because the credit is too low. Read the two numbers and check your costs now. `was not needed: ...`: leave the input out next time. Releases up to v0.11.0 do not print this line. It has offline tests only |
| `first install: fresh; VM absent` | the first-install path was chosen |
| `tailnet applied` | the hardened tailnet policy was applied |
| `tailnet policy verified (bytes)` | live check Q-D, first read-back ([Prove that it works](live-checks.md#q-d-tailnet-policy-read-back)); a release that sets `ACL_READBACK = "noop-and-committed-hash"` prints `tailnet policy verified (noop-and-committed-hash)` instead |
| `step-3 receipt recorded` | the VM exists and its creation record is stored |
| `recipient pin: <outcome>` | the host's delivery key is pinned. The run can wait most of an hour before this line, while the new host checks its data disk |
| `tailnet policy verified (bytes)` | Q-D again, just before the join (same mode as the first line) |
| `join-tailnet policy receipt written` | the host wrote its join receipt |
| `tailnet node: recorded` or `tailnet node: unrecorded` | the host's tailnet node was or was not recorded (both are allowed) |
| `expires: renewed to <date>; ...` | the [server's expiry date](renewals.md#renew-the-servers-expiry-date) is now 30 days after this run |
| `The host is ready for its secrets. ...`, then one `tailscale ssh ...` line per secret and one `gh workflow run ...` line | the commands for [B3a](#b3a-set-the-two-secrets-and-start-run-2) |
| `refused: refused: operator-secrets-required: ...` | the planned stop |
| `maintenance cleared (60-second lapse)` | the run released its maintenance hold |

Expected end of run 1: the job **fails** with `operator-secrets-required`, and the VM stays on. The
stop opens no alert issue. If the run stopped with another reason, go to
[B4](#b4-when-the-run-stops).

## B3a. Set the two secrets and start run 2

1. On your computer in the tailnet, copy the commands from the end of the log and run them one at a
   time. They look like this, with your host's real name in place of `<host-dns-name>`. Write that
   name down: you need it for every sign-in.

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl secret set github-token
   tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl secret set openai-api-key
   ```

   The log shows only the secrets that are missing, so without Hermes there is only the first line. The
   name in the second line depends on `hermes_provider`: `openai-api-key`, `azure-openai-api-key` or
   `anthropic-api-key`. Keep `-t` after the host name: `tailscale ssh` rejects an option before it.

   Tailscale may ask you to sign in again: open the link that it prints. Then the prompt `Secret:`
   appears. Paste the value and press Enter. **The prompt shows nothing while you paste.** Never add
   the value to the command itself.

   Expected: each command ends without a message. If it prints an error, fix the
   cause and run it again until it ends without a message. For `github-token` the host asks GitHub when the token expires:

   - `GitHub rejected this token`: the value is wrong, incomplete or revoked. Copy the whole token
     again, or create a new one.
   - `The host cannot reach api.github.com` or `GitHub answered with HTTP status ...`: the token may be
     fine. Try again later.
   - `GitHub token has no real expiration header`: create a token with an expiry.

   If the token expires before run 2, run 2 stops at the same point again and asks for `github-token`.

   Nothing asks the provider if the API key for Hermes works. The command refuses only a key that clearly
   belongs to another provider, and the login of a Claude plan. If you stored a wrong value, run the same
   command again.

2. Wait until both commands have ended. An open `Secret:` prompt blocks the host, and run 2 then stops
   with `install-settings-refused`.
3. Start run 2: dispatch the same workflow again and approve it as in [B2](#b2-dispatch-and-approve). It must again
   be more than 150 minutes before `shutdown_time`:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   ```

You can do this on another day. Azure turns the VM off at `shutdown_time`, and `ph-power` cannot start
it before the install is complete. If the host is off, dispatch `ph-deploy`: it starts the VM and stops
again at the same point with the host on. Then set the secrets and dispatch once more.

Run 2 prints the first lines of the table above again, with `first install: resume; VM present`, one
`tailnet policy verified` line and `recipient pin: kept`. It skips the join and goes on:

| Line | Meaning |
| --- | --- |
| `health: healthy` | the kit started and passed its health check |
| `port scan: no open port` | no public port answers |
| `expires: renewed to <date>; ...` | the server's expiry date is now 30 days after this run |
| `SF_HANDOFF_MANIFEST={...}` then `handoff manifest emitted; owner-trust-step raised` | `sf-approved-sha` is on the VM, and these are the four ops caller refs to hand off |
| `installation complete` | the install is recorded as complete |
| `maintenance cleared (60-second lapse)` | the run released its maintenance hold |

Expected end: the job succeeds, an issue titled `owner-trust-step: <target>` (label `ops-alert`) is
open, and the VM has the tag `sf-approved-sha` equal to `<release-sha>`:

```sh
az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].tags" -o json
```

[B4](#b4-when-the-run-stops) is only for a run that stopped. It is after B7.

> **Report back after run 2** ([without private names](README.md#how-to-report)): the date, the result and the duration of both runs, every `refused:`
> line, every `tailnet policy verified` line, the `tailnet node:` line, the `recipient pin:` lines, and
> whether the commands in B3a worked as written.

## B5. Live check Q-D

Do [Q-D](live-checks.md#q-d-tailnet-policy-read-back) now, from the logs of both runs.

## First sign-in

Do this right after run 2 succeeds. Use a browser on your computer in the tailnet. `<host-dns-name>` is
the name in the commands of [B3a](#b3a-set-the-two-secrets-and-start-run-2). Skip the app that you did
not install.

### Paperclip

1. Open `https://<host-dns-name>/`. The first page can take a minute, while Tailscale gets the
   certificate.
2. Select **Sign in / Create account** and create your account in this Paperclip. It is a new account:
   it is not your GitHub or Tailscale login.
3. On the page **Finish setting up this Paperclip**, select **Claim this instance**. Expected:
   **You're the instance admin**. The first account that claims becomes the administrator, so do not
   leave this step for later.

   You need no claim link. `sfctl claim-url` reports `No claim URL available` on a new install, because
   Paperclip writes such a link only for an instance that ran without sign-in before.

### Hermes

1. Read the generated password and store it in your password manager. The command prints it in your
   terminal, so clear the screen afterwards:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo cat /opt/software-factory/current/.secrets/hermes-dashboard-basic-auth-password
   ```

2. Open `https://<host-dns-name>:9443/` and sign in as user `operator` with that password.

### Next steps

You are now signed in. To connect the coding agent, Hermes and GitHub inside Paperclip, follow
[Private HTTPS and operator sign-in](../../hosting/paperclip-hermes/kit/README.md#private-https-and-operator-sign-in)
in the kit README, from its step 2. A command there that does not start with `tailscale ssh` runs on the host: open a
shell with `tailscale ssh admin@<host-dns-name>`, go to `/opt/software-factory/current`, and write `sudo` before it.

Note the day on which the GitHub token expires, and [renew it](renewals.md#renew-the-github-token) before that day.

### If no page opens

Check `tailscale status` on your computer, then check that the VM is on.
On Windows, Tailscale must run on Windows itself, not only in WSL.
Azure turns it off every day at `shutdown_time`, unless you use [`always_on`](always-on.md). `ph-power`, which starts and stops it, works only
after [B6](#b6-hand-off-the-ops-callers-owner-trust-step). Before B6, start it yourself. After B6, never
do this: [use `ph-power`](start-and-stop.md#start-it).

```sh
az vm start --ids "$(az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv)"
```

> **Report back** ([without private names](README.md#how-to-report)): whether each page opened, what Paperclip showed after you created the account, and
> whether the Hermes sign-in worked. Never the password.

## B6. Hand off the ops callers (owner trust step)

The open `owner-trust-step: <target>` issue lists the four ops refs at `<release-sha>`. Check that
GitHub also sent you this issue by mail. All later alerts come the same way, so if no mail came, correct
your GitHub notification settings now. Within 24 hours:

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

2. Repeat [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe) (probe, merge, approve, collect). Stay on the
   branch from step 1, and do not run `git pull` after the merge in A6.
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
   [A4](first-install.md#a4-make-the-instance-directory-a-working-copy) and no `deleted:` line. Then
   [review and merge](first-install.md#review-and-merge) the PR. Merge it only when no `ph-deploy` run waits for approval
   or works: such a run still uses the configuration from before the merge, and a changed caller can stop it with
   `handoff-unresolved` or `tags-changed`. If that happens, dispatch `ph-deploy` again.

   Expected before you merge: `ph-plan` runs on this pull request, and its `plan` job is **red**. The
   summary says `head configuration refused: untrusted-context: credential configuration changed:
   config/instance.tfvars.json`. `ph-plan` never plans a pull request that changes `workflow_refs`, because
   they decide which workflows Azure trusts. This is also true for later pull requests that change them,
   for example in an upgrade. Check that the four new refs are exactly the ones from step 1, and merge. If
   the summary gives another reason, stop and report it.

   Merge on the same day. `ph-plan` also runs every day at 06:00 UTC. If the pull request is still open then, it opens an
   issue `Trust drift`. That is no fault: merge the pull request, and the issue closes after the next daily run.

   Expected after the merge: the push run of `ph-deploy` stops with `default-target-missing`, as in
   [A12](first-install.md#a12-commit-the-instance-configuration): close its alert issue.

5. Confirm the handoff tool agrees, from the public checkout:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <deploy-run-id>
   python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo <org>/<instance-repo> --target <target>
   ```

   Expected: `CHECK ... ok` lines, then `already handed off: <target> callers are at <release-tag>`
   and `ph-host-monitor already at <release-tag>`. If either proposes a change, rerun it with
   `--apply`; it opens a PR. [Review and merge](first-install.md#review-and-merge) it (see also the bootstrap README,
   "Deploy handoff", step 3).

6. Wait for the next `ph-host-monitor` run, at most about 15 minutes, and open the `Status` issue of the
   instance repository.

   Expected: a line `write mode: active`. Until now it was
   `write mode: report-only; main has no ops callers yet`. From now on a red
   `ph-host-monitor` run is a real problem: read its log. With a fork as `<source-repo>` this does not
   work: the monitor stays `report-only` and its runs are red from now on
   ([Forks](../../templates/instance/README.md#forks)).

From now on `ph-ops` runs on schedule for this target, and the workflows stop the host every day (not with
[`always_on`](always-on.md)).
[Understand an alert](alerts.md) says what each issue means that they can open.

**The host stops by itself every day,** and it can stop while you are still on B7. Read
[Start and stop the server](start-and-stop.md) now. In short:

- **Start it** with the workflow `ph-power`, and wait until the run is green:

  ```sh
  gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
  ```

- **Stop it** with `action=stop`, before `shutdown_time`. At that time Azure turns the host off without a backup.
- From now on, do not use `az vm start`: it does not start the apps.

## B7. Finalize

The server runs now, but the install is not finished. Go to [Prove that it works](live-checks.md) and do its checks in their order. The
finalize of this install is one of the first: [C1](live-checks.md#c1-finalize-the-first-install). After it, that page takes you through:

1. [P1](live-checks.md#p1-a-workflow-that-is-not-approved-gets-no-azure-access) and the
   [restore drill](live-checks.md#restore-drill-can-you-open-a-real-backup).
2. The [alert drills](alert-drills.md), and [what to prepare for a lost login](break-glass.md#prepare-now-before-you-need-this-page).
3. The [self-tests](live-checks.md#run-the-self-tests), about 5 days after the last `ph-deploy` run.

**Put no real data on the server before all of them have passed.** Then put only data on it that you can lose.

If a run stopped, read [When the run stops](#b4-when-the-run-stops) below. The page for each later task is in
[See all the steps](README.md#later).

Go on with [Prove that it works](live-checks.md). The rest of this page is only for a run that stopped.

## B4. When the run stops

A stopped run prints `refused: <outcome>: <reason>: <guidance>` and, for most reasons, opens an
issue titled `deploy-failed: <target>`. Some reasons are the outcome themselves, for example
`refused: instance-setting-missing: hermes_model`. The install is resumable: after fixing the cause,
dispatch the same command again; it continues at the recorded phase. A resumed run skips the steps
of the phases already recorded, so it prints fewer lines than the tables in B3 and B3a: for example,
after the join it prints only the first `tailnet policy verified` line.

This also holds when run 2 stops after it wrote `sf-approved-sha` but before `installation complete`:
dispatch again before you start B6. The new run prints a line that starts with
`first install: finishing after its approval tag`, checks the health and the ports again and prints the
last lines of B3a. It applies no configuration change that you merged in the meantime. After B6, dispatch
once more for a change to the Azure resources, and see
[Change a host setting later](change-settings.md#change-a-host-setting-later) for a change to a host setting. The run also
does not check the GitHub token. If the token expires soon,
[renew it](renewals.md#renew-the-github-token) after B6.

Resuming needs the same release: a run at another release refuses `install-sha-changed` and changes nothing.
If the fix is in a later release, or you want to give up:

- **No VM and no disk exists in `<target-rg>`** (`az vm list` and `az disk list` with
  `--resource-group <target-rg>` print nothing): there is nothing to remove. Move the instance to
  the later release as below, then dispatch again.
- **The VM exists**, and Azure does not show it as Failed (see the next item): remove the stopped host first:
  [Remove a first install that stopped](teardown.md#remove-a-first-install-that-stopped). This also works
  at the planned stop `operator-secrets-required`, and as long as no application was ever started on
  the host. Once run 2 has started them, finish the install at its own release. If that
  release cannot finish it, stop and report, and
  [turn the host off while you wait](teardown.md#turn-a-joined-host-off-while-you-wait).
- **The VM exists and Azure shows it as Failed**: Azure created the VM but could not start it. The next run
  then stops, mostly with `plan-refused`. It can also stop with `power state unavailable`, `azure-error` or
  `no accepted custom_data candidate`. Delete the VM and its disks by hand, but **only if no run printed
  `step-3 receipt recorded` for this VM**. Otherwise stop and report.

  1. Read the state. `<vm-id>` is the output of the first command:

     ```sh
     az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv
     az vm show --ids <vm-id> --query provisioningState -o tsv
     ```

     Expected: `Failed`. With any other word, do not delete anything: report it.
  2. Find the cause with the command [below](#find-the-reason-that-azure-gave), before you delete the VM.
  3. Delete the VM, then list the disks. Delete each disk that is left, also the data disk: it never held data:

     ```sh
     az vm delete --ids <vm-id> --yes
     az disk list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
     az disk delete --ids <disk-id> --yes
     ```

  4. Check that both lists are empty:

     ```sh
     az vm list --resource-group <target-rg> --subscription <target-subscription-id> -o tsv
     az disk list --resource-group <target-rg> --subscription <target-subscription-id> -o tsv
     ```

     Expected: both print nothing.
  5. Fix the cause and dispatch the same command again. Expected:
     `first install: continuing after a host apply that created no VM; the data disk is gone`. If the run stops with
     `restore-required`, stop and report.
- **Only a disk exists**: Azure refused the VM after the data disk was created, for example for
  quota or capacity. [Find the reason](#find-the-reason-that-azure-gave) and fix it, then dispatch the same command again. The run prints
  `first install: continuing after a host apply that created no VM`, and uses the empty disk. It
  does this only if no VM ever attached that disk and it is the data disk in the Terraform state; otherwise it refuses with `restore-required`,
  and you must stop and report. To change the region or the release first, delete the disk: check
  that `az disk list --resource-group <target-rg> -o table` shows exactly one disk, and that
  `az disk show --ids <disk-id> --query "[diskState, lastOwnershipUpdateTime, LastOwnershipUpdateTime]"`
  prints `Unattached` and no time, then run `az disk delete --ids <disk-id>`.

**An install that v0.9.0 or an earlier release began** cannot go on with a later release if Azure already has its
public IP address (its name ends in `-egress`). That address has a zone setting that cannot be changed, so the run
stops before it changes anything. Stop and report it.

To move the instance to a later release before the install is complete, do these parts of
[Install a later release](upgrade.md), then dispatch as in [B2](#b2-dispatch-and-approve):
[step 1](upgrade.md#1-get-the-new-release) without its item 2,
[step 2](upgrade.md#2-let-azure-and-tailscale-trust-the-new-release) and
[step 3](upgrade.md#3-move-the-workflows-to-the-new-release). Changing the callers alone is
not enough: Azure and Tailscale trust only the exact release you authorized, so the run would be
refused. From then on, `<release-tag>` and `<release-sha>` mean the later release in every step,
B6 included. After B7, remove the old release with [step 8](upgrade.md#8-remove-the-old-release).
Before A8 there is a shorter way: [Change to a later release before A8](first-install.md#change-to-a-later-release-before-a8).

**A fix that you merge can start a run by itself.** A merge that changes only
`config/host-<target>.tfvars.json` starts a `ph-deploy` run for `<target>`: approve that run and do not
dispatch another one. After any other configuration merge, the run that it starts stops with
`default-target-missing`: close its alert issue, then dispatch by hand.

### Find the reason that Azure gave

When Azure refuses something, the run prints a short code:
`refused: refused: deploy-failed: host apply: terraform-failed (Azure error code <code>)`. There can be up to three codes.
If the run does not know the code, the line ends after `terraform-failed`. The full reason is in Azure for you to read:

```sh
az monitor activity-log list --resource-group <target-rg> --subscription <target-subscription-id> --status Failed \
  --offset 6h --query "[].{operation:operationName.value, message:properties.statusMessage}" -o json
```

Expected: one entry for each refused operation. It can take some minutes until Azure shows it. If the run is older than
six hours, write a larger number. The usual reasons:

| The message is about | What to do |
| --- | --- |
| quota, for example `QuotaExceeded` or `OperationNotAllowed` | ask Azure for more vCPUs in the region, or choose a smaller VM size (`vm_size` in `config/host-<target>.tfvars.json`, in a pull request). On a server that is already installed, see [Change the server size](change-size.md) |
| capacity, for example `AllocationFailed` or `SkuNotAvailable` | dispatch again later, or choose another VM size |
| a policy, for example `RequestDisallowedByPolicy` | ask the person who manages your Azure policies |
| anything else | [report](README.md#how-to-report) the code. Remove your IDs from the message first |

### Reasons of a stopped run

| Reason | What to do |
| --- | --- |
| `operator-secrets-required` | expected at the end of run 1: do [B3a](#b3a-set-the-two-secrets-and-start-run-2). If you see it again, the log shows the secret that is still missing |
| `schedule-mismatch` | make `shutdown_time` and `timezone` the same in `config/instance.tfvars.json` and `config/host-<target>.tfvars.json` ([A12](first-install.md#a12-commit-the-instance-configuration)). Nothing in Azure changed for this reason. If your merge changes only the host file, it starts the next run itself (see above) |
| `install-settings-refused` | the host did not accept its settings. Check five causes. A `Secret:` prompt is still open on the host: finish it or press Ctrl+C. A backup on the host was cut off: `tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl status` shows `service-op` with `"phase": "running"` while no backup runs; run the same command with `recover` in place of `status`. Ubuntu does not know an old `timezone` name ([A12](first-install.md#a12-commit-the-instance-configuration)): change it in a pull request; if that changes only the host file, it starts the next run itself (see above). After the join, HTTPS certificates are off on the DNS page of the Tailscale admin console: turn them on. After the join, Tailscale on the host does not run as a connected node with `tag:pcpilot`: look for the host on the Machines page, and approve it there if it waits for approval. The run then stops, so that it never makes a second join key. Then dispatch again once. If it fails again, report it |
| `tailnet-hostname-unknown` | the host joined earlier, but Tailscale on it is logged out now. Look for it on the Machines page of the Tailscale admin console and dispatch again once. If it fails again, report what you see |
| `read-watermark-missing` | an earlier run stopped while it pinned the host, and Azure's Activity Log did not show this run's reads within 20 minutes. Nothing was delivered to the host. Leave the host as it is and report it |
| `recipient-unproven` | the workflow could not prove that the new host is still untouched, mostly after an earlier run that stopped early. This run delivered nothing to it. With `activity-log-unavailable` or `recipient re-entry limit`, dispatch again once. With any other reason, a new dispatch stops here again: [remove the host](teardown.md#remove-a-first-install-that-stopped), then dispatch `ph-deploy`. `background-writer` means that Azure itself acted on the VM, for example through Azure Policy or Defender for Cloud, and `foreign-event` that somebody else did. The removal can then refuse with `backup-receipt-required`: report it |
| `tailnet-policy-unverified` | follow [If the policy does not match](live-checks.md#if-the-policy-does-not-match): check the admin console for policy edits, retry the same release **once**, and stop and report if it fails again |
| `tailnet-not-hardened` | [A13](first-install.md#a13-tailnet-baseline-and-hardening) is not merged: `mode` must be `hardening` and `hardening_applied` `true` |
| `policy-lint-failed` | fix `config/tailnet/policy.hujson` on `main` |
| `prerequisites-failed` | if the message says that a provider or feature is not registered: run the `trust` command of [A8](first-install.md#a8-create-the-vault-and-identities-trust) again with `--apply`, then dispatch again. If it says that the check did not finish: dispatch again once, and run `trust` only if it fails again |
| `plan-refused` | the plan would delete or change something protected. If Azure shows the VM as `Failed`, follow the item "The VM exists and Azure shows it as Failed" above. Otherwise do not dispatch again: report it |
| `azure-error`, `port-scan-incomplete`, `public-ip-unavailable`, `join-key-encrypt-failed` or `credential-delivery-failed` | Azure or the network did not answer in time, or not as expected. Dispatch again once. If it stops here again, report it. After `azure-error: CLI request timed out`, a host that has joined can still be on |
| `headroom` | the forecast leaves less credit than your `headroom`: check `headroom`, `monthly_credit` and `billing_period_start_day` |
| `cost-authz` | the workflow could not read the cost forecast, so it does not know if the credit is enough. If the message says that Azure has no cost forecast, the subscription has too little cost history: Azure needs one week after the first charges. A new subscription answers no cost question at all in its first 48 hours, and the message then says `cost read`. Wait and dispatch again, or look at the costs yourself in the Azure portal, under Cost Management, and dispatch with `-f override_cost=true` at the end of the command. This option skips only the check of the credit, but all of it: if Azure has a forecast by then and it is too high, the run goes on too. [The log](#b3-read-the-log) says what was skipped. The next dispatches need it too, until Azure has a forecast: also run 2, whose printed command does not contain it. If the subscription is older than that, check `monthly_credit` and `billing_period_start_day`; if both are right, report it |
| `run-command-transport` | Azure did not return the result of a command on the host, although the run waited 10 minutes longer than the command may take. Dispatch again once. If it stops here again, report it |
| `source-mismatch` | the host was created to fetch its kit from another repository than the one in the callers: use the `<source-repo>` it was created with. To change it, the host must be created again. |
| `recovery-required` | the data disk is not mounted. If two disks carry the label `sf-data`, follow [Two disks labelled sf-data](../../hosting/paperclip-hermes/terraform/modules/host/bootstrap/README.md#two-disks-labelled-sf-data); otherwise report it |
| `agent-unavailable` | the setup of the new VM failed, or the host did not answer. Dispatch again once. If it stops here again, [report it](README.md#how-to-report) first. If a run has already printed `recipient pin:` for this host, stop there. If not, [remove the host](teardown.md#remove-a-first-install-that-stopped) and dispatch `ph-deploy` for a new one. Do not run a command on the VM and do not open its serial console before that: the removal would then refuse with `backup-receipt-required`. If a second new host stops here too, leave it as it is and report again: the cause is in `/var/log/cloud-init-output.log` on the VM |
| `prepare-failed` or `verification-failed` | the host could not install Docker, or could not download or check the kit. Often a download failed. Dispatch again once: the run repeats this step. If it fails again, report it, and run no command on the VM, for the same reason as for `agent-unavailable`. The people who fix it can find the cause as in [the notes on exit 7](../../hosting/paperclip-hermes/terraform/modules/host/bootstrap/README.md#machine-contract) |
| `unsafe-host` | a system file on the host has the wrong owner or permissions. Do not dispatch again: report it |
| `shutdown-window` | wait until more than 150 minutes before `shutdown_time`. This also holds with `always_on`: the server does not stop then, but its nightly backup starts 45 minutes before that time |
| `always-on-settings` | `always_on` is `true`, but `operator_email` or a value of `alert_application` is missing in `config/host-<target>.tfvars.json`, or still a placeholder, or `budget_webhook` is `false`. The text names it. Fill it in ([A12](first-install.md#a12-commit-the-instance-configuration)) in a pull request. Nothing in Azure changed |
| `always-on-too-early` | `always_on` is `true`, but this server is not completely installed, or its ops callers are not on `main` ([B6](#b6-hand-off-the-ops-callers-owner-trust-step)). Until then no workflow can stop it, so it needs Azure's daily stop. Remove `always_on` in a pull request, finish the install and B6, then [switch it on](always-on.md#switch-it-on). Nothing in Azure changed |
| `resize-failed` | the size change did not work. Read the text: the server runs on the old size, or it is **off**. See [If the run stops with `resize-failed`](change-size.md#if-the-run-stops-with-resize-failed) |
| `vm-size-settings` | `vm_size` or `allowed_vm_sizes` in `config/host-<target>.tfvars.json` is wrong. Only sizes of the families Basv2, Dasv5 and Easv5 are allowed ([Change the server size](change-size.md)), and `allowed_vm_sizes` must be a list with at least one size. `ph-plan` refuses the same values. Correct it in a pull request. Nothing in Azure changed |
| `invalid-input` with `vm_size` | the input `vm_size` is not possible. The text says why: the size is not in `allowed_vm_sizes` on `main`, it is not a size that the server can use, the run has `finalize_handoff` or no `host` in `stacks`, or the install, an upgrade or a rollback is not finished. Correct it, or finish that first. The size did not change |
| `shutdown-settings` | set `shutdown_time` (`HHMM`) and `timezone` (for example `Europe/London`) |
| `instance-setting-missing` | the named key is missing from `bootstrap.json` or the config, or has the wrong form. If the text names a file, look in that file: `tailnet_operator_login` must be `name@domain`, `fixture_repository` `owner/name`, `hermes_model` a model name without spaces, `hermes_provider` `openai`, `azure-openai` or `anthropic`. `hermes_azure_resource` is only for `azure-openai`, which needs it: the name before `.openai.azure.com`, not an address ([A5](first-install.md#a5-fill-in-the-instance-configuration), [A12](first-install.md#a12-commit-the-instance-configuration)) |
| `install-sha-changed` | this host belongs to an install at another release: dispatch again at that release. Only if its applications were never started, you can instead [remove the host](teardown.md#remove-a-first-install-that-stopped) and install at this one. Once the host has a backup, do not remove it for this: the same target cannot be installed again |
| `merge-gate-missing` | [A11](first-install.md#a11-rulesets-and-the-merge-gate-rulesets) is not complete |
| `restore-required` | the target has old data, records or a disk: a first install never runs over them; report it |
| `tailnet-join-receipt-unavailable` | the host's receipt writer failed; dispatch again |
| `retry-later` | the new VM was still starting after about 45 checks, one a minute; dispatch again |
| `port-scan-open` | a public port answers: stop and report the ports |
| `deploy-failed` with `join-tailnet failed` | the usual cause is that HTTPS certificates are off on the DNS page of the Tailscale admin console: turn them on. Then dispatch again once. If the host already joined, the run goes on without a second join key. If it fails again, report it |
| `deploy-failed` with `kit bootstrap failed` | dispatch again once. If it fails again, the log does not hold the error. The host has joined, so run the bootstrap on it and read the error: `tailscale ssh admin@<host-dns-name> -t sudo bash /opt/software-factory/current/bootstrap.sh --non-interactive /data`. Report the error. This starts the applications, so afterwards the host can no longer be removed without a backup. Never run it on a host that has not joined |
| `deploy-failed` with `host apply: terraform-failed` | [find the reason that Azure gave](#find-the-reason-that-azure-gave), fix it and dispatch again. If the VM exists now and Azure shows it as Failed, first follow that item above. With `no accepted custom_data candidate` in place of `terraform-failed`, check the same: if the VM is not Failed, report it |
| `deploy-failed` with `tailnet apply: terraform-failed` | if `Invalid ACL: ...` follows, Tailscale refused your policy: the text names the failing test. Correct `config/tailnet/policy.hujson` in a pull request, then dispatch again. Otherwise dispatch again once, then report it |
| `deploy-failed` | read the reason after it (for example `join key: ...`); report it |
| any other reason | look in [Other reasons](troubleshooting.md#other-reasons), and follow the text at the end of the `refused:` line, if there is one. If that does not help, [report](README.md#how-to-report) the date and time of the run, and the whole line without your names and IDs |

## Moved to other pages

<!-- Messages of the workflows, and links in older releases, name the headings below. Keep them. -->

Older releases and the messages of the workflows name the headings below. Each one says where the text is now.

## Change a host setting later

Now here: [Change a setting](change-settings.md#change-a-host-setting-later).

### Change the provider of Hermes

Now here: [Change the provider of Hermes](change-settings.md#change-the-provider-of-hermes).

## Change the size

Now here: [Change the server size](change-size.md).

### If the run stops with `resize-failed`

Now here: [If the run stops with `resize-failed`](change-size.md#if-the-run-stops-with-resize-failed).

### Add the input to an existing installation

Now here: [Add the input to an existing installation](change-size.md#add-the-input-to-an-existing-installation).

## Run the server 24 hours a day

Now here: [Run it 24 hours a day](always-on.md).

### Switch it on

Now here: [Switch it on](always-on.md#switch-it-on).

## The server can reboot at night

Now here: [The server can reboot at night](automatic-updates.md#the-server-can-reboot-at-night).

## Docker and Tailscale update by themselves

Now here: [Docker and Tailscale update by themselves](automatic-updates.md#docker-and-tailscale-update-by-themselves).

### If an update of Docker or Tailscale fails

Now here: [If an update of Docker or Tailscale fails](automatic-updates.md#if-an-update-of-docker-or-tailscale-fails).

## Renew the GitHub token

Now here: [Renew the GitHub token](renewals.md#renew-the-github-token).

## Renew the server's expiry date

Now here: [Renew the server's expiry date](renewals.md#renew-the-servers-expiry-date).

**Next:** when the install is complete, [Start and stop the server](start-and-stop.md)
