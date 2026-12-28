# Prove that the alerts work

Three drills make real alerts open on your server. Then you know that a problem will reach you. In the first one, the GitHub token of
the agents is close to its expiry. In the second one, the server stops without a backup. In the third one, somebody cancels a run.

**Nobody has run these drills against real Azure yet.** They come from the code and its offline tests. If a step behaves
differently, stop and report what you saw.

The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use) and
[Words that all pages use](README.md#words-that-all-pages-use). `<run-id>` is the ID of the run that you just started.

## Before you start

| Drill | The alert that opens | VM | Safe on the pilot target? |
| --- | --- | --- | --- |
| [D1](#d1-worker-token-close-to-expiry) | `token-expiry` | running | Yes, in a quiet window, if the drill token has the same repository and permissions as the normal one |
| [D2](#d2-stop-without-a-backup-dead-man) | `dead-man` | running, then stopped by hand | Yes, but it stops the host without a backup. Do it **only right after a good backup** |
| [D3](#d3-cancelled-run) | `host-run-cancelled` | deallocated | Yes, while the VM is deallocated: `ph-ops` then sends no command to the host |

- Do them in this order: each drill leaves the VM as the next one needs it.
- Use your normal target, after [C1](live-checks.md#c1-finalize-the-first-install). The `drill`
  target of `ph-move` is something else; do not use it here.
- Do not start during an upgrade that is not finalized, a restore, a move or a teardown.
- Choose a quiet window. A `ph-power` start normally takes a data backup, which stops the apps for a
  few minutes, also when the VM is already running.
- Start early in the day, so that the automatic stop does not end a drill halfway.
- Repeat all three each quarter, and after an upgrade that changes `ph-ops`, `ph-power` or
  `ph-host-monitor`. D1 fits well with a planned renewal of the worker token.

1. [Print the `Status` issue](troubleshooting.md#print-the-status-issue).

   Expected: under `<!-- sf-status writer=ph-ops.yml target=<target> -->` the first line starts with
   `mode: normal`. With `mode: refuse`, a workflow can stop the VM but takes no backup, so do not
   start.
2. Every drill reads the alert issues with this command. Set `KIND` to the alert's name first:

   ```sh
   KIND=token-expiry
   gh api --paginate "repos/<org>/<instance-repo>/issues?labels=ops-alert&state=all&per_page=100" \
     --jq '.[] | select(.title == "'"$KIND"': <target>") | [.number, .state, .body] | @tsv'
   ```

   Each line has the number, the state and the body. The body starts with a hidden marker,
   `<!-- sf-alert kind=... target=... key=... -->`; "the key" below is its `key=` value. Run the
   command now for `token-expiry`, `dead-man` and `host-run-cancelled`. If
   one is already `open`, solve that first: it is a real alert ([Understand an alert](alerts.md)). A `dead-man` issue with the key
   `receipts` means that a run could not read the backup records. It closes after a `ph-ops` run that reads all of them.
3. Start the target and wait for the run to finish. Do this also when the VM is already running:
   D2 needs the start record that only this workflow writes.

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
   gh run list --repo <org>/<instance-repo> --workflow ph-power.yml --limit 1
   gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
   ```

   Expected: the run is green and its log shows a data backup after the start. If the log says that
   the backup was skipped, do not start a drill: report the reason it gives.

   **If you see** a red run, a `backup-failed` issue or an app that does not answer: stop here and
   report it. The backup before a stop leaves the app containers stopped. The start brings back the
   ones that this backup stopped, but no live run on a real host has shown this yet.

**While Azure has no cost forecast**, each `ph-ops` run is red. Where a step below expects a green `ph-ops` run, a red run is fine
if the only problem in the `ph-ops` section of `Status` is `Azure has no cost forecast for this subscription.`
([the issue `cost-forecast`](cost.md#the-issue-cost-forecast-target)). The issue of the drill must still open and close as the step says.

## D1: worker token close to expiry

**What it proves.** `ph-ops` warns when the worker's GitHub token expires within 7 days
(`token_expiry` in `hosting/paperclip-hermes/tools/sfwf/ops.py`).

1. On GitHub, signed in as `<machine-user>`, create a fine-grained token with the same repository and the same permissions as the
   normal worker token, and a custom expiry about 3 days from now.
2. Install it on the host. The prompt does not show what you paste. Keep `-t` after the host name:
   `tailscale ssh` rejects an option before it.

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl secret set github-token
   ```

   **If you see** `Another host operation is running`, wait a few minutes and repeat.
3. Check that the host recorded the date. A missing date also raises this alert, and then the drill
   would prove nothing about the 7 days:

   ```sh
   tailscale ssh admin@<host-dns-name> sudo /opt/software-factory/current/sfctl status | jq '."github-token"'
   ```

   Expected: `expires_at` is the date you chose, not `null`.
4. Run the check:

   ```sh
   gh workflow run ph-ops.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   gh run list --repo <org>/<instance-repo> --workflow ph-ops.yml --limit 1
   gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
   ```

   Expected: this alert does not make the run red.
5. Read the issue with `KIND=token-expiry`. Expected: one `open` issue titled
   `token-expiry: <target>`, with the key `ops` and the text
   `Worker token expires within seven days or no longer matches the recorded token.`
   If there was a closed one from an earlier drill, the same issue is open again.
6. Clean up. As `<machine-user>`, create a new normal token that expires well after 7 days, for example in 30 days, and
   repeat steps 2 to 4 with it. If you use the coding agent in Paperclip, also replace the token in
   Paperclip's GitHub connection, as in
   [Renew the GitHub token](renewals.md#renew-the-github-token). Expected: the issue is `closed`, with the text
   `Resolved by the workflow's authoritative state check.`
7. The running services keep the token they started with, and a closed alert does not prove that they
   use the new one. Run the `ph-power` start from [Before you start](#before-you-start), step 3, again.
   Its backup restarts the app containers, so do not skip it because the VM already runs. When it is
   green, check that every app container started after you installed the new token:

   ```sh
   tailscale ssh admin@<host-dns-name> sudo docker ps --format "'{{.Names}} {{.Status}}'"
   ```

   Expected: for the containers of `paperclip`, `hermes` and `sandbox`, the `Up` time is shorter than the time since
   step 6. Only then delete the drill token and the old normal token on GitHub. If a container is
   older, keep both tokens and report it.

> **Report back (D1)** ([without private names](README.md#how-to-report)): the date and time of both `ph-ops` runs, the title of the issue, its key,
> and whether GitHub sent you a notification for it.

## D2: stop without a backup (dead-man)

**What it proves.** When the VM is stopped outside the workflows, no pre-stop backup is taken.
`ph-ops` must notice the stop and raise an alert, following the dead-man check in
[ADR 0001](../adr/0001-azure-deployment.md), "Backups and key custody". The rule is `dead_man` in
`hosting/paperclip-hermes/tools/sfwf/ops.py`: the VM is deallocated, and the newest start record has
no stop record after it.

**Risk.** What the apps write after the last backup exists only on the data disk until the next
backup. Deallocating keeps that disk, but treat this stop like a power cut.

1. Stop working in the apps. Then check the last backup:

   ```sh
   tailscale ssh admin@<host-dns-name> sudo /opt/software-factory/current/sfctl status \
     | jq '."last-backup" | {completed_at, success, data_backup}'
   ```

   Expected: both flags are `true`, and `completed_at` (UTC) is later than your `ph-power` start
   and later than your last change in the apps. If not, repeat the start in
   [Before you start](#before-you-start), step 3, which takes a new backup. Without a good backup,
   do not go on.
2. Check that the VM runs and that no other run is using it:

   ```sh
   az vm show -d --ids <vm-id> --query powerState -o tsv
   gh run list --repo <org>/<instance-repo> --limit 20
   ```

   Expected: `VM running`, and no `ph-*` run for this target in progress or queued. If the VM is
   already deallocated, a workflow stopped it: do the start again.
3. Stop the VM without a workflow:

   ```sh
   az vm deallocate --ids <vm-id>
   az vm show -d --ids <vm-id> --query powerState -o tsv
   ```

   Expected: `VM deallocated`.
4. Start `ph-ops` as in D1 step 4. Expected: **the run ends red**, with
   `ops-failed: one or more duties failed; see Status` in the `host` job. That is correct: a
   dead-man alert always fails the run. Every `ph-ops` run stays red until step 6, the scheduled
   ones too.
5. Read the issue with `KIND=dead-man`. Expected: one `open` issue titled `dead-man: <target>`, with
   the text `Stop has no correlated data backup.` and a key that starts with `stop-observed-`,
   followed by the ID and the attempt number of the `ph-ops` run that saw the stop first. That can
   be a scheduled run instead of yours.

   In `Status`, the `ph-ops` section says `state: uninitialized; power: deallocated`. That is normal
   for a stopped VM, because `ph-ops` cannot read the host.
6. Clean up. Start the VM, then stop it through the workflow, so that a backup belongs to the newest
   stop. Run these one at a time. After each one, get the run ID with `gh run list` and wait for a
   green end with `gh run watch <run-id> --repo <org>/<instance-repo> --exit-status`:

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
   ```

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=stop
   ```

   ```sh
   gh workflow run ph-ops.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   ```

   Expected: `ph-ops` is green, the issue is `closed`, and the `ph-ops` section of `Status` says
   `dead-man history: older unmatched stops superseded`. That line stays for about 47 days, because
   the record of the drill's stop is kept. It is not an alert.

   Do not close this issue by hand: while the stop is unmatched, the next `ph-ops` run opens it
   again.

> **Report back (D2)** ([without private names](README.md#how-to-report)): the date and time of the red and the green `ph-ops` run, the title of the issue, its key,
> whether GitHub sent you a notification, and whether the issue closed by itself.

## D3: cancelled run

**What it proves.** When a run that holds the host is cancelled, `ph-host-monitor` reports it and
requests the cancelled `ph-ops` run again (`cancellations` and `redispatch` in
`hosting/paperclip-hermes/tools/sfwf/monitor.py`).

1. Check that the VM is deallocated, as D2 leaves it. On a running host, a cancel could interrupt a
   backup or a stop.

   ```sh
   az vm show -d --ids <vm-id> --query powerState -o tsv
   ```

2. Start `ph-ops` and get its ID:

   ```sh
   gh workflow run ph-ops.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   gh run list --repo <org>/<instance-repo> --workflow ph-ops.yml --limit 5 \
     --json databaseId,displayTitle,event,status --jq '.[] | [.databaseId, .displayTitle, .event, .status] | @tsv'
   ```

   Use the ID of the newest line that says `ph-ops <target> run` and `workflow_dispatch`. **Never cancel
   a run named `ph-ops all run`**: that is a scheduled run for every target, and it may be working on
   another host.

3. Cancel it while its `host` job runs. The job is short on a stopped VM, so let the shell wait for
   it:

   ```sh
   until gh run view <run-id> --repo <org>/<instance-repo> --json jobs \
     --jq '.jobs[] | select(.name == "target-<target> / host") | .status' | grep -qx in_progress; do sleep 2; done
   gh run cancel <run-id> --repo <org>/<instance-repo>
   ```

   If the loop does not end within a few minutes, press Ctrl+C and look at the run. The job is short,
   so it may finish before the shell sees it. That is normal: go back to step 2.
4. When the run has ended, check the job:

   ```sh
   gh run view <run-id> --repo <org>/<instance-repo> --json jobs \
     --jq '.jobs[] | select(.name == "target-<target> / host") | .conclusion'
   ```

   Expected: `cancelled`. With any other value the monitor reports nothing: go back to step 2.
5. Run the monitor (it also runs by itself every 15 minutes):

   ```sh
   gh workflow run ph-host-monitor.yml --repo <org>/<instance-repo> --ref main
   gh run list --repo <org>/<instance-repo> --workflow ph-host-monitor.yml --limit 1
   gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
   ```

   Here `<run-id>` is the monitor's run.
6. Read the issue with `KIND=host-run-cancelled`. Expected: one `open` issue titled
   `host-run-cancelled: <target>`, with the key `run-` followed by the ID of the cancelled run, and
   the text `<URL of the cancelled run>; requested run`.
7. List the `ph-ops` runs. Expected: a new run after the cancelled one. The monitor starts it unless
   a later `ph-ops` run for this target already exists. It may also open a
   `stop-outstanding: <target>` issue with `key=ph-ops.yml`. No VM is waiting for a stop; it is the
   monitor's note that it had to request `ph-ops` again.
8. Clean up **by hand**. Nothing closes a `host-run-cancelled` issue for you, and the monitor opens
   it again on every pass until the cancelled run is 48 hours old. So close it after that time:

   ```sh
   gh issue close <number> --repo <org>/<instance-repo> --comment "Alert drill D3"
   ```

   Close the `stop-outstanding` issue with `key=ph-ops.yml` too, if it is still open. You can do
   that as soon as the new `ph-ops` run exists.
9. Start the target again if you need it: `ph-power` with `action=start`.

> **Report back (D3)** ([without private names](README.md#how-to-report)): the date and time of the cancelled run, the monitor run and the new `ph-ops` run, the
> title of the issue and its key, and whether a `stop-outstanding` issue appeared.

**Next:** [prepare for a lost login](break-glass.md#prepare-now-before-you-need-this-page). Do it before you put real data on the server.
