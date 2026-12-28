# Remove everything

Use this page when you have tried the product and want nothing of it left: no server, no backup, no vault, no
access for the workflows. **Nobody has done this on a real server yet.** The steps come from the code of this
repository and from the documentation of Microsoft, GitHub and Tailscale.

To stop paying for the server but keep the backups, do only [Remove the server](teardown.md).

The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use). The page is for one vault,
with the vault and the servers in one Microsoft Entra tenant, as in the first install. If you moved the vault, or if
you use two tenants, stop and report.

## It takes about six weeks, and three visits

| When | What you do | Why not earlier |
| --- | --- | --- |
| Day 0 | [Part 1](#part-1-day-0): destroy the servers, then take away the access of the workflows | |
| 31 days after you destroyed the last server | [Part 2](#part-2-after-31-days-let-azure-delete-the-backups): let Azure delete the backups | each file in the backup account is protected against deletion for 30 days after it was written |
| About 10 days after part 2 | [Part 3](#part-3-about-10-days-later-delete-the-vault): delete the vault. [Part 4](#part-4-github-and-your-computer): GitHub and your computer | a deleted file stays for 7 more days, and Azure deletes a protected account only when it is empty |

**Keep the order.** `ph-teardown` signs in with the Azure identities and the Tailscale credentials of this
installation, and it needs the Terraform state and the approvals in GitHub. If you remove one of them first, no
workflow can destroy the server any more.

**Part 2 may not work.** It uses a rule of Azure to delete the backups, and Microsoft's documentation says that such a rule
does not delete files in a protected container. Read [the open question](#open-question-will-the-rule-delete-the-files)
before you plan the dates. In the worst case the vault stays, and costs a little, until the question is answered.

No step on this page removes the protection of the backups. Do not try to do that to save time: the vault costs only
a little. The delete locks of the storage accounts go only in part 3, when no backup is left.

## What stays, for how long, and what it costs

| What stays | How long | Cost |
| --- | --- | --- |
| Backups and records in `<prefix>backups` | 30 days after the last one was written. Nobody should delete them earlier. Then 7 to 10 days until Azure has really deleted them, if the rule of part 2 works ([open question](#open-question-will-the-rule-delete-the-files)) | about £0.03 for each GB a month ([below](#how-much-the-backups-cost)) |
| Terraform state, `<prefix>staging`, key vault | until part 3 | almost nothing. The whole vault is under £3 a month ([what still costs money](cost.md#what-still-costs-money-while-the-vm-is-off)) |
| The deleted key vault, and its name `kv-<prefix>` | 90 days after you delete it. Purge protection is on, so [nobody can shorten this, also not Microsoft](https://learn.microsoft.com/en-us/azure/key-vault/general/key-vault-recovery#what-are-soft-delete-and-purge-protection). Until then you cannot use this name again | [no bill](https://learn.microsoft.com/en-us/azure/key-vault/general/soft-delete-overview#billing-implications) |
| The deleted app registration | [30 days](https://learn.microsoft.com/en-us/entra/identity-platform/howto-restore-app). You can restore it in this time | nothing |
| The deleted instance repository | an organization owner can restore it [for 90 days](https://docs.github.com/en/repositories/creating-and-managing-repositories/restoring-a-deleted-repository) | nothing |
| The name of the server in the public list of web certificates | [for ever](https://tailscale.com/docs/how-to/set-up-https-certificates). Everybody can read the full name `<host-dns-name>` there, but nobody can connect with it | nothing |

### How much the backups cost

The three storage accounts are `Standard_GRS`: Azure keeps copies in two regions. The list price in UK South was £0.0293
for each GB a month on 2026-12-26 ([prices](https://azure.microsoft.com/pricing/details/storage/blobs/)). Protection
costs nothing extra. Nobody has measured the size of real backups. This prints yours in bytes:

```sh
az storage blob list --account-name <prefix>backups --container-name backups --include vd --num-results "*" \
  --auth-mode login --subscription <vault-subscription-id> --query "sum([].properties.contentLength)" -o tsv
```

For example, 45 backups of 1 GB each cost about £1.30 a month.

## Rules for every step

- Run the commands in a Linux shell, in the folder `<instance-dir>`, signed in as in
  [Local tools](first-install.md#local-tools), as Owner of both subscriptions.
- Each step starts with a command that changes nothing and shows what the step will delete. Read its output. **If it
  shows something that this page does not name, do not delete it.** Your subscription, your organization and your
  tailnet can hold things of other people.
- Never delete a whole subscription, and never a resource group that is not empty. A group is deleted with everything
  in it, and Azure [cannot bring it back](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/delete-resource-group#can-i-recover-a-deleted-resource-group).
- If a thing does not exist because your install stopped early, go to the next step.
- When a command asks `(y/n)`, read the name in your command once more before you answer.

## Before you begin: keep what you want

After part 1 the applications are gone. Part 2 deletes the backups too, and nobody can bring them back.

If you want to keep the data, [download the last backup](restore.md#find-and-download-the-backup) after step 1.
Keep the [backup key](first-install.md#a9-create-the-backup-key-age-key), the key file and its passphrase, as long
as you keep any backup. Without the key, a backup is of no use. Before you delete anything, check that your copy of the key
[opens a real backup](live-checks.md#restore-drill-can-you-open-a-real-backup). With `custody` = `vault`, the key vault has a
second copy, and part 3 deletes it.

## Part 1: day 0

### 1. Destroy every server

1. List the servers of this installation. This changes nothing:

   ```sh
   cd <instance-dir>
   git switch main && git pull
   jq -r '.targets | to_entries[] | [.key, .value.resource_group_name, .value.subscription_resource_id] | @tsv' \
     config/instance.tfvars.json
   ls config/targets
   ```

   Expected: one line for each target, with its resource group and subscription. If `config/targets` also has a file
   for a drill target, for example `drill.json`, its group is `rg-<prefix>-drill` in the vault subscription.
2. For each of them, see what is there:

   ```sh
   az resource list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].[type, name]" -o tsv
   ```

   - Nothing: this server is gone already. Go to the next one.
   - A line with `Microsoft.Compute/virtualMachines`: do [Destroy the host](teardown.md#destroy-the-host), steps 1 to 4.
     For a first install that never finished, do
     [Remove a first install that stopped](teardown.md#remove-a-first-install-that-stopped). If Azure shows the server as
     `Failed`, do the item "The VM exists and Azure shows it as Failed" in
     [When the run stops](first-deploy.md#b4-when-the-run-stops), without its last point, and then
     [A first install without a server](#a-first-install-without-a-server). For an old server that you
     replaced after a [restore](restore.md), stop and report.
   - No such line, but a disk `<target>-data`: ask Azure if a server ever used this disk:

     ```sh
     az disk show --name <target>-data --resource-group <target-rg> --subscription <target-subscription-id> \
       --query "[diskState, lastOwnershipUpdateTime, LastOwnershipUpdateTime]"
     ```

     - `Unattached` and no time (`null`): Azure refused the server of your first install, for example because of a quota.
       Do [A first install without a server](#a-first-install-without-a-server).
     - `Unattached` and a time: a server used the disk. If a run of `ph-teardown` ended with `parked: <target>`, read
       [Park instead of destroy](teardown.md#park-instead-of-destroy). If the workflow then refuses the destroy, see
       [A parked server that no workflow can destroy](#a-parked-server-that-no-workflow-can-destroy). If no run printed that
       line, a park or a destroy was interrupted: look for its last lines in the table of
       [Park instead of destroy](teardown.md#park-instead-of-destroy) or in
       [After an unprotected-disk notice](teardown.md#after-an-unprotected-disk-notice).
     - Any other word: stop and report.
   - Neither a server nor this disk, but other lines: if this is a first install that never got a server, do
     [A first install without a server](#a-first-install-without-a-server). Otherwise stop and report.

   With more than one server, do the last two sections of this page last: they turn off the workflows that the other servers need.

   **Cannot be undone:** the destroy deletes the server and its data disk. Only the final backup is left.

   You do not need to commit the destroy line or run `trust ... --remove-target`, because nothing will be installed again.
3. [Delete the tailnet device by hand](teardown.md#delete-the-tailnet-device-by-hand), once for each server. A server that
   never joined the tailnet has no device.
4. Run the command of item 2 again for each group. Expected: it prints nothing.

**Do not go on while a server exists.** From step 2 on, the workflows cannot remove it, back it up or stop it.

### 2. Turn the workflows off

1. Look at the workflows and at the runs that are not finished:

   ```sh
   gh workflow list --repo <org>/<instance-repo>
   for state in in_progress queued waiting pending; do
     gh run list --repo <org>/<instance-repo> --status "$state"
   done
   ```

   Wait until every run has ended. Cancel a run that waits for an approval with
   `gh run cancel <run-id> --repo <org>/<instance-repo>`.
2. Turn off all workflows of the instance repository. If you added workflows of your own, and want to keep them, turn off
   only `Bootstrap OIDC probe` and the ones whose name starts with `ph-`, with
   `gh workflow disable <id> --repo <org>/<instance-repo>`. Otherwise:

   ```sh
   gh workflow list --repo <org>/<instance-repo> --json id --jq '.[].id' | while read -r id; do
     gh workflow disable "$id" --repo <org>/<instance-repo> </dev/null
   done
   gh workflow list --all --repo <org>/<instance-repo>
   ```

   Expected: all of them are `disabled_manually`. You can undo this with `gh workflow enable`.

### 3. Tailscale

You need to be an Owner, Admin or Network admin of the tailnet. Other people may use the same tailnet: remove only
what is named here.

1. List the credentials that the bootstrap made ([A10](first-install.md#a10-federate-tailscale-tailscale)):

   ```sh
   jq -r 'to_entries[] | [.key, .value.client_id] | @tsv' config/tailnet/federation.json
   ```

   Expected: names that start with `sf-plan-` and `sf-production-`.
2. Open the [Trust credentials page](https://console.tailscale.com/admin/settings/trust-credentials) of the admin
   console. Find each of these credentials, compare the name and the ID, and select **Revoke**
   ([Tailscale](https://tailscale.com/docs/reference/trust-credentials)). **Cannot be undone.**
3. Open the [Machines page](https://console.tailscale.com/admin/machines). Expected: no machine has the tag `tag:pcpilot`.
4. Open **Access controls**. Copy the whole text into a file on your computer first. Then select **Edit anyway**, and remove
   only what [A13](first-install.md#a13-tailnet-baseline-and-hardening) added, all in one edit:
   - in `tagOwners`: `tag:pcpilot` and `tag:pc-deployer`;
   - the grant and the SSH rule with `tag:pcpilot`;
   - in `tests` and `sshTests`: every entry with `tag:pcpilot` or `tag:pc-deployer`.

   Save. If Tailscale refuses the text, something still uses one of the two tags: the message names it.
   Keep all other rules. A13 also replaced the rule of a new tailnet that lets every device reach every other device. Put
   it back only if you want that.
5. See which setting was changed:

   ```sh
   jq '.settings.acls_externally_managed_on' config/tailnet/import.json
   ```

   If it prints `false`, open the
   [Policy file management page](https://console.tailscale.com/admin/settings/policy-file-management) and turn **Prevent edits in the admin console** off
   ([Tailscale](https://tailscale.com/docs/integrations/github/gitops)). If it prints `true`, it was on before: leave it.
6. MagicDNS and HTTPS certificates: turn them off only if you turned them on for this product **and** nobody else uses them.

### 4. The Azure identities of the workflows

The workflows used five identities in the group `rg-<prefix>-vault`. First remove their roles, then the
identities. In the other order, Azure keeps the roles as
[Identity not found](https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting#symptom---role-assignments-with-identity-not-found).

1. Write the roles to a file and look at it. This changes nothing. The second loop reads the vault subscription and the
   target subscription. If your targets are in more subscriptions, add each one there:

   ```sh
   for name in deploy mint ops plan restore; do
     id="$(az identity show --name "id-sf-$name" --resource-group rg-<prefix>-vault \
       --subscription <vault-subscription-id> --query principalId -o tsv)"
     if [ -z "$id" ]; then echo "id-sf-$name: not found" >&2; continue; fi
     for sub in <vault-subscription-id> <target-subscription-id>; do
       az role assignment list --all --assignee-object-id "$id" --subscription "$sub" \
         --query "[].[id, roleDefinitionName, scope]" -o tsv
     done
   done | grep -vi '/storageAccounts/' | sort -u > "$HOME/sf-remove-roles.tsv"
   cut -f2,3 "$HOME/sf-remove-roles.tsv"
   ```

   Keep the test for an empty `$id`: without an ID, `az role assignment list --all` lists the roles of **everybody**.

   Expected: with one server, 16 lines. Each role is for `<target-rg>`, `rg-<prefix>-drill`, `rg-<prefix>-vault` or a whole
   subscription, and is one of these: `Reader`, `Contributor`, `Role Based Access Control Administrator`,
   `Cost Management Reader`, `Cost Management Contributor`, or a name that starts with `<prefix> SF`. If you see `Owner`
   or the group of another product, stop: do not run item 2, and report it.

   With `custody` = `vault` in `config/instance.tfvars.json` there is one line more: `Key Vault Secrets User` on `kv-<prefix>`.

   The roles on the storage accounts are left out on purpose. The accounts have a delete lock, which also protects their
   roles. They go away in part 3, with the accounts.
2. Delete the roles in the file. **Cannot be undone:** from now on no workflow can work in Azure.

   ```sh
   cut -f1 "$HOME/sf-remove-roles.tsv" | while read -r id; do
     az role assignment delete --ids "$id" --subscription "$(echo "$id" | cut -d/ -f3)" </dev/null
   done
   ```

   Then run item 1 again. Expected: the file is empty.
3. Look at the identities:

   ```sh
   az identity list --resource-group rg-<prefix>-vault --subscription <vault-subscription-id> --query "[].name" -o tsv
   ```

   Expected: `id-sf-deploy`, `id-sf-mint`, `id-sf-ops`, `id-sf-plan` and `id-sf-restore`.
4. Delete these five. The trust in GitHub is a part of each identity and goes with it. **Cannot be undone:** a new identity
   with the same name is another identity.

   ```sh
   for name in deploy mint ops plan restore; do
     az identity delete --name "id-sf-$name" --resource-group rg-<prefix>-vault --subscription <vault-subscription-id>
   done
   ```

### 5. The empty server groups

1. Look at each group. The destroy leaves the group itself, but nothing in it:

   ```sh
   az resource list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   az resource list --resource-group rg-<prefix>-drill --subscription <vault-subscription-id> --query "[].id" -o tsv
   ```

   Expected: both print nothing. `ResourceGroupNotFound` is also right for `<target-rg>` if the host file has
   `"rg_managed_by": "host"`: then the destroy deleted the group too. If a line appears, do not delete that group. Go back to
   [step 1](#1-destroy-every-server), or keep the group if you use it for something else.
2. Delete each group that is empty. **Cannot be undone.**

   ```sh
   az group delete --name <target-rg> --subscription <target-subscription-id>
   az group delete --name rg-<prefix>-drill --subscription <vault-subscription-id>
   ```

3. Check that the budgets are gone too. The destroy deletes them:

   ```sh
   az consumption budget list --subscription <target-subscription-id> --query "[].name" -o tsv
   ```

   Expected: no `<target>-subscription`. Other budgets are not from this product.

### 6. The app registration for the budget alert

If you never ran `alert-app.py`, because you installed
[without the budget webhook](first-install.md#install-without-the-budget-webhook), skip this step.

You need the role Application Administrator, as in [A12](first-install.md#a12-commit-the-instance-configuration).

1. Look at the app:

   ```sh
   az login --tenant <target-tenant-id>
   az ad app list --filter "displayName eq 'sf-<prefix>-budget-webhook'" --query "[].[appId, displayName]" -o tsv
   jq -r .alert_application.identifier_uri config/host-<target>.tfvars.json
   ```

   Expected: one app, and its ID is the part after `api://` in the last line.
2. Delete it. You can restore it for 30 days:

   ```sh
   az ad app delete --id <app-id>
   ```

Leave the enterprise application of Azure Monitor (`AzNS AAD Webhook`) alone. Microsoft owns it, and every secure alert
webhook in your tenant uses the same one.

### 7. The keys of the applications

Copies of these keys are in the backups. When you revoke them, all copies are useless. **Cannot be undone.**

1. Sign in to GitHub as `<machine-user>` and delete the token of the fixture repository
   ([Application accounts](first-install.md#application-accounts), item 3).
2. Delete the API key of Hermes at OpenAI, Azure or Anthropic. If you made a project, a workspace or a model deployment
   only for this product, delete it there too.
3. Remove `<machine-user>` from your organization if it has no other work.

The fixture repository is yours: this page does not touch it.

## Part 2: after 31 days, let Azure delete the backups

This product gave Azure a rule to delete each backup 45 days after it was made. But the same container also holds small
records of the workflows (`receipts/`), and no rule deletes those. An account with this protection can be deleted
[only when it is empty](https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-version-level-worm-policies#deletion).
So you give Azure one new rule for the whole account.

### Open question: will the rule delete the files?

Microsoft writes about these rules: "The delete action of a lifecycle management policy won't work with any blob in an
immutable container" ([known issues](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-overview#known-issues-and-limitations)).
The container `backups` is such a container. Microsoft does not say if this is still true for a file whose 30 days are over,
and nobody has tried it here. The rule of 45 days has the same question ([issue 248](https://github.com/agenticcodingops/software-factory/issues/248)).

Try it when you no longer need the backups. If the rule does not work, nothing is deleted, and part 3 tells you
[what to do then](#if-the-number-does-not-fall).

### Give Azure the rule

1. Find out when the last file was written. Every file is protected for 30 days from its own time:

   ```sh
   last="$(az storage blob list --account-name <prefix>backups --container-name backups --include v --num-results "*" \
     --auth-mode login --subscription <vault-subscription-id> --query "max([].properties.lastModified)" -o tsv)"
   echo "last file: $last"
   date -u -d "$last + 31 days" '+do not go on before: %F'
   ```

   Expected: a time on the day of the last destroy, and a date 31 days later. If `last file:` is empty or `None`,
   there is no file, or the command failed: do not use the date.

   If the date is in the future, stop here and come back on that day. Nothing breaks if you come later. Do not look for
   the end of the protection with `--include i`: at least in version 2.81.0, `az` accepts this letter but does not show
   the protection.
2. Look at the present rules:

   ```sh
   az storage account management-policy show --account-name <prefix>backups --resource-group rg-<prefix>-vault \
     --subscription <vault-subscription-id> --query "policy.rules[].name" -o tsv
   ```

   Expected: `expire-backups` and `expire-staging`. Both are from this product.
3. Write the new rule to a file, and give it to the account. **Cannot be undone:** if the rule works, all backups are gone some days later.

   ```sh
   cat > "$HOME/sf-remove-rule.json" <<'JSON'
   {"rules": [{"name": "remove-everything", "enabled": true, "type": "Lifecycle", "definition": {
     "filters": {"blobTypes": ["blockBlob"]},
     "actions": {
       "baseBlob": {"delete": {"daysAfterModificationGreaterThan": 1}},
       "version": {"delete": {"daysAfterCreationGreaterThan": 1}}}}}]}
   JSON
   az storage account management-policy create --account-name <prefix>backups --resource-group rg-<prefix>-vault \
     --subscription <vault-subscription-id> --policy @"$HOME/sf-remove-rule.json"
   ```

   It replaces the two rules from item 2, and only for `<prefix>backups`. It does not change the protection: Azure
   refuses to delete a protected file, also for this rule.

   Expected: the command prints the new rule. Azure needs
   [up to 24 hours](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-overview) to start with it,
   and then some days: it deletes the file first, then its older version, and the deleted version stays for 7 days.

## Part 3: about 10 days later, delete the vault

### 1. Check that no backup is left

```sh
az storage blob list --account-name <prefix>backups --container-name backups --include vd --num-results "*" \
  --auth-mode login --subscription <vault-subscription-id> --query "length(@)" -o tsv
```

Expected: `0`. With another number, wait some days and run it again. **Do not go on before it is `0`.** The next step
removes the lock that protects the account.

#### If the number does not fall

If the number is still the same 14 days after part 2, the rule does not work for these files
([open question](#open-question-will-the-rule-delete-the-files)). Stop here and report it. Nothing is broken: the vault
stays as it is and costs under £3 a month.

Microsoft documents another way: when the 30 days of a file are over, its version
[can be deleted](https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-version-level-worm-policies#scenarios) by hand.
This page gives no commands for it, because the maintainers of this product have not decided two things yet:

- **The role.** You have only `Storage Blob Data Reader`. To delete an old version you need
  [`Storage Blob Data Owner`](https://learn.microsoft.com/en-us/azure/storage/blobs/versioning-overview#azure-rbac-action-to-delete-a-blob-version),
  or a new custom role. `Storage Blob Data Owner` can also
  [remove the protection](https://learn.microsoft.com/en-us/rest/api/storageservices/delete-blob-immutability-policy) of files
  whose protection is not locked.
- **The tool.** `az storage blob delete` cannot delete one version, at least in version 2.81.0.

Do not give yourself this role before they have decided.

### 2. Remove the locks of the three storage accounts

1. List them:

   ```sh
   for account in <prefix>backups <prefix>staging <state-account>; do
     az lock list --subscription <vault-subscription-id> --query "[].id" -o tsv --resource \
       "/subscriptions/<vault-subscription-id>/resourceGroups/rg-<prefix>-vault/providers/Microsoft.Storage/storageAccounts/$account"
   done
   ```

   Expected: three lines. Each contains `/storageAccounts/`, one of the three names, and `/locks/`. A lock without
   `/storageAccounts/` is not from this product: do not delete it. It also blocks the next steps, so ask the person who made it.
2. Delete each of the three locks, with the whole line as `<lock-id>`:

   ```sh
   az lock delete --ids "<lock-id>" --subscription <vault-subscription-id>
   ```

### 3. Delete the storage accounts

1. Look at the accounts, and at the containers of the backup account:

   ```sh
   az storage account list --resource-group rg-<prefix>-vault --subscription <vault-subscription-id> --query "[].name" -o tsv
   az storage container-rm list --storage-account <prefix>backups --resource-group rg-<prefix>-vault \
     --subscription <vault-subscription-id> --query "[].name" -o tsv
   ```

   Expected: `<prefix>backups`, `<prefix>staging` and `<state-account>`, then the containers `backups` and
   `restore-staging`.
2. Delete the two containers, then the backup account. Azure refuses while anything is in them:

   ```sh
   az storage container-rm delete --storage-account <prefix>backups --name backups \
     --resource-group rg-<prefix>-vault --subscription <vault-subscription-id>
   az storage container-rm delete --storage-account <prefix>backups --name restore-staging \
     --resource-group rg-<prefix>-vault --subscription <vault-subscription-id>
   az storage account delete --name <prefix>backups --resource-group rg-<prefix>-vault --subscription <vault-subscription-id>
   ```

   If Azure refuses one of them because it is not empty, wait 8 days and try again: a deleted file and a deleted container
   stay for 7 days. Microsoft does not say if they count. If it refuses again, report the message.
3. Delete the other two accounts. `<state-account>` holds the Terraform state, the only list of everything that Terraform
   made. **Cannot be undone.** Microsoft can restore a deleted account
   [in some cases](https://learn.microsoft.com/en-us/azure/storage/common/storage-account-recover) for 14 days, but does not
   promise it.

   ```sh
   az storage account delete --name <prefix>staging --resource-group rg-<prefix>-vault --subscription <vault-subscription-id>
   az storage account delete --name <state-account> --resource-group rg-<prefix>-vault --subscription <vault-subscription-id>
   ```

### 4. Delete the key vault

1. Look at it, and at the place of your backup key:

   ```sh
   az keyvault show --name kv-<prefix> --resource-group rg-<prefix>-vault --subscription <vault-subscription-id> \
     --query "[name, properties.enablePurgeProtection, properties.softDeleteRetentionInDays]" -o tsv
   jq -r .custody config/instance.tfvars.json
   ```

   Expected: `kv-<prefix>`, `true` and `90`, then `operator`: only you have the backup key, and the key vault is empty. If the
   last line is `vault`, the key vault has a second copy of the key. The first one is the key file from A9. If you keep a
   downloaded backup and do not have that file and its passphrase, stop: nobody can open the backup without the key.
2. Delete it:

   ```sh
   az keyvault delete --name kv-<prefix> --resource-group rg-<prefix>-vault --subscription <vault-subscription-id>
   az keyvault show-deleted --name kv-<prefix> --subscription <vault-subscription-id> \
     --query properties.scheduledPurgeDate -o tsv
   ```

   Expected: a date in 90 days. Azure deletes it then by itself. You can restore it until that day, and nobody can delete it
   earlier. Do not run `az keyvault purge`: Azure refuses it.

### 5. Delete the custom roles

1. List them, in the vault subscription and in the target subscription:

   ```sh
   for sub in <vault-subscription-id> <target-subscription-id>; do
     az role definition list --custom-role-only true --subscription "$sub" \
       --query "[?starts_with(roleName, '<prefix> SF ')].roleName" -o tsv
   done | sort -u
   ```

   Expected: these nine names, each with `<prefix>` and a space in front. Do not delete any other role.

   | Subscription | Roles |
   | --- | --- |
   | vault | `SF Backup Writer`, `SF Delegation Key`, `SF Vault Authorization Reader`, `SF Drill Host Operator`, `SF Backup Migration Writer` |
   | target (the one of your first `trust`) | `SF Host Operator`, `SF VM Deallocator`, `SF Authorization Reader`, `SF Prerequisite Reader` |

2. For each role, check that nobody has it:

   ```sh
   az role assignment list --all --role "<role-name>" --subscription <subscription-id> --query "[].[id, scope]" -o tsv
   ```

   Expected: nothing. A line whose scope is one of the deleted storage accounts or groups is a leftover. Delete it with
   `az role assignment delete --ids "<id>" --subscription <subscription-id>`. Any other line means that somebody uses the
   role: ask first.
3. Delete each role in its own subscription. **Cannot be undone.** Azure refuses if somebody still has the role:

   ```sh
   az role definition delete --name "<role-name>" --custom-role-only true --subscription <subscription-id>
   ```

### 6. Delete the vault group

1. Look at it:

   ```sh
   az resource list --resource-group rg-<prefix>-vault --subscription <vault-subscription-id> --query "[].id" -o tsv
   az lock list --resource-group rg-<prefix>-vault --subscription <vault-subscription-id> --query "[].id" -o tsv
   ```

   Expected: both print nothing. If the first one prints a line, do not delete the group: do the missing step above, or find
   out who made that resource. If the second one prints a line, somebody else locked the group: ask them first.
2. Delete it. **Cannot be undone.**

   ```sh
   az group delete --name rg-<prefix>-vault --subscription <vault-subscription-id>
   ```

3. Check all three groups:

   ```sh
   az group exists --name rg-<prefix>-vault --subscription <vault-subscription-id>
   az group exists --name rg-<prefix>-drill --subscription <vault-subscription-id>
   az group exists --name <target-rg> --subscription <target-subscription-id>
   ```

   Expected: `false` three times.

## Part 4: GitHub and your computer

Do this last. The configuration in the instance repository is your list of all names.

1. **Only if you own `<source-repo>`** and did the `org-merge-gate` part of
   [A11](first-install.md#a11-rulesets-and-the-merge-gate-rulesets): list the rulesets of the organization, and look at the one
   with the name `software-factory-instance-merge-gate`:

   ```sh
   gh api "orgs/<org>/rulesets" --jq '.[] | "\(.id) \(.name)"'
   gh api "orgs/<org>/rulesets/<ruleset-id>" --jq .conditions.repository_name
   ```

   Expected: `include` has only `<instance-repo>`. Then delete this one ruleset. **Cannot be undone.**

   ```sh
   gh api --method DELETE "orgs/<org>/rulesets/<ruleset-id>"
   ```

   Leave `software-factory-release-notes-gate` and the rules in `<source-repo>`: they protect that repository, not your
   installation.
2. If you added `<source-repo>/.github/workflows/*@<release-sha>` to the Actions policy of the organization, and no other
   installation uses it, remove that entry there.
3. The instance repository. It holds only configuration and issues, no secret. Look at it first:

   ```sh
   gh repo view <org>/<instance-repo> --json nameWithOwner,isPrivate,createdAt,description
   ```

   Choose one:
   - **Archive it.** It stays, read-only. You can undo this:

     ```sh
     gh repo archive <org>/<instance-repo>
     ```

   - **Delete it**, with its issues, run logs, environments, variables and its ruleset:

     ```sh
     gh auth refresh --hostname github.com --scopes delete_repo
     gh repo delete <org>/<instance-repo>
     gh auth refresh --hostname github.com --remove-scopes delete_repo
     ```

     An organization owner can restore it for 90 days.
4. On your computer, delete by hand:
   - `<instance-dir>`. If it has a folder `recovery` with a file `errored.tfstate`, stop and report first;
   - the public checkout of A1, if you do not need it;
   - the SSH key `~/.ssh/sf-<target>` and `~/.ssh/sf-<target>.pub`;
   - `$HOME/sf-remove-roles.tsv` and `$HOME/sf-remove-rule.json`;
   - `$HOME/sf-backup-key`, and the entry of the backup key in your password manager, **only if you keep no
     downloaded backup**. Cannot be undone: nobody can make this key again.
5. Look at **Cost analysis** in the Azure portal some days later. Expected: no new cost for `<target-rg>` and
   `rg-<prefix>-vault`.

## What this page leaves on purpose

These things cost nothing, and other products can use them:

- the registered resource providers and the feature `EncryptionAtHost` in your subscriptions
  ([A8](first-install.md#a8-create-the-vault-and-identities-trust));
- the group `NetworkWatcherRG`. Azure makes it
  [by itself](https://learn.microsoft.com/en-us/azure/network-watcher/network-watcher-create) for every virtual network in
  the subscription;
- the enterprise application `AzNS AAD Webhook`;
- your organization, your tailnet, the fixture repository and the accounts of `<machine-user>`.

## A first install without a server

Azure refused the server, so `ph-deploy` stopped early. The other resources exist and cost money: at least the disk
and the public IP address. `ph-teardown` cannot remove them: without a server and without a backup it refuses
`backup-receipt-required`. For this case only, and only because you will not install this product here again, you can
delete the rest by hand. After that, no workflow can work with this target again.

No data can be lost: no server ever used the disk.

1. If you have other servers, [destroy them](#1-destroy-every-server) first. Then do
   [step 2 of part 1](#2-turn-the-workflows-off), so that no run works with this target.
2. Look at what is there:

   ```sh
   az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   az resource list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   az disk show --name <target>-data --resource-group <target-rg> --subscription <target-subscription-id> \
     --query "[diskState, lastOwnershipUpdateTime, LastOwnershipUpdateTime]"
   az consumption budget list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].name" -o tsv
   az consumption budget list --subscription <target-subscription-id> --query "[].name" -o tsv
   ```

   Expected: no VM. The disk is `Unattached` and has no time, or it does not exist. The budgets of this product are
   `<target>-rg` for the group and `<target>-subscription` for the subscription. The resources are some or all of these.
   How many depends on where the run stopped:

   | Order | Name | What it is |
   | --- | --- | --- |
   | 1 | `<target>-data` | the disk |
   | 2 | `<target>-nic` | the network card |
   | 3 | `<target>-egress` | the public IP address |
   | 4 | `<target>-vnet` | the network |
   | 5 | `<target>-nsg` | the network security group |
   | 6 | `<target>-deallocator` | the Logic App |
   | 7 | `<target>-email`, `<target>-deallocate` | the two action groups |

   If there is a VM, a disk with a time, or a resource with another name, stop and report.
3. Delete the budgets that exist, then the disk, then each other resource in the order of the table, because Azure refuses to
   delete a network that is in use. `<resource-id>` is its line from item 2. **Cannot be undone.**

   ```sh
   az consumption budget delete --budget-name <target>-rg --resource-group <target-rg> --subscription <target-subscription-id>
   az consumption budget delete --budget-name <target>-subscription --subscription <target-subscription-id>
   az disk delete --name <target>-data --resource-group <target-rg> --subscription <target-subscription-id>
   az resource delete --ids "<resource-id>"
   ```

4. If there was a Logic App, delete its role as in item 5 of
   [the next section](#a-parked-server-that-no-workflow-can-destroy).
5. Go on with [part 1, step 1](#1-destroy-every-server), item 4.

## A parked server that no workflow can destroy

After a park, `ph-teardown mode=destroy` can refuse for good
([Park instead of destroy](teardown.md#park-instead-of-destroy)). The disk then stays and costs money. For this case only, and
only because you will not install this product here again, you can delete the rest by hand. After that, no
workflow can work with this target again.

1. **Your data.** The disk holds the only copy of everything that is newer than the last backup. Go on only if you do not need
   it, or if you have [downloaded and opened](live-checks.md#restore-drill-can-you-open-a-real-backup) the final backup.
2. If you have other servers, [destroy them](#1-destroy-every-server) first: the next command turns off all workflows, and
   they need them. Then do [step 2 of part 1](#2-turn-the-workflows-off), so that no run works with this target.
3. Look at what is there:

   ```sh
   az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   az resource list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   az disk show --name <target>-data --resource-group <target-rg> --subscription <target-subscription-id> \
     --query "[diskState, diskSizeGB]" -o tsv
   az consumption budget list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].name" -o tsv
   az consumption budget list --subscription <target-subscription-id> --query "[].name" -o tsv
   ```

   Expected: no VM. Four resources: the disk `<target>-data`, the Logic App `<target>-deallocator`, and the action groups
   `<target>-email` and `<target>-deallocate`. The disk is `Unattached`, with 64 GB. The budgets are `<target>-rg` for the
   group and `<target>-subscription` for the subscription. If there is a VM, or something else in the group, stop and report.
   [Without the budget webhook](first-install.md#install-without-the-budget-webhook) there are only two resources, the disk and
   `<target>-email`. Then skip item 5.
4. Delete the two budgets, then the disk, then the other resources, each with its line from item 3 as `<resource-id>`.
   **Cannot be undone.**

   ```sh
   az consumption budget delete --budget-name <target>-rg --resource-group <target-rg> --subscription <target-subscription-id>
   az consumption budget delete --budget-name <target>-subscription --subscription <target-subscription-id>
   az disk delete --name <target>-data --resource-group <target-rg> --subscription <target-subscription-id>
   az resource delete --ids "<resource-id>"
   ```

5. The Logic App had the role `<prefix> SF VM Deallocator` on the group. Find it, and delete the line whose scope is
   `<target-rg>`:

   ```sh
   az role assignment list --all --role "<prefix> SF VM Deallocator" --subscription <target-subscription-id> \
     --query "[].[id, scope]" -o tsv
   az role assignment delete --ids "<id>" --subscription <target-subscription-id>
   ```

6. Go on with [part 1, step 1](#1-destroy-every-server), item 3.

> **Report back:** the step where something was different, the command and its message. Remove your IDs first
> ([how](README.md#how-to-report)). A report that everything worked helps too: this page is untested.

This is the end. If you want to try it again later, begin with [See all the steps](README.md).
