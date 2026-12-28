# First deploy: the first install

This page continues the [bootstrap](first-install.md). Placeholders are the ones in
[Values you will use](first-install.md#values-you-will-use).

A first install takes **two runs of the same workflow, each with its own approval**:

1. Run 1 creates the host, writes its settings and joins it to your tailnet. Then it stops on purpose,
   because the host needs two secrets that only you may enter. **This run ends red. That is expected.**
2. You enter the secrets on the host, over Tailscale SSH.
3. Run 2 starts the apps, takes the first backup and ends green.

Begin early in the day. **Approve** each run more than 150 minutes before `shutdown_time`: the run looks at the clock
after your approval, not when you start it. Nobody has
measured a real install yet: allow up to two hours for run 1 and one hour for run 2.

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
   `CurrentValue` from `Limit`:
   `az vm list-usage --location <region> --subscription <target-subscription-id> -o table`.
   Check that the size is offered to you in the region:
   `az vm list-skus --location <region> --size <vm-size> --subscription <target-subscription-id> -o table`
   must list it with `None` under **Restrictions**. A restriction with `type: Zone` is fine too, because the server uses no
   availability zone. If Azure refuses the VM anyway, see
   "Only a disk exists" [below](#b4-when-the-run-stops). `vm_size` accepts only some families, and you can
   [change the size](#change-the-size) after the install.
3. Confirm it is more than 150 minutes before `shutdown_time` in `timezone`, and that you can
   approve within 60 minutes (the default `approval_hold_minutes`).
4. Confirm that you have the GitHub token of `<machine-user>`, not one of your own account, and the API key for Hermes if you install it, from
   [Application accounts](first-install.md#application-accounts), and that `fixture_repository` and
   `hermes_model` are in `config/instance.tfvars.json` on `main`. If an organization must approve the
   GitHub token, wait for the approval. Once run 1 has created the host, only the same release can finish the
   install. To use another release, you must remove the host first ([B4](#b4-when-the-run-stops)).
5. On your computer in the tailnet, run `tailscale status`. It must list this computer with
   `<tailnet-login>`.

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
| `tailnet policy verified (bytes)` | live check Q-D, first read-back ([Live checks](live-checks.md#q-d-tailnet-policy-read-back)); a release that sets `ACL_READBACK = "noop-and-committed-hash"` prints `tailnet policy verified (noop-and-committed-hash)` instead |
| `step-3 receipt recorded` | the VM exists and its creation record is stored |
| `recipient pin: <outcome>` | the host's delivery key is pinned. The run can wait most of an hour before this line, while the new host checks its data disk |
| `tailnet policy verified (bytes)` | Q-D again, just before the join (same mode as the first line) |
| `join-tailnet policy receipt written` | the host wrote its join receipt |
| `tailnet node: recorded` or `tailnet node: unrecorded` | the host's tailnet node was or was not recorded (both are allowed) |
| `expires: renewed to <date>; ...` | the [server's expiry date](#renew-the-servers-expiry-date) is now 30 days after this run |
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

   Expected: each command ends without a message. If it prints an error, nothing was stored: fix the
   cause and run it again. For `github-token` the host asks GitHub when the token expires:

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
3. Dispatch the same workflow again and approve it as in [B2](#b2-dispatch-and-approve). It must again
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
[Change a host setting later](#change-a-host-setting-later) for a change to a host setting. The run also
does not check the GitHub token. If the token expires soon,
[renew it](#renew-the-github-token) after B6.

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
| quota, for example `QuotaExceeded` or `OperationNotAllowed` | ask Azure for more vCPUs in the region, or choose a smaller VM size (`vm_size` in `config/host-<target>.tfvars.json`, in a pull request). On a server that is already installed, see [Change the size](#change-the-size) |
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
| `tailnet-policy-unverified` | follow [Q-D](live-checks.md#q-d-tailnet-policy-read-back) step 4: check the admin console for policy edits, retry the same release **once**, and stop and report if it fails again |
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
| `always-on-too-early` | `always_on` is `true`, but this server is not completely installed, or its ops callers are not on `main` ([B6](#b6-hand-off-the-ops-callers-owner-trust-step)). Until then no workflow can stop it, so it needs Azure's daily stop. Remove `always_on` in a pull request, finish the install and B6, then [switch it on](#switch-it-on). Nothing in Azure changed |
| `resize-failed` | the size change did not work. Read the text: the server runs on the old size, or it is **off**. See [If the run stops with `resize-failed`](#if-the-run-stops-with-resize-failed) |
| `vm-size-settings` | `vm_size` or `allowed_vm_sizes` in `config/host-<target>.tfvars.json` is wrong. Only sizes of the families Basv2, Dasv5 and Easv5 are allowed ([Change the size](#change-the-size)), and `allowed_vm_sizes` must be a list with at least one size. `ph-plan` refuses the same values. Correct it in a pull request. Nothing in Azure changed |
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

Note the day on which the GitHub token expires, and [renew it](#renew-the-github-token) before that day.

**If you see** no page at all, check `tailscale status` on your computer, then check that the VM is on.
On Windows, Tailscale must run on Windows itself, not only in WSL.
Azure turns it off every day at `shutdown_time`, unless you use [`always_on`](#run-the-server-24-hours-a-day). `ph-power`, which starts and stops it, works only
after [B6](#b6-hand-off-the-ops-callers-owner-trust-step). Before B6, start it yourself. After B6, never
do this: use the `ph-power` command at the end of B6.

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
[`always_on`](#run-the-server-24-hours-a-day)).
[Alert issues](alerts.md) says what each issue means that they can open.

**When the host stops.** The workflows stop it soon after it has run for `daily_run_hours`, by day at
most about two hours later. The instance template sets 8 hours, and 14 is the maximum. Azure still
turns it off at `shutdown_time`, if that comes first. So a host that you started in the morning can
stop in the afternoon, while you are still on B7. If Azure does not say when the host started, and you did
not start it with `ph-power`, the hours count from the first `ph-ops` run that sees it. You can change `daily_run_hours` in
`config/instance.tfvars.json`; for `shutdown_time`, see
[A12](first-install.md#a12-commit-the-instance-configuration).

When Azure turns the host off at `shutdown_time`, no backup is taken before the stop, and `ph-ops` keeps a
`dead-man: <target>` issue open and fails until a workflow stops the host the next time. To avoid this,
stop the host yourself before that time: use the `ph-power` command below with `action=stop`.

The workflows also stop the host when the cost forecast is too high. The issue `cost-forecast: <target>`
then says what you can do. While Azure has no forecast yet, in the first week after the first charges, the
same issue says so and `ph-ops` and `ph-cost-guard` end red, but they do not stop the host for it.

**Start the host again** with `ph-power`, and wait until the run is green:

```sh
gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
gh run list --repo <org>/<instance-repo> --workflow ph-power.yml --limit 1
gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
```

From now on, do not use `az vm start`. The workflows stop the apps for a backup before they stop the VM,
and Docker does not start them again with the VM; `ph-power` does. If the VM runs but no page opens, run
the same command: it also works on a running VM.

After an upgrade, `ph-power` cannot start the host until you have done the
[handoff](upgrade.md#6-hand-off-the-ops-workflows), and the host makes no backup until the
[finalize](upgrade.md#7-finalize).

## B7. Finalize

Read [Cost](cost.md) now: it says what the host costs while it is off, and what each cost alert means.

Continue with [live test (c)](live-checks.md#live-test-c-install-finalize-upgrade-rollback): its
first step is the finalize of this install.

Before you put real data on the server, do
[P1](live-checks.md#p1-a-workflow-that-is-not-approved-gets-no-azure-access) and the
[restore drill](live-checks.md#restore-drill-can-you-open-a-real-backup). About 4 days after the install, run the
[self-tests](live-checks.md#run-the-self-tests). If you ever need them:
[Restore](restore.md) and [Break glass](break-glass.md).

## Change a host setting later

Until run 2 has written `sf-approved-sha`, each dispatch gives the host the settings that are on `main`.
Do not change `apps` once the applications have started: the health check then refuses the host.
After that, no workflow changes these settings on the host: `timezone`, `shutdown_time`,
`fixture_repository`, `hermes_model`, `hermes_provider` and `hermes_azure_resource`. For the last two, see
[Change the provider of Hermes](#change-the-provider-of-hermes). The size of the server is different: see
[Change the size](#change-the-size). To change one of the first four settings after B6:

1. Change it in the configuration on `main`, so that both places agree. For `timezone` and
   `shutdown_time`, see [A12](first-install.md#a12-commit-the-instance-configuration) and stop here: it
   names the host file and the command.
2. For `fixture_repository` and `hermes_model`, open a shell on the host with `tailscale ssh admin@<host-dns-name>`. Edit
   `FIXTURE_REPOSITORY` or `HERMES_MODEL` with
   `sudo nano /opt/software-factory/current/.secrets/compose.env`. Write no quotes and no spaces.
3. Apply it. This restarts the applications that use the setting:

   ```sh
   sudo bash /opt/software-factory/current/bootstrap.sh --non-interactive /data
   ```

   Expected: the last line starts with `Stack started.`

### Change the provider of Hermes

Hermes can use OpenAI, Azure OpenAI or Anthropic. The last two need a release later than v0.10.1, and they
have offline tests only: no live call is recorded yet. Follow the steps in this order. The nightly backup
fails when the key of the chosen provider is missing.

1. Check that no upgrade is open: the VM has no tag `sf-recovery-sha`
   ([how](upgrade.md#1-get-the-new-release), item 2). Otherwise finish the upgrade first.
2. Create the new key as in [Application accounts](first-install.md#application-accounts). Change
   `hermes_provider`, `hermes_azure_resource` and `hermes_model` in `config/instance.tfvars.json` on `main`
   ([A5](first-install.md#a5-fill-in-the-instance-configuration)).
3. On the host, store the new key. The name is `openai-api-key`, `azure-openai-api-key` or
   `anthropic-api-key`:

   ```sh
   sudo /opt/software-factory/current/sfctl secret set <name>
   ```

4. Edit the settings with `sudo nano /opt/software-factory/current/.secrets/compose.env`. Write no quotes
   and no spaces:

   | Provider | `HERMES_PROVIDER` | `HERMES_AZURE_RESOURCE` | `HERMES_MODEL` |
   | --- | --- | --- | --- |
   | Azure OpenAI | `azure-openai` | the name before `.openai.azure.com` | the name of your deployment |
   | Anthropic | `anthropic` | remove the line | a Claude model |
   | OpenAI | remove the line | remove the line | an OpenAI model |

5. Apply it:

   ```sh
   sudo bash /opt/software-factory/current/bootstrap.sh --non-interactive /data
   ```

   Expected: the last line starts with `Stack started.` Then ask Hermes something in the browser.
6. Start a backup, so that the newest one has the new key:

   ```sh
   sudo systemctl start paperclip-hermes-backup.service
   ```

7. Revoke the old key at the old provider. The old key is still on the host and in older backups. Only
   revoking it makes all copies useless.

With Azure OpenAI or Anthropic, every start of Hermes switches its plugins off and removes the logins of Claude and
ChatGPT plans. Named profiles of Hermes keep their own provider, key and plugins. Change them by hand
([kit README](../../hosting/paperclip-hermes/kit/README.md#choose-the-provider-of-hermes)).

## Change the size

Make the server bigger for busy days and smaller for quiet days. One `ph-deploy` run does it, with your approval. Your data stays.

**No size change has run on a real Azure server yet.** It has offline tests only. Do the
[live check](live-checks.md#change-the-size-and-go-back) first, while the server holds only test data.

| Size | vCPU | Memory | For |
| --- | --- | --- | --- |
| `Standard_B2as_v2` | 2 | 8 GiB | one app. The default for one app |
| `Standard_B4as_v2` | 4 | 16 GiB | both apps. The default for both |
| `Standard_B8as_v2` | 8 | 32 GiB | busy days, for example many agent runs at the same time |

The numbers are from [Microsoft's page](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/basv2-series).
Nobody has measured yet how much the apps need. You can also use other sizes of the families Basv2,
[Dasv5](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv5-series) and
[Easv5](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/easv5-series), for example
`Standard_D8as_v5`. All other sizes are refused, because the server needs an x64 processor, a SCSI data disk and at least 8 GiB.

**The apps are away while it runs.** The run first takes a backup, which stops the apps for a short time. Then it turns the server off,
changes the size and starts it again. Nobody has measured how long this takes. After the start, the run waits up to about 20 minutes for a
healthy server. If the new size does not work, it goes back to the old size, and this takes the same time again.

Before you begin:

- The install, or the last upgrade, must be finished, also its [finalize](upgrade.md#7-finalize). Do an upgrade and a size change in two runs.
- Your `ph-deploy` workflow file must know the input `vm_size`. If you installed with v0.10.1 or earlier, do
  [Add the input to an existing installation](#add-the-input-to-an-existing-installation) once.
- If the server is off, start it with [`ph-power`](#b6-hand-off-the-ops-callers-owner-trust-step). Otherwise the run turns it off again at its end.

### 1. Check the Azure quota

You can skip this for a smaller size of the same family.

```sh
az vm list-usage --location <region> --subscription <target-subscription-id> -o table
az vm list-skus --location <region> --size Standard_B8as_v2 --subscription <target-subscription-id> -o table
```

In the first list, look at two rows: `Total Regional vCPUs`, and the family of the new size, for example `BASv2`. Subtract `CurrentValue`
from `Limit`. This is what is free. Your server counts already,
[also when it is off](https://learn.microsoft.com/en-us/azure/virtual-machines/quotas):

- **In the same family**, both rows need the difference. From `Standard_B4as_v2` (4) to `Standard_B8as_v2` (8), 4 must be free.
- **In another family**, the row of that family needs all vCPUs of the new size. `Total Regional vCPUs` needs the difference.

The second command must show the size with `None` under **Restrictions**, or only with `type: Zone`. If the quota is too low,
[ask Azure for more](https://learn.microsoft.com/en-us/azure/quotas/per-vm-quota-requests) first.

### 2. Allow the sizes, once

In `<instance-dir>`, list the sizes that you accept in `config/host-<target>.tfvars.json`. **The size that the server has now must be in the
list too**, or you cannot go back to it:

```sh
git switch main && git pull
git switch -c chore/vm-sizes
```

```json
"allowed_vm_sizes": ["Standard_B2as_v2", "Standard_B4as_v2", "Standard_B8as_v2"],
```

```sh
git add config
git commit -m "chore: allow VM sizes for <target>"
git push origin chore/vm-sizes
gh pr create --repo <org>/<instance-repo> --base main --head chore/vm-sizes --fill
```

Expected: `ph-plan` is green. Then [review and merge](first-install.md#review-and-merge). The merge starts a `ph-deploy` run. The list does
not need it: reject it, or approve it if you also want to renew the [expiry date](#renew-the-servers-expiry-date). Do not leave it open,
because the next run waits behind it.

### 3. Change it

1. Check the [budget for a bigger server](cost.md#budget-for-a-bigger-server). If it is too low, Azure or a workflow stops the server
   before the end of the month.
2. Check that it is more than 150 minutes before `shutdown_time`, and that nobody works with the apps.
3. Dispatch, with the new size:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f vm_size=Standard_B8as_v2
   ```

   Until Azure has a cost forecast, add `-f override_cost=true`.
4. **Read the cost before you approve.** Open the run. The job `resolve` has written the cost to the summary, below the list of jobs: the price
   per hour and for 30 days of the configured size (`vm_size`, or the default) and of the size that you ask for, then your budget and your
   `monthly_credit`. The prices are in US dollars and without the disks. Your budget is in the currency of your subscription: if that is not US dollars,
   convert the prices first. A line with `WARNING` means that the new size is too expensive for your limits. `price unavailable` does not stop the run.
5. Approve it as in [B2](#b2-dispatch-and-approve).

   Expected in the log of the `deploy` job, between other lines:

   | Line | Meaning |
   | --- | --- |
   | `VM size: Standard_B8as_v2, from the input vm_size of this run` | the size that this run wants |
   | `mode: reapply` | the release stays the same |
   | `pre-upgrade backup: ok` | the backup is done. Without it, the size does not change |
   | `VM size: changing Standard_B4as_v2 to Standard_B8as_v2; the host is off for some minutes` | the change begins |
   | `VM size: Standard_B8as_v2; the host is healthy` | the server runs on the new size |
   | `host applied`, then `health: healthy` | Terraform agrees, and the apps work |
   | `expires: renewed to <date>; ...` | the [expiry date](#renew-the-servers-expiry-date) is 30 days after this run |

   If the server has this size already, there is no line `VM size: changing`, and the server stays on.
6. Check the number of processors. Expected: `8`.

   ```sh
   tailscale ssh admin@<host-dns-name> nproc
   ```

**To go back**, do the same with `-f vm_size=Standard_B4as_v2`. Nothing does this for you on a timer.

**Later runs keep the size** while it is in `allowed_vm_sizes`. They say
`VM size: Standard_B8as_v2 is kept, because the server has it now and allowed_vm_sizes lists it; ...`. If you take the size out of the list,
the next approved `ph-deploy` run changes the server back to `vm_size`, or to the default for your apps, and `ph-plan` says so before.

### The other way: change `vm_size` by pull request

Use this if you want one fixed size and no `allowed_vm_sizes`. Do step 1, then set the size in `config/host-<target>.tfvars.json`:

```json
"vm_size": "Standard_B8as_v2",
```

`ph-plan` shows the change and the cost lines on the pull request. The merge starts a `ph-deploy` run: approve it. It changes the size in the
same safe order.

**With `allowed_vm_sizes`, this does nothing** while the size of the server is in the list: that size is kept. Use the input then.

### If the run stops with `resize-failed`

The run also opens the issue `deploy-failed: <target>` with the same text. The text begins with the reason. The data disk is not touched.

| The text says | What to do |
| --- | --- |
| `The host runs on the old size ...` | The apps work as before. If you changed `vm_size` on `main`, set it back in a pull request: otherwise each later `ph-deploy` run tries again. Check the quota as in step 1. If it is enough, Azure has no free capacity for this size now: try again on another day, or use another size |
| `the host was not healthy before the size change, so this run did not change the size ...` | You asked for an upgrade and a new size in one run. Do the upgrade first: dispatch without `vm_size`. If you changed `vm_size` on `main`, set it back to the size in the text first. Change the size when the upgrade is finished |
| `The host runs on the old size ..., but it is not healthy` | Run `tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl health`, and report what it says |
| **`THE HOST IS OFF`** or `THE HOST DOES NOT RUN` | **The apps are away until you act.** Check the quota, then start the server with [`ph-power`](#b6-hand-off-the-ops-callers-owner-trust-step). The text has the exact command, and the size that Azure shows now. If it does not start, dispatch `ph-deploy` with another size, as in step 3, for example the one that worked before. Without `allowed_vm_sizes`, change `vm_size` on `main` instead. The run turns the server off again at its end, because it was off: then start it with `ph-power` |

After the next good run, close the issue by hand if it is still open.

**If you cancel the run** while it changes the size, the server can stay off, on the old or the new size. The issue `host-run-cancelled: <target>` says so.
Dispatch the same command again. A server that was off when this run began is off again at its end, so start it with `ph-power` then. The issue has the exact command.

### Add the input to an existing installation

Only for an installation that began with v0.10.1 or earlier. No workflow and no update tool adds the input for you.

**First [install a later release](upgrade.md), up to and with its [finalize](upgrade.md#7-finalize).** GitHub
[refuses](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onworkflow_callinputs) every `ph-deploy` run if your file passes
an input that the installed release does not know. This is also why the input must not be there while you may still go back to the old release.

1. In `<instance-dir>`, start a branch:

   ```sh
   git switch main && git pull
   git switch -c chore/vm-size-input
   ```

2. In `.github/workflows/ph-deploy.yml`, add these three lines below the block `finalize_handoff:` that is under `inputs:`. Keep the spaces:

   ```yaml
         vm_size:
           required: false
           type: string
   ```

   Add this line at the end of the file, below `finalize_handoff: ...`:

   ```yaml
         vm_size: ${{ inputs.vm_size }}
   ```

   The first line of each block starts with six spaces.
3. Copy the new schema, so that your editor knows the setting. `B` is the variable of [A2](first-install.md#a2-create-the-instance-directory), and
   the public checkout is at the new release:

   ```sh
   cp "$(dirname "$B")/../../../templates/instance/schemas/host.tfvars.schema.json" schemas/
   ```

4. Commit, push and open a pull request:

   ```sh
   git add .github/workflows/ph-deploy.yml schemas
   git commit -m "chore: add the vm_size input"
   git push origin chore/vm-size-input
   gh pr create --repo <org>/<instance-repo> --base main --head chore/vm-size-input --fill
   ```

   Expected: `ph-plan` is **red** and opens the issue `Workflow shape suspect`. This is right: it reports each change to a workflow file that is more
   than a new release. Compare your file with the template:

   ```sh
   diff "$(dirname "$B")/../../../templates/instance/.github/workflows/ph-deploy.yml" .github/workflows/ph-deploy.yml
   ```

   Expected: only the line with `uses:` differs. Then [review and merge](first-install.md#review-and-merge), and close the issue. The merge starts a
   `ph-deploy` run that stops with `default-target-missing`: close its alert issue too.

## Run the server 24 hours a day

Normally the server stops every day. With `"always_on": true` it does not, for example for a chat bot.

**This is not supported yet.** The setting is in the releases after v0.10.1. It has offline tests, but it **has never run on a
real Azure server**. Use it only with data that you can lose. Before we call it supported, somebody must run it for at least
8 days on a real server and record:

- a backup every night, and how long the apps are away for it;
- one reboot for an update;
- one renewal of the backup credential, which lasts 7 days;
- one backup that is missed on purpose, and the new one that `ph-ops` then takes
  ([the steps](live-checks.md#miss-one-nightly-backup-on-purpose)).

**Do not use it on a subscription with Visual Studio credit.** Microsoft
[can suspend a VM there](https://azure.microsoft.com/en-us/pricing/member-offers/credit-for-visual-studio-subscribers/) that
runs for more than 120 hours without a break, or that is used for production.

### What changes, and what stays

| | With `always_on` |
| --- | --- |
| Daily stop | none. `daily_run_hours`, the limit of 14 hours and `shutdown_time` do not stop the server. **One exception:** if a `ph-ops` run cannot read your settings from GitHub, it uses the daily stop. It can then stop a server that has run for more than `daily_run_hours`, and you start it again |
| **The apps pause every night** | the nightly backup starts 45 minutes before `shutdown_time`. It stops the apps, copies the data and starts them again. Expect some minutes. Nobody has measured it |
| **The server stops after 30 days without a renewal** | somebody must approve a `ph-deploy` run at least every 30 days ([how](#renew-the-servers-expiry-date)). Otherwise `ph-ops` stops the server, and it stays off |
| Cost stops | all stay: the forecast, `ph-cost-guard` and the Azure budgets. After such a stop the server stays off |
| When it is off | `ph-ops` opens the issue `host-off: <target>`. No workflow starts the server: [you do](cost.md#the-issue-host-off-target) |
| A missed nightly backup | after more than 26 hours without a backup, `ph-ops` takes one by day. This is one more pause. It opens an issue if that backup fails |
| **GitHub Actions does not run** | no check of the backups, no stop at the expiry date, no alerts. `shutdown_time` does not protect you any more: **only the Azure budgets still act** ([details](cost.md#when-github-actions-does-not-run)) |
| Reboots | about 04:00, only when an update needs it, as on every server ([details](#the-server-can-reboot-at-night)) |
| Updates of Docker and Tailscale | normally 03:00, always one hour before the time of the reboot. A new Docker version restarts the apps ([details](#docker-and-tailscale-update-by-themselves)) |
| Deploys | still not in the 150 minutes before `shutdown_time`, because of the nightly backup |

### Switch it on

For a server that is already installed, with [B6](#b6-hand-off-the-ops-callers-owner-trust-step) done. Before that, `ph-deploy` refuses the
setting with `always-on-too-early`. Do the steps in this order.

1. **Check the release.** The server must run a release later than v0.10.1. If you installed it with a later one, you need no upgrade:
   go on with step 2. If you installed it with v0.10.1 or earlier, do all of [Install a later release](upgrade.md), also its finalize.
2. **Prepare.** Choose the [budget](cost.md#budget-for-a-server-that-runs-24-hours-a-day), and
   [set a GitHub usage alert](cost.md#set-a-github-usage-alert). Check that `operator_email` in
   `config/host-<target>.tfvars.json` is an inbox that you read, and that `alert_application` has its three values
   ([A12](first-install.md#a12-commit-the-instance-configuration)). `ph-plan` and `ph-deploy` refuse `always_on` without them, and with
   `"budget_webhook": false`.
3. **Start the server** with [`ph-power`](#b6-hand-off-the-ops-callers-owner-trust-step) if it is off. Otherwise the deploy in step
   5 turns it off again at its end.
4. **Change the setting by pull request.** In `<instance-dir>`:

   ```sh
   git switch main && git pull
   git switch -c chore/always-on
   ```

   Add these lines to `config/host-<target>.tfvars.json`. The numbers are for one app: take yours from step 2. If a key is there
   already, change its value: each key may be in the file only once.

   ```json
   "always_on": true,
   "override_cost": true,
   "pilot_monthly_cap": 90,
   "headroom": 20,
   "monthly_credit": 100,
   ```

   Write `true` without quotes. With `"true"`, or in `config/instance.tfvars.json`, the setting does nothing and the daily stop
   stays. `monthly_credit` and `headroom` must be the same in `config/instance.tfvars.json`: if you change one, change it
   there too. If your `monthly_credit` is already higher, keep it.

   ```sh
   git add config
   git commit -m "chore: run <target> 24 hours a day"
   git push origin chore/always-on
   gh pr create --repo <org>/<instance-repo> --base main --head chore/always-on --fill
   ```

   Expected: `ph-plan` is green. The plan updates the daily shutdown schedule and the budgets, and it does not replace the VM.
   The cost line ends with `always_on: 24 hours a day`, or it says `unavailable` if the file has no `vm_size`. If the run
   is red with `always_on needs ...`, add the settings that it names. Then [review and merge](first-install.md#review-and-merge).
5. **Deploy.** The merge starts a `ph-deploy` run. What you do with it depends on the pull request:

   - **It changed only the host file, and Azure has a cost forecast:** approve the run.
   - **It changed only the host file, and Azure has no cost forecast yet:** reject the run, because it would stop with `cost-authz`.
     Dispatch and approve one as in [B2](#b2-dispatch-and-approve) with `-f override_cost=true`. If Azure has a forecast by then,
     the run also goes on when that forecast is too high. [The log](#b3-read-the-log) says what was skipped. The `override_cost` in
     the host file changes only the budget, not this check.
   - **It also changed `config/instance.tfvars.json`:** the run stops by itself with `default-target-missing`. Close its alert issue, and
     dispatch and approve one as in [B2](#b2-dispatch-and-approve). Add `-f override_cost=true` if Azure has no cost forecast yet.

   Approve more than 150 minutes before `shutdown_time`.

   Expected: the run is green, with `host applied`, `health: healthy` and `expires: renewed to <date>`. Do this on the day of the
   merge. The workflows follow the new setting as soon as it is on `main`, but until this run has the line `host applied`, Azure
   still turns the server off at `shutdown_time`.

   **If the run is red after `host applied`,** Azure's daily stop is off already, and going back to an older release does not turn it
   on again. Dispatch `ph-deploy` again. If you want the daily stop back instead, do [Switch it off](#switch-it-off).
6. **Run this once.** It gives the server its [reboot time](#the-server-can-reboot-at-night) and the
   [daily update of Docker and Tailscale](#docker-and-tailscale-update-by-themselves), which an upgrade does not do:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl configure-host
   tailscale ssh admin@<host-dns-name> -t systemctl list-timers paperclip-hermes-reboot.timer
   ```

   Expected: the first command ends without an error. The second shows one timer, and the time of its next run under `NEXT`. With
   v0.11.0 it shows no timer: that release reboots without a check for a running backup.
7. **Check.** In the Azure portal, open the VM and select **Auto-shutdown**. Expected: it is off. On the next morning, the server
   still runs, and the last `ph-ops` run has the line `stop: not due`.

Write the date from `expires: renewed to <date>` in your calendar.

### Switch it off

1. In a pull request, delete the line `"always_on": true` from `config/host-<target>.tfvars.json`, or write `false`. Set the
   budget values back too. Merge it.
2. **The daily stop is back at once.** The next `ph-ops` run stops a server that has run for more than `daily_run_hours`. It takes
   a backup first. An open issue `host-off` closes.
3. Approve the `ph-deploy` run, as in step 5 above. Only this run turns Azure's own stop at `shutdown_time` on again.

## The server can reboot at night

This is true for every server, with or without `always_on`. Ubuntu installs security updates by itself. Some of them work only after
a reboot. Then the server reboots at **04:00** in its `timezone`, only on a day when an update needs it. The apps are away for some minutes
and start again by themselves. Nobody has tested this on a real server yet.

- A server that is off at 04:00 does not reboot. Its next start loads the update.
- If the nightly backup starts between 01:01 and 04:15, the reboot comes 3 hours after the start of the backup.
- **While a backup, a restore or an upgrade runs at that time, the server does not reboot.** It tries again the next night. The same
  is true for every other `sfctl` command that changes something. One that crashed does not stop the reboot.
- To stop the reboots, run `tailscale ssh admin@<host-dns-name> -t sudo systemctl stop paperclip-hermes-reboot.timer`. They come back
  with the next start of the server, which also loads the update.
- A server that was installed with v0.11.0 or earlier does this only after you upgrade it to a later release and then run step 6 of
  [Switch it on](#switch-it-on) once. You can do that without `always_on`. Until then, v0.11.0 can reboot in the middle of a backup, a
  restore or an upgrade that you started by hand. If the apps stay off after that, run
  `tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl recover`.
- A reboot that v0.11.0 already planned for the next night still comes, without the check. To cancel it, run
  `tailscale ssh admin@<host-dns-name> -t sudo shutdown -c`.
- If you go back to v0.11.0 or earlier, the check stays. It is gone if you then run `sfctl configure-host` of v0.11.0.

## Docker and Tailscale update by themselves

Ubuntu's automatic updates
[do not include other package sources](https://documentation.ubuntu.com/server/how-to/software/automatic-updates/#where-to-pick-updates-from),
and Docker and Tailscale come from their own. So the server updates these two itself, once a day. **Nobody has tested this on a real Azure
server yet**, and a new Docker version can be newer than the one that we tested.

- **When:** normally at 03:00 in its `timezone`, and always one hour before [the time of the reboot](#the-server-can-reboot-at-night). A server that is off at
  that time does it at its next start, before `ph-power` starts the apps. So `ph-power` can take some minutes longer.
- **What restarts:** nothing on a day without a new version. A new Docker version restarts all apps, and work that runs in them at that
  moment stops. A new Tailscale version closes your open connections.
- **While a backup, a restore, an upgrade or another `sfctl` command runs, the update waits for 10 minutes.** After that it tries again the next day.
  It also does nothing between an upgrade and its [finalize](upgrade.md#7-finalize).
- **After a new version, the server checks the health** for up to 10 minutes. If the update or this check fails, `ph-ops` opens the issue
  `host-update: <target>`.
- **What you see:** after each `ph-ops` run, the pinned Status issue has a line that starts with `updates:`. It shows when an update last ran to
  its end, how many packages you hold, if a restart waits, and if Ubuntu's own security updates are on. A restart that waits comes at night, or
  at the next start.
- **What is not updated here:** the apps themselves, PostgreSQL and Caddy. They come with [a later release](upgrade.md).

A server that was installed with v0.11.0 or earlier does this only after you upgrade it to a later release and then run step 6 of
[Switch it on](#switch-it-on) once. You can do that without `always_on`.

**To update Docker only when you want it,** turn that part off. Tailscale still updates. The part is on at first, because a security fix for
Docker then does not wait for you, and because the update comes when normally nobody works:

```sh
tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl docker-updates off
```

`on` turns it on again. A new server starts with `on`. To keep the version of a single package, use `sudo apt-mark hold <package>`: the update
skips it. The `updates:` line shows the number of held packages, and `apt-mark showhold` shows their names.

**To update now,** choose a time when nobody works. If you turned Docker off, turn it on first. Then run this on the server:

```sh
sudo systemctl start --no-block paperclip-hermes-update.service
sudo journalctl -f -u paperclip-hermes-update.service
```

Your connection can stop when Tailscale restarts. Connect again and run the second command again. The first lines can come from an earlier run,
so look at their time. Expected: a new line `Up to date:` with the names of the packages. A line `Postponed to the next run:` means that no
new version was installed, also when `Finished paperclip-hermes-update.service` follows. The line gives the reason. If an earlier update was cut
off, this run can have finished it first and restarted the apps.

### If an update of Docker or Tailscale fails

The issue `host-update: <target>` is open. Nothing goes back to the old version by itself. The next run repairs an update that was cut off, and
tries again.

1. Check that the apps open. If they do not, run [`ph-power` with `action=start`](#b6-hand-off-the-ops-callers-owner-trust-step), also if the server is
   on. If the server cannot be reached, see [Break glass](break-glass.md#first-look-for-a-simple-cause).
2. Look for the reason on the server:

   ```sh
   sudo journalctl -u paperclip-hermes-update.service --since=-2d
   sudo /opt/software-factory/current/sfctl health
   ```

   - `Postponed to the next run: an upgrade, a backup or a restore is not finished`: finish it. For an upgrade, do its
     [finalize](upgrade.md#7-finalize).
   - `Postponed to the next run: a package source did not answer`: the lines above it show which one.
   - No lines: the update did not start. Do step 6 of [Switch it on](#switch-it-on) again, then stop and start the server with `ph-power`.
   - The second command shows `"healthy":false`: the name with `false` shows what is wrong.
3. Try again with the commands under **To update now** above. If it fails again, report it, with these lines but without your names and addresses.

The next `ph-ops` run closes the issue when the server is good again.

## Renew the GitHub token

The [server's expiry date](#renew-the-servers-expiry-date) is also due every 30 days. Do both on the same day.

The token of `<machine-user>` expires after 30 days. From 7 days before that, `ph-ops` keeps an issue
`token-expiry: <target>` open. Renew the token then, after B6 is done. The token is in two places, on
the host and in Paperclip, and you must replace both before you delete the old one:

1. Sign in to GitHub as `<machine-user>` and create a new token exactly as in
   [Application accounts](first-install.md#application-accounts). Keep the old one for now.
2. Store it on the host. Start the host with `ph-power` first if it is off:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl secret set github-token
   ```

3. If you use the coding agent in Paperclip, replace the token in Paperclip's GitHub connection too
   ([kit README](../../hosting/paperclip-hermes/kit/README.md#private-https-and-operator-sign-in), step 6).
   Nothing on the host updates that copy, and `ph-ops` does not check it.
4. The running apps keep the old token until they restart. Do step 7 of
   [D1](alert-drills.md#d1-worker-token-close-to-expiry): a `ph-power` start, and the check that the
   containers restarted.
5. Check that the new token can push from every app you installed. With Paperclip, let a coding run push a
   branch to `<fixture-repository>`: this tests the copy in Paperclip. With Hermes, ask Hermes to push a
   branch there: this tests the copy on the host. Do not go on until each push works.
6. Only then delete the old token on GitHub. The next `ph-ops` run closes the issue.

## Renew the server's expiry date

The server has an expiry date, so that a server you forget does not cost money for ever. It is 30 days after
the last `ph-deploy` run that ended well. From 3 days before it, `ph-ops` keeps an issue `expires: <target>`
open. After the date, every `ph-ops` run stops the server, also one with [`always_on`](#run-the-server-24-hours-a-day).
Nothing is deleted, and you can still renew.

To renew, deploy the same release again, even if nothing else has to change:

1. Check that it is more than 150 minutes before `shutdown_time`.
2. Dispatch and approve, as in [B2](#b2-dispatch-and-approve). The server can be off: the run
   starts it, and stops it again at the end.

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   ```

   Expected: the run is green, its log has the line `expires: renewed to <date>`, and the issue closes.
3. [Renew the GitHub token](#renew-the-github-token) on the same day.
4. If the server has `always_on` and was off before the run, it is off again now. Start it with
   [`ph-power`](#b6-hand-off-the-ops-callers-owner-trust-step).

An upgrade, a finalize and a completed rollback also set a new date. `ph-power`, `ph-ops` and
`ph-rotate-age` do not.

**If the last upgrade is not finalized** (an issue `handoff-expired: <target>` is open), finish
[C5](live-checks.md#c5-finalize-the-upgrade) instead: its finalize sets the new date and closes the upgrade.
The command above only sets the date and prints the handoff manifest again.

**If the run fails** with `the VM's expires tag was not renewed`, everything before that step is
done. Dispatch it again: the next run finishes it.
