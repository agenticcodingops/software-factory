# Teardown: removing the host

Use this when you want to stop paying for the host. Placeholders are the ones in
[Values you will use](first-install.md#values-you-will-use).

`ph-teardown` has two modes:

| Mode | Deletes | Keeps |
| --- | --- | --- |
| `park` | the VM, its OS disk, NIC, public IP, network security group and network | the data disk (protected), every backup, the vault |
| `destroy` | everything `park` deletes, plus the data disk, after a fresh verified final backup | every backup, the vault |

Neither mode deletes the vault resource group `rg-<prefix>-vault` (state, backups, Key Vault).
Backups are under a 30-day write-once retention and cannot be deleted early. No workflow removes
the vault, and this guide does not cover deleting it by hand. Storage in the vault still costs a
little each month.

The `ph-teardown` refs must be in `workflow_refs` (they are, if you followed
[A5](first-install.md#a5-fill-in-the-instance-configuration)) and in
`config/tailnet/federation.json` as `sf-production-phTeardownR1`.

## Destroy the host

1. Check the host is healthy and initialized (it must be running a completed install). A live VM
   takes its own final backup; do not pass `backup_receipt`.
2. Dispatch, typing the confirmations exactly:

   ```sh
   gh workflow run ph-teardown.yml --repo <org>/<instance-repo> --ref main \
     -f target=<target> -f mode=destroy -f confirm=<target-rg> -f "confirm_destroy=DESTROY <target>"
   ```

   `confirm` must equal the target's resource group name; `confirm_destroy` must be the word
   `DESTROY`, one space, then the target name.
3. Approve the `production` review of the `host` job.
4. Expected log, in order:
   - `final backup <backup-id> (stop operation <run>-<attempt>)`
   - `deallocated after the final backup`
   - `destroy authorized: <target>; data disk ...; verified backup ...`
   - `preparatory apply: no deletes; protection rendered off`
   - `destroy applied`
   - `tailnet applied`
   - `NOTICE the tailnet device of <target> needs deletion by the operator (P-U follow-up)`
   - `tailnet device: operator-pending`
   - `destroyed: <target>; commit this exact content as config/receipts/destroy-<target>.json through review:`
   - one line of JSON, `{"destroyed":true,"receipt":"receipts/<target>/destroy-<key>.json","run_id":"...","target":"<target>"}`
   - `then run: sf-bootstrap.sh trust ... --remove-target ...`
5. Commit the JSON line, exactly as printed, as `config/receipts/destroy-<target>.json` in
   `<instance-dir>` in a PR, then [review and merge](first-install.md#review-and-merge) it.
6. Delete the tailnet device by hand (next section). The run also opened an issue
   `teardown-failed: <target>` saying the device was not deleted; close it once you have.

If the run stops:

| Line | What to do |
| --- | --- |
| `refused: ... invalid-input: confirm` or `confirm_destroy` | retype the confirmation exactly |
| `refused: ... backup-receipt-required` | nothing was deleted: there is no final backup and the host is not proved empty. Read the guidance on the line; for a stopped first install see [Remove a first install that stopped](#remove-a-first-install-that-stopped) |
| `refused: ... final-backup-failed` | nothing was deleted; dispatch again |
| `destroy interrupted; protection restored` | protection is back on; dispatch again as in [After an unprotected-disk notice](#after-an-unprotected-disk-notice), steps 2 to 4 (if the VM is already gone, step 4 says which hosts can be retried) |
| `destroy interrupted after the data disk was deleted ...` | follow the steps printed on that line and report |
| `NOTICE URGENT: the data disk of <target> may be unprotected` | a recovery warning, never part of a successful destroy: the run was cancelled inside the window in which protection is off, or it failed there and could not re-apply protection (`_destroy` and `protect` in `hosting/paperclip-hermes/tools/sfwf/teardown.py`). The issue `disk-unprotected: <target>` stays open. **Stop**: do not dispatch anything else for this target (nothing reads the issue, so nothing stops other runs). Follow [After an unprotected-disk notice](#after-an-unprotected-disk-notice) |

**About `--remove-target`.** The printed `trust ... --remove-target` command refuses to remove the
last target and the trust home (the target of your first `trust`). With one target, skip it: the
target stays registered with no host.

> **Report back (teardown):** the run URL, every `NOTICE` line, the `tailnet device:` line and
> the destroy JSON line.

## Remove a first install that stopped

Use this when a first install stopped and you cannot or do not want to resume it at the same
release, for example because the fix is in a later release. If the same release can still finish
it, dispatch `ph-deploy` again instead.

This works only for an install that stopped **before the join**: no run printed
`join-tailnet policy receipt written`. From then on the host can be reached and used, so it may hold
data and the destroy refuses `backup-receipt-required`. An install at the planned stop
`operator-secrets-required` has already joined: set the secrets and finish it
([B3a](first-deploy.md#b3a-set-the-two-secrets-and-start-run-2)), then destroy it normally. The same holds if somebody started or
restored the kit by hand on the host, even if that failed: never do that before the join. In that case finish the install at its own
release, then use the normal destroy, which takes a final backup. If it cannot finish, stop and
report, and [turn the host off while you wait](#turn-a-joined-host-off-while-you-wait).

1. Dispatch the destroy exactly as in [Destroy the host](#destroy-the-host) step 2, without
   `backup_receipt`, and approve it.
2. Expected log, instead of the `final backup` lines:
   - only if the install stopped before the kit was prepared:
     `deallocated; waiting up to 20 minutes for Azure's Activity Log to show it`. Azure publishes the
     log some minutes late; the run waits so that it does not miss a command by a person
   - `deallocated; no final backup: the first install stopped before the join`
   - `destroy authorized: <target>; data disk ...; the host never held data (install phases: ...); ...`
   - then the same lines as a normal destroy, ending with
     `to install <target> again instead, skip that commit and command and dispatch ph-deploy`.

   `backup-receipt-required` here means that the records do not prove the host empty: for example, an
   install interrupted before its `step-3 receipt recorded` line and then resumed, a run that printed
   `new data disk not recorded`, a host that a `ph-restore` rebuild joined, a host installed by
   v0.9.0 or earlier, a host on which a backup, a restore or the applications were ever started, or
   Docker not answering. If the install stopped before the kit was prepared, it can also mean that Azure's Activity
   Log shows a serial console session or a command by a person on the VM, or that the VM is older
   than 90 days. Nothing was deleted, but a stopped VM may now be running: deallocate it, then
   report. If the message says that the Activity Log `did not show within 20 minutes` that only the
   workflows used the host, the VM is already stopped: dispatch the destroy again after 30 minutes. If it
   refuses again, report.
3. The run also prints `tailnet device: never-joined`: there is no device to delete.
4. To install again on the same target, do **not** commit the destroy JSON line and do **not** run
   `trust ... --remove-target`: that would remove the target's access to Azure. If you already
   committed the line, remove it first. Move the instance to the fixed release
   ([how](first-deploy.md#b4-when-the-run-stops)), then dispatch `ph-deploy` as in
   [the first deploy](first-deploy.md). Expected: `first install: fresh; VM absent`.

> **Report back:** the run URL, the `destroy authorized:` line and every `NOTICE` or `refused:`
> line.

## Turn a joined host off while you wait

Use this for a first install that has joined and cannot be finished yet, for example because it needs a
fix. No workflow can remove such a host. Azure turns it off at `shutdown_time` every day, but each
`ph-deploy` run turns it on again and leaves it on. To stop paying for compute at once:

```sh
az vm deallocate --ids "$(az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv)"
```

The disks and the public IP address still cost money. When you can go on, dispatch `ph-deploy` as in
[B2](first-deploy.md#b2-dispatch-and-approve): it starts the VM again. Do not do this before the join:
remove that host instead, as above.

## After an unprotected-disk notice

The protection is a setting of the Terraform code, and only the interrupted destroy run used code
without it. Azure itself holds no lock on the disk. A cancelled run prints the notice without
checking anything, so it may come before or after the VM and the data disk were deleted.

1. Stop automatic runs until the recovery is complete. `ph-ops` and `ph-cost-guard` run on a
   schedule, and the cost guard can dispatch a park. Skip a workflow your instance does not have
   yet (the ops callers arrive in
   [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step)):

   ```sh
   gh workflow list --all --repo <org>/<instance-repo>   # note the state of both before you change it
   gh workflow disable ph-ops.yml --repo <org>/<instance-repo>
   gh workflow disable ph-cost-guard.yml --repo <org>/<instance-repo>
   gh api --paginate "repos/<org>/<instance-repo>/actions/runs?per_page=100" \
     --jq '.workflow_runs[] | select(.status != "completed") | [.id, .name, .status, .display_title] | @tsv'
   ```

   With one target this pauses nothing else; with more, it pauses their nightly stop and cost
   guard too. Cancel every queued or waiting run for this target with
   `gh run cancel <run-id> --repo <org>/<instance-repo>`. Wait until every run in progress
   that can touch this target has ended: the interrupted destroy, and any `ph-ops` or
   `ph-cost-guard` run, because those cover every target and a cost guard run can dispatch a park.
   Then run the last command again, and cancel a park it dispatched. Go on only when no such run is
   left. A run for another target only can stay.
2. Find the data disk's resource ID: it is on the interrupted run's
   `destroy authorized: <target>; data disk <disk-id>; ...` line. Then list what exists:

   ```sh
   az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   az disk list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   ```

   Compare whole IDs (letter case does not matter). A partial destroy can leave the OS disk, so a
   disk in the list does not prove that the **data** disk exists. If the run has no
   `destroy authorized` line, or you are unsure which disk is which, stop and report.
3. **The VM exists.** Dispatch the same destroy again, without `backup_receipt`. It starts the VM,
   takes a new final backup (none for a first install that stopped before the join) and finishes.
4. **The VM is gone and the data disk exists.** If the host was **parked** before
   this destroy, dispatch the same destroy again. A host parked before its first join takes no
   `backup_receipt`. Any other parked host needs `-f backup_receipt=<backup-id>` again, the final
   backup of its newest park, and only while that backup is under 24 hours old: do this first, and
   quickly. If the host was never parked, or the retry refuses, stop and report: `ph-teardown` refuses, because nothing proves that the disk was not used after that
   run's checks. The disk and any network resources left in `<target-rg>` stay and cost money until
   you decide. Deleting them is done by hand, after checking that the final backup is in the vault
   and accepting that anything written after it is lost, or that the `destroy authorized` line says
   `the host never held data`. Do not delete anything before you have reported: the Terraform state
   still lists the disk, and until that entry is removed too, `ph-deploy` refuses a new install with
   `restore-required`.
5. **The data disk is gone.** No workflow can finish this destroy. Follow the manual completion in
   the tools README (`hosting/paperclip-hermes/tools/README.md`, `ph-teardown`): remove the
   remaining host resources in `<target-rg>` by hand, and the tailnet device if the host had
   joined, and record the outcome
   for review together with the run's authorization record
   `receipts/<target>/destroy-auth-<run-id>-<attempt>.json` in the `backups` container of
   `<prefix>backups`. No destroy receipt or manifest was written, so do not run
   `trust ... --remove-target`.
6. When the destroy has completed, it closes the `disk-unprotected: <target>` issues of the earlier
   runs. After step 5, close them by hand. Then turn the automatic runs back
   on, but only the workflows that were `active` in step 1:

   ```sh
   gh workflow enable ph-ops.yml --repo <org>/<instance-repo>
   gh workflow enable ph-cost-guard.yml --repo <org>/<instance-repo>
   ```

If a retry stops with `terraform-failed` before it changed anything, the interrupted run may still
hold the Terraform state lock: stop and report it.

> **Report back:** both run URLs, the notice, the two `az` outputs and the `destroy authorized:`
> line.

## Delete the tailnet device by hand

While `DEVICE_DELETE` is off in `hosting/paperclip-hermes/tools/sfwf/teardown.py` (it is off in
this release), the destroy never deletes the host's tailnet device; its receipt says
`operator-pending`. A parked host's device also stays.

1. Open the Tailscale admin console, **Machines** page.
2. Find the machine whose tags include `tag:pcpilot` and whose name matches the host (the
   `<host-dns-name>` you used for SSH). It shows as offline.
3. Make sure it is the right machine: only one should carry `tag:pcpilot` for this target. If
   more than one matches, stop and report.
4. Select the **...** (ellipsis) menu next to the machine, then select **Remove**. In the
   confirmation dialog, select **Remove machine**
   ([Tailscale: remove a device](https://tailscale.com/docs/features/access-control/device-management/how-to/remove)).
   You need to be an Owner, Admin or IT admin of the tailnet.
5. Expected: the machine is no longer listed.

## Park instead of destroy

`park` stops compute charges but keeps the data disk (protected) and the backups. **In this
release a parked host cannot be brought back into service.** Service stays down after a park
until the restore work of #123 and #124 ships (see [Before a flag is turned on](before-flags.md)):

- `ph-restore phase=rebuild target=<target>` creates a new VM and rejoins the tailnet, but it
  restores no data and no service: the new OS disk has no kit checkout and the VM has no backup
  since its creation, so the workflows treat it as uninitialized (`restore.py` module notes).
- `ph-restore phase=restore` refuses `restore-fetch-unavailable` while `restore.STAGED_FETCH` is
  off (#123, `_restore` in `hosting/paperclip-hermes/tools/sfwf/restore.py`).
- `ph-deploy` refuses `restore-required` on a rebuilt VM while
  `deploy.REAUTHORIZE_RESTORED` is off (#124, `select_path` in `deploy.py`).

A parked target can still be destroyed, but only for 24 hours after the park's final backup:
`destroy` then needs `-f backup_receipt=<backup-id>`, the ID from the park's
`final backup <backup-id> (stop operation ...)` line, and refuses once that backup is older than
24 hours (`evidence` and `fresh` in `teardown.py`). After that, destroying it needs a restore to a
fenced host, which is not available in this release, so the disk keeps costing money until #123
ships. A host parked before its first join takes no final backup. It can be destroyed with no
`backup_receipt`, at any time, but only with the same proof as a running one
([Remove a first install that stopped](#remove-a-first-install-that-stopped), step 2): the install
recorded its new data disk, the park receipt
`receipts/<target>/park-<run-id>-<attempt>.json` holds an `empty_disk` with a `unique_id`, an
`owned_at` and `never_used: true` (parks by v0.9.0 or earlier have no `never_used`), and nothing
attached the disk since. The park prints `the host may hold data` or `parked disk not recorded as
empty` when it leaves `empty_disk` out.
Otherwise the destroy refuses `backup-receipt-required` and no workflow can remove the disk. So
**destroy** a stopped first install; do not park it.

**Which to choose.** If you do not need this host back, **destroy** it (above): every backup and
the vault stay. Park only if you plan to wait for #123 and #124 to bring this host back, and you
accept paying for the disk until then.

```sh
gh workflow run ph-teardown.yml --repo <org>/<instance-repo> --ref main \
  -f target=<target> -f mode=park -f confirm=<target-rg>
```

Expected end: `parked: <target>; the data disk is retained and protected; restore with ph-restore phase=rebuild target=<target>, then phase=restore target=<target> blob=<blob>`.
The second half of that line names the path for a release with #123 and #124; in this release
the `phase=restore` step refuses as described above. Write down the `final backup <backup-id>`
line in case you destroy within 24 hours.
Do not pass `confirm_destroy` or `backup_receipt` with `park`; it refuses them.
