# Remove the server

Use this page when you want to stop paying for the server. **Nobody has done these steps on a real server yet.** They come from the code
and its tests. The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use) and [Words that all pages use](README.md#words-that-all-pages-use).

To use a backup after the server is gone, see [Get a working server back](restore.md). Do it soon: a backup
can be [gone 45 days after it was made](restore.md#find-and-download-the-backup).

`ph-teardown` has two modes:

| Mode | Deletes | Keeps |
| --- | --- | --- |
| `park` | the VM, its OS disk, NIC, public IP, network security group and network | the data disk (protected), every backup, the vault |
| `destroy` | everything `park` deletes, plus the data disk, after a fresh verified final backup | every backup, the vault |

**Use `destroy` if you do not need this server back.** This release cannot bring a parked server back into service
([Park instead of destroy](#park-instead-of-destroy)).

A third mode, `probe-device`, deletes nothing. It is a check for
[`DEVICE_DELETE`](before-flags.md#125-device_delete).

Neither `park` nor `destroy` deletes the vault resource group `rg-<prefix>-vault` (state, backups, Key Vault).
Backups are under a 30-day write-once retention and cannot be deleted early. No workflow removes
the vault. Storage in the vault still costs a little each month. If you want nothing left, also no vault, no backups
and no access for the workflows, follow [Remove everything](remove-everything.md) instead of this page. It tells you
when to come back here. Do not delete the vault first: a teardown needs it.

The `ph-teardown` refs must be in `workflow_refs` (they are, if you followed
[A5](first-install.md#a5-fill-in-the-instance-configuration)) and in
`config/tailnet/federation.json` as `sf-production-phTeardownR1`. After an [upgrade](upgrade.md) the name ends in `R2`.

## Destroy the host

This is final for a host that has a backup: afterwards `ph-deploy` refuses a new install of the same target
with `restore-required`, and no workflow of this release can restore the backup (#123, #124). You can only restore
it by hand, on a new server under another target name: [Get a working server back](restore.md).

1. Check the host is healthy and initialized (it must be running a completed install). A live VM
   takes its own final backup; do not pass `backup_receipt`.
2. Start the workflow, and type the confirmations exactly:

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
   - `remove the tailnet device by hand. ...`, with the name and node ID of the device
   - `tailnet device: operator-pending`
   - `destroyed: <target>; commit this exact content as config/receipts/destroy-<target>.json through review:`
   - one line of JSON, `{"destroyed":true,"receipt":"receipts/<target>/destroy-<key>.json","run_id":"...","target":"<target>"}`
   - `then run: sf-bootstrap.sh trust ... --remove-target ...`
5. Commit the JSON line, exactly as printed, as `config/receipts/destroy-<target>.json` in
   `<instance-dir>` in a PR, then [review and merge](first-install.md#review-and-merge) it.
6. [Delete the tailnet device by hand](#delete-the-tailnet-device-by-hand). The run also opened an issue
   `teardown-failed: <target>` saying the device was not deleted; close it once you have.
7. If this was your last host and you do not install again, turn the scheduled workflows off. Otherwise they go on, open
   alerts for a server that is gone, and use [paid Actions minutes](cost.md#what-still-costs-money-while-the-vm-is-off):

   ```sh
   for f in ph-ops ph-cost-guard ph-backup-verify ph-host-monitor ph-plan; do
     gh workflow disable "$f.yml" --repo <org>/<instance-repo>
   done
   gh workflow list --all --repo <org>/<instance-repo>
   ```

   Expected: these five are `disabled_manually`. Then close the open [alert issues](alerts.md). Before a new install, run the
   same loop with `enable` in place of `disable`: without `ph-plan` and `ph-host-monitor`, the install does not work as
   the guide says.

If the run stops:

| Line | What to do |
| --- | --- |
| `refused: ... invalid-input: confirm` or `confirm_destroy` | retype the confirmation exactly |
| `refused: ... backup-receipt-required` | nothing was deleted: there is no final backup and the host is not proved empty. Read the guidance on the line; for a stopped first install see [Remove a first install that stopped](#remove-a-first-install-that-stopped) |
| `refused: ... final-backup-failed` | nothing was deleted; dispatch again. One possible cause: Paperclip or Hermes started again while the backup ran. The backup then misses data, so it does not count |
| any other stop after a line that starts with `deallocated` and before `preparatory apply`, without one of the lines below | nothing was deleted, the VM is off and its applications stay stopped. Dispatch again: the new run takes a new final backup if the host had one, and does not start the applications |
| `destroy interrupted; protection restored` | protection is back on; dispatch again as in [After an unprotected-disk notice](#after-an-unprotected-disk-notice), steps 2 to 4 (if the VM is already gone, step 4 says which hosts can be retried) |
| `destroy interrupted after the data disk was deleted ...` | follow the steps printed on that line and report |
| `refused: ... destroy-record-failed` | the target is destroyed; only its receipt could not be written. Do not dispatch the destroy again, and close the issue `disk-unprotected: <target>` if it is still open. Go on with step 5 above: the printed JSON line then names the run's authorization, `receipts/<target>/destroy-auth-<key>.json` |
| `NOTICE URGENT: the data disk of <target> may be unprotected` | a recovery warning, never part of a successful destroy: the run was cancelled inside the window in which protection is off, or it failed there and could not re-apply protection (`_destroy` and `protect` in `hosting/paperclip-hermes/tools/sfwf/teardown.py`). The issue `disk-unprotected: <target>` stays open. **Stop**: do not dispatch anything else for this target (nothing reads the issue, so nothing stops other runs). Follow [After an unprotected-disk notice](#after-an-unprotected-disk-notice). When the notice goes on with `or already deleted`, first look in the Azure portal for the disk that it names. If the disk is gone, follow the rest of the notice instead |

The printed `trust ... --remove-target` command refuses to remove the
last target and the trust home (the target of your first `trust`). With one target, skip it: the
target stays registered with no host.

> **Report back (teardown)** ([without private names](README.md#how-to-report)): the date and time of the run, every `NOTICE` line, the `tailnet device:` line and
> the destroy JSON line.

## Remove a first install that stopped

Use this when a first install stopped and you cannot or do not want to resume it at the same
release, for example because the fix is in a later release. **No other release can finish it: to go on
at a later release, remove this host first, then install again.** If the same release can still finish
it, dispatch `ph-deploy` again instead.

This works while **no application was ever started** on the host. That includes a host at the planned
stop `operator-secrets-required`: it has joined the tailnet and waits for its secrets. It does not matter
if you already set a secret. The run asks the host itself, and deletes nothing unless the host and the
install records agree that it was never used.

It refuses `backup-receipt-required` once the applications were started, by run 2 or by hand, or once
somebody restored or backed up the kit, even if that failed. The host may then hold
data. A run 2 that stopped with `kit bootstrap failed` has turned on the nightly backup, and one attempt of it
counts too: to remove such a host, do it on the same day, more than 45 minutes before `shutdown_time`. Finish the
install at its own release. If you still want to remove it, use the normal destroy, which takes a final backup;
the same target cannot be installed again after that. If the install cannot finish, stop and report, and [turn the host off while you wait](#turn-a-joined-host-off-while-you-wait).

The check covers application data. Files that you stored on the host yourself are deleted with it. Do not sign
in to the host while the destroy runs.

1. Dispatch the destroy exactly as in [Destroy the host](#destroy-the-host) step 2, without
   `backup_receipt`, and approve it.
2. Expected log, instead of the `final backup` lines:
   - only if the install stopped before the kit was prepared:
     `deallocated; waiting up to 20 minutes for Azure's Activity Log to show it`. Azure publishes the
     log some minutes late; the run waits so that it does not miss a command by a person
   - only after the join: `tailnet node: recorded`, if the install had not recorded the device
   - `deallocated; no final backup: the first install stopped before the join`, or
     `... stopped after the join, and its applications were never started`
   - `destroy authorized: <target>; data disk ...; the host never held data (install phases: ...); ...`
   - then the same lines as a normal destroy, ending with
     `to install <target> again instead, skip that commit and command and dispatch ph-deploy`.

   `backup-receipt-required` here means that the records do not prove the host empty: for example, an
   install interrupted before its `step-3 receipt recorded` line and then resumed, a run that printed
   `new data disk not recorded`, a host that a `ph-restore` rebuild joined, a host installed by
   v0.9.0 or earlier, a host on which a backup, a restore or the applications were ever started, or
   Docker not answering. To see what a joined host reports, run
   `tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl status`:
   `docker-volumes` must be `false`, `join-started` must have a value, and `last-op`, `last-backup`,
   `service-op` and `last-restore` must be `null`. Never delete a Docker volume to get past this refusal: the
   volumes are the data. If the install stopped before the kit was prepared, it can also mean that Azure's Activity
   Log shows a serial console session or a command by a person on the VM, or that the VM is older
   than 90 days. Nothing was deleted, but a stopped VM may now be running: deallocate it, then
   report. If the message says that the Activity Log `did not show within 20 minutes` that only the
   workflows used the host, the VM is already stopped: dispatch the destroy again after 30 minutes. If it
   refuses again, report.
3. Before the join, the run prints `tailnet device: never-joined`: there is no device to delete. After the
   join it prints `tailnet device: operator-pending` and a line that starts with
   `remove the tailnet device by hand`. That line gives the name and node ID of the device, and the issue
   `teardown-failed: <target>` repeats them. [Delete that device](#delete-the-tailnet-device-by-hand) now, before you
   install again: otherwise Tailscale gives the new host another name. Then close the issue.
4. To install again on the same target, do **not** commit the destroy JSON line and do **not** run
   `trust ... --remove-target`: that would remove the target's access to Azure. If you already
   committed the line, remove it first. Move the instance to the fixed release
   ([how](first-deploy.md#b4-when-the-run-stops)), then dispatch `ph-deploy` as in
   [Create the server](first-deploy.md). Expected: `first install: fresh; VM absent`.

> **Report back** ([without private names](README.md#how-to-report)): the date and time of the run, the `destroy authorized:` line and every `NOTICE` or `refused:`
> line.

## Turn a joined host off while you wait

Use this for a first install that has joined and cannot be finished yet, for example because it needs a
fix. If its applications were never started, you can
[remove it](#remove-a-first-install-that-stopped) instead. Azure turns it off at `shutdown_time` every day, but each
`ph-deploy` run turns it on again and leaves it on.

Do not use this command before the join: remove that host instead, as above. After the join, to stop paying for compute at once:

```sh
az vm deallocate --ids "$(az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv)"
```

The disks and the public IP address still cost money. When you can go on, dispatch `ph-deploy` as in
[B2](first-deploy.md#b2-dispatch-and-approve): it starts the VM again.

## After an unprotected-disk notice

The protection is a setting of the Terraform code, and only the interrupted destroy run used code
without it. Azure itself holds no lock on the disk. A cancelled run prints the notice without
checking anything, so it may come before or after the VM and the data disk were deleted.

1. Stop automatic runs until the recovery is complete. `ph-ops`, `ph-cost-guard` and
   `ph-host-monitor` run on a schedule, and each of them can stop the VM. In a release that can bring a parked host
   back, the cost guard can also dispatch a park. Until you turn them on again, no workflow watches the host and no
   alert arrives. Skip a workflow your instance does not have yet (the ops callers arrive in
   [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step)):

   ```sh
   gh workflow list --all --repo <org>/<instance-repo>   # note the state of all three before you change it
   gh workflow disable ph-ops.yml --repo <org>/<instance-repo>
   gh workflow disable ph-cost-guard.yml --repo <org>/<instance-repo>
   gh workflow disable ph-host-monitor.yml --repo <org>/<instance-repo>
   gh api --paginate "repos/<org>/<instance-repo>/actions/runs?per_page=100" \
     --jq '.workflow_runs[] | select(.status != "completed") | [.id, .name, .status, .display_title] | @tsv'
   ```

   With one target this pauses nothing else; with more, it pauses their nightly stop and cost
   guard too. Cancel every queued or waiting run for this target with
   `gh run cancel <run-id> --repo <org>/<instance-repo>`. Wait until every run in progress
   that can touch this target has ended: the interrupted destroy, and any `ph-ops`,
   `ph-cost-guard` or `ph-host-monitor` run, because those cover every target and can dispatch a park or a stop.
   Then run the last command again, and cancel a park or a stop that they dispatched. Go on only when no such run is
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
   takes a new final backup (none for a first install whose applications were never started) and finishes.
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
   gh workflow enable ph-host-monitor.yml --repo <org>/<instance-repo>
   gh workflow enable ph-ops.yml --repo <org>/<instance-repo>
   gh workflow enable ph-cost-guard.yml --repo <org>/<instance-repo>
   ```

If a retry stops with `terraform-failed` before it changed anything, the interrupted run may still
hold the Terraform state lock: stop and report it.

> **Report back** ([without private names](README.md#how-to-report)): the date and time of both runs, the notice, the two `az` outputs and the `destroy authorized:`
> line.

## Delete the tailnet device by hand

While `DEVICE_DELETE` is off in `hosting/paperclip-hermes/tools/sfwf/teardown.py` (it is off in
this release), the destroy never deletes the host's tailnet device; its receipt says
`operator-pending`. A parked host's device also stays.

When a line says `Already gone, do not look for: ...`, those machines no longer exist. Remove only
the machine that the line names after `remove the tailnet device by hand`.

1. Open the [Machines page](https://console.tailscale.com/admin/machines) of the Tailscale admin console.
2. Find the machine that the run named after `remove the tailnet device by hand`. If the run printed
   `its name was not recorded`, find the machine whose tags include `tag:pcpilot` and whose name matches
   the host (the `<host-dns-name>` you used for SSH). It shows as offline.
3. Make sure it is the right machine: only one should carry `tag:pcpilot` for this target. If
   more than one matches, stop and report.
4. Select the **...** (ellipsis) menu next to the machine, then select **Remove**. In the
   confirmation dialog, select **Remove machine**
   ([Tailscale: remove a device](https://tailscale.com/docs/features/access-control/device-management/how-to/remove)).
   You need to be an Owner, Admin or IT admin of the tailnet.
5. Expected: the machine is no longer listed.

## Park instead of destroy

`park` stops compute charges but keeps the data disk (protected) and the backups. **In this
release a parked host cannot be brought back into service.**

If you do not need this host back, **[destroy](#destroy-the-host) it**: every backup and
the vault stay. Park only if you plan to wait for #123 and #124 to bring this host back, and you
accept paying for the disk until then.

### Park the server

**Do not park a first install that stopped.** If it has joined the tailnet, the park leaves a disk that no workflow can remove.
[Remove it](#remove-a-first-install-that-stopped) instead.

If the server was in use, a workflow can still destroy it after the park, but only while the final backup of the park is less than
24 hours old ([Destroy a parked server](#destroy-a-parked-server)).

```sh
gh workflow run ph-teardown.yml --repo <org>/<instance-repo> --ref main \
  -f target=<target> -f mode=park -f confirm=<target-rg>
```

Expected end: `parked: <target>; the data disk is retained and protected; restore with ph-restore phase=rebuild target=<target>, then phase=restore target=<target> blob=<blob>`.
The second half of that line names the path for a release with #123 and #124; in this release
the `phase=restore` step refuses ([What does not work after a park](#what-does-not-work-after-a-park)). Write down the `final backup <backup-id>`
line in case you destroy within 24 hours.
Do not pass `confirm_destroy` or `backup_receipt` with `park`; it refuses them.

### If the park stops

A park has succeeded when its log ends with `parked: <target>; ...`. If the run stops:

| Line | What to do |
| --- | --- |
| `refused: ... park-record-failed` or `final-backup-failed` | nothing was deleted. Dispatch the park again |
| `refused: ... park-receipt-failed`, or any other stop after a line that starts with `deallocated`, without one of the lines below | the VM may be deleted while its park receipt is missing, and a destroy needs that receipt; until then it refuses `backup-receipt-required` or `backup-receipt-invalid`. Wait 30 minutes, then dispatch the park again and approve it. If network resources are left, it deletes them first and prints `interrupted park finished: <n> deletes`. It ends with `park receipt completed ...`; if the VM still exists, it does a normal park. If this second run stops too, do the same once more, then stop and report |
| `refused: ... park-receipt-incomplete` | no VM exists, and the run could not show that nothing used the disk since the interrupted park. If the line says `this run deleted nothing`, network resources can also be left. Dispatch again when the line says so; otherwise stop and report |
| `refused: ... park-plan-unexpected` or `plan-refused` | this run deleted nothing: its plan would change more than a park may change. If the park before it stopped after the VM was deleted, the plan did not match the record of that park; a park by v0.11.0 or earlier has no such record. Delete nothing by hand; stop and report |
| `refused: ... park state unexpected` or `the resource group must hold only the data disk` | something that the park should have deleted is still there, and no record of an interrupted park explains it, or the resource group holds another disk. Delete nothing by hand; stop and report |

### Destroy a parked server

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
**destroy** a stopped first install; do not park it. This holds above all after the join: a park of a joined
first install leaves a disk that no workflow can remove.

### What does not work after a park

Service stays down after a park until the restore work of #123 and #124 ships
(see [Features that are switched off](before-flags.md)):

- `ph-restore phase=rebuild target=<target>` creates a new VM and rejoins the tailnet, but it
  restores no data and no service: the new OS disk has no kit checkout and the VM has no backup
  since its creation, so the workflows treat it as uninitialized (`restore.py` module notes). The old
  Docker state on the data disk is renamed to `/data/retained-<UTC time>`, not deleted. It is still your
  data, although `sfctl status` on the new VM no longer shows it.
- `ph-restore phase=restore` refuses `restore-fetch-unavailable` while `restore.STAGED_FETCH` is
  off (#123, `_restore` in `hosting/paperclip-hermes/tools/sfwf/restore.py`).
- `ph-deploy` refuses `restore-required` on a rebuilt VM while
  `deploy.REAUTHORIZE_RESTORED` is off (#124, `select_path` in `deploy.py`).

**Next:** if nothing should stay, [Remove everything](remove-everything.md)
