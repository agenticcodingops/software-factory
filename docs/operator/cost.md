# Choose your budget

On this page you choose the budget of your server before you install it. The second half says
[what stops the server](#what-stops-the-vm) because of its cost, and what each cost alert means. You need that half only later.

You need the number of hours that the server will run each day, and whether you want Paperclip, Hermes or both.

**No real bill exists yet, because nobody has run this server.** The amounts on this page are estimates from UK list prices, from
[ADR 0001](../adr/0001-azure-deployment.md#cost-guardrails). Look at **Cost analysis** in the Azure portal
after the first week, and use those numbers. The words in `<...>` are your own values: see
[Values you will use](first-install.md#values-you-will-use).

## Check your budget before the first month

You choose three numbers. All three are in the billing currency of the subscription of the server:

| Setting | What it is | Where you write it |
| --- | --- | --- |
| `pilot_monthly_cap` | The most that the server may cost in a month | [A12](first-install.md#a12-commit-the-instance-configuration) |
| `headroom` | The credit that must stay unused | [A5](first-install.md#a5-fill-in-the-instance-configuration) and A12, the same value |
| `monthly_credit` | The most that the whole subscription may cost in a month | A5 and A12, the same value |

The [check in A2](first-install.md#check-before-you-create-anything) asks for them first.

The budget of the host's resource group is the lower of `pilot_monthly_cap` and `headroom`, rounded down, but at least 5.
Both are in `config/host-<target>.tfvars.json` ([A12](first-install.md#a12-commit-the-instance-configuration)). Azure
stops the VM when 80 % is spent, and again at 100 %.

If you write `"override_cost": true` in that file, `headroom` does not count: a cap of 80 and a headroom of 50 then give a
budget of 80, not 50. The input `override_cost` of a `ph-deploy` run does not change the budget. It only skips the
`headroom` check of that run: when Azure has no forecast, and also when the forecast is too high. The log of the run says
which of the two it was, with the numbers, or that the input was not needed.

**The example values in A12 give a budget of 80 pounds.** That lasts a full month with both apps and 8 hours a day:

| Step | With the prices of ADR 0003 | With the prices on this page |
| --- | --- | --- |
| Cost of the server in a month of 31 days | about £41 | about £50 |
| `ph-cost-guard` acts early: add the cost of 4 more days | about £46 | about £57 |
| The VM stops at 80 % of the budget: divide by 0.8 | **a budget of at least £58** | **a budget of at least £72** |

The example is a little higher than 72, because the 4 days count the cost of the **whole** subscription, and
because a day can be longer than 8 hours. For your own hours or currency, do the same calculation. A budget that is too low is
safe, but it can surprise you: with a budget of 20, Azure stops the VM after about ten days, and `ph-cost-guard` some days
earlier.

Set `pilot_monthly_cap` and `headroom` to the budget that you want, before the first deploy. `headroom` is also in
`config/instance.tfvars.json`: change it in both files.

- `headroom` is also the credit that must stay unused: `ph-deploy` refuses with `headroom` when the forecast of the
  whole subscription leaves less than that.
- `monthly_credit` is the most that the whole subscription may cost in a month. It must be at least `headroom` plus that
  forecast. For example, a server that costs 50 and a headroom of 80 need at least 130, plus everything else in the
  subscription. The example has 150, so about 20 is left for the vault and everything else.
- When that forecast is above 95 % of `monthly_credit`, the workflows stop the VM too. With 150 that is 142.50, far above
  the cost of this server alone.

### Budget for a bigger server

If you [change the size](change-size.md), the budget does not change with it. These are Azure list prices for UK South in pounds, before tax,
read on 2026-12-26. They are not bills:

| Size | An hour | 8 hours | 31 days with 8 hours, with the disks and the IP address (£8.8) |
| --- | --- | --- | --- |
| `Standard_B2as_v2` | £0.0648 | £0.52 | about £25 |
| `Standard_B4as_v2` | £0.1296 | £1.04 | about £41 |
| `Standard_B8as_v2` | £0.2593 | £2.07 | about £73 |

- For a few busy days, one day of 8 hours on `Standard_B8as_v2` costs about £1 more than on `Standard_B4as_v2`. Check that your budget has room for it.
- For a whole month on `Standard_B8as_v2`, the example budget of 80 is too low. The calculation above gives a budget of at least £103: £73, and £9 for 4 more
  days, divided by 0.8. Raise `pilot_monthly_cap` and `headroom`, and check that `monthly_credit` is still high enough. Do this before you change the size.
- The `ph-deploy` run shows the prices of both sizes before you approve it, and `ph-plan` shows them on a pull request that changes `vm_size`. They are in US dollars. The run
  warns when 35 days of the new size cost more than 80 % of the budget or 85 % of `monthly_credit`: a month of 31 days, and the four days that `ph-cost-guard` stops early. If your two files in `config/` have different limits, it uses the lower one. It compares the numbers without converting the currency, and the disks
  are not in them. It never refuses the size because of the cost.

### Budget for a server that runs 24 hours a day

This is for a server with [`always_on`](always-on.md). The example values are
too low for it: `ph-cost-guard` stops a server with both apps after about two weeks, and one with one app at the end of a long month.

**These are estimates, not bills.** They use Azure list prices for UK South in pounds, before tax, read on 2026-12-26, and a
month of 31 days (744 hours). **They are right only if nothing else in the subscription costs money**, except £3 for the vault:

| | One app, `Standard_B2as_v2` | Both apps, `Standard_B4as_v2` |
| --- | --- | --- |
| VM | 744 × £0.0648 = £48.2 | 744 × £0.1296 = £96.4 |
| Two disks and the IP address | £8.8 | £8.8 |
| **Together** | **£57.0** | **£105.2** |
| `pilot_monthly_cap` | **90** | **160** |
| `monthly_credit`, at least | **100** | **160** |
| `headroom` | **20** | **20** |
| Room for disk transactions | about £6 | about £7 |

- Add `"override_cost": true` to `config/host-<target>.tfvars.json`. Then the budget is `pilot_monthly_cap`, and `headroom`
  does not lower it.
- Set `headroom` to 20, also in `config/instance.tfvars.json`. With the 80 of the example, `ph-deploy` refuses with `headroom`,
  because a credit of 100 minus a forecast of about 60 leaves only 40.
- **Why the numbers are so much higher than the cost:** Azure stops the server at 80 % of the budget. `ph-cost-guard` stops it
  at 80 % of the budget and at 85 % of `monthly_credit`, in both cases about four days early. It counts these four days with the
  cost of the **whole subscription**. So you need at least:
  - `pilot_monthly_cap` = (one month of the server + four days of the whole subscription) ÷ 0.8
  - `monthly_credit` = (one month of the whole subscription + four days of it) ÷ 0.85
- **If something else in the subscription costs money, both numbers go up.** Example: one app, and £100 a month for other things.
  The whole subscription is then £160 a month, and four days of it are £20.6. The cap must be at least (57 + 20.6) ÷ 0.8 = £98, and
  the credit at least (160 + 20.6) ÷ 0.85 = £213. Add some room for the disk transactions.
- **Disk transactions are extra.** Azure [bills each read and write](https://learn.microsoft.com/en-us/azure/virtual-machines/disks-types#standard-ssd-transactions)
  of these disks: about £0.0015 for 10,000. Five a second, all month, are about £2. Nobody has measured the real number. After
  the first week, look at **Cost analysis** and correct the cap.
- With another region, size or currency, use the same formula with your own prices.
- **Do not take the smaller VM for both apps to save money.** Nobody has measured yet if 8 GiB of memory is enough for both. With
  both apps, each one may use at most 70 % of the memory, and a task that needs more is stopped
  ([Memory limits](../../hosting/paperclip-hermes/kit/README.md#memory-limits)).

## What still costs money while the VM is off

The workflows and `shutdown_time` turn the VM off **and release it** (Azure calls this `Stopped (deallocated)`).
Then you pay nothing for the processor and memory.
[Azure still bills disks and networking](https://learn.microsoft.com/en-us/azure/virtual-machines/states-billing).

If somebody shuts the VM down from inside, with `sudo poweroff` for example, Azure shows `Stopped` without
`deallocated` and **bills the full price**. Always stop it with `ph-power`.

| Item | While the VM is off | Estimate a month |
| --- | --- | --- |
| VM (processor, memory) | nothing | 0 |
| OS disk, data disk (64 GB) and the public IP address | full price, day and night | about £15 together |
| Vault: backups, Terraform state, Key Vault | full price. Each backup is deleted after 45 days | under £3 |
| Budgets, action groups, the small stop app | almost nothing | about 0 |

While the VM is on, it costs about £0.14 an hour more with both apps and the default size ([a bigger size costs more](#budget-for-a-bigger-server)). So 8 hours every day is about £50 a month in
total, and 12 hours every day about £67. [ADR 0003](../adr/0003-hosting-options.md) uses newer prices and comes to about £40
for 8 hours. Plan with the higher number until your first real bill. A server that runs 24 hours a day costs about £57 a
month with one app and £105 with both ([the budget for it](#budget-for-a-server-that-runs-24-hours-a-day)).

To pay less than the "off" price, you must [remove the host](teardown.md#destroy-the-host). The vault then still costs a
little, until you [remove everything](remove-everything.md).

## What is not in the Azure budgets

These costs are **not** in the Azure budgets: OpenAI, Anthropic, your Claude and ChatGPT plans, GitHub and Tailscale. Set a
limit at OpenAI yourself, and turn on **Enforce a hard limit** there. Without it, the limit only warns, and
[requests continue](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform). At Anthropic, set a monthly
[spend limit for the workspace](https://platform.claude.com/docs/en/manage-claude/workspaces#setting-workspace-limits) of the key.

**Azure OpenAI is different.** If its resource is in the subscription of the server, its cost counts against `monthly_credit`, and a
high use can stop the server. Do not put it in `<target-rg>`: there it also uses up the budget of the server. An Azure budget
does not stop Azure OpenAI itself: [your consumption isn't stopped](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets).

## Set a GitHub usage alert

**GitHub Actions costs money too in a private repository.** `ph-host-monitor` runs two jobs every 15 minutes, day and night, and GitHub
[counts at least one minute for each job](https://docs.github.com/en/billing/reference/actions-runner-pricing). That is about
5,760 minutes, or about 35 US dollars, a month at the list price of $0.006 a minute. The other workflows add a little. GitHub
Enterprise Cloud
[includes 300 US dollars a month](https://docs.github.com/en/billing/concepts/product-billing/github-actions), for all
repositories of the organization together. When that is used up, GitHub can stop all workflows, for example
because of a budget. **Then no workflow stops the server, backs it up or sends an alert.** Only `shutdown_time` and
the Azure budgets still work. With `always_on`, `shutdown_time` does not stop the server either
([what you lose](#when-github-actions-does-not-run)). So set an alert now, and look
at the Actions usage of `<org>` once a month.

Do this once, before you rely on the workflows, and always before you use `always_on`. You must be an owner or a billing
manager of the account that pays: the enterprise, or the organization `<org>`.

1. On GitHub, open the enterprise or the organization, select **Billing & Licensing**, then **Budgets and alerts**
   ([GitHub's steps](https://docs.github.com/en/billing/how-tos/set-up-budgets#viewing-budgets)).
2. Under **Included usage alerts**, select **Receive alerts when my included usage reaches 90% and 100%**.
3. Look for a budget for **Actions** in the list. If **Stop usage when budget limit is reached** is on, GitHub stops all your
   workflows at that amount. Select **Receive budget threshold alerts** in that budget too, and choose an amount that is well
   above your normal month.

If the account has no valid payment method, GitHub
[blocks the workflows](https://docs.github.com/en/billing/concepts/product-billing/github-actions#using-more-than-your-included-compute-usage)
as soon as the included amount is used.

For a first install, this is enough: go on with [Prepare a first install](first-install.md). Come back to the parts below when a server runs.

## What stops the VM

| Who | When | Tries a backup first? | What you see |
| --- | --- | --- | --- |
| `ph-host-monitor` through `ph-power`, or `ph-ops` every two hours from 07:00 to 23:00 UTC | the VM ran for `daily_run_hours`. Not with `always_on`, unless a `ph-ops` run cannot read your settings from GitHub | yes | nothing: this is the normal stop |
| `ph-ops`, at the same times | **30 days after the last `ph-deploy` run that ended well**: the date in the VM's `expires` tag has passed | yes | the issue `expires: <target>`, from three days before. See [below](#the-issue-expires-target) |
| `ph-ops`, at the same times | the cost forecast is above 95 % of `monthly_credit` | yes | the issue `cost-forecast: <target>` |
| `ph-cost-guard`, every day at 07:00 UTC | the forecast is above 95 %, or a limit below is near | yes | for the forecast, the issue. For a limit, only the line `cost thresholds: ...` in the run |
| The Azure budget of the resource group | 80 % and 100 % of the budget are spent. At 80 %, not during maintenance (see below) | **no** ([#186](https://github.com/agenticcodingops/software-factory/issues/186)) | a mail from Azure that names the budget `<target>-rg`. After the next `ph-ops` run also the issue `dead-man: <target>` |
| The Azure budget of the subscription | 85 % and 100 % of `monthly_credit` are spent | **no** | a mail. Azure stops the VM only if `billing_month_verified` is `true`. The default is `false` |
| Azure's schedule | `shutdown_time`. Not with `always_on` | **no** | the issue `dead-man: <target>` until a workflow stops the VM the next time |

Without the [budget webhook](first-install.md#install-without-the-budget-webhook) (`budget_webhook` is `false`), the two rows of
the Azure budgets do not apply: Azure only sends the mails.

With `always_on`, each stop in this table also opens the issue `host-off: <target>` ([what to do](#the-issue-host-off-target)).

Releases after v0.10.1 send the mails at 80 % and 100 %. An older server gets them with the `ph-deploy` run that installs a later
release. No budget mail and no budget stop has been tested on real Azure yet.

**"Yes" is not a guarantee.** If the backup fails, or the server does not answer, the workflow stops the VM all the same.
Nothing is deleted: the data stays on the disk, but the newest changes are in no backup. The run is then red. After a failed
backup you also see the issue `backup-failed: <target>`. Start the server with `ph-power`: this takes a new backup. If the
run is green, the next `ph-ops` run closes the issue. If not, report it.

`ph-cost-guard` compares the real cost with 80 % and 100 % of the first budget and 85 % and 100 % of the second. It
acts some days early, because Azure reports cost late (`thresholds` in
`hosting/paperclip-hermes/tools/sfwf/ops.py`).

**During maintenance**, Azure does not stop the VM at 80 % of the first budget or 85 % of the second. It sends the mail all the
same. Maintenance is the
time, at most two hours, that a workflow such as `ph-deploy` reserves with the tag `sf-maintenance-until` on the VM. If
the VM still runs after it, the next daily `ph-cost-guard` run stops it. At 100 %, Azure stops the VM also during
maintenance.

No cost rule deletes anything or asks for a park. After a stop, `ph-power` can start the VM again. While the forecast
is too high, the next `ph-ops` run stops it again.

Azure counts cost with a delay of 8 to 24 hours and
[checks a budget once a day](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets).
So every rule on this page can be a day late. **None of them is a hard limit.**

## What each alert means and what to do

### The issue `cost-forecast: <target>`

Read the text of the issue. There are three kinds.

**"The cost forecast for this billing period is ..."**: Azure expects the **whole subscription** to spend more than
95 % of `monthly_credit`.

1. If the text says `NOT confirmed stopped`, stop the VM now:

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=stop
   ```

2. Open **Cost analysis** for the subscription in the Azure portal. Group by resource group. See what costs the most:
   it may be something else than this server.
3. Remove or stop what you do not need there.
4. Wait. The issue closes itself after a daily run with a low enough forecast, or in the next billing period. It also closes when
   the target has no VM any more. This does not say that the cost is low: a disk that is still there costs money.
5. Raise `monthly_credit` only if the subscription really has more credit or, without a credit, if you accept a
   higher total. It is in `config/instance.tfvars.json` and in
   `config/host-<target>.tfvars.json`: change both in one pull request.

Do not run `ph-teardown mode=park` for this. This release cannot bring a parked host back.

**"Azure has no cost forecast for this subscription. The usual cause is too little cost history: a forecast needs one week after the first
charges. Evaluation failed closed."**: this is normal for a new subscription. `ph-ops` and `ph-cost-guard` are red until Azure has a
forecast, but they do not stop the server for it.

1. Do nothing in the workflows. The issue closes itself when Azure has a forecast.
2. Until then, look at **Cost analysis** yourself every few days.
3. If the issue is still open two weeks after the first charges, report it.

**"Forecast malformed or unavailable; evaluation failed closed."**, or another text that ends like this: the check could not read the cost, or a setting is missing. This does not say that
you spent too much. The run is red, and this check stops nothing while it cannot read.

Look in the `Status` issue for a line that begins with `why the cost`. `HTTP 429` means that Azure was too busy to answer, also after the run
asked again. Your settings are not the cause, and the next run checks again. Do item 3 below until a run can read the cost.
For any other text, or without such a line, do all three:

1. Check that `monthly_credit`, `pilot_monthly_cap`, `headroom` and `billing_period_start_day` (1 to 28) are set
   ([A5](first-install.md#a5-fill-in-the-instance-configuration), A12).
2. If they are, wait for the next daily run. In the first 48 hours of a new subscription, Azure can answer no cost question at all:
   then wait until they are over. If it still fails after that, report it.
3. Until it works, look at **Cost analysis** yourself.

### The issue `cost-authz: <target>`

Azure refused to show the cost to the workflow. Nothing is known about your spending, and this check stops nothing. The
Azure budgets and the daily stop still work. A server with `always_on` has no daily stop.

1. If the subscription is new, wait: Microsoft says that Cost Management can take
   [up to 48 hours](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets)
   to work, and a forecast needs
   [one week after the first charges](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/cost-management-error-codes).
2. Otherwise run the [A8](first-install.md#a8-create-the-vault-and-identities-trust) `trust` command again, first dry,
   then with `--apply`. It gives the workflow's identity the role **Cost Management Reader** back.
3. The issue closes itself after the next daily run that can read the cost. If it stays open, report it.

### The issue `expires: <target>`

The server has an expiry date, so that a server you forget does not cost money for ever: the `expires` tag on the VM.
Every `ph-deploy` run that ends well sets it to 30 days later. From three days before that date `ph-ops` keeps this issue
open. After the date, **every** `ph-ops` run stops the VM. You can still start it with `ph-power`, but by day it runs for
two hours at most. Nothing is deleted, and each of these stops takes a backup first if the server is healthy. **This also stops
a server with `always_on`:** if nobody approves a renewal within 30 days, it goes off and stays off.

Run the command in the issue and approve the run. The steps are in
[Renew the server's expiry date](renewals.md#renew-the-servers-expiry-date).

### The issue `host-off: <target>`

Only for a server with [`always_on`](always-on.md). It should run, but it is off. No workflow
starts it again. A stop by the workflows themselves opens this issue too, because the server is then off all the same.

1. Find the reason:

   | Look at | It says |
   | --- | --- |
   | the open issues `expires`, `cost-forecast` and `stop-outstanding` of the same target | the workflows stopped it |
   | an open issue `deploy-failed` with `resize-failed` in the text | a size change failed, and the server did not start again ([what to do](change-size.md#if-the-run-stops-with-resize-failed)) |
   | your mail from Azure | the budget `<target>-rg` reached 80 % or 100 % |
   | the last runs of `ph-ops`, `ph-cost-guard` and `ph-power` under **Actions** | which workflow stopped it, or who started that run |
   | the **Activity log** of the VM in the Azure portal | who or what stopped it in Azure |

2. Solve the reason first. After the expiry date, [renew it](renewals.md#renew-the-servers-expiry-date). For cost, see the
   part of this page about that alert. If you start the server before that, it can go off again.
3. Start it, and wait until the run is green:

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
   ```

4. The next `ph-ops` run closes the issue.
5. If an issue `dead-man: <target>` is open too, the stop had no backup. Step 3 has taken a new one, so the next `ph-ops` run closes
   this issue too.

### The mails from Azure about a budget

They go to `operator_email`. The name of the budget says which one it is. If none arrives, look in your junk
mail: [Microsoft names the sender address](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets#configure-forecasted-budget-alerts)
that you can allow.

| Budget in the mail | Threshold | Meaning | Do |
| --- | --- | --- | --- |
| `<target>-rg` | 50 % actual | the server used half of its budget | compare with the day of the month |
| `<target>-rg` | 80 % actual | **Azure stops the server now**, without a backup. Not during maintenance | read [how to choose the budget](#check-your-budget-before-the-first-month). Raise the budget on purpose, or leave the server off until next month. Then start it with `ph-power`. If you start it without a change, Azure stops it again at 100 %, and `ph-cost-guard` at its next daily run |
| `<target>-rg` | 100 % actual | **Azure stops the server now**, also during maintenance | the same |
| `<target>-rg` | 100 % forecast | it will probably reach its budget | use it less, or raise the budget on purpose. Expect a stop at 80 % |
| `<target>-subscription` | 70 % actual | the subscription used 70 % of the credit | look at **Cost analysis** |
| `<target>-subscription` | 85 % or 100 % actual | nearly all of the credit is used | stop the VM with `ph-power` yourself. With the default setting nothing else does it because of this mail. With `billing_month_verified` set to `true`, Azure stops it |
| `<target>-subscription` | 100 % forecast | the credit will probably not last | as for `cost-forecast` |

Without the [budget webhook](first-install.md#install-without-the-budget-webhook), no mail means that Azure stops the server. Stop it
with `ph-power` yourself.

If the subscription has a [spending limit](https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/spending-limit)
and the credit ends, Azure disables the subscription and stops the VM. Storage becomes read-only: if the vault is in the
same subscription, you can still read the backups, but nothing can write a new one. What to do depends on the
subscription:

- **It gets new credit every month**, for example with Visual Studio: Azure turns it on again at the start of the next
  billing period. Then start the VM with `ph-power`.
- **It is an Azure free account:** do not wait, because it gets no new credit. The server comes back only after you
  [upgrade the account to pay-as-you-go](https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/upgrade-azure-subscription).
  From then on you pay for everything that it uses. If you do not want that,
  [download a backup](restore.md#find-and-download-the-backup) soon: Azure
  [deletes a disabled subscription](https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/subscription-states#disabled)
  after 1 to 90 days, with everything in it.

**If the VM is off and you do not know why:** look at the last `ph-ops` and `ph-cost-guard` runs. If neither stopped
it, look for a mail about the budget `<target>-rg`, and at `shutdown_time`. For a server with `always_on`, start with
[the issue `host-off`](#the-issue-host-off-target).

## When GitHub Actions does not run

This can happen because of a budget, a missing payment method or an outage at GitHub. The server itself goes on. What you lose:

| | Normal server | Server with `always_on` |
| --- | --- | --- |
| The daily stop | Azure still stops it at `shutdown_time`, without a backup | there is none |
| The stop at the expiry date, at a high forecast and by `ph-cost-guard` | lost | lost |
| Alerts and issues, `host-off` too | lost | lost |
| The check that backups exist, and the backup that `ph-ops` takes after a missed one | lost | lost |
| The nightly backup on the server | runs only if the server is on at that time | goes on for about 3 to 7 days. Then its credential expires, because only the workflows renew it |
| `ph-power` and `ph-deploy` | do not run | do not run |
| The Azure budgets | still send mails, and the one of the resource group still stops the server. **Without the [budget webhook](first-install.md#install-without-the-budget-webhook) they only send mails**, and nothing stops the server because of its cost | the same, always with the webhook. **Nothing else stops this server** |

What to do:

1. Look at **Budgets and alerts** as above, and at [GitHub Status](https://www.githubstatus.com/). Solve the reason.
2. If it takes longer than a day, decide if the server may go on. You can stop it without the workflows, but this takes no backup
   first:

   ```sh
   az vm deallocate --ids <vm-id>
   ```

   `<vm-id>` is the output of
   `az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv`.
3. When the workflows run again, start the server with `ph-power`. This renews the credential and takes a backup.

**Next:** if you have no server yet, [Prepare a first install](first-install.md)
