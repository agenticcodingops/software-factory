# Start and stop the server

The server stops every day, so that you do not pay for it at night. No workflow starts it again: you do.

**Before you begin:** finish [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) of the install. Before that,
`ph-power` does not exist in your instance repository, and [First sign-in](first-deploy.md#first-sign-in) and
[Next steps](first-deploy.md#next-steps) say how to start the server. These commands need only the GitHub CLI. The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use) and [Words that all pages use](README.md#words-that-all-pages-use).

## Start it

1. Start the workflow `ph-power`. It needs no approval:

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
   ```

2. Wait about 20 seconds: before that, the list can still show the run before this one. Then find the number of the new run:

   ```sh
   gh run list --repo <org>/<instance-repo> --workflow ph-power.yml --limit 1
   ```

   Put this number in place of `<run-id>`, and wait until the run ends:

   ```sh
   gh run watch <run-id> --repo <org>/<instance-repo> --exit-status
   ```

   Expected: the run is green. It has started the server and the applications, and checked their health.
3. Open the applications in your browser, as in [First sign-in](first-deploy.md#first-sign-in).

**Do not use `az vm start` or the button in the Azure portal.** The workflows stop the applications for a backup before they stop the
server, and Docker does not start them again with the server; `ph-power` does. If the server runs but no page opens, run
the same command: it also works on a running server.

After an upgrade, `ph-power` cannot start the server until you have done the
[handoff](upgrade.md#6-hand-off-the-ops-workflows), and the server makes no backup until the [finalize](upgrade.md#7-finalize).

If the run is red, see [Fix a server problem](troubleshooting.md).

## Stop it

Stop it yourself when you finish early, or before `shutdown_time`. The same workflow does it. It takes a backup first:

```sh
gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=stop
```

Wait for the run as in step 2 above. Expected: the run is green, and in the [issue `Status`](troubleshooting.md#print-the-status-issue) of your instance repository,
the part of `ph-power` has a line that starts with `stop: deallocated`, or `stop: already deallocated` if the server was off before. The log of the run does not have this line.

To undo it, start the server again. A server that is off [still costs money](cost.md#what-still-costs-money-while-the-vm-is-off) for its disks and its public IP address.

## When it stops by itself

With [`always_on`](always-on.md), the daily stop after `daily_run_hours` and the stop at `shutdown_time` do not apply.

| When | What happens |
| --- | --- |
| It has run for `daily_run_hours` | The workflows take a backup and stop it, by day at most about two hours later. The instance template sets 8 hours, and 14 is the maximum. So a server that you started in the morning can stop in the afternoon |
| At `shutdown_time`, if that comes first | Azure turns it off **without a backup before the stop**. `ph-ops` then keeps an issue `dead-man: <target>` open and fails, until a workflow stops the server the next time. To avoid this, [stop it yourself](#stop-it) before that time |
| The cost forecast is too high | The workflows stop it. The issue `cost-forecast: <target>` [says what you can do](cost.md#the-issue-cost-forecast-target). While Azure has no forecast yet, in the first week after the first charges, the same issue says so, and `ph-ops` and `ph-cost-guard` end red, but they do not stop the server for it |
| Its expiry date has passed | The workflows stop it. [Renew the date](renewals.md#renew-the-servers-expiry-date) |

If Azure does not say when the server started, and you did not start it with `ph-power`, the hours count from the first `ph-ops` run
that sees it.

To change the times: `daily_run_hours` is in `config/instance.tfvars.json`. For `shutdown_time`, see
[A12](first-install.md#a12-commit-the-instance-configuration).

**Next:** during the install, [Prove that it works](live-checks.md). Later, [Renew what expires](renewals.md).
