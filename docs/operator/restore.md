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
- the sign-ins of the agents (Codex, Claude) and browser sessions: you sign in again;
- work in the agents' sandbox that was not pushed to GitHub.

The complete list is in the kit README,
[What is not recovered](../../hosting/paperclip-hermes/kit/README.md#what-is-not-recovered).

**In case 1, the newer data on the kept disk is not used.** No tool of this release reads the
applications back from an old data disk. The data stays on the disk, and the disk keeps costing money.
Keep it until the new server is proven.

**Without the backup key or its passphrase, no backup can be opened.** Then only case 3 without a restore
is left: repair the data in the applications. Nobody can make the key again.

## Find and download the backup

**Do this soon. Azure deletes each backup 45 days after it was made** (rule `expire-backups` in
`hosting/paperclip-hermes/terraform/modules/trust/storage.tf`), also when the server is gone and no newer backup
exists. The downloaded file does not expire.

Do this on your own computer, signed in with `az login`. Your account may read the backups: the `trust`
step gave it that right.

1. List the backups. The newest is at the bottom:

   ```sh
   az storage blob list --auth-mode login --subscription <vault-subscription-id> \
     --account-name <prefix>backups --container-name backups \
     --prefix backups/paperclip-hermes- --include m \
     --query "sort_by([].{completed:metadata.completed_at, reason:metadata.reason, target:metadata.target, kit:metadata.kit_commit, name:name}, &name)" \
     -o table
   ```

   Expected: one line for each backup. Look only at lines with your `<target>`. If the list is empty, there is nothing to restore: stop and report.

2. Choose one:
   - the server is gone: the newest one;
   - the data is bad: the newest one that is **older** than the bad change.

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

`age` takes the encrypted key file directly and asks for the passphrase itself
([age manual](https://github.com/FiloSottile/age/blob/v1.4.0/doc/age.1.ronn), option `--identity`). Never write the plain key to
a file, and never copy the key file to the server.

## Cases 1 and 2: make a replacement server

The way that gives you a **complete** server is a normal first install under a **new target name**, and
then a restore on it. The same name does not work: `ph-deploy` refuses it with `restore-required`, because
it has a history (`select_path` in `hosting/paperclip-hermes/tools/sfwf/deploy.py`).

You install the release that **made the backup**. A kit only restores a backup of the same kit commit.

1. Find that release. In the public checkout:

   ```sh
   git fetch --tags
   git tag --points-at <kit_commit>
   ```

   Expected: one `vX.Y.Z`. That tag and `<kit_commit>` are `<release-tag>` and `<release-sha>` in all
   steps below. If your instance is at another release now, move it first:
   [how](first-deploy.md#b4-when-the-run-stops). If nothing is printed, stop and
   report.
2. If the old server is still listed in Tailscale,
   [delete its device by hand](teardown.md#delete-the-tailnet-device-by-hand).
3. Use the checkout of that release, with `B` and `SF_INSTANCE_DIR` set as in
   [A1](first-install.md#a1-check-out-the-release) and [A2](first-install.md#a2-create-the-instance-directory).
   In `<instance-dir>`, update `main` and make a branch:

   ```sh
   cd <instance-dir>
   git switch main && git pull
   git switch -c chore/replacement-server
   ```

4. Delete the whole `"ops": {...}` entry from `workflow_refs` in `config/instance.tfvars.json`. Step 6
   refuses with `Stale ops SHAs` otherwise. Until you hand the ops callers off again in step 9, the
   scheduled runs of the old server fail. That is expected. The old server then gets no new backup, and Azure
   deletes each old one 45 days after it was made.
5. Write new dates in `cost-query.json` ([A7](first-install.md#a7-create-the-cost-query)).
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
     change `name` and `resource_group_name`. Keep the other values, above all `apps`;
   - skip item 3;
   - do items 4 to 6 on the branch from step 3.

   Expected before you merge: `ph-plan` is **red** on this pull request. Its summary says
   `head configuration refused: untrusted-context: target file set changed`. `ph-plan` never plans a pull request
   that adds a target (`head_inputs` in `hosting/paperclip-hermes/tools/sfwf/plan.py`). Check that only the files of
   steps 4 to 7 changed, and merge. If the summary gives another reason, stop and report it.

   Expected after the merge: a push run of `ph-deploy` stops with `default-target-missing`, as in A12. Close its alert
   issue. If you have set `default_target`, reject that run.

   The other steps of Part A belong to the whole instance. Do not repeat them.
8. Do the [first deploy](first-deploy.md) from B1 to B3a with `-f target=<new-target>`. Skip "First
   sign-in": the restore replaces this empty installation.
9. Do [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) and
   [C1](live-checks.md#c1-finalize-the-first-install) for the new target.
10. Go on with [Restore a backup on a running server](#restore-a-backup-on-a-running-server). Everywhere on
    that part of the page, `<target>`, `<target-rg>`, `<vm-id>` and `<host-dns-name>` are now those of the **new** server.

The new server has another name, so its web addresses change. It is a normal installation: it has backups,
scheduled operations and upgrades.

**The old data disk.** Keep it until you have worked with the new server for some days. No workflow of this
release removes a disk without its VM unless the server was parked
([which hosts can be retried](teardown.md#after-an-unprotected-disk-notice), step 4). Report before you
delete it by hand.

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
server, take a backup by hand and move to a new target with the steps above:

```sh
tailscale ssh admin@<host-dns-name>
sudo install -d -m 0700 -o root -g root /data/manual-backup
sudo bash /opt/software-factory/current/backup.sh --local-dir /data/manual-backup \
  --recipient <age_recipient> --target <target> --vm-id <vm-id> --work-dir /data
sudo ls -l /data/manual-backup
```

`<age_recipient>` is the public value `age_recipient` in `config/instance.tfvars.json`. Copy the file off the
server before you do anything else.

## Restore a backup on a running server

**This deletes the application data that is on the server now.** It takes the applications offline. Nobody
has measured how long; allow half a day, and begin early.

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
   three, of `ph-power` or of `ph-deploy`, wait until it has ended and run the last command again.

   Azure still turns the VM off at `shutdown_time`, and the nightly backup starts 45 minutes before that.
   Be ready before then. Dispatch no other workflow for this target until the end, except where this page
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
   `sudo /opt/software-factory/current/sfctl recover` and look again. An upgrade under `last-op` must be
   complete too. If it is not, stop and report.
5. **On the server**, compare the kit:

   ```sh
   readlink -f /opt/software-factory/current
   ```

   The path contains `kit-<commit>`. The commit must be the `kit_commit` of your backup. If it is another
   one, this server cannot take this backup: the restore refuses
   `The backup was made with different kit code`. Choose a backup with the same commit, or
   [make a replacement server](#cases-1-and-2-make-a-replacement-server) at the release of the backup. Do not
   switch the kit of a running server by hand.
6. **On the server**, compare the space:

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

   Expected: `DONE` after some minutes, and `last-backup` in the status shows a time of just now.

If it fails, because a service is not healthy for example, **stop**. If you go on without this copy, the
present data is gone for good. Report first, unless you are sure that you do not need it.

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
4. **On the server**, make it private to root:

   ```sh
   sudo install -m 0600 -o root -g root ~/recovery.tar.age /var/tmp/recovery.tar.age
   rm ~/recovery.tar.age
   ```

### 4. Test the backup before you delete anything

**On the server:**

```sh
sudo bash /opt/software-factory/current/restore.sh --fenced --verify-only \
  --archive /var/tmp/recovery.tar.age --identity /run/paperclip-hermes/restore.key \
  --target /opt/software-factory/restored --work-dir /data
```

Expected: `Verified recovery bundle hashes and manifest`. It changes nothing. If it fails, stop: your present
data is still there. Do not add `--staged` here, because that deletes the one-use key.

### 5. Delete the present application data

The commands of parts 5 and 6 come from the code and have never run on a real server. Your first real restore is their
first run. Try it once while the server holds only test data.

**From here on the applications are down, and the present data is deleted.** Go on only if part 4 printed its
expected line and you have the copy of part 2.

1. **On the server**, delete the containers, volumes and networks of the project. Run the lines one at a time:

   ```sh
   sudo docker ps --all -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker rm --force --volumes
   sudo docker volume ls -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker volume rm
   sudo docker network ls -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker network rm
   ```

2. **On the server**, let the kit check that nothing is left:

   ```sh
   sudo /opt/software-factory/current/sfctl restore-clear
   ```

   Expected: `{"restore":"cleared"}`. If it refuses, something is left: repeat item 1.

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

**If it fails**, it starts no partial data, and the one-use key is deleted. Read the message, then do part 3,
part 5 and part 6 again. If the terminal closed, first look at `sfctl status` as in part 1: `sfctl recover`
cleans up after a restore that was cut off.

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

   If you changed the OpenAI key after the backup, do the same with `openai-api-key`. If you use the coding
   agent in Paperclip, replace the token in its GitHub connection too
   ([Renew the GitHub token](first-deploy.md#renew-the-github-token), step 3).
4. Messaging is off after a restore, so that two servers never answer in the same chat. If the old server is
   gone or you restored on the same server, turn it on:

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
   a backup and stops it soon after this. That is the normal daily stop. Let it end before item 6.
6. Start the server with `ph-power` once more, as in part 1. This takes a backup and restarts the
   applications, so that they use the new token. Expected: the run is green, and `last-backup` in
   `sfctl status` is newer than the restore.
7. Sign the agents in again (Codex and Claude), as on the first day:
   [Next steps](first-deploy.md#next-steps).
8. Delete the copies. **On the server:** `sudo rm -f /var/tmp/recovery.tar.age`. **On your computer:**
   `rm -r "$HOME/sf-restore"`. Both files are encrypted, but nobody needs them now.

> **Report back (restore):** the case, the `name` and `kit` of the backup, the start and end time, the two
> last lines of the restore, the results of item 1, the URL of the `ph-power` run, and every step that
> behaved differently.
