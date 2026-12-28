# Restore: get a working server back

Use this page when the server is gone, or when the data on it is bad. You restore an **encrypted
backup** by hand, with the kit's own commands.

**Nobody has done this on a real server yet.** The kit's backup and restore run in containers on every
change of the kit (the `kit-e2e` job in `.github/workflows/ci.yml`). The Azure, Tailscale and download
steps of this page were written from the code. Do the
[restore drill](live-checks.md#restore-drill-can-you-open-a-real-backup) before real data goes on the server.
Stop and report when a step behaves differently.

**Do not use `ph-restore phase=restore` in this release.** It stops on purpose with
`restore-fetch-unavailable`, because `restore.STAGED_FETCH` is off
([#123](before-flags.md#123-staged_fetch)). `sf-bootstrap.sh restore-assist` serves only that workflow, so
you do not need it here.

Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use) and at the top of
[Live checks](live-checks.md). This page adds:

- `<key-file>`: the file with your backup key, from step
  [A9](first-install.md#a9-create-the-backup-key-age-key). You also need its passphrase.
- `<new-target>` and `<new-target-rg>`: the name and resource group of a replacement server.
- `<old-vm-id>`: the VM resource ID of the server that you replace, if that VM still exists.

## Which case is yours

| What happened | Can this release do it? | What to do |
| --- | --- | --- |
| The VM is off | Yes | Nothing is lost. [Start it](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) with `ph-power` |
| An upgrade went wrong less than 24 hours ago | Yes | Roll back first: [C3](live-checks.md#c3-roll-back-inside-the-recovery-window). It does not need the backup key |
| **Case 1.** The VM is gone, the data disk was kept | Only from a backup, on a **new** server | [Make a replacement server](#cases-1-and-2-make-a-replacement-server), then [restore](#restore-a-backup-on-a-running-server) |
| **Case 2.** The VM and the data disk are gone | Only from a backup, on a **new** server | the same |
| **Case 3.** The server runs, but its data is bad | Yes, on the same server | [Restore](#restore-a-backup-on-a-running-server) |

**What is lost in every case:**

- everything that changed after the backup you choose;
- the sign-ins of the agents (Codex, Claude) and browser sessions: you sign in again. The Claude login is not in the backup.
  The Codex login is, but it may be too old to work;
- work in the agents' sandbox that was not pushed to GitHub.

The complete list is in the kit README,
[What is not recovered](../../hosting/paperclip-hermes/kit/README.md#what-is-not-recovered).

**In case 1, the newer data on the kept disk is not used.** No tool of this release reads the
applications back from an old data disk. The data stays on the disk, and the disk keeps costing money.
Keep it until the new server is proven.

**Without the backup key or its passphrase, no backup can be opened.** Then only case 3 without a restore
is left: repair the data in the applications. Nobody can make the key again.

## Find and download the backup

**Do this soon: count on 45 days, not more.** Azure has a rule to delete each backup 45 days after it was made (`expire-backups` in
`hosting/paperclip-hermes/terraform/modules/trust/storage.tf`), also when the server is gone and no newer backup
exists. Nobody has checked yet that this rule works on protected files
([issue 248](https://github.com/agenticcodingops/software-factory/issues/248)), so a backup can also stay longer. The downloaded file does not expire.

Do this on your own computer, signed in with `az login`. Your account may read the backups: the `trust`
step gave it that right.

1. List the backups. The newest is at the bottom:

   ```sh
   az storage blob list --auth-mode login --subscription <vault-subscription-id> \
     --account-name <prefix>backups --container-name backups \
     --prefix backups/paperclip-hermes- --include m \
     --query "sort_by([].{completed:metadata.completed_at, reason:metadata.reason, target:metadata.target, kit:metadata.kit_commit, modified:metadata.kit_modified || 'missing', name:name}, &name)" \
     -o table
   ```

   Expected: one line for each backup. Look only at lines with your `<target>`. If the list is empty, there is nothing to restore: stop and report.

2. Choose one:
   - the server is gone: the newest one;
   - the data is bad: the newest one that is **older** than the bad change.

   Its `modified` must be `false`. With `true` or `unknown`, somebody may have changed the kit files on the server that
   made it, and a restore can refuse it: choose another one. If there is none, stop and report, and delete nothing.
   `missing` is normal for a backup from v0.11.0 or earlier: item 7 looks inside it.

3. Write down its `name` and its `kit`. Set the name:

   ```sh
   BLOB=backups/paperclip-hermes-<time>-<id>.tar.age
   ```

4. Print its other values:

   ```sh
   az storage blob show --auth-mode login --subscription <vault-subscription-id> \
     --account-name <prefix>backups --container-name backups --name "$BLOB" --query metadata -o json
   ```

   Write down `backup_id` (32 characters) and `kit_commit` (40 characters).

5. Download it. The file is still encrypted:

   ```sh
   mkdir -m 700 -p "$HOME/sf-restore"
   az storage blob download --auth-mode login --subscription <vault-subscription-id> \
     --account-name <prefix>backups --container-name backups --name "$BLOB" \
     --file "$HOME/sf-restore/backup.tar.age"
   ```

6. Check now that your key opens it. This writes nothing to the disk:

   ```sh
   age --decrypt --identity <key-file> "$HOME/sf-restore/backup.tar.age" >/dev/null && echo OPENS
   ```

   `age` asks for the passphrase of the key file. Expected: `OPENS`. A message that no identity
   matched the recipients means that another key made this backup: look for the older key file.

7. Only if `modified` was `missing` in item 1: look for the same value inside the backup. This writes nothing to the disk
   either:

   ```sh
   age --decrypt --identity <key-file> "$HOME/sf-restore/backup.tar.age" | tar -xOf - manifest.json | grep '"kit_'
   ```

   Expected: `"kit_commit"` with the `kit_commit` of item 4, and `"kit_modified": false`. With another value, do what
   item 2 says.

`age` takes the encrypted key file directly and asks for the passphrase itself
([age manual](https://github.com/FiloSottile/age/blob/v1.4.0/doc/age.1.ronn), option `--identity`). Never write the plain key to
a file, and never copy the key file to the server.

## Cases 1 and 2: make a replacement server

The way that gives you a **complete** server is a normal first install under a **new target name**, and
then a restore on it. The same name does not work: `ph-deploy` refuses it with `restore-required`, because
it has a history (`select_path` in `hosting/paperclip-hermes/tools/sfwf/deploy.py`).

You install the release that **made the backup**. A kit only restores a backup of the same kit commit. So
[find and download the backup](#find-and-download-the-backup) first, if you do not have it yet: step 1 needs its
`<kit_commit>`.

1. Find that release. In the public checkout:

   ```sh
   git fetch --tags
   git tag --points-at <kit_commit>
   ```

   Expected: one `vX.Y.Z`. That tag and `<kit_commit>` are `<release-tag>` and `<release-sha>` in all
   steps below. If nothing is printed, stop and report.

   If your instance is at another release now, do step 2 first. Then move the instance to this release
   ([how](first-deploy.md#b4-when-the-run-stops)), and go on with step 3. Delete the `"ops"` entry (step 4) in the same
   pull request, before you run `trust`. Otherwise `trust` can refuse with `Stale ops SHAs`. If the release is v0.10.1 or earlier and your
   `.github/workflows/ph-deploy.yml` passes `vm_size`, remove both `vm_size` parts in that pull request too, or GitHub refuses the
   first run. [Add them again](first-deploy.md#add-the-input-to-an-existing-installation) after the next finished upgrade.
2. Make sure that the old server is off and stays off. **Two servers must never work on the same restored data:** the
   agents on both would do the same work, also when messaging is off. **On your computer:**

   1. Look if the old VM still exists:

      ```sh
      az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
      ```

      If it prints nothing, or says that the resource group is not found, the VM is gone. If the server is still listed
      in Tailscale, [delete its device by hand](teardown.md#delete-the-tailnet-device-by-hand). Skip items 2 to 4, and do only item 5. Do not skip that
      one: while the target is `active`, a workflow could create the old server again, for example an old run that waits for your approval.

      If it prints a line, that is `<old-vm-id>`. Do the next four items. Keep its device in Tailscale.
   2. Stop it, and wait until the run has ended:

      ```sh
      gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=stop
      gh run list --repo <org>/<instance-repo> --workflow ph-power.yml --limit 1
      gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
      ```

      Go on also if the first command fails or the run is red: the next item shows if the VM is off.
   3. Check it:

      ```sh
      az vm get-instance-view --ids <old-vm-id> \
        --query "instanceView.statuses[?starts_with(code, 'PowerState/')].code" -o tsv
      ```

      Expected: `PowerState/deallocated`. If not, run `az vm deallocate --ids <old-vm-id>` and check again. This takes
      no backup, but the data stays on the disk. If it still shows something else, stop and report.
   4. Lock it, so that nobody starts it by mistake:

      ```sh
      az lock create --name sf-old-server-stays-off --lock-type ReadOnly --resource <old-vm-id> \
        --subscription <target-subscription-id> --query level -o tsv
      ```

      Expected: `ReadOnly`. Azure then
      [refuses to start the VM](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/lock-resources).
      If the command fails, stop and report.
   5. Tell the workflows too. In a pull request of its own, change the `status` from `active` to `fenced` in
      `config/targets/<target>.json`, and nothing else. In `<instance-dir>`:

      ```sh
      git switch main && git pull
      git switch -c chore/fence-<target>
      sed -i.bak 's/"status": *"active"/"status":"fenced"/' config/targets/<target>.json && rm config/targets/<target>.json.bak
      git diff --stat
      grep -o '"status": *"[a-z]*"' config/targets/<target>.json
      git add config/targets/<target>.json
      git commit -m "chore: fence <target>"
      git push origin chore/fence-<target>
      gh pr create --repo <org>/<instance-repo> --base main --head chore/fence-<target> --fill
      ```

      Expected: one changed file, then `"status":"fenced"`. [Review and merge](first-install.md#review-and-merge) it. After the merge, a push
      run of `ph-deploy` is red with `target-fenced`. That is right: it deployed nothing.

   **If the VM still exists, you need both, the lock and the status.** Only the lock stops a start in the Azure portal. Only the status tells the
   workflows that this server must stay off: they then refuse to start it, also in an old run that waited for your approval. If
   GitHub does not answer at that moment, such an old run can go on, and then the lock stops it. Workflows of v0.11.0 or earlier
   refuse a fenced server only with `workflow request failed`, and an old run of them does not look at the new status.
   So reject every run for the old server that waits for approval, also when its VM is gone.

   **Not there yet** ([#200](https://github.com/agenticcodingops/software-factory/issues/200)): no workflow stops a fenced server that
   somebody started. `ph-ops` only opens an issue `fenced-running` with the command that stops it. No workflow parks or deletes a fenced
   server either.
   **Nobody has tried the status `fenced` on a real server yet.** It was tested only without Azure. Report what is different.

   If the old server was healthy, the `ph-power` run took one more backup. If you want that newest data,
   [find and download it](#find-and-download-the-backup) now, and do step 1 again for its `kit`.
3. Use the checkout of that release, with `B` and `SF_INSTANCE_DIR` set as in
   [A1](first-install.md#a1-check-out-the-release) and [A2](first-install.md#a2-create-the-instance-directory).
   In `<instance-dir>`, update `main` and make a branch:

   ```sh
   cd <instance-dir>
   git switch main && git pull
   git switch -c chore/replacement-<new-target>
   ```

   If git says that this branch already exists, take another name, and use it in step 7 too.

4. Delete the whole `"ops": {...}` entry from `workflow_refs` in `config/instance.tfvars.json`. Step 6
   can refuse with `Stale ops SHAs` otherwise. Until you hand the ops callers off again in step 9, `ph-power` does not
   work, also not to stop a server, and the scheduled runs of the old server fail. That is expected. The old server then gets no new backup, and each old one
   can be [gone 45 days after it was made](#find-and-download-the-backup).
5. Make `cost-query.json` again, with new dates ([A7](first-install.md#a7-create-the-cost-query)).
6. Create the identities for the new target. This is step
   [A8](first-install.md#a8-create-the-vault-and-identities-trust) with one more option,
   `--role-home-target`. Its value is `role_home_target` in `config/instance.tfvars.json`: the **first** target
   that this instance ever had. For a first replacement that is the old target. If you used `--vault-mode same-subscription` or
   `--accept-vault-risk` in A8, add it here too:

   ```sh
   "$B" trust --vault-subscription <vault-subscription-id> --target <new-target> \
     --subscription <target-subscription-id> --resource-group <new-target-rg> --location <region> \
     --role-home-target <role_home_target>
   ```

   Read the dry run, then run it again with `--apply`. Expected: `config/targets/<new-target>.json` exists.
   The old target stays in the configuration. Do not remove it: it holds the shared roles.
7. Repeat [A12](first-install.md#a12-commit-the-instance-configuration) for the new name:
   - in item 1, check that `backends` in `bootstrap.json` has `host-<new-target>`, with the key
     `host-<new-target>.tfstate`. `trust` wrote it in step 6;
   - in item 2, copy `config/host-<target>.tfvars.json` to `config/host-<new-target>.tfvars.json`, and
     change `name` and `resource_group_name`. Keep the other values, above all `apps`. If the file has `"always_on": true`,
     write `false` there in the new file. Otherwise the install stops with `always-on-too-early`.
     [Switch it on](first-deploy.md#switch-it-on) again when the restore is finished, with a new branch name in place of
     `chore/always-on` if you used that name before. If `<release-tag>` is v0.11.0 or older and the file has `"budget_webhook": false`,
     delete that line in the new file: these releases always install the budget webhook. They also need a valid line
     `alert_application`, or the first deploy stops with `terraform-failed`. If the line is missing, take it from the git history of the old
     file. If somebody deleted its Entra app, run `alert-app.py` again as in item 2 of A12 and use the line that it prints. Leave the old
     file as it is;
   - skip item 3;
   - do item 4 without its `git switch -c` line: you are already on the branch from step 3. In place of its last two
     commands, which name the branch of the first install, run:

     ```sh
     git push origin chore/replacement-<new-target>
     gh pr create --repo <org>/<instance-repo> --base main --head chore/replacement-<new-target> --fill
     ```

   - do items 5 and 6.

   Expected before you merge: `ph-plan` is **red** on this pull request. Its summary says
   `head configuration refused: untrusted-context: target file set changed`. `ph-plan` never plans a pull request
   that adds a target (`head_inputs` in `hosting/paperclip-hermes/tools/sfwf/plan.py`). Check that only the files of
   steps 4 to 7 changed, and merge. If the summary gives another reason, stop and report it.

   Expected after the merge: a push run of `ph-deploy` stops with `default-target-missing`, as in A12. Close its alert
   issue. If you have set `default_target`, reject that run.

   The other steps of Part A belong to the whole instance. Do not repeat them.
8. Do the [first deploy](first-deploy.md) from B1 to B3a. From here on, `<target>` and `<target-rg>` on that page mean
   `<new-target>` and `<new-target-rg>`. Skip "First sign-in": the restore replaces this empty installation.
9. Do [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) and
   [C1](live-checks.md#c1-finalize-the-first-install) for the new target. The branch `chore/ops-callers` can still exist
   from the first install: write `chore/ops-callers-<new-target>` in its place in every command of B6. The `trust` command
   in B6 is the one of step 6 on this page, with `--apply`.
10. Go on with [Restore a backup on a running server](#restore-a-backup-on-a-running-server). Everywhere on
    that part of the page, `<target>`, `<target-rg>`, `<vm-id>` and `<host-dns-name>` are now those of the **new** server.

The new server has another name, so its web addresses change. It is a normal installation: it has backups,
scheduled operations and upgrades.

**The old server.** If its VM still exists, leave it off, locked and fenced. `ph-teardown` refuses it.

From B6 on, `ph-ops` and `ph-cost-guard` look at both servers. For the fenced one they only check that it is off. They are green, and
`ph-ops` closes the issues that ask for a server in use. `dead-man`, `backup-failed` and `host-first-backup-failed` stay open on
purpose: read them before you delete the old disk. `ph-backup-verify` checks the old backups until Azure has deleted the last one.

This is only true while the four ops workflows of the old server run at a release later than v0.11.0 that Azure trusts. If the old server
was at another release than the new one, or after an upgrade of the new one, move them too: [Upgrade, step 6](upgrade.md#6-hand-off-the-ops-workflows),
item 6.

The lock also blocks other changes to the VM, such as tags and extensions. Leave it on for as long as the VM exists. When
you no longer need the old server, report it first: its data disk can hold work that is in no backup.

**The old data disk.** Keep it until you have worked with the new server for some days. No workflow of this
release removes a disk without its VM unless the server was parked
([which hosts can be retried](teardown.md#after-an-unprotected-disk-notice), step 4). Report before you
delete it by hand.

### Go back to the old server

Use this if you give up the replacement and want the old server back. Only one of them may run. `<old-target>` is the name of the old
server. Nobody has tried this on a real server.

1. **Check first that the way back works.** This only reads. In `<instance-dir>`:

   ```sh
   git switch main && git pull
   az tag list --resource-id <old-vm-id> --query properties.tags -o json
   grep uses: .github/workflows/ph-deploy.yml
   for f in ops power cost-guard backup-verify; do
     sed -n '/^  target-<old-target>:/,/uses:/p' ".github/workflows/ph-$f.yml" | grep uses:
   done
   for id in deploy mint ops; do
     az identity federated-credential list --identity-name "id-sf-$id" --resource-group rg-<prefix>-vault \
       --subscription <vault-subscription-id> --query "[].subject" -o tsv \
       | grep -o 'ph-[a-z-]*\.yml@[0-9a-f]*' | sort -u | sed "s/^/$id /"
   done
   ```

   Expected:

   - The tags have `sf-approved-sha`, and no `sf-recovery-sha`. The value is `<old-sha>`, the release of the old server.
   - One line for `ph-deploy.yml`. The 40 characters after `@` are `<now-sha>`, the release of your workflows now. Its tag is at the end.
   - Four lines for the ops workflows of the old server. All four name one release.
   - The last command shows what Azure trusts. These six lines must be there, each with `@<now-sha>`: `deploy ph-deploy.yml`,
     `mint ph-deploy.yml`, `ops ph-ops.yml`, `ops ph-power.yml`, `ops ph-cost-guard.yml` and `ops ph-backup-verify.yml`. There can be more.

   **Only the four `ops` lines may be missing.** That is normal between step 6 and step 9 of the replacement: item 7 puts them back. If the
   pull request of step 7 is not merged yet, do step 7 first, and then this item again.

   **If something else is missing or different, stop here and report it.** You have changed nothing, so leave the new server as it is.

   In the public checkout, `git tag --points-at <old-sha>` prints `<old-tag>`. Compare it with the tag of `ph-deploy.yml`:

   - **The same release, and the four workflows of the old server name it too:** do items 2 to 8.
   - **`<old-tag>` is older:** if the four `ops` lines are missing, stop here and report it. If they are there, do items 2 to 6, then 9 and 10.
     They upgrade the old server, because `ph-power` cannot start it at its old release. Look for `deploy ph-deploy.yml@<old-sha>` and
     `mint ph-deploy.yml@<old-sha>` in the last list. Without these two lines you cannot roll that upgrade back. This is normal after step 8 of an
     earlier upgrade. If you do not want that risk, stop here and report it.
   - **`<old-tag>` is later:** stop here and report it. No workflow can install an earlier release over it. Stop also when the release is the
     same, but the four workflows name another one.
2. Stop and fence the **new** server. Look if its VM exists:

   ```sh
   az vm list --resource-group <new-target-rg> --subscription <target-subscription-id> --query "[].id" -o tsv
   ```

   - It prints a line: do items 2 to 5 of [step 2](#cases-1-and-2-make-a-replacement-server) for the new server.
   - It prints nothing, or says that the resource group is not found: do only item 5 there. Do not skip it, because a first deploy that waits
     for approval can still create the server. Only if `main` has no file `config/targets/<new-target>.json`, there is nothing to fence.

   In those items, `<target>` and `<old-vm-id>` are now the name and the VM of the new server.
3. End the runs that began before. List them:

   ```sh
   gh api --paginate "repos/<org>/<instance-repo>/actions/runs?per_page=100" \
     --jq '.workflow_runs[] | select(.status != "completed") | [.id, .name, .status, .display_title] | @tsv'
   ```

   Reject every run that is `waiting` for your approval, and wait until every other run has ended. Repeat the command until it prints nothing.
4. Run the `az vm list` command of item 2 again. Expected: the same as before, so nothing, or only the VM that you locked. If a VM is there now that was
   not there before, do items 2 to 4 of step 2 for it. Do not go on before the new server is off and locked, or does not exist.
5. In a second pull request, change the `status` of the old server from `fenced` to `active` again in `config/targets/<old-target>.json`. After the
   merge, a push run of `ph-deploy` can wait for your approval. Reject it.
6. Remove the lock of the old server:

   ```sh
   az lock delete --name sf-old-server-stays-off --resource <old-vm-id> --subscription <target-subscription-id>
   ```

7. **Only if the four `ops` lines of item 1 were missing:** do items 1 to 4 of
   [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) for the old server. Not earlier: `trust` refuses with `Stale ops SHAs` while
   the old server is fenced. The differences:
   - `<release-sha>` is `<now-sha>`, and the branch is `chore/ops-callers-<old-target>`;
   - the `trust` command is the one of [step 6](#cases-1-and-2-make-a-replacement-server), with the name, the resource group and the region of the **old**
     server, and with `--apply`. It prints four lines that start with `Preserving existing <old-target>/`, and it does not change the four workflows.

   Then run the last command of item 1 again. Expected: the four `ops` lines are there, with `@<now-sha>`.
8. **Only for the same release:** start the old server with [`ph-power`](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step), and wait
   until the run is green. Open Paperclip and Hermes, sign in, and look at your data. **Then you are finished.** Leave the new server off,
   locked and fenced. If you did item 7, no workflow watches the new server: only its lock and its status keep it off.
9. **Only for an older release, and only if the four workflows in item 1 do not name `<old-sha>`,** because you moved them in an
   [upgrade](upgrade.md#6-hand-off-the-ops-workflows) (step 6, item 6): put them back. Otherwise `ph-deploy` refuses with
   `handoff-unresolved`. In the public checkout:

   ```sh
   PYTHONPATH=hosting/paperclip-hermes/tools python3 -c 'import sys; from sfwf import handoff; sys.stdout.buffer.write(handoff.manifest(*sys.argv[1:]))' \
     <old-target> <old-sha> <old-tag> <source-repo> > "$HOME/back-<old-target>.json"
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --manifest "$HOME/back-<old-target>.json"
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --manifest "$HOME/back-<old-target>.json" --apply
   ```

   Expected: four `CHECK` lines, then `PR <number> <url>`. If it refuses with `main-moved` or `foreign-branch`, delete the old branch that it
   names on GitHub, and repeat. Check that the pull request changes only one `uses:` line of `target-<old-target>` in each of the four files, to
   `<old-sha>`. Then [review and merge](first-install.md#review-and-merge) it. Until item 10 is done, the scheduled runs of the old server fail.
10. **Only for an older release:** do steps 4 to 7 of [Upgrade](upgrade.md#4-upgrade-the-server) for the old server. There, `<target>` is
    `<old-target>`, `<release-sha>` is `<old-sha>` and `<new-sha>` is `<now-sha>`. The differences:
    - in step 4, skip items 1 and 2: the server is off. The run starts the server, and turns it off again at its end;
    - in step 6, do only item 4: Azure trusts these ops workflows already;
    - then start the server with `ph-power`, check the applications as in step 5, and do step 7. The run of `ph-power` ends red until then.

    When step 7 is done, you are finished. Leave the new server off, locked and fenced.

### Why not `ph-restore phase=rebuild`

That workflow can create the old server again under its old name, and the flags do not stop it. **Do not
choose it.** It needs workflow refs that this guide does not set up. It restores no data, and its result has no approved release (`sf-approved-sha`), because
`deploy.REAUTHORIZE_RESTORED` is off ([#124](before-flags.md#124-reauthorize_restored)). After a restore by
hand, such a server works but:

- `ph-deploy` refuses it with `restore-required`: **no upgrades**;
- `ph-power action=start` refuses it, and `ph-ops` renews no credential, repairs nothing and takes no backup
  before it stops it;
- it has **no nightly backup**.

You would have to do a second restore, to a new target, to get out of this state. If you already have such a
server, take a backup by hand and restore that file on a new target:

1. **On the server** (`tailscale ssh admin@<host-dns-name>`), make the backup. `<age_recipient>` is the public value
   `age_recipient` in `config/instance.tfvars.json`:

   ```sh
   sudo install -d -m 0700 -o root -g root /data/manual-backup
   sudo bash /opt/software-factory/current/backup.sh --local-dir /data/manual-backup \
     --recipient <age_recipient> --target <target> --vm-id <vm-id> --work-dir /data
   sudo cat /data/paperclip-hermes/last-backup.json
   ```

   Expected: `Backup published: backups/paperclip-hermes-<time>-<id>.tar.age`, then one line with the details of this
   backup. If the first line is missing, stop and report. Write down `blob`, `backup_id`, `kit_commit` and `kit_modified`
   from the last line. `kit_modified` must be `false`. A kit of v0.11.0 or earlier does not print it.
   **Azure does not have this backup**, although `blob` looks like it. The only copy is on this server.
2. **On the server**, make a copy that you can fetch. The file name is `blob` without `backups/`:

   ```sh
   sudo install -m 0600 -o admin /data/manual-backup/paperclip-hermes-<time>-<id>.tar.age ~/backup.tar.age
   ```

3. **On your computer**, fetch it:

   ```sh
   mkdir -m 700 -p "$HOME/sf-restore"
   scp admin@<host-dns-name>:backup.tar.age "$HOME/sf-restore/backup.tar.age"
   ```

   On Windows with WSL, see the note about `scp` in [part 3](#3-encrypt-the-backup-again-for-this-server).

   Then do item 6 of [Find and download the backup](#find-and-download-the-backup) with this file, and also item 7 if
   item 1 here printed no `kit_modified`. If a check fails, stop and report: the server still has its data.
4. **On the server**, run `rm ~/backup.tar.age`.
5. Do all steps of [Make a replacement server](#cases-1-and-2-make-a-replacement-server), and soon: what changes on this
   server after item 1 is not in the file. In part 6 of the restore, `<backup_id>` and `--blob` are the values of item 1.
   The restore only records them. It reads the file, not Azure.

## Restore a backup on a running server

**This deletes the application data that is on the server now.** It takes the applications offline. Nobody
has measured how long; allow half a day, and begin early.

**The backup also brings back the provider of Hermes and its key, from the time of the backup.** A backup from before a
[change of provider](first-deploy.md#change-the-provider-of-hermes) returns the old provider. If you revoked that
key, Hermes does not answer until you set a new one in [step 7](#7-check-and-put-it-back-into-service).

### 1. Prepare

1. Stop the automatic runs, so that nothing stops the server halfway. With more than one server this pauses
   them for all:

   ```sh
   gh workflow disable ph-ops.yml --repo <org>/<instance-repo>
   gh workflow disable ph-cost-guard.yml --repo <org>/<instance-repo>
   gh workflow disable ph-host-monitor.yml --repo <org>/<instance-repo>
   gh api --paginate "repos/<org>/<instance-repo>/actions/runs?per_page=100" \
     --jq '.workflow_runs[] | select(.status != "completed") | [.id, .name, .status, .display_title] | @tsv'
   ```

   All three can stop the server: `ph-host-monitor` starts a `ph-power` stop when the server has run for
   `daily_run_hours`, also if a restore is in progress. Until you turn them on again, no workflow watches the
   server and no alert arrives. The budgets in Azure still work, and they can still stop the server.

   The last command lists the runs that have not ended. Expected: nothing. If it lists a run of one of these
   three, of `ph-power` or of `ph-deploy`, wait until it has ended and run the last command again. Reject a run that
   waits for approval.

   **If you stop anywhere before part 5**, turn the three workflows on again
   ([part 7](#7-check-and-put-it-back-into-service), item 5).

   Azure still turns the VM off at `shutdown_time`, and the nightly backup starts 45 minutes before that.
   Be ready before then. **With [`always_on`](first-deploy.md#run-the-server-24-hours-a-day), Azure does not turn it off.** Only
   the Azure budget can still stop it, so do not leave the work half done. Dispatch no other workflow for this target until the end, except where this page
   says so.
2. Start the server, also if it is on already, and wait until the run is green:

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
   gh run list --repo <org>/<instance-repo> --workflow ph-power.yml --limit 1
   gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
   ```

   If the run is red because the applications are not healthy, the VM can still be on. Go on: part 2 decides
   whether you can continue.
3. Open a shell on the server, and keep it open:

   ```sh
   tailscale ssh admin@<host-dns-name>
   ```

4. **On the server**, look at the state:

   ```sh
   sudo /opt/software-factory/current/sfctl status
   ```

   `service-op` must be `null` or show `"phase": "complete"`. If it shows `"phase": "running"`, run
   `sudo /opt/software-factory/current/sfctl recover` and look again. If `recover` fails, item 1 of
   [part 5](#5-delete-the-present-application-data) says if you can go on. If `last-op` shows `"operation": "upgrade"`, its
   phase must be `complete`, `rolled-back` or `prepare-failed`. With `healthy-awaiting-handoff`,
   [finalize the upgrade](live-checks.md#c5-finalize-the-upgrade) first. With anything else, stop and report.
5. **On the server**, compare the space:

   ```sh
   df -h /data /
   ```

   Compare `Avail` with the size of `backup.tar.age`. On `/data`, have at least four times that size: the
   restore needs about twice the size to work in, and then room for the restored data. The data disk has 64 GB.
   On `/`, have at least three times that size: the encrypted file is there twice for a moment (part 3), and the
   backup of part 2 is packed there.

### 2. Keep a copy of the present data

Do this even if the data is bad. It is your only way back. On a new, empty replacement server you can skip
it.

1. **On the server:**

   ```sh
   sudo systemctl start paperclip-hermes-backup.service && echo DONE
   sudo /opt/software-factory/current/sfctl status
   ```

   Expected: `DONE` after some minutes, and `last-backup` in the status shows a time of just now. This copy is in Azure.
   Write down its `blob` and `backup_id`. To go back to it later, restore that backup in the same way.

If it fails, because a service is not healthy for example, **stop**. If you go on without this copy, the
present data is gone for good. Report first, unless you are sure that you do not need it.

**If `recover` failed in part 1**, you cannot make this copy: the kit refuses every new backup while the interrupted one
is open. Everything that is newer than the backup you restore is then lost. Go on to part 3 only if you are sure that you
do not need it. Otherwise stop and report.

### 3. Encrypt the backup again for this server

The server never gets your backup key. It makes a key for one use, and you encrypt the backup again for that
key.

1. **On the server:**

   ```sh
   sudo /opt/software-factory/current/sfctl restore-key-ephemeral
   ```

   Expected: one line that starts with `age1`. If it says `A restore identity already exists`, run
   `sudo /opt/software-factory/current/sfctl restore-abort` and try again. The key is lost if the server
   restarts; then do this whole part again.
2. **On your computer**, in `bash` or `zsh`, with that line as `<restore-recipient>`:

   ```sh
   set -o pipefail
   rm -f "$HOME/sf-restore/recovery.tar.age"
   age --decrypt --identity <key-file> "$HOME/sf-restore/backup.tar.age" |
     age --encrypt --recipient <restore-recipient> --output "$HOME/sf-restore/recovery.tar.age" && echo READY
   ```

   Enter the passphrase of the key file. Expected: `READY`. Without `READY` the new file is not usable, although it
   exists: run the command again.
3. **On your computer**, copy it to the server:

   ```sh
   scp "$HOME/sf-restore/recovery.tar.age" admin@<host-dns-name>:recovery.tar.age
   ```

   The first time, `scp` asks if you trust the key of this server: type `yes`. The connection goes only through your
   tailnet. Tailscale may ask you to sign in: open the link that it prints. `scp` works
   [over Tailscale SSH](https://tailscale.com/docs/features/tailscale-ssh); `tailscale file cp` does not
   work here, because the server is a tagged machine.

   On Windows, Tailscale runs on Windows and not in WSL, and nobody has tested yet whether `scp` in WSL then reaches the server.
   If it does not find the server or gets no answer, run the same `scp` in PowerShell, with a folder of Windows in place of
   `$HOME/sf-restore`. In WSL, that folder is under `/mnt/c/`. Delete that copy too at the end.
4. **On the server**, make it private to root:

   ```sh
   sudo install -m 0600 -o root -g root ~/recovery.tar.age /var/tmp/recovery.tar.age
   rm ~/recovery.tar.age
   ```

### 4. Test the backup before you delete anything

1. **On the server:**

   ```sh
   sudo bash /opt/software-factory/current/restore.sh --fenced --verify-only \
     --archive /var/tmp/recovery.tar.age --identity /run/paperclip-hermes/restore.key \
     --target /opt/software-factory/restored --hostname <host-dns-name> --work-dir /data
   ```

   Expected: `Verified recovery bundle hashes and manifest`, and then `This kit can restore this backup`. It changes
   nothing on the server. The file is complete, and the kit on this server accepts it. If it stops with:
   - `The backup was made with different kit code (kit commit ...)`: this server cannot take this backup. Clean up as
     below. Then choose a backup whose `kit` is the commit of this server, or
     [make a replacement server](#cases-1-and-2-make-a-replacement-server) at the release of the backup. Do not switch
     the kit of a running server by hand. If the message also says `with local changes`, no release has this kit: choose
     another backup;
   - `--activate requires an unmodified kit at a known commit`: somebody changed the kit on this server. Stop and report;
   - `Restore target must be a new or empty directory`: an earlier restore left files there. Do not delete them: the
     applications may use them. Write `/opt/software-factory/restored-2` as `--target`, here and in part 6.

   **If the second line is missing**, this server has a kit of v0.11.0 or earlier, which does not compare the kit files or
   look at the target. Do it yourself:

   ```sh
   sudo git -C /opt/software-factory/current/ rev-parse HEAD
   sudo git -C /opt/software-factory/current/ status --porcelain -- .
   sudo ls -A /opt/software-factory/restored
   ```

   Go on only if the first command prints the `kit_commit` of your backup and the second prints nothing. The third must
   print nothing, or `No such file or directory`. If it prints names, use `/opt/software-factory/restored-2` as above.
2. **On your computer**, only if you made a replacement and the old VM still exists: run the check of
   [step 2, item 3](#cases-1-and-2-make-a-replacement-server) there again. It must still print `PowerState/deallocated`.
   `--fenced` in the commands is only your promise that no other server runs with this data. The kit cannot check it.

**If a check fails, or if you want to stop here:** part 4 deletes nothing, so your present data is still there.
Clean up **on the server:**

```sh
sudo /opt/software-factory/current/sfctl restore-abort
sudo rm -f /var/tmp/recovery.tar.age ~/recovery.tar.age
```

Expected: `{"restore":"discarded"}`. Then turn the automatic runs on again
([part 7](#7-check-and-put-it-back-into-service), item 5), and report the check that failed.

### 5. Delete the present application data

The commands of parts 5 and 6 come from the code and have never run on a real server. Your first real restore is their
first run. Try it once while the server holds only test data.

**From here on the applications are down, and the present data is deleted.** Go on only if every check of part 4 is
good, and you have the copy of part 2 or, as part 2 says, are sure that you do not need it.

1. **On the server**, look at the state once more with `sudo /opt/software-factory/current/sfctl status`. `service-op`
   must be `null` or show `"phase": "complete"`. If it shows `"phase": "running"`, run
   `sudo /opt/software-factory/current/sfctl recover`. If that fails, you can go on only if all three are true:
   - part 4 printed `This kit can restore this backup`. An older kit cannot do item 3 in this case;
   - `service-op` shows `"operation": "backup"`;
   - the message is `Expected exactly one container for ...`, `Interrupted backup container generation changed` or
     `Command failed: docker ...`: the containers of that backup are gone, or a service cannot start.

   Item 3 then closes that backup. In every other case, delete nothing, stop and report.
2. **On the server**, delete the containers, volumes and networks of the project. Run the lines one at a time:

   ```sh
   sudo docker ps --all -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker rm --force --volumes
   sudo docker volume ls -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker volume rm
   sudo docker network ls -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker network rm
   ```

3. **On the server**, let the kit check that nothing is left:

   ```sh
   sudo /opt/software-factory/current/sfctl restore-clear
   ```

   Expected: `{"restore":"cleared"}`. If it refuses:
   - `... still has containers, volumes or networks`: repeat item 2, then this item;
   - `Recover the interrupted backup/restore before another operation`: do items 1 to 3 again.

These are the commands of the kit README,
[Clear a restore](../../hosting/paperclip-hermes/kit/README.md#clear-a-restore).

### 6. Restore

**On the server**, with your values. `--blob` is the full name, with `backups/` at the front:

```sh
sudo bash /opt/software-factory/current/restore.sh --fenced --staged --activate \
  --archive /var/tmp/recovery.tar.age --identity /run/paperclip-hermes/restore.key \
  --target /opt/software-factory/restored --hostname <host-dns-name> --work-dir /data \
  --backup-id <backup_id> --blob backups/paperclip-hermes-<time>-<id>.tar.age --vm-id <vm-id>
```

Do not close the terminal. Expected, among other lines:

- `Restore complete; messaging is off until you remove KIT_MESSAGING_OFF. Recovery point: ...`
- `Reauthenticate OAuth logins and reconcile in-flight run IDs before submitting work.`

**If it fails, or the terminal closed**, do not run it again at once. The kit starts no partial data, but it can
leave half-restored volumes. Your backup is still on your computer. Keep the message.

If the server went off meanwhile, start it with `az vm start --ids <vm-id>`. Only here this is right: `ph-power` would try
to back up applications that may not exist. Then do this in this order:

1. **On the server**, look at the state with `sudo /opt/software-factory/current/sfctl status`:
   - `service-op` shows `"phase": "running"`: run `sudo /opt/software-factory/current/sfctl recover`. This is normal after
     a restore that failed halfway. Expected: a line that starts with `Interrupted restore`, and then `"phase": "complete"`
     under `service-op`. If it says `Another host operation is running`, wait some minutes and look again.
   - `service-op` shows `"phase": "complete"` or is `null`: there is nothing to recover. Do not run `recover`. If `last-op` shows
     `"operation": "restore"` with `"phase": "complete"` too, the restore succeeded: skip the rest and do part 7.
2. Do part 5 again, all items. This deletes the half-restored volumes.
3. Do parts 3 and 4 again, because the one-use key is deleted. Then do part 6 again.

If `recover` or a check of part 4 fails now, or if the restore fails a second time, stop and report. Until you have
help, leave the automatic runs off and do not start the server with `ph-power`. Azure still turns it off at
`shutdown_time`. **With `always_on` it does not:** turn the server off yourself with `az vm deallocate --ids <vm-id>`, or it runs and
costs money day and night.

### 7. Check and put it back into service

1. **On the server:**

   ```sh
   sudo /opt/software-factory/current/sfctl health
   sudo /opt/software-factory/current/sfctl restore-check
   ```

   Expected: `"healthy":true` in the first, `{"restored":true}` from the second.
2. Open Paperclip and Hermes in the browser and look at your data. The addresses are in
   [First sign-in](first-deploy.md#first-sign-in). The passwords are those **of the time of the backup**.
   Check something that you know: an issue, an attachment, a Hermes conversation. Look for work that was
   running at the time of the backup, and compare it with GitHub before an agent does it a second time.
3. The restore put the **old** secrets back. Set the current ones. The command asks for the value:

   ```sh
   sudo /opt/software-factory/current/sfctl secret set github-token
   ```

   If you changed the API key of Hermes after the backup, do the same with `openai-api-key`,
   `azure-openai-api-key` or `anthropic-api-key`. Take the one of the provider that the backup brought back.
   Hermes reads the new key when step 4 starts it again. If you use the coding
   agent in Paperclip, replace the token in its GitHub connection too
   ([Renew the GitHub token](first-deploy.md#renew-the-github-token), step 3).
4. Messaging is off after a restore, so that two servers never answer in the same chat. If the old server is
   gone, or is off and locked, or you restored on the same server, turn it on:

   ```sh
   sudo /opt/software-factory/current/sfctl messaging on
   ```

   Do this also if you use no messaging: `ph-power` cannot start the applications while it is off.
5. **On your computer**, turn the automatic runs on again:

   ```sh
   gh workflow enable ph-ops.yml --repo <org>/<instance-repo>
   gh workflow enable ph-cost-guard.yml --repo <org>/<instance-repo>
   gh workflow enable ph-host-monitor.yml --repo <org>/<instance-repo>
   gh workflow list --all --repo <org>/<instance-repo>
   ```

   Expected: all three show `active`. If the server has run longer than `daily_run_hours` by now, a workflow takes
   a backup and stops it soon after this. That is the normal daily stop. Let it end before item 6. With `always_on` there is no
   such stop.
6. Start the server with `ph-power` once more, as in part 1. This takes a backup and restarts the
   applications, so that they use the new token. Expected: the run is green, and `last-backup` in
   `sfctl status` is newer than the restore.
7. Sign the agents in again (Codex and Claude), as on the first day:
   [Next steps](first-deploy.md#next-steps).
8. Delete the copies. **On the server:** `sudo rm -f /var/tmp/recovery.tar.age ~/recovery.tar.age`. **On your computer:**
   `rm -r "$HOME/sf-restore"`. Both files are encrypted, but nobody needs them now.

> **Report back (restore)** ([without private names](README.md#how-to-report)): the case, the `name` and `kit` of the backup, the start and end time, the two
> last lines of the restore, the results of item 1, the date and time of the `ph-power` run, and every step that
> behaved differently.
