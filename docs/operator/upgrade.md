# Install a later release

Use this page to move a running server to a later release. **Nobody has done an upgrade on a real server yet.** This page comes from the
code and its tests. When a step behaves differently, stop and report it.

**Plan one day.** Begin in the morning. Steps 4 to 7 belong together: 24 hours after the run of step 4, a rollback is
no longer possible and `ph-ops` may only stop the server. The run of step 4 and the run of step 7 must each
be approved more than 150 minutes before `shutdown_time`.

**From step 4 until step 7 is done, the server makes no backup.** The last one is from just before the upgrade. A stop in that time opens
the issues `backup-failed` and `dead-man`. So do steps 4 to 7 on one day, while the server is on, and do no important work before step 7 is done.

From step 4 until step 6 is merged, `ph-power` cannot start the server. The server still goes off each day (not
with [`always_on`](always-on.md)).

The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use), and for `<vm-id>` and
`<host-dns-name>` see [Words that all pages use](README.md#words-that-all-pages-use). This page adds `<new-tag>` and `<new-sha>`, the
release that you want to install. `<release-tag>` and `<release-sha>` are the one that you have now.

To hear of new releases, open `https://github.com/<source-repo>`, select **Watch**, then **Custom**, then
**Releases**.

## Before you start: does one of these fit you?

| Your server | What to do |
| --- | --- |
| Hermes uses `gpt-5-mini` from OpenAI. This was the example up to v0.11.0 | OpenAI shut the model down on 11 December 2026, and an upgrade keeps your old setting. Change `hermes_model` before step 1, for example to `gpt-6.1-terra`: see [Change a host setting later](change-settings.md#change-a-host-setting-later). Azure OpenAI still has `gpt-5-mini` |
| Hermes uses Azure OpenAI or Anthropic, and the old or the new release is v0.10.1 or older | These releases know only OpenAI. The server refuses a rollback or an upgrade to them until you [go back to OpenAI](change-settings.md#change-the-provider-of-hermes), steps 3 and 4. Before such an upgrade, also do step 5 there: v0.10.1 and older releases do not remove the old key from the files of Hermes |
| You come from v0.11.0 or older | Do not turn off the [budget webhook](first-install.md#install-without-the-budget-webhook) before step 7 is done. These releases do not know `budget_webhook`, and they need the line `alert_application` in `config/host-<target>.tfvars.json`. Without that line, a rollback to them stops before it starts ([C3](live-checks.md#c3-roll-back-inside-the-recovery-window) says what to do then) |
| You come from v0.12.0 or older | There is no weekly port scan between step 4 and step 7. The run of step 4 still scans the server. `ph-ops` needs the address of the server for its weekly scan, and step 7 stores it, in the tag `sf-public-ip`. It is not stored earlier because `ph-deploy` of a release older than v0.12.0 refuses a server that has this tag, also in a rollback |

**Do not change the provider of Hermes between step 4 and step 7**, on any server.

[Test an upgrade and a rollback](live-checks.md#live-test-c-install-finalize-upgrade-rollback) is another path. It goes back to the old
release on purpose, on a server without real data.

## 1. Get the new release

1. Read the [release notes](https://github.com/agenticcodingops/software-factory/releases) of every release after yours.
   If they name an extra step, do it when they say so.
2. Check that the last install or upgrade is finished:

   ```sh
   az tag list --resource-id <vm-id> --query properties.tags -o json
   ```

   Expected: `sf-approved-sha` is `<release-sha>`, and there is no `sf-recovery-sha`. If `sf-recovery-sha` is there,
   the last upgrade is not finalized: do steps 6 and 7 for that upgrade first.
3. In the public checkout from [A1](first-install.md#a1-check-out-the-release), get the new release:

   ```sh
   git fetch --tags
   git checkout <new-tag>
   git rev-parse '<new-tag>^{commit}'
   gh release verify <new-tag> --repo <source-repo>
   ```

   Expected: the third command prints 40 characters. This is `<new-sha>`. Then
   `Resolved tag <new-tag> to sha1:<new-sha>` and `Release <new-tag> verified!`. Stop if the SHA differs or a command fails.
4. In the same directory, set the two variables of [A2](first-install.md#a2-create-the-instance-directory) again:

   ```sh
   export SF_INSTANCE_DIR=<instance-dir>
   B="$PWD/hosting/paperclip-hermes/bootstrap/sf-bootstrap.sh"
   ```

5. If the Actions policy of `<org>` allows only selected actions, allow
   `<source-repo>/.github/workflows/*@<new-sha>` too. Keep the old entry until step 8.
6. See if the template of the instance changed:

   ```sh
   git diff --stat <release-tag> <new-tag> -- templates/instance
   ```

   If this prints nothing, go on. Otherwise make the same changes in `<instance-dir>` in a separate pull request,
   but keep your own values, and keep each `uses:` line as it is. For a changed workflow file, `ph-plan` is then red and opens the
   issue `Workflow shape suspect`. Compare the file with the template, and close the issue if they are the same.

   **One exception: a new input of `ph-deploy.yml`, such as `vm_size`.** Add it only after [step 7](#7-finalize). Until then, GitHub refuses every
   `ph-deploy` run whose file passes an input that the release in its `uses:` line does not know. The steps are in
   [Add the input to an existing installation](change-size.md#add-the-input-to-an-existing-installation).
7. If you come from v0.10.1 or earlier, look at `vm_size` in `config/host-<target>.tfvars.json`. The new release refuses every size that is not in the
   families Basv2, Dasv5 and Easv5 ([Change the server size](change-size.md)). `null` and no `vm_size` are fine. If yours is another
   size, stop here and report it: nobody has tried an upgrade that also changes the family.
   If somebody changed the size of the server in the Azure portal, set `vm_size` to that size first. Otherwise the run of the upgrade changes it back,
   and the server is off for some minutes. `ph-plan` shows this in a line that begins with `VM size:`.

## 2. Let Azure and Tailscale trust the new release

Azure and Tailscale trust each workflow only at the exact release that you authorized. So this step comes before you
move a workflow.

1. Start a branch:

   ```sh
   cd <instance-dir>
   git switch main && git pull
   git switch -c chore/refs-<new-tag>
   ```

2. In `config/instance.tfvars.json`, **add** these entries to `workflow_refs`. Keep every entry that is there. If a name
   that ends in `R2` already exists, use `R3`, and so on:

   | Under | Add |
   | --- | --- |
   | `plan` | `"phPlanR2": "<source-repo>/.github/workflows/ph-plan.yml@<new-sha>"` |
   | `plan` | `"phTailnetImportR2": "<source-repo>/.github/workflows/ph-tailnet-import.yml@<new-sha>"` |
   | `deploy` **and** `mint` | `"phDeployR2": "<source-repo>/.github/workflows/ph-deploy.yml@<new-sha>"` |
   | `deploy` **and** `mint` | `"phTeardownR2": "<source-repo>/.github/workflows/ph-teardown.yml@<new-sha>"` |

   Do not add the four ops workflows yet: `trust` refuses them with `Stale ops SHAs` until step 4 is done.
3. Do [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe). Stay on this branch, and do not run `git pull`
   after the merge in A6.
4. Run the `trust` command of [A8](first-install.md#a8-create-the-vault-and-identities-trust) again, first dry, then with
   `--apply`. In a new billing period, first make `cost-query.json` again
   ([A7](first-install.md#a7-create-the-cost-query)).
5. Do steps 4 and 5 of [A10](first-install.md#a10-federate-tailscale-tailscale), with a new Tailscale API token.

   Expected: `config/tailnet/federation.json` also has `sf-plan-phPlanR2`, `sf-plan-phTailnetImportR2`,
   `sf-production-phDeployR2` and `sf-production-phTeardownR2`.
6. Commit everything and open a pull request:

   ```sh
   git add -A
   git status
   git commit -m "chore: trust <new-tag>"
   git push origin chore/refs-<new-tag>
   gh pr create --repo <org>/<instance-repo> --base main --head chore/refs-<new-tag> --fill
   ```

   Before you commit, check that `git status` lists no ledger file from
   [A4](first-install.md#a4-make-the-instance-directory-a-working-copy) and no `deleted:` line.

   Expected: `ph-plan` is **red** with `credential configuration changed: config/instance.tfvars.json`, as in
   [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) step 4. Check that the new entries are exactly the ones above, then
   [review and merge](first-install.md#review-and-merge).

   After the merge, a push run of `ph-deploy` stops with `default-target-missing`: close its issue
   `push-target-ambiguous: all`. This happens after each merge on this page that changes `config/` or `ph-deploy.yml`.

## 3. Move the workflows to the new release

This moves nine workflow files. It does not move `ph-host-monitor` and the four ops workflows (`ph-ops`, `ph-power`,
`ph-cost-guard`, `ph-backup-verify`): they follow in step 6.

1. Change the files:

   ```sh
   cd <instance-dir>
   git switch main && git pull
   git switch -c chore/callers-<new-tag>
   for f in deploy plan tailnet-import teardown restore move vault-move rotate-age selftest; do
     sed -i.bak -E 's|(uses: <source-repo>/\.github/workflows/ph-[a-z-]+\.yml)@[0-9a-f]{40} # v[0-9.]+$|\1@<new-sha> # <new-tag>|' ".github/workflows/ph-$f.yml"
     rm ".github/workflows/ph-$f.yml.bak"
   done
   git diff --stat
   ```

   Expected: `9 files changed, 9 insertions(+), 9 deletions(-)`.
2. Commit, push and open a pull request:

   ```sh
   git commit -am "chore: move the workflows to <new-tag>"
   git push origin chore/callers-<new-tag>
   gh pr create --repo <org>/<instance-repo> --base main --head chore/callers-<new-tag> --fill
   ```

   Expected: `ph-plan` runs on this pull request at the new release and is **green**. That also proves that Azure and Tailscale
   trust the new release. If it stops at a login, step 2 is not complete. If it is red for another reason, stop and report it.
3. When no `ph-deploy` run waits or works, [review and merge](first-install.md#review-and-merge) it.

**If you use the Renovate app**, it opens this pull request itself. Do **not** merge it before step 2 is merged: its `ph-plan` run
is refused at the login until then, and after such a merge the daily `ph-plan` and any teardown would fail. After step 2,
close and reopen the pull request, wait until `ph-plan` is green, and merge.

Only `ph-deploy`, `ph-plan`, `ph-tailnet-import` and `ph-teardown` have a login. The other five move too, so that all nine name
the same release, but Azure refuses them at each release until you add them to `workflow_refs`.

## 4. Upgrade the server

1. Start the server with [`ph-power`](start-and-stop.md#start-it) if it is off. An upgrade also
   works on a server that is off, but the run then turns it off again, and you cannot look at the applications in step 5.
2. Check the [free space](live-checks.md#data-disk-free-space).
3. Start the workflow, and approve the `production` review:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   ```

   Until Azure has a cost forecast, add `-f override_cost=true`, here and in step 7.

   Expected log, after the guard lines: `mode: upgrade`, `backup credential delivered`, `pre-upgrade backup: ok`,
   `tailnet applied`, `host applied`, `health: healthy`, `port scan: no open port`,
   `tags: sf-recovery-sha, sf-recovery-until and sf-approved-sha published`, `expires: renewed to <date>; ...`, the
   `SF_HANDOFF_MANIFEST=` line and `handoff manifest emitted; owner-trust-step raised`.
4. Write down the ID of this run, and the time it ended. You have 24 hours from the `tags:` line.

If the run stops, look for the reason in [When the run stops](first-deploy.md#b4-when-the-run-stops). A new dispatch at the same
release goes on where the last one stopped. Do not remove the server: that advice is only for a first install.

**If the run printed the `tags:` line but did not end green**, the new release is approved, but step 6 accepts only the ID of a green
run. Repeat item 3. Expected: `mode: resume`, `tags already published` and the `SF_HANDOFF_MANIFEST=` line. In step 6, use
the ID of this new run. The 24 hours still count from the first `tags:` line. This also works after the 24 hours: the log then says
`the recovery deadline <time> has passed: finish the handoff; a rollback is refused`, so go on with steps 6 and 7.

## 5. Check the applications

Open Paperclip and Hermes, sign in, and look at your data. Then choose:

- It works: go on with step 6 now.
- It does not work: do not do step 6. [Go back to the old release](#go-back-to-the-old-release), before the 24 hours are over. Then
  report the problem.

### Go back to the old release

This works only within 24 hours after the `tags:` line of step 4, and not after step 7. It puts back the data from just before the
upgrade: **what you changed after it is lost.** Only `ph-deploy` goes back to `<release-sha>`. Leave the other workflows at the new release.

1. In `<instance-dir>`, change the one `uses:` line of `ph-deploy.yml` back:

   ```sh
   git switch main && git pull
   git switch -c chore/rollback-<release-tag>
   sed -i.bak -E 's|(uses: <source-repo>/\.github/workflows/ph-deploy\.yml)@[0-9a-f]{40} # v[0-9.]+$|\1@<release-sha> # <release-tag>|' .github/workflows/ph-deploy.yml
   rm .github/workflows/ph-deploy.yml.bak
   git diff --stat
   ```

   Expected: one file, with one line changed. If the old release is v0.10.1 or earlier and the file passes `vm_size`, remove both
   `vm_size` parts too, or GitHub refuses the run.
2. Commit it, open a pull request, and [review and merge](first-install.md#review-and-merge) it:

   ```sh
   git commit -am "chore: go back to <release-tag>"
   git push origin chore/rollback-<release-tag>
   gh pr create --repo <org>/<instance-repo> --base main --head chore/rollback-<release-tag> --fill
   ```

   The merge starts a run of `ph-deploy` that stops with `default-target-missing`: close its issue.
3. Start `ph-deploy` with the command of step 4, item 3, and approve it. Do not add `finalize_handoff`.

   Expected log: `mode: rollback`, `rollback: sf-approved-sha restored to the recovery SHA`,
   `tags: sf-recovery-sha and sf-recovery-until removed` and `rollback: complete`. The server then runs the old release, and `ph-power`
   works again.

If the run stops, look for its message in the table of [C3](live-checks.md#c3-roll-back-inside-the-recovery-window). For
`recovery-expired`, do the next section.

### If the rollback stops with `recovery-expired`

The 24 hours are over. The run changed nothing on the server, which still has the new release. But `ph-deploy.yml` now names the old
release, and step 7 works only when it names the new one. So first put the new release back:

1. In `<instance-dir>`, change the `uses:` line again:

   ```sh
   git switch main && git pull
   git switch -c chore/restore-<new-tag>
   sed -i.bak -E 's|(uses: <source-repo>/\.github/workflows/ph-deploy\.yml)@[0-9a-f]{40} # v[0-9.]+$|\1@<new-sha> # <new-tag>|' .github/workflows/ph-deploy.yml
   rm .github/workflows/ph-deploy.yml.bak
   git diff --stat
   ```

   Expected: one file, with one line changed. If you removed the two `vm_size` parts for the rollback, put them back too.
2. Commit it, open a pull request, and [review and merge](first-install.md#review-and-merge) it:

   ```sh
   git commit -am "chore: put <new-tag> back"
   git push origin chore/restore-<new-tag>
   gh pr create --repo <org>/<instance-repo> --base main --head chore/restore-<new-tag> --fill
   ```

   The merge starts a run of `ph-deploy` that stops with `default-target-missing`: close its issue.
3. Go on with steps 6 and 7, and report the problem. In step 6, `<run-id>` is still the run of step 4.

### After step 7 there is no way back

Do not install an older release then: a newer application can change its database so that
the older one cannot read it. Also, `ph-deploy` of a release older than v0.12.0 refuses the server, because step 7 gives it the tag
`sf-public-ip`. Report the problem.

## 6. Hand off the ops workflows

Do this within the 24 hours.

1. In `<instance-dir>`, start a branch from `main`, as in step 2, with the name `chore/ops-refs-<new-tag>`. **Add** four entries to
   `workflow_refs`, under `ops`, and keep the old ones:

   ```json
   "phOpsR2": "<source-repo>/.github/workflows/ph-ops.yml@<new-sha>",
   "phPowerR2": "<source-repo>/.github/workflows/ph-power.yml@<new-sha>",
   "phCostGuardR2": "<source-repo>/.github/workflows/ph-cost-guard.yml@<new-sha>",
   "phBackupVerifyR2": "<source-repo>/.github/workflows/ph-backup-verify.yml@<new-sha>"
   ```

2. Do [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe), then the `trust` command with `--apply`, as in step 2.

   Expected: four lines that start with `Preserving existing <target>/`, then
   `Static caller changes staged in the private instance directory; submit them for CODEOWNER review.`

   **If `trust` refuses `Stale ops SHAs`**, the 24 hours are over. Remove the old entries that it lists, and repeat this item.
3. Commit, open a pull request and merge it, as in step 2 item 6. `ph-plan` is red again for the same reason.
4. Move the four workflows, from the public checkout. `<run-id>` is the run of step 4:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <run-id>
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <run-id> --apply
   ```

   Expected: `CHECK manifest ok`, `CHECK target ok`, `CHECK tag ok`, `CHECK recomputed ok`, then `PR <number> <url>`.
   [Review and merge](first-install.md#review-and-merge) it. The account that pushed cannot approve it.
5. Move the monitor:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo <org>/<instance-repo> --target <target> --apply
   ```

   Expected: `PR <number> <url>`. [Review and merge](first-install.md#review-and-merge) it.
6. Only if you have a server that another one replaced ([Make a replacement server](restore.md#cases-1-and-2-make-a-replacement-server), step 2): move its four
   workflows too. An upgrade never does this. After step 8, Azure does not trust their old release any more. Then `ph-power` cannot stop that
   server, `ph-ops` cannot tell you that it runs, and `ph-backup-verify` cannot check its backups. So do this also when its VM is gone, until
   its last backup is gone. Azure has a rule for that, 45 days after the backup was made, but
   [nobody has checked it](restore.md#find-and-download-the-backup). When the VM and all its backups are gone, you can skip this item. The
   scheduled runs of that server then fail, but they have nothing useful left to do. `<old-target>` is the name of that server:

   ```sh
   gh run view <run-id> --repo <org>/<instance-repo> --log | grep -o 'SF_HANDOFF_MANIFEST={.*}' | tail -n 1 \
     | sed 's/^[^{]*//; s/"target":"<target>"/"target":"<old-target>"/' > "$HOME/handoff-<old-target>.json"
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --manifest "$HOME/handoff-<old-target>.json"
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --manifest "$HOME/handoff-<old-target>.json" --apply
   ```

   Expected: the same lines as in item 4, with the branch `sf/ops-ref-<old-target>-<new-sha>`. If the last line is
   `already handed off: <old-target> callers are at <new-tag>` instead, the four files name the new release already: there is no pull request,
   and this item is done. No workflow can check the pull request, because the server is fenced or gone. Check yourself that it changes only one
   `uses:` line of `target-<old-target>` in each of the four files, to `<new-sha>`. Then [review and merge](first-install.md#review-and-merge) it. Nobody has tried this item on a real installation yet.

   After this, the workflows can stop and watch that server, but none can start or upgrade it: its VM still has the old release. If you want it
   back, [Go back to the old server](restore.md#go-back-to-the-old-server) first puts the four lines back.

From now on `ph-power` can start the server again. Until step 7 is done, that run still ends red, because the backup that it takes is refused.

## 7. Finalize

1. Start the workflow, and approve the `production` review:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f finalize_handoff=true
   ```

   Expected log: `mode: finalize`, `finalize_handoff: callers and host verified`,
   `tags: sf-recovery-sha and sf-recovery-until removed`, `journal: upgrade to <new-sha> complete`,
   `finalize_handoff: complete`. The issue `owner-trust-step: <target>` closes. For a refusal, see the table in [C5](live-checks.md#c5-finalize-the-upgrade).
2. Read the tags again as in step 1. Expected: `sf-approved-sha` is `<new-sha>`, and there is no `sf-recovery-sha`.
3. Make a new backup now: dispatch [`ph-power` with `action=start`](start-and-stop.md#start-it), also when the
   server is on. Expected: the run is green. If an issue `backup-failed` is open from the hours before, the next `ph-ops` run closes it. If its text has no
   `Failed at` time (v0.11.0 or earlier wrote it), close it yourself after the green run. An issue `dead-man`
   closes after the next time a workflow stops the server.
4. If your server has both applications, this step should also switch on the memory limits of the new release: each application may use
   at most 70 % of the memory of the server. If one needs more, Linux stops a process of that application, for example a build. This
   number is not measured yet. **Check the limits,** because the upgrade also completes when they cannot be written: after the next
   `ph-ops` run, the pinned Status issue has a line that starts with `memory:`. Expected: `limit:` with a number of MiB for each application. If
   not, run `sudo /opt/software-factory/current/sfctl configure-host` on the server. To change them, read
   [Memory limits](../../hosting/paperclip-hermes/kit/README.md#memory-limits). With one application there is no limit.

5. Only if the server was installed with v0.11.0 or earlier, and you have not run this command on a later release yet: run
   `tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl configure-host` once. It gives the server its
   [reboot time for security updates](automatic-updates.md#the-server-can-reboot-at-night), and the check that no backup, restore or
   upgrade runs at that time. It also turns on the [daily update of Docker and
   Tailscale](automatic-updates.md#docker-and-tailscale-update-by-themselves). An upgrade does not do this.

With more than one target, do steps 4 to 7 for each target before step 8.

## 8. Remove the old release

Do this on the same day or soon after. Until then Azure and Tailscale still trust the old release, and the next `trust` run refuses
`Stale ops SHAs`.

1. Start a branch from `main`, for example `chore/remove-<release-tag>`. Remove **every** entry from `workflow_refs` that ends in
   `@<release-sha>`: under `plan`, `deploy`, `mint` and `ops`.
2. Do items 3 to 6 of [step 2](#2-let-azure-and-tailscale-trust-the-new-release) again. Expected: `config/tailnet/federation.json` has only the four new entries.
3. If you added an entry to the Actions policy in step 1, remove the old one now.
4. The next time that you run `init`, for example to add a reviewer, add `--release-sha <new-sha>` once. `bootstrap.json` still names the
   old release, and only `init` with this option changes it. Without it, `init` checks and probes the old release.

From now on, `<release-tag>` and `<release-sha>` mean the new release on every page of this guide.

> **Report back (upgrade)** ([without private names](README.md#how-to-report)): the date and time of both runs, their `mode:`, `tags:` and `journal:` lines, how long the upgrade run took, and every
> step that behaved differently.

**Last check:** [look for roles and tags that stayed behind](live-checks.md#look-for-roles-and-tags-that-stayed-behind) in Azure. Then the upgrade is complete.
