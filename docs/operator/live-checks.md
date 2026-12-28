# Prove that it works

With these checks you prove, on your own server, what the tests of this project can only imitate. Do them after you
[created the server](first-deploy.md) and before you put real data on it.

**Nobody has run these checks on a real server yet.** They come from the code and its offline tests. If a step behaves
differently, stop and report what you saw.

![Seven checks before you use real data. 1: check the network rules in both logs. 2: finish the install. 3: prove that only approved workflows get access. 4: open a real backup. 5: prove that the alerts work. 6: prepare for a lost login. Do 5 and 6 while you wait. 7: run the self-tests, about 5 days after the last deployment. When all have passed, use data that you can lose.](../images/before-real-data.svg)

Before you begin:

- The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use), and for `<vm-id>` and
  `<host-dns-name>` see [Words that all pages use](README.md#words-that-all-pages-use).
- "Merge" on this page means [review and merge](first-install.md#review-and-merge).
- Q-D, C1 and P1 are only names. The other pages and the messages of the workflows use them.
- Each check ends with a **Report back** box: send what it asks for, [without your names and IDs](README.md#how-to-report).
- If your earlier `ph-deploy` runs needed `-f override_cost=true`, add it to **every** `ph-deploy` command on this page too, until
  Azure has a forecast. Without it a run stops with `cost-authz` ([B4](first-deploy.md#b4-when-the-run-stops)).
- Each `ph-deploy` run that ends well also prints `expires: renewed to <date>; ...`, and the VM's tag `expires` gets
  that date. This is the [server's expiry date](renewals.md#renew-the-servers-expiry-date).
- Until [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) is done, the ops workflows do
  not run for the target, so the results of `ph-host-monitor` are incomplete. Do not read them as a
  check of the host before then.

## Q-D: tailnet policy read-back

This check needs no new run. You read the logs of the two install runs. It proves that Tailscale keeps your policy as you merged it.

`ph-deploy` reads the policy back from Tailscale before the host joins, and makes a second plan that it never applies. The SHA-256 of
the live policy text must equal the SHA-256 of `config/tailnet/policy.hujson` on `main`. If Tailscale provider 0.30.0 rewrites the HuJSON (for
example drops comments or reformats it), the two differ and the run stops.

1. Open the log of run 1 ([B3](first-deploy.md#b3-read-the-log)): the `deploy` job, step `sf-workflow.py deploy`. The job summary has the
   same lines.
2. Note the line `first install: <path>; VM <absent|present>`, printed before `tailnet applied`.
3. Search for `tailnet policy`. Expected: two lines, each exactly `tailnet policy verified (bytes)`. The first comes right after
   `tailnet applied`, and the second right before `join-tailnet policy receipt written`.
4. Open the log of run 2. It does not join again, so it prints only the first line.

Run 1 ends with the planned stop `operator-secrets-required` ([B3a](first-deploy.md#b3a-set-the-two-secrets-and-start-run-2)). That
refusal is not a fail of this check.

A run that resumes an install whose `joined` phase is already recorded also prints only the first line. That is a pass only if an
earlier run of the same install printed the second line, before its `join-tailnet policy receipt written`: report both runs.

The word in brackets is the release's `ACL_READBACK` value in `hosting/paperclip-hermes/tools/sfwf/deploy.py`. A later release can
print `tailnet policy verified (noop-and-committed-hash)`. Then the second plan made no change, and the committed
policy hashes to the linted value. This mode does not compare the bytes that Tailscale returned. If the line names another mode than your
release's value, report it.

### If the policy does not match

The check fails with this line and an open issue `deploy-failed: <target>`:

```text
refused: refused: tailnet-policy-unverified: the tailnet policy read back from Tailscale does not match the linted policy on main; re-run the approved workflow (resumable)
```

`verify_applied_policy` in `deploy.py` gives this same refusal for every failure inside the read-back: a byte mismatch, a change in the
second plan (for example after someone edits the policy in the admin console), and a failed Terraform plan or provider
call (Terraform's output is captured, not logged). **Nothing in the log tells them apart.** So:

1. Check that nobody changed the policy file in the Tailscale admin console since the hardening PR merged. If someone did, put the
   policy back to the file on `main` (or merge the change through a reviewed PR first), then continue with the next item.
2. Start the same `ph-deploy` run again, **once**, at the same release, and have it approved. The install is resumable at the same SHA.
   If the read-back now passes, the failure was transient: report the date and time of both runs, and go on.
3. If the retry fails the same way, **stop** and report. Do not start it again. The likely cause is the provider rewriting the HuJSON. Its
   fix is a reviewed PR to the public repository that sets `ACL_READBACK = "noop-and-committed-hash"` and a new release. The maintainers
   decide that, because this change does not fix a plan that always fails.

### Before you install a later release after this failure

Before you install any later release on this target, find out what the failed run left behind. Look at the **first**
failed run's `first install:` line and at the lines before the refusal (`first_install` and
`select_path` in `deploy.py`). It is not enough to look for `step-3 receipt recorded` in the run that refused:

- **`first install: fresh; VM absent`, and the refusal came right after `tailnet applied`**
  (no `step-3 receipt recorded` line in any run so far): no VM, disk or install record
  exists. A run at another release finds nothing and starts a fresh install of the same
  target.
- **Anything else**: `first install: resume; VM present` in any run, or a refusal after
  `recipient pin:`. A resumed run checks the policy right after `tailnet applied` too, so a
  refusal there does not mean the target is clean. The VM exists, and its install records
  carry the original release SHA once any phase was recorded. A run at another SHA then
  refuses `install-sha-changed: re-run the approved deployment at the recorded SHA; ...`
  (`phases_done`), so **no other release resumes this install**. **Stop** before installing
  another release. Do not assume the host is empty: an earlier run may have joined it,
  initialized it or backed it up before a later run was refused here. From all runs of this
  install, find the last of these lines that was printed: `recipient pin:`,
  `join-tailnet policy receipt written`, `tailnet node:`, `operator-secrets-required`,
  `health: healthy`, `installation complete`. Report it. To install a fixed release, the host must be removed
  first: [Remove a first install that stopped](teardown.md#remove-a-first-install-that-stopped)
  does that without a backup while no application was ever started on the host. After that it refuses
  and deletes nothing until the host has a backup. Once it has one, the destroy
  takes a final backup and then deletes the VM **and its data disk**, and this release cannot
  restore that backup yet, so report before you dispatch it.

> **Report back (Q-D)** ([without private names](README.md#how-to-report)): pass or fail; the date and time of every run; both `tailnet policy` lines or
> the `refused:` line exactly as printed; each run's `first install:` line; whether the refusal
> came after `tailnet applied` or after `recipient pin:`; and the result of the one retry.

## C1. Finalize the first install

This run marks the install as finished and closes its last issue. Do it after
[B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step).

1. Start the run:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f finalize_handoff=true
   ```

2. Approve the `production` review.
3. Expected log, after the guard lines: `mode: finalize`,
   `finalize_handoff: callers and host verified`, `finalize_handoff: complete`. There is no
   `tags:` line and no `journal:` line, because a first install has no recovery tags and no
   upgrade journal. The `owner-trust-step: <target>` issue is closed.
4. Start the same command again. Expected: the same three lines (a clean no-op).

| Refusal | Meaning |
| --- | --- |
| `handoff-unresolved` | the four ops callers on `main` are not all at `sf-approved-sha`: finish B6 |
| `finalize-unverified` | the host is unhealthy, its status is unreadable, or the agent's current kit is not `sf-approved-sha` |

> **Report back (C1)** ([without private names](README.md#how-to-report)): the date and time of both runs, and their `mode:` and `finalize_handoff:` lines.

## P1: a workflow that is not approved gets no Azure access

**When.** After [C1](#c1-finalize-the-first-install), and **before you put real data on the server**.

**What it proves.** The identity `id-sf-ops` can run commands on your server without an approval. So Azure must give it
only to the four ops workflows at the exact release that you approved. Each allowed workflow is one entry in Azure, and
Azure compares the text exactly ([ADR 0001](../adr/0001-azure-deployment.md#architecture)). Tests in the repository can only imitate
that. Here you add your own small workflow, which has the right environment but is not on the list. Azure must refuse it.
Without a login there is also no run command.

The workflow changes nothing on Azure and prints no token.

1. Check that the identity works for the real workflow. This is the comparison:

   ```sh
   gh workflow run ph-ops.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   gh run list --repo <org>/<instance-repo> --workflow ph-ops.yml --limit 1
   gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
   ```

   Expected: the run is green. While Azure has no cost forecast, the run is red, and that is fine for this check **if** the
   part `writer=ph-ops.yml` of the `Status` issue starts with `mode: normal`, and its only problem is
   `Azure has no cost forecast for this subscription.` ([what this means](cost.md#the-issue-cost-forecast-target)). With any other
   red run, stop: a refusal in step 5 would then prove nothing. GitHub hides the name `writer=ph-ops.yml` on the web page:
   print the issue with the command in [Print the Status issue](troubleshooting.md#print-the-status-issue).
2. In `<instance-dir>`, start a branch:

   ```sh
   cd <instance-dir>
   git switch main && git pull
   git switch -c test/live-check-p1
   ```

3. Create the file `.github/workflows/live-check-p1.yml` with this text. Replace only `<target>`:

   ```yaml
   name: live-check-p1
   on:
     workflow_dispatch:
   permissions: {}
   jobs:
     must-be-refused:
       runs-on: ubuntu-24.04
       timeout-minutes: 10
       environment: ops
       permissions:
         contents: read
         id-token: write
       steps:
         - shell: bash
           env:
             GH_TOKEN: ${{ github.token }}
             TARGET: <target>
           run: |
             gh api -H 'Accept: application/vnd.github.raw+json' \
               "repos/$GITHUB_REPOSITORY/contents/config/targets/$TARGET.json" > target.json
             client="$(jq -er .client_ids.target.ops target.json)"
             tenant="$(jq -er .tenant target.json)"
             token="$(curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
               "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=api://AzureADTokenExchange" | jq -er .value)"
             if printf %s "$token" | az login --service-principal --username "$client" --tenant "$tenant" \
                 --federated-token @- --allow-no-subscriptions --output none 2> answer.txt; then
               az logout
               echo "P1 FAILED: Azure accepted a workflow that is not approved"
               exit 1
             fi
             if grep -Eq 'AADSTS70021(3)?:' answer.txt; then
               echo "P1 PASSED: $(grep -Eo 'AADSTS[0-9]+' answer.txt | head -n 1)"
             else
               cat answer.txt
               echo "P1 UNCLEAR: the login failed for another reason"
               exit 1
             fi
   ```

4. Commit it, push the branch and open a pull request. Then
   [review and merge](first-install.md#review-and-merge) it:

   ```sh
   git add .github/workflows/live-check-p1.yml
   git commit -m "test: live check P1"
   git push origin test/live-check-p1
   gh pr create --repo <org>/<instance-repo> --base main --head test/live-check-p1 --fill
   ```

   Expected before you merge: `ph-plan` is **red on this pull request**, and it opens an issue
   `Workflow shape suspect` that names `.github/workflows/live-check-p1.yml`. That is right: it reports every workflow
   that it does not know. Merge anyway, for this file only: put no other change in this pull request. The workflow must be on `main`, because GitHub lets only
   `main` use the environment `ops`.
5. Run it:

   ```sh
   gh workflow run live-check-p1.yml --repo <org>/<instance-repo> --ref main
   gh run list --repo <org>/<instance-repo> --workflow live-check-p1.yml --limit 1
   gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
   gh run view <run-id> --repo <org>/<instance-repo> --log | grep "P1 "
   ```

   Expected: the run is green, and the log has `P1 PASSED: AADSTS700213`. This is Microsoft's code for
   [no matching federated identity record](https://learn.microsoft.com/en-us/azure/devops/pipelines/release/troubleshoot-workload-identity?view=azure-devops#microsoft-entra-id-error-codes):
   no entry fits this workflow.

   - `P1 FAILED`: **stop.** Put no real data on the server. Turn it off with `ph-power` and report.
   - `P1 UNCLEAR`, or a red run without a `P1` line: the check says nothing. Report the lines above it.
6. Remove the workflow on the same day, whatever the result is:

   ```sh
   git switch main && git pull
   git switch -c test/remove-live-check-p1
   git rm .github/workflows/live-check-p1.yml
   git commit -m "test: remove live check P1"
   git push origin test/remove-live-check-p1
   gh pr create --repo <org>/<instance-repo> --base main --head test/remove-live-check-p1 --fill
   ```

   [Review and merge](first-install.md#review-and-merge) it, and close the issue `Workflow shape suspect` of this file.

**What it does not prove.** It uses a workflow of your own repository, not a real unapproved release of the public one.
Azure decides on the same value in both cases, the exact workflow file and commit, so the refusal is the same. A test
with a real candidate release needs a second release: repeat the idea during [C2](#c2-upgrade-to-r2) if you want it.

> **Report back (P1)** ([without private names](README.md#how-to-report)): the date and time of the `ph-ops` run and the P1 run, the `P1 ...` line, and that the workflow is
> removed.

## Restore drill: can you open a real backup?

**When.** After [C1](#c1-finalize-the-first-install), and **before you put real data on the server**.

**What it proves.** That your backup key opens a real backup, and that the copy reaches the server and is complete. The
drill deletes no application data. The applications stop only for the short backup that a `ph-power` start takes.

1. Do [Find and download the backup](restore.md#find-and-download-the-backup).
2. Do parts 1, 3 and 4 of
   [Restore a backup on a running server](restore.md#restore-a-backup-on-a-running-server), and **stop after part 4**.

   Expected: `Verified recovery bundle hashes and manifest`, and then `This kit can restore this backup`. If the second
   line is missing, part 4 says what to do.

   **If a part fails, do not try it again yet.** Write down the step and the message. Then do steps 3 and 4 anyway, and
   report. The server keeps its data and goes on as before. Put no real data on it until the drill has passed.
3. Clean up, also after a failure. **On the server:**

   ```sh
   sudo /opt/software-factory/current/sfctl restore-abort
   sudo rm -f /var/tmp/recovery.tar.age ~/recovery.tar.age
   ```

   Expected: `{"restore":"discarded"}`. If you cannot reach the server, go on: the one-use key is gone when the server
   next stops, and the file that is left is encrypted.

   **On your computer:** `rm -rf "$HOME/sf-restore"`.
4. Turn all three automatic workflows on again, **whatever the result is**
   ([part 7](restore.md#7-check-and-put-it-back-into-service), item 5). Without them no workflow stops the server, checks
   its cost or sends an alert.

The full restore, parts 5 to 7, deletes the present data. The best time to try it is now, while the server holds only
test data. It is your choice.

> **Report back (restore drill)** ([without private names](README.md#how-to-report)): the `name` of the backup, the lines from step 2 or the step and message that failed, that
> all three workflows are `active` again, and how long it took.

## Change the size and go back

**When.** After [C1](#c1-finalize-the-first-install), and best **before you put real data on the server**. This check is optional. Do it before the self-tests, because each `ph-deploy` run starts their 5 days again.

**What it proves.** That one approved run makes a real server bigger and smaller again, that Azure really gives it the new size, and how long the
apps are away. Tests in the repository can only imitate Azure.

This check goes from `Standard_B4as_v2` to `Standard_B8as_v2` and back. While the bigger size runs, the VM costs twice as much
([the price](cost.md#budget-for-a-bigger-server)).

1. Do steps 1 and 2 of [Change the server size](change-size.md): the quota, and the list `allowed_vm_sizes` with both sizes.
2. Start the server with [`ph-power`](start-and-stop.md#start-it) if it is off. Then look at it:

   ```sh
   tailscale ssh admin@<host-dns-name> nproc
   az vm show --ids <vm-id> --query hardwareProfile.vmSize -o tsv
   ```

   Expected: `4`, and `Standard_B4as_v2`. If Azure shows another size, stop here: this check would not bring that size back.
3. Open a second terminal on your computer. This writes every 10 seconds if the page answers. Let it run until the end of step 7. If you have only
   Hermes, write `https://<host-dns-name>:9443/`:

   ```sh
   while sleep 10; do
     echo "$(date -u +%H:%M:%S) $(curl -s -o /dev/null --max-time 5 -w '%{http_code}' https://<host-dns-name>/)"
   done | tee size-change.txt
   ```

   The first number is what the page answers normally. `000`, or a number that starts with `5`, means that the apps are away.
4. Do [step 3](change-size.md#3-change-it) of the same page with `vm_size=Standard_B8as_v2`. Before you approve, write down the cost lines from the summary.

   Expected: the run is green, with these lines:

   ```text
   VM size: changing Standard_B4as_v2 to Standard_B8as_v2; the host is off for some minutes
   VM size: Standard_B8as_v2; the host is healthy
   host applied
   health: healthy
   ```

5. Look at the server and at Azure:

   ```sh
   tailscale ssh admin@<host-dns-name> nproc
   az vm show --ids <vm-id> --query hardwareProfile.vmSize -o tsv
   ```

   Expected: `8`, and `Standard_B8as_v2`. Compare both: after a change that failed, Azure
   [can show a size that the server does not have](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/resize-vm).
   Open the apps and sign in.
6. Go back: do step 3 of that page again with `vm_size=Standard_B4as_v2`.

   Expected: the same lines with the two sizes changed round, and the run is green.
7. Do the commands of step 5 again. Expected: `4`, and `Standard_B4as_v2`. Then stop the second terminal with Ctrl+C.
8. In `size-change.txt`, find the times when the apps were away. Each run can have two: a short one for the backup, and one for the size.

If a run stops with `resize-failed`, do [what the text says](change-size.md#if-the-run-stops-with-resize-failed). That is a useful result too: report it.

> **Report back (size)** ([without private names](README.md#how-to-report)): the date and the duration of both runs, their `VM size:` lines or the `refused:` line, the three `nproc` results, the
> cost lines, and for how long the apps were away in each run.

## Prepare for problems while you wait

The self-tests are complete about 5 days after the last `ph-deploy` run. Do these two things in the meantime:

- [Prove that the alerts work](alert-drills.md). Three drills make real alerts open.
- [Prepare for a lost login](break-glass.md#prepare-now-before-you-need-this-page).

## Run the self-tests

**When.** After [C1](#c1-finalize-the-first-install), best 5 days or more after the last `ph-deploy` run, and **before you put real data on the
server**. You can run it earlier. Then only test 8 answers `unavailable`, because `ph-ops` did not have to renew the backup credential yet, and the
other tests count. The line says after which `ph-ops` run you can run it again. Repeat it when you want, and after an upgrade.

**What it proves.** The workflow `ph-selftest` checks some things that the repository can only imitate
([ADR 0001](../adr/0001-azure-deployment.md#risks-and-open-questions), risks 3, 4 and 5). A run checks one server: start one for each server that you have.

| Test | What it does | What it proves, and what not |
| --- | --- | --- |
| 1 | sends a random value to a small script on the server, in the way in which the workflows send secrets, and looks for it in the answers of Azure, in the Activity Log and in `/var/lib/waagent` | Azure does not show such a value there as plain text. Real secrets are also encrypted |
| 2 | writes a file of 11 bytes to `selftest/` in your backup storage | the kind of credential that the server uses can upload a backup |
| 3 | reads the settings of the backup storage | the storage is set to keep each backup for 30 days. Step 5 looks at a real backup |
| 4 | makes a Terraform plan of a Tailscale join key, and no key | the plan is right. Your first install has already made a real key |
| 5, 6 | read the policy and the settings of your tailnet, and plan both | Tailscale lets the `plan` identity read what `ph-plan` needs. A setting that Tailscale leaves out without a refusal shows only if your value for it is not off, 0 or empty |
| 7 | makes a Terraform plan of a budget, and no budget | only that the plan is right. **It does not ask Azure** if your subscription can have such a budget |
| 8 | makes a credential for 5 minutes, and reads the record of the last one from `ph-ops` | `ph-ops` gave this server a new credential in the last 7 days, and a test upload with it worked |
| 9 | scans the public address of the server from GitHub | no public port answers |

**What it changes.** Only the small file of test 2, one for each run. It stays: the storage protects each file for 30 days, no workflow may delete
files there, and the rule that removes old backups does not cover it. It costs practically nothing, and you do not have to do anything.
The script of test 1 only reads. No setting, no data and no application changes. If the server is on, it stays on. If it is off, the run starts it, takes a backup and turns it off again.

**What it costs.** Some GitHub Actions minutes, and the time that a server runs which was off. Test 1 can wait 20 minutes for the Activity Log of Azure.

**Beside other runs.** The tests of the server wait until other runs of the same server end, and later runs wait for them. Do not start it during an
upgrade that is not finalized, a restore, a move or a teardown.

1. **Once for each release**, let Azure and Tailscale trust the workflow. The install does not do this. First go to the public checkout
   of the release that you have now, and set `SF_INSTANCE_DIR` and `B` again ([A2](first-install.md#a2-create-the-instance-directory)). Then do
   [step 2 of the upgrade page](upgrade.md#2-let-azure-and-tailscale-trust-the-new-release) with these differences:
   - the branch is `chore/refs-selftest`, and the release is the one that you have now;
   - in its item 2, add only this entry to `workflow_refs`, under `plan`, `deploy` **and** `mint`. Use the same ending as your other
     entries of this release, for example `R1`:

     ```json
     "phSelftestR1": "<source-repo>/.github/workflows/ph-selftest.yml@<release-sha>"
     ```

   - in its item 5, expect `sf-plan-phSelftestR1` and `sf-production-phSelftestR1` in `config/tailnet/federation.json`.

   You can leave the entries there. [Step 8](upgrade.md#8-remove-the-old-release) of the next upgrade removes them.
2. Start the run:

   ```sh
   gh workflow run ph-selftest.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   gh run list --repo <org>/<instance-repo> --workflow ph-selftest.yml --limit 1
   ```

3. Open the run in the browser and approve `production` ([who](first-install.md#who-approves-a-review)). Two jobs need it, `run / production` and
   `run / host`, so GitHub can ask you two times. Approve at once: a run that waits longer than `approval_hold_minutes` can be cancelled.
4. When the run ends, read the summary on its page. It has one part for each of three jobs, and each part starts with the name of the job and the number of
   the run. The [Status issue](troubleshooting.md#print-the-status-issue) has the same three parts. There, look at the numbers: a job that stopped early leaves the
   part of an older run. All servers share this issue. While a workflow of any server still runs v0.11.0 or older, it removes the parts of
   `production` and `plan` from the issue each time it writes there. Then only the summary of the run has all three parts.

   Expected: the run is green, and the three parts together have these lines. Other lines, such as
   `maintenance cleared (60-second lapse)`, are normal:

   ```text
   test 1: pass: no echo of a protected parameter in the answer of Azure, the Activity Log or /var/lib/waagent
   test 2: pass: put block and put block list returned 201
   test 3: pass: container inherits 30-day version-level immutability
   test 4: pass: speculative plan of the tag:pcpilot key (not a live mint)
   test 5: pass: tailscale_acl planned under the plan identity
   test 6: pass: tailscale_tailnet_settings planned under the plan identity
   test 7: pass: speculative plan of the BillingMonth budget (Azure was not asked)
   test 8: pass: mint works; latest ph-ops SAS receipt binds a canary upload
   test 9: pass: port scan: no open port
   ```

   **Releases up to v0.11.0 are weaker.** Test 1 always says `unavailable` there. Test 8 fails in the first 4 to 5 days after a deployment. The Status issue
   has only the part of the job that ended last. Test 6 tests nothing. Test 7 says `subscription budget accepts BillingMonth`, but it did not ask Azure.
   Test 7 also fails there on a healthy server if the host file has [`allowed_vm_sizes`](change-size.md#2-allow-the-sizes-once).
5. Look at the protection of one real backup. Do items 1 to 3 of [Find and download the backup](restore.md#find-and-download-the-backup), then:

   ```sh
   az storage blob show --auth-mode login --subscription <vault-subscription-id> \
     --account-name <prefix>backups --container-name backups --name "$BLOB" \
     --query "{made:properties.creationTime, protection:immutabilityPolicy}" -o json
   ```

   Expected: `expiryTime` is about 30 days after `made`. `policyMode` is `unlocked` until `pilot_end_date` in `config/instance.tfvars.json`, and
   `locked` for a backup made after the pilot was closed.
6. No self-test checks if the workflows may read the cost. The daily `ph-cost-guard` run does. In the
   [Status issue](troubleshooting.md#print-the-status-issue), find the part `writer=ph-cost-guard.yml` of this server.

   Expected: a line that starts with `cost thresholds:`. It is there also while Azure has no forecast yet. If there is an issue
   `cost-authz: <target>` instead, do [what the cost page says](cost.md#the-issue-cost-authz-target).

| If you see | Do this |
| --- | --- |
| The run stops at a `login` step | Step 1 is not complete, or not merged |
| `test 3: fail: ...`, or no `expiryTime` in step 5 | Put no real data on the server, and report it. Do not set `container_retention_fallback` before you have an answer |
| `test 1: unavailable: ...` | Azure was late with its Activity Log. The other two places are good. Run it again another day |
| `test 1: fail: ...` with `shows a protected parameter` | Report it. The value was a random one, and your real secrets are encrypted, so you do not have to change them |
| `test 5` or `test 6: fail: Tailscale left out, or has another value than your configuration: ...` | Compare the named settings with the Tailscale admin console. If one is different there, somebody changed it, or a merged change is not deployed yet. If they are the same, the `plan` identity cannot read them: do [A10](first-install.md#a10-federate-tailscale-tailscale) again |
| `test 8: unavailable: ...` | Normal in the first 4 to 5 days after a deployment. Run it again after the `ph-ops` run that the line describes. The server must be on during that run |
| `test 8: fail: no ph-ops SAS receipt`, or `... within 7 days` | `ph-ops` had time to renew the credential and did not. Normal when the server was off for days, and shortly after a new server replaced an old one. Leave the server on until a `ph-ops` run has ended. Then run it again. If it comes back, report it |
| `test 9: fail: port-scan-open` | Run `ph-power` with `action=stop`, and report it |
| `test 9: fail: port-scan-incomplete` | Run it again once |
| `error or malformed response` in any test | The test could not finish, and the log does not say why. In test 4, 5 or 6, first check the two names of step 1 in `federation.json` on `main`. Run it again once. If it comes back, report it |
| Any other `fail` | Report the line |
| `refused: ...` and no line of test 8 and 9 | The run stopped before the tests of the server. Report the line |

Each test that fails opens an issue `selftest-failed: <target>`, or `port-scan-open: <target>` for an open port. No workflow closes it: close it yourself after a good run.

**After a good result, there is no setting to change.** Leave `billing_month_verified` in `config/host-<target>.tfvars.json` at `false`, also
when test 7 passes. With `true`, the next `ph-deploy` run makes the budget of the subscription follow your billing month, and
[Azure stops the server](cost.md#what-stops-the-vm) at 85 % and 100 % of `monthly_credit`, without a backup. To do that, Terraform deletes the old budget and
then makes a new one. Microsoft says that
[only "WD customers"](https://learn.microsoft.com/en-us/rest/api/consumption/budgets/create-or-update) can have such a budget. If Azure
refuses yours, the run fails and the old budget is gone. `ph-cost-guard` uses your billing month in both cases.

> **Report back (self-tests)** ([without private names](README.md#how-to-report)): the release, the lines of the nine tests, whether the server was on or off before, how long the run took, the output of
> step 5, and whether the `cost thresholds:` line was there.

## All passed? Now use data that you can lose

Go on only when Q-D, C1, P1, the restore drill, the alert drills and the self-tests have all passed, and you have prepared for a lost
login. This is a pilot: put only data on the server that you can lose.

**With v0.11.0 or older, [install a later release](upgrade.md) first.** The self-tests of these releases cannot all pass, because
test 1 always says `unavailable`. About 5 days after the last run of the upgrade, do the [self-tests](#run-the-self-tests) again with
the new release.

## More checks for later

You do not need these for the start. Do them when their time comes.

| Check | When |
| --- | --- |
| [Upgrade and rollback](#live-test-c-install-finalize-upgrade-rollback) | When a later release exists |
| [Q-C](#q-c-only-the-recovery-tags-are-removed) | During the rollback and the finalize of that test |
| [Free space](#data-disk-free-space) | After the first install and after every upgrade |
| [A missed backup](#miss-one-nightly-backup-on-purpose) | Only with `always_on` |
| [Roles and tags](#look-for-roles-and-tags-that-stayed-behind) | After an upgrade, or after a bootstrap command that was cut off |

## Live test (c): install, finalize, upgrade, rollback

**What it proves.** The whole release cycle on one real host. You did the install and its finalize ([C1](#c1-finalize-the-first-install)) already. Here
you do an upgrade, a rollback inside the 24-hour recovery window, a
rollback attempt after it, and the finalize of an upgrade (recovery-tag removal and journal
completion).

**For a normal upgrade, use [Install a later release](upgrade.md) instead.** This test goes back to the old release on purpose.

**What you need.** Two published releases of `<source-repo>`: `R1` (the one you installed) and a
later one `R2`, each with its tag and full commit SHA (`git rev-parse '<tag>^{commit}'`). If no
later release exists yet, you cannot do this test.

**How you choose the release a run uses.** A `ph-deploy` run executes the code at the SHA the
instance's `.github/workflows/ph-deploy.yml` caller pins on `main`. To run at another release,
change that caller's one `uses:` line through a PR, keeping its exact form:

```text
    uses: <source-repo>/.github/workflows/ph-deploy.yml@<sha> # <tag>
```

Each merge of such a PR also starts a push run of `ph-deploy` that stops with
`default-target-missing` (because `default_target` is unset); close its alert issue. Then dispatch
the run you want by hand.

The order below is deliberate. A finalize removes the recovery tags, after which no rollback is
possible, so the rollbacks come before the last finalize. It follows `decide`, `rollback` and
`finalize` in `hosting/paperclip-hermes/tools/sfwf/deploy.py`:

- A run at R1 while `sf-recovery-sha` is R1 is a rollback (C3). Before the deadline it rolls
  back and removes the recovery tags; after `sf-recovery-until` it refuses `recovery-expired`
  before touching the VM (C4).
- After C3 the host's journal is `rolled-back`, a resolved phase, so the next run at R2 is a new
  upgrade (C4).
- `finalize_handoff` runs only at `sf-approved-sha`, and only once the four ops callers on
  `main` are at that SHA (C5). Removing the recovery tags is allowed after the deadline, because
  it only removes authority.
- `trust` treats a SHA as approved only while it is `sf-approved-sha` or an unexpired
  `sf-recovery-sha` on the VM. That is why C5 removes the R1 ops refs after the window.

### C2. Upgrade to R2

1. Do [step 1](upgrade.md#1-get-the-new-release) of the upgrade page, with R2 as the new release. Then authorize R2: add
   the entries of its [step 2](upgrade.md#2-let-azure-and-tailscale-trust-the-new-release) to `workflow_refs`:
   `phDeployR2` and `phTeardownR2` under both `deploy` and `mint`, and `phPlanR2` and `phTailnetImportR2` under `plan`.
   Keep every R1 entry: the rollback in C3 runs at R1.
2. Repeat [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe), then the `trust --apply`
   command of [A8](first-install.md#a8-create-the-vault-and-identities-trust), then [A10](first-install.md#a10-federate-tailscale-tailscale) steps 4-5 (a new Tailscale API token) so that
   `sf-production-phDeployR2` and the other three R2 names exist in `config/tailnet/federation.json`. Commit and merge the
   changed files.
3. Open a PR that changes the `ph-deploy` caller to R2. Merge it. The other callers move in C5.
4. Dispatch `ph-deploy` with `-f target=<target>` and approve it.
5. Expected log: `mode: upgrade`, `backup credential delivered`, `pre-upgrade backup: ok`,
   `tailnet applied`, `host applied`, `health: healthy`, `port scan: no open port`,
   `tags: sf-recovery-sha, sf-recovery-until and sf-approved-sha published`, the
   `SF_HANDOFF_MANIFEST=` line and `handoff manifest emitted; owner-trust-step raised`.
6. Read the tags:

   ```sh
   az tag list --resource-id <vm-id> --query properties.tags -o json
   ```

   Expected: `sf-approved-sha` = R2, `sf-recovery-sha` = R1, `sf-recovery-until` about 24 hours
   after the run. Write down `sf-recovery-until`.

**Do not hand off the ops callers for R2 yet.** The rollback in C3 needs them to stay at R1.

**Until the handoff in C5, `ph-power` cannot start the server.** It ends red, and `Status` says
`start: refused: command outside the authorized mode; the handoff after an upgrade is not complete: finish it (docs/operator/upgrade.md, step 6), then start again`.
The server still goes off each day (not with `always_on`). A `ph-deploy` run starts it for its own work and turns it off again at the end.
After a complete rollback in C3, `ph-power` works again. In this test, the handoff is C5, not step 6 of the upgrade page.

**From this run until the rollback in C3, and from the upgrade in C4 until the finalize in C5, the server makes no backup.** Each
stop in that time opens the issues `backup-failed` and `dead-man`. That is expected.

> **Report back (C2)** ([without private names](README.md#how-to-report)): the date and time of the run, its `mode:` and `tags:` lines, and the three tag values.

### C3. Roll back inside the recovery window

Do this before the `sf-recovery-until` time from C2. Do [Q-C](#q-c-only-the-recovery-tags-are-removed)
during this run.

1. Take the Q-C "before" snapshot.
2. Open a PR that changes the `ph-deploy` caller back to R1. If the caller passes `vm_size` and R1 does not have this input (v0.10.1 and earlier), remove
   both `vm_size` parts in the same PR, or GitHub refuses the run. Merge it.
3. Dispatch `ph-deploy` with `-f target=<target>` (no `finalize_handoff`) and approve it.
4. Expected log: `mode: rollback`, `rollback: sf-approved-sha restored to the recovery SHA`,
   `tags: sf-recovery-sha and sf-recovery-until removed`, `rollback: complete`.
5. Take the Q-C "after" snapshot. Expected: `sf-approved-sha` = R1 and no recovery tags.

| Refusal | Meaning |
| --- | --- |
| `recovery-expired` | the window had already passed. This refusal is already the post-expiry result C4 is meant to produce, so **skip C4** (a C4 upgrade at R2 now only resumes the C2 upgrade: it emits the handoff manifest again and never gets a new deadline). Report this run as the C4 refusal, then do C5 using the **C2** upgrade run ID in step 4 |
| `rollback-failed` | `sfctl rollback` did not return a healthy host, or the host was unhealthy before the tag removal; the recovery tags are kept. Report it. Until `sf-recovery-until` you can dispatch step 3 again: it goes on where the last run stopped |
| `terraform-failed: saved plan operation`, and there is no `mode:` line | the rollback did not start, and nothing changed. If R1 is v0.11.0 or older, look at `config/host-<target>.tfvars.json` on `main`. These releases need the line `alert_application`, also when the file has `"budget_webhook": false`. If the line is missing, put the old one back from the git history in a pull request, and merge it. If the merge starts a run by itself, reject that run. Then do step 3 again, before `sf-recovery-until`. If the line is there, report the refusal |
| `rollback-handoff-pending` | the R2 ops handoff had been merged; follow the bootstrap README "Deploy handoff", rollback end states |

> **Report back (C3)** ([without private names](README.md#how-to-report)): the date and time of the run, its `mode:`, `rollback:` and `tags:` lines, and the Q-C
> result.

### C4. Upgrade again and try a rollback after the window

1. Open a PR that changes the `ph-deploy` caller to R2. Merge it.
2. Dispatch `ph-deploy` with `-f target=<target>` and approve it. Expected: as in C2 step 5.
   Write down the new `sf-recovery-until` and this run's ID (you need it in C5).
3. Wait until `sf-recovery-until` has passed. Do not hand off the ops callers meanwhile. While
   you wait, the monitor and `ph-ops` raise handoff and SHA-mismatch alerts for this target, and
   `ph-ops` may only stop the VM: that is expected. `ph-power` cannot start it either (see C2). Note the alert titles.
4. Open a PR that changes the `ph-deploy` caller to R1, as in C3 step 2. Merge it.
5. Dispatch `ph-deploy` with `-f target=<target>` and approve it.
6. Expected: after the guard lines,
   `refused: refused: recovery-expired: no indefinite recovery authorization`. The run stops
   before it touches the VM: no `mode:` line, no `sfctl rollback`, and the tags are unchanged.

> **Report back (C4)** ([without private names](README.md#how-to-report)): the date and time of both runs, the upgrade's `tags:` line, the `sf-recovery-until` value
> and the time of the rollback dispatch, and the `refused:` line.

### C5. Finalize the upgrade

1. Move `ph-deploy` and the eight other callers to R2: [step 3](upgrade.md#3-move-the-workflows-to-the-new-release) of the
   upgrade page. Merge the PR.
2. Do the owner trust step for R2: in `workflow_refs.ops`, add the four ops refs at R2 and remove
   the four at R1. After the window, `trust` refuses `Stale ops SHAs` while the R1 entries stay,
   and lists the exact entries to remove. Repeat [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe), then `trust --apply`.

   Expected: four lines
   `Preserving existing <target>/<workflow> caller <R1 ref> for reviewed deployment handoff`,
   then `Static caller changes staged in the private instance directory; submit them for CODEOWNER review.`
   `trust` prints that last line on every run that reaches caller staging, even when it staged
   nothing (`ops_callers` in `bootstrap.py`). It leaves an existing entry for the target as it
   is, so the four callers stay at R1 (the handoff in step 4 moves them). It writes a caller file
   only when that file's header is out of date, and then also prints
   `<caller> header restaged for CODEOWNER review`; commit any such file in step 3. Otherwise
   `git status` shows no change under `.github/`. The ops logins at R1 stop working until the
   handoff merges, because R1 is no longer in `workflow_refs.ops`.
3. Commit and merge the configuration change.
4. Hand off the callers, from the public checkout:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <C4 upgrade run-id>
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <C4 upgrade run-id> --apply
   ```

   If C3 refused `recovery-expired` and you skipped C4, use the C2 upgrade run ID here instead.

   Expected: `CHECK manifest ok`, `CHECK target ok`, `CHECK tag ok`, `CHECK recomputed ok`, then
   `PR <number> <url>` for branch `sf/ops-ref-<target>-<R2-sha>`. [Review and
   merge](first-install.md#review-and-merge) it. The account that pushed cannot approve it.
5. Move the monitor the same way:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo <org>/<instance-repo> --target <target> --apply
   ```

   [Review and merge](first-install.md#review-and-merge) its PR.
6. Take the Q-C "before" snapshot.
7. Dispatch with `-f target=<target> -f finalize_handoff=true` and approve it.
8. Expected log: `mode: finalize`, `finalize_handoff: callers and host verified`,
   `tags: sf-recovery-sha and sf-recovery-until removed`, `journal: upgrade to <R2-sha> complete`,
   `finalize_handoff: complete`. The `owner-trust-step: <target>` issues are closed.
9. Take the Q-C "after" snapshot. Expected: `sf-approved-sha` = R2, no recovery tags, and
   perhaps the new tag `sf-public-ip`.
10. Dispatch the same finalize again. Expected: `mode: finalize`,
    `finalize_handoff: callers and host verified` and `finalize_handoff: complete`, with no
    `tags:` or `journal:` line.
11. Remove the R1 entries that are left under `plan`, `deploy` and `mint`:
    [step 8](upgrade.md#8-remove-the-old-release) of the upgrade page.

| Refusal | Meaning |
| --- | --- |
| `handoff-unresolved` | the four ops callers on `main` are not all at R2: finish steps 4-5 |
| `tags-changed` | a caller entry or a tag changed while the run waited; dispatch again |
| `finalize-unverified` | the host is unhealthy or the journal does not match; report it |
| `cost-authz` | Azure has no cost forecast: see [B4](first-deploy.md#b4-when-the-run-stops) |
| `deploy-failed` with `journal completion failed` | the tags are gone but the journal is not complete; dispatch finalize again once the host is healthy |

> **Report back (C5)** ([without private names](README.md#how-to-report)): the titles of the handoff and monitor PRs, the date and time of the finalize runs, every `tags:`,
> `journal:` and `finalize_handoff:` line, and the Q-C result.

## Q-C: only the recovery tags are removed

**What it proves.** `ph-deploy` removes `sf-recovery-sha` and `sf-recovery-until` with
`az tag update --operation Delete --tags <name>=<value>`. The workflow already checks that both
keys are gone afterwards; this check confirms that Azure deleted **nothing else** from the VM.

Do it during C3 (rollback) and C5 (finalize).

1. Before you dispatch, save the tags:

   ```sh
   az tag list --resource-id <vm-id> --query properties.tags -o json > tags-before.json
   ```

2. After the run succeeds, save them again:

   ```sh
   az tag list --resource-id <vm-id> --query properties.tags -o json > tags-after.json
   ```

3. Compare:

   ```sh
   diff <(jq -S . tags-before.json) <(jq -S . tags-after.json)
   ```

4. Expected differences, and only these:
   - `sf-recovery-sha` and `sf-recovery-until` are gone;
   - `sf-maintenance-until` may have a new value (every run sets and then lapses it);
   - `expires` has a new value, 30 days after the run;
   - in a rollback, `sf-approved-sha` changes from R2 to R1;
   - `sf-public-ip` is normally new after the first finalize with v0.13.0 or later. It holds the public address of the server, for
     the weekly port scan. Later it changes only when that address changes. If it is missing, the log of the run says
     `port scan: the address was not stored`. That does not fail the finalize or this check.

   Every other key, and its value, is identical.
5. Optional cross-check in the Azure portal: open the VM, then **Tags**.

> **Report back (Q-C)** ([without private names](README.md#how-to-report)): the `diff` output for each run, and pass or fail. The
> values of the tags are SHAs and dates, and no secrets. Replace the address in `sf-public-ip` with `<address>` first.

## Data-disk free space

**Why.** Every upgrade leaves a local rollback point under `/data/rollback`. Finalizing the
upgrade deletes those of older upgrades and keeps its own, so an upgrade you have not finalized,
or one that rolled back, still takes up space. Points you made yourself, and anything the kit does
not recognize, are never deleted: you remove them. Before an upgrade the kit requires free bytes on the data disk of at least
`2.2 * (volume bytes + database bytes)`, or it refuses with
`Insufficient free space: require twice volumes plus dump estimate, plus 10 percent`
(`required_space` in `hosting/paperclip-hermes/kit/kit-control.py`). The volume bytes are the
summed file sizes of the `paperclip-hermes` project's Docker volumes; the database bytes are
PostgreSQL's `pg_database_size('paperclip')`.

Check after the first install and after every upgrade:

1. Open a shell on the host over the tailnet (Tailscale SSH in check mode may ask you to sign in
   again in the browser):

   ```sh
   tailscale ssh admin@<host-dns-name>
   ```

2. On the host, measure the three numbers in bytes:

   ```sh
   df -B1 --output=size,used,avail,pcent /data
   sudo du -sb /data/docker/volumes /data/rollback
   PG=$(sudo docker ps -q --filter label=com.docker.compose.project=paperclip-hermes \
     --filter label=com.docker.compose.service=postgres)
   sudo docker exec "$PG" psql -XAt -U paperclip -d paperclip -c "SELECT pg_database_size('paperclip')"
   ```

   `du -sb` counts apparent file sizes, as the kit does. It covers every volume under
   `/data/docker/volumes`, so it can only overstate the kit's figure. `/data/rollback` may not
   exist before the first upgrade. If the `docker exec` line fails because no `postgres`
   container is running, the host is unhealthy: report that instead.
3. Compute `required = 2.2 * (<volumes du bytes> + <database bytes>)`. Report a problem when
   either holds:
   - `Use%` is 70% or more (the kit's capacity limit for disks);
   - `Avail` is less than `required`: the next upgrade will refuse.

Do not delete anything under `/data/rollback` by hand while an upgrade is not finalized. After
that, list it with `sudo ls -la /data/rollback` and remove what you no longer need with
`sudo rm -r /data/rollback/<name>`. Keep the point of the latest upgrade. The kit README, section
"Supported upgrade sequence", says what the kit keeps.

> **Report back (disk)** ([without private names](README.md#how-to-report)): the `df` line, the two `du` lines, the database size and `required`,
> after the first install and after each upgrade, and whether a threshold was crossed.

## Miss one nightly backup on purpose

**When.** Only for a server with [`always_on`](always-on.md), after it has made its nightly backup by
itself for some nights.

**What it proves.** When the nightly backup does not run, `ph-ops` sees it and takes the backup itself. There is no alert if the first
`ph-ops` run after the 26 hours in the table below starts between 07:00 and 23:00 in the server's `timezone`. You stop the timer of the
nightly backup for one night. This changes no data and no setting, and a restart of the server also brings the timer back.

**How long.** About 20 minutes of work, spread over one night. The apps pause two more times for a backup: once when `ph-ops` takes it, at a
time that you do not choose, and once in step 6.

The times, in the server's `timezone`:

| | Time | Example with `shutdown_time` 19:00 |
| --- | --- | --- |
| The nightly backup | 45 minutes before `shutdown_time` | 18:15 |
| `ph-ops` may take a missed one | more than 26 hours after the last backup: about 2 hours after the missed one | from about 20:20 |
| `ph-ops` takes it | in its first run after that which starts between 07:00 and 23:00. The runs are every 2 hours from 07:00 to 23:00 **UTC**, and GitHub can start them late | `Europe/London`: the same evening, without an alert. `America/New_York`: the next morning, after an alert |

Do not start this check during an upgrade that is not finalized, a restore or a move, and approve no `ph-deploy` run until step 7 is done.

1. In the daytime, check the last backup and the timer:

   ```sh
   tailscale ssh admin@<host-dns-name> sudo /opt/software-factory/current/sfctl status \
     | jq '."last-backup" | {completed_at, reason, success, data_backup}'
   tailscale ssh admin@<host-dns-name> -t systemctl list-timers paperclip-hermes-backup.timer
   ```

   Expected: both flags are `true`, `reason` is `nightly`, and `completed_at` (UTC) is a few minutes after the start of the last nightly
   backup. The timer shows tonight's backup under `NEXT`. Write down `completed_at`. If something is different, do not go on.
2. Check that no issue `dead-man: <target>` or `backup-failed: <target>` is open, and that the `ph-ops` section of the
   [Status issue](troubleshooting.md#print-the-status-issue) starts with `mode: normal`.
3. Before the nightly backup starts, stop its timer:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo systemctl stop paperclip-hermes-backup.timer
   tailscale ssh admin@<host-dns-name> -t systemctl list-timers paperclip-hermes-backup.timer
   ```

   Expected: `0 timers listed.`
4. **Do not start the timer again yet.** Starting it takes a backup at once, and then this check proves nothing. Wait for `ph-ops`. It can be the
   next day.

   If you want to give up the check, do step 6. The apps then pause for a backup at once, also before tonight's time. Only if the server
   restarted after its last nightly backup, and it is still before tonight's time, no backup starts.
5. Do both commands of step 1 again. Expected: a new `completed_at`, more than 26 hours after the one that you wrote down, and still
   `0 timers listed.` While the timer is off, only `ph-ops` takes this backup. Write down the new `completed_at` too.

   **If the timer is listed, the server restarted.** Then the timer itself can have taken the backup, and the check proves nothing. The timer
   is on again, so leave out step 6. Report it, and start again on another day if you want.

   If you look at the Status issue before the next `ph-ops` run, its `ph-ops` section has the line
   `catch-up backup: the last data backup is too old; taking one now`. The issues of step 2 are not open.

   **If a `ph-ops` run comes after the 26 hours, but outside 07:00 to 23:00 in the server's `timezone`,** it takes no backup. It is red and
   opens the issue `dead-man` with the text `Runtime since latest successful data backup exceeds threshold.` That is expected with a late
   `shutdown_time`. It is also expected with an earlier one in a timezone west of UTC, such as America, because no run starts between 23:00
   and 07:00 UTC. The first run after 07:00 in the server's `timezone` takes the backup and closes the issue.
6. Start the timer again:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo systemctl start paperclip-hermes-backup.timer
   ```

   Expected: a backup starts at once. If you also want to know how long the apps are away, start the loop of
   [Change the size](#change-the-size-and-go-back), step 3, before this command.
7. After some minutes, do both commands of step 1 again. Expected: `completed_at` is a few minutes ago, and the timer shows tonight's backup under
   `NEXT`. Open the apps. The next morning, check once more that the nightly backup came at its normal time.

   If the server restarted after step 5, the timer was on again already, and step 6 started no backup. Then the `completed_at` of step 5 is
   still the last one. That is good: only check that the timer shows the next backup, and that it comes.

| If you see | Do this |
| --- | --- |
| No new backup in the afternoon of the next day | Read the lines in the `ph-ops` section of the Status issue. `catch-up backup: skipped: an operation on the host is not finished`, or `catch-up backup: deferred: per-run budget`: the next run tries again. With any other text, do step 6 and report it |
| The issue `backup-failed: <target>` | The backup by `ph-ops` failed. Do step 6, then what [Understand an alert](alerts.md#do-something-soon) says |
| The issue `dead-man: <target>` is still open in the afternoon of the next day | Do step 6. The next `ph-ops` run closes the issue when the backup is good. If not, report it |
| No new backup some minutes after step 6, and the server did not restart | Run `tailscale ssh admin@<host-dns-name> -t sudo systemctl status paperclip-hermes-backup.service`. While it says `activating`, wait. Otherwise start [`ph-power`](start-and-stop.md#start-it) with `action=start`, which takes a backup and starts the apps, and report it |

Do step 6 in every case. While the timer is off, no nightly backup runs, and `ph-ops` takes one only every 26 hours or later.

The weekly `ph-backup-verify` run looks at the days, not at this check. If one whole day (UTC) has no backup, and the two backups around it are at
most 44 hours apart, its section of the Status issue has a line that starts with `missed backup: none is dated`. If they are further apart, for
example because `ph-ops` had to try more than once, it opens an issue `backup-verify-failed` with `No data backup for a day the VM ran`. That is
correct for this night and does not mean that the backup of step 5 is bad.

> **Report back (missed backup)** ([without private names](README.md#how-to-report)): `shutdown_time` and `timezone`, the three values of `completed_at` (before, by `ph-ops`, after step 6), the date and time of
> the `ph-ops` run that took the backup, each issue that opened and if it closed by itself, and how long the apps were away if you measured it.

## Look for roles and tags that stayed behind

**What it proves.** The bootstrap removes its temporary Azure roles, and each upgrade ends its recovery window. `audit` asks Azure if
that is true. It changes nothing: it only reads, and it has no `--apply`.

**When.** After [C5](#c5-finalize-the-upgrade), and later when a bootstrap command or an upgrade was cut off. Releases up to v0.11.0 do
not have this command. It compares Azure with the list of roles that `trust --apply` writes, so run `trust --apply` once with a release
that has `audit`.

1. Sign in with `az login`. The role `Reader` on the vault subscription and on the target subscription is enough.
2. If your last `trust --apply` stopped early, run it again first. Until then, `audit` can report a new and correct role as `FOUND`.
3. Set `B` and `SF_INSTANCE_DIR` as in [A2](first-install.md#a2-create-the-instance-directory), and run no other bootstrap command:

   ```sh
   "$B" audit
   ```

   Expected: `READ` lines, then one line for each point, then `AUDIT: <n> CLEAN, 0 FOUND, 0 NOT KNOWN. ...`.

| If you see | What it means, and what to do |
| --- | --- |
| `CLEAN` | Nothing to do |
| `FOUND: Roles, ...` | A role that the design does not have. It can be a temporary role that stayed, or a role that somebody gave by hand. If you know why it is there, keep it. If not, check that no bootstrap command works on another computer, then run the command in the line. If Azure answers `ScopeLocked`, a lock protects the storage: do not remove the lock, stop and report |
| `FOUND: Interrupted bootstrap runs: ...` | An earlier run could not clean up. Run `"$B" cleanup --apply` |
| `FOUND: Tags, ...` | A recovery window that ended, or a tag with a value that no run writes. The line says what to do. If it says that a date is too late, first check the clock of your computer: a clock that is slow gives this line for a correct tag. For a recovery tag, first look at step 7 of [the upgrade](upgrade.md#7-finalize). After a rollback, do [C3](#c3-roll-back-inside-the-recovery-window) to its end instead |
| `NOT KNOWN` | The point could not be read. **This does not mean that it is clean.** Do what the line says, and run `audit` again |
| `Another bootstrap command works now` | Its temporary roles are normal. Wait until it ends |

The exit code is 0 only if every point is `CLEAN`. Run `audit` again after you removed something.

These states are normal, so `audit` does not report them: a recovery window that is still open, an old date in `sf-maintenance-until`, a
date in `expires` that has passed (the [alert](alerts.md#cost-and-dates) is for that), your own role `Owner`, roles of other people on
the whole subscription, and roles from a management group. It does not say who changed a tag.

> **Report back (audit)** ([without private names](README.md#how-to-report)): the lines with `FOUND`, `NOT KNOWN` and `AUDIT`, without your IDs.

## Live checks that can wait

The [tools README](../../hosting/paperclip-hermes/tools/README.md) and ADR 0001 name more live checks. This is why they
are not steps of this page, and when they are due.

| Check | What it is | Why it can wait, and until when |
| --- | --- | --- |
| P3 | A run that waits for your approval keeps other runs of the same server waiting | A failure costs time, not data: each run looks at the server again after the approval. You see it by chance in [C2](#c2-upgrade-to-r2): a second dispatch for the same target stays `Pending` while the first one waits. Report it if it does not |
| P19 | On a real server the data disk has the expected name, is formatted once, and survives a rebuild | The first half is proved by a first install that ends with `installation complete`. The second half needs a rebuild of a server with a kept disk, which this release does not finish. Until #123 and #124 |
| L-pin | Azure's Activity Log has the fields and the delay that the pin of the server's public key relies on | A first install reads the log to pass the line `recipient pin:`, and refuses when it cannot. The drills with a wrong writer need a server that you can throw away |
| Teardown with injected failures | A park or destroy that is broken off halfway keeps the disk protected, or says so | It needs a server that you can throw away. Until your first destroy of a server with real data: before that, [download a backup](restore.md#find-and-download-the-backup) |
| Key-rotation restore, and restore with rebuild | `ph-restore phase=restore` after a change of the backup key, and on a rebuilt server | The workflow stops while `restore.STAGED_FETCH` is off (#123). Do not change the backup key (`age-key --rotate`) before that |
| P13 | A vault move between two real subscriptions | Only before you move the vault. This guide has no such step |
| P23 | The merge gate resists the machine user | Only if you gave `--machine-user` in [A11](first-install.md#a11-rulesets-and-the-merge-gate-rulesets). Then do the test in the [rulesets README](../../hosting/paperclip-hermes/rulesets/README.md) before that account opens pull requests |

**Next:** [Prove that the alerts work](alert-drills.md)
