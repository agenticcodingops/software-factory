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
   `<instance-dir>` through a reviewed PR.
6. Delete the tailnet device by hand (next section). The run also opened an issue
   `teardown-failed: <target>` saying the device was not deleted; close it once you have.

If the run stops:

| Line | What to do |
| --- | --- |
| `refused: ... invalid-input: confirm` or `confirm_destroy` | retype the confirmation exactly |
| `refused: ... backup-receipt-required` | the host is not initialized; read the guidance on the line |
| `refused: ... final-backup-failed` | nothing was deleted; dispatch again |
| `destroy interrupted; protection restored` | protection is back on; dispatch again |
| `destroy interrupted after the data disk was deleted ...` | follow the steps printed on that line and report |
| `NOTICE URGENT: the data disk of <target> may be unprotected` | a recovery warning, never part of a successful destroy: the run was cancelled inside the window in which protection is off, or it failed there and could not re-apply protection (`_destroy` and `protect` in `hosting/paperclip-hermes/tools/sfwf/teardown.py`). The issue `disk-unprotected: <target>` stays open. **Stop**: do not dispatch `ph-deploy`, `ph-ops`, `ph-power`, `ph-restore` or anything else for this target (nothing reads the issue, so nothing else stops them). Then see [After an unprotected-disk notice](#after-an-unprotected-disk-notice) |

**About `--remove-target`.** The printed `trust ... --remove-target` command refuses to remove the
last target and the trust home (the target of your first `trust`). With one target, skip it: the
target stays registered with no host.

> **Report back (teardown):** the run URL, every `NOTICE` line, the `tailnet device:` line and
> the destroy JSON line.

## After an unprotected-disk notice

A cancelled run prints the notice without checking anything, so it may come before or after the
destroy apply deleted the VM and the data disk. Find out which, without changing anything:

```sh
az vm list --resource-group <target-rg> --subscription <target-subscription-id> -o table
az disk list --resource-group <target-rg> --subscription <target-subscription-id> -o table
```

- **The data disk is gone.** No workflow can finish this destroy: a `ph-teardown` retry
  refuses, because there is no VM and no park receipt to take a final backup from
  (`evidence` in `teardown.py`). Follow the manual completion in the tools README
  (`hosting/paperclip-hermes/tools/README.md`, `ph-teardown`): remove the remaining host
  resources in `<target-rg>` and the tailnet device by hand, and record the outcome for review
  together with the run's authorization record `receipts/<target>/destroy-auth-<run-id>-<attempt>.json`
  in the `backups` container of `<prefix>backups`. No destroy receipt or manifest was written, so
  do not run `trust ... --remove-target`.
- **The data disk still exists.** Its protection may be off. A `ph-teardown` run that re-applies
  protection or resumes the destroy is the intended recovery, but a retry may refuse before it
  gets there: a live VM must still take a fresh final backup, and a parked target's
  `backup_receipt` must be under 24 hours old (`evidence`, `fresh`). Do not retry on your own.

In both cases report the run URL, the notice, and the two `az` outputs. Issue #133 tracks the
recovery of this state; until it lands, recovery is decided with the maintainers.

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
ships. A host that was never initialized takes no final backup when parked and cannot be
destroyed this way at all.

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
