# Run the server 24 hours a day

**Before you begin:** the install is finished, and you know what [the budget](cost.md#budget-for-a-server-that-runs-24-hours-a-day) must be.
Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use); `<host-dns-name>` and `<vm-id>` are in
[Words that all pages use](README.md#words-that-all-pages-use).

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

## What changes, and what stays

| | With `always_on` |
| --- | --- |
| Daily stop | none. `daily_run_hours`, the limit of 14 hours and `shutdown_time` do not stop the server. **One exception:** if a `ph-ops` run cannot read your settings from GitHub, it uses the daily stop. It can then stop a server that has run for more than `daily_run_hours`, and you start it again |
| **The apps pause every night** | the nightly backup starts 45 minutes before `shutdown_time`. It stops the apps, copies the data and starts them again. Expect some minutes. Nobody has measured it |
| **The server stops after 30 days without a renewal** | somebody must approve a `ph-deploy` run at least every 30 days ([how](renewals.md#renew-the-servers-expiry-date)). Otherwise `ph-ops` stops the server, and it stays off |
| Cost stops | all stay: the forecast, `ph-cost-guard` and the Azure budgets. After such a stop the server stays off |
| When it is off | `ph-ops` opens the issue `host-off: <target>`. No workflow starts the server: [you do](cost.md#the-issue-host-off-target) |
| A missed nightly backup | after more than 26 hours without a backup, `ph-ops` takes one by day. This is one more pause. It opens an issue if that backup fails |
| **GitHub Actions does not run** | no check of the backups, no stop at the expiry date, no alerts. `shutdown_time` does not protect you any more: **only the Azure budgets still act** ([details](cost.md#when-github-actions-does-not-run)) |
| Reboots | about 04:00, only when an update needs it, as on every server ([details](automatic-updates.md#the-server-can-reboot-at-night)) |
| Updates of Docker and Tailscale | normally 03:00, always one hour before the time of the reboot. A new Docker version restarts the apps ([details](automatic-updates.md#docker-and-tailscale-update-by-themselves)) |
| Deploys | still not in the 150 minutes before `shutdown_time`, because of the nightly backup |

## Switch it on

For a server that is already installed, with [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) done. Before that, `ph-deploy` refuses the
setting with `always-on-too-early`. Do the steps in this order.

1. **Check the release.** The server must run a release later than v0.10.1. If you installed it with a later one, you need no upgrade:
   go on with step 2. If you installed it with v0.10.1 or earlier, do all of [Install a later release](upgrade.md), also its finalize.
2. **Prepare.** Choose the [budget](cost.md#budget-for-a-server-that-runs-24-hours-a-day), and
   [set a GitHub usage alert](cost.md#set-a-github-usage-alert). Check that `operator_email` in
   `config/host-<target>.tfvars.json` is an inbox that you read, and that `alert_application` has its three values
   ([A12](first-install.md#a12-commit-the-instance-configuration)). `ph-plan` and `ph-deploy` refuse `always_on` without them, and with
   `"budget_webhook": false`.
3. **Start the server** with [`ph-power`](start-and-stop.md#start-it) if it is off. Otherwise the deploy in step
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
     Dispatch and approve one as in [B2](first-deploy.md#b2-dispatch-and-approve) with `-f override_cost=true`. If Azure has a forecast by then,
     the run also goes on when that forecast is too high. [The log](first-deploy.md#b3-read-the-log) says what was skipped. The `override_cost` in
     the host file changes only the budget, not this check.
   - **It also changed `config/instance.tfvars.json`:** the run stops by itself with `default-target-missing`. Close its alert issue, and
     dispatch and approve one as in [B2](first-deploy.md#b2-dispatch-and-approve). Add `-f override_cost=true` if Azure has no cost forecast yet.

   Approve more than 150 minutes before `shutdown_time`.

   Expected: the run is green, with `host applied`, `health: healthy` and `expires: renewed to <date>`. Do this on the day of the
   merge. The workflows follow the new setting as soon as it is on `main`, but until this run has the line `host applied`, Azure
   still turns the server off at `shutdown_time`.

   **If the run is red after `host applied`,** Azure's daily stop is off already, and going back to an older release does not turn it
   on again. Dispatch `ph-deploy` again. If you want the daily stop back instead, do [Switch it off](#switch-it-off).
6. **Run this once.** It gives the server its [reboot time](automatic-updates.md#the-server-can-reboot-at-night) and the
   [daily update of Docker and Tailscale](automatic-updates.md#docker-and-tailscale-update-by-themselves), which an upgrade does not do:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl configure-host
   tailscale ssh admin@<host-dns-name> -t systemctl list-timers paperclip-hermes-reboot.timer
   ```

   Expected: the first command ends without an error. The second shows one timer, and the time of its next run under `NEXT`. With
   v0.11.0 it shows no timer: that release reboots without a check for a running backup.
7. **Check.** In the Azure portal, open the VM and select **Auto-shutdown**. Expected: it is off. On the next morning, the server
   still runs, and in the [issue `Status`](alert-drills.md#before-you-start) of your instance repository, the part of `ph-ops` has the
   line `stop: not due`.

Write the date from `expires: renewed to <date>` in your calendar.

## Switch it off

1. In a pull request, delete the line `"always_on": true` from `config/host-<target>.tfvars.json`, or write `false`. Set the
   budget values back too. Merge it.
2. **The daily stop is back at once.** The next `ph-ops` run stops a server that has run for more than `daily_run_hours`. It takes
   a backup first. An open issue `host-off` closes.
3. Approve the `ph-deploy` run, as in step 5 above. Only this run turns Azure's own stop at `shutdown_time` on again.

**Next:** [Renew what expires every 30 days](renewals.md) · [Operator pages](README.md)
