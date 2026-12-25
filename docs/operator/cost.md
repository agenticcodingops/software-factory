# Cost: what you pay, and what each cost alert means

Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use).

**No real bill exists yet.** The amounts on this page are estimates from UK list prices, from
[ADR 0001](../adr/0001-azure-deployment.md#cost-guardrails). Look at **Cost analysis** in the Azure portal
after the first week, and use those numbers.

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

While the VM is on, it costs about £0.14 an hour more with both apps. So 8 hours every day is about £50 a month in
total, and 12 hours every day about £67.

These costs are **not** in the Azure budgets: OpenAI, your Claude and ChatGPT plans, GitHub and Tailscale. Set a
limit at OpenAI yourself.

To pay less than the "off" price, you must [remove the host](teardown.md#destroy-the-host).

## Check your budget before the first month

The budget of the host's resource group is the lower of `pilot_monthly_cap` and `headroom`, but at least 5. Both are in
`config/host-<target>.tfvars.json` ([A12](first-install.md#a12-commit-the-instance-configuration)). Azure stops the VM
when 80 % is spent, and again at 100 %.

**The example values in A12 give a budget of 20.** The disks and the IP address alone take about 15 of it. So with
8 hours a day, expect Azure to stop the VM for the budget after about ten days. `ph-cost-guard` acts some days earlier,
but only at its daily run at 07:00 UTC. That is safe, but it can surprise you. If you want
to use the server every day, decide what you accept and set both values to at least that amount, before the first
deploy. `headroom` is also in `config/instance.tfvars.json`: change it in both files. `ph-deploy` then also asks for
that much free credit: it refuses with `headroom` when the forecast leaves less than `headroom` free.

## What stops the VM

| Who | When | Backup first? | What you see |
| --- | --- | --- | --- |
| `ph-host-monitor` through `ph-power`, or `ph-ops` every two hours from 07:00 to 23:00 UTC | the VM ran for `daily_run_hours` | yes | nothing: this is the normal stop |
| `ph-ops`, at the same times | **30 days after the first deploy**, the date in the VM's `expires` tag has passed | yes | the issue `expires: <target>`, from three days before. See [below](#the-issue-expires-target) |
| `ph-ops`, at the same times | the cost forecast is above 95 % of `monthly_credit` | yes, while the server is healthy | the issue `cost-forecast: <target>` |
| `ph-cost-guard`, every day at 07:00 UTC | the forecast is above 95 %, or a limit below is near | yes, while the server is healthy | for the forecast, the issue. For a limit, only the line `cost thresholds: ...` in the run |
| The Azure budget of the resource group | 80 % and 100 % of the budget are spent | **no** | **no mail and no issue.** The VM is off |
| The Azure budget of the subscription | 85 % and 100 % of `monthly_credit` are spent | **no** | a mail only, and no stop, until `billing_month_verified` is `true`. The default is `false` |
| Azure's schedule | `shutdown_time` | **no** | the issue `dead-man: <target>` until a workflow stops the VM the next time |

`ph-cost-guard` compares the real cost with 80 % and 100 % of the first budget and 85 % and 100 % of the second. It
acts some days early, because Azure reports cost late (`thresholds` in
`hosting/paperclip-hermes/tools/sfwf/ops.py`).

No cost rule deletes anything or asks for a park. After a stop, `ph-power` can start the VM again. While the forecast
is too high, the next `ph-ops` run stops it again.

Azure counts cost with a delay of 8 to 24 hours and
[checks a budget once a day](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets).
So every rule on this page can be a day late. **None of them is a hard limit.**

## What each alert means and what to do

### The issue `cost-forecast: <target>`

Read the text of the issue. There are two kinds.

**"The cost forecast for this billing period is ..."**: Azure expects the **whole subscription** to spend more than
95 % of `monthly_credit`.

1. If the text says `NOT confirmed stopped`, stop the VM now:

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=stop
   ```

2. Open **Cost analysis** for the subscription in the Azure portal. Group by resource group. See what costs the most:
   it may be something else than this server.
3. Remove or stop what you do not need there.
4. Wait. The issue closes itself after a daily run with a low enough forecast, or in the next billing period.
5. Raise `monthly_credit` only if the subscription really has more credit. It is in `config/instance.tfvars.json` and in
   `config/host-<target>.tfvars.json`: change both in one pull request.

Do not run `ph-teardown mode=park` for this. This release cannot bring a parked host back.

**"... evaluation failed closed"**: the check could not read the cost, or a setting is missing. This does not say that
you spent too much. The run is red, and this check stops nothing while it cannot read.

1. Check that `monthly_credit`, `pilot_monthly_cap`, `headroom` and `billing_period_start_day` (1 to 28) are set
   ([A5](first-install.md#a5-fill-in-the-instance-configuration), A12).
2. If they are, wait for the next daily run. If that fails too, report it.
3. Until it works, look at **Cost analysis** yourself.

### The issue `cost-authz: <target>`

Azure refused to show the cost to the workflow. Nothing is known about your spending, and this check stops nothing. The
Azure budgets and the daily stop still work.

1. If the subscription is new, wait: Microsoft says that Cost Management can take
   [up to 48 hours](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets)
   to work.
2. Otherwise run the [A8](first-install.md#a8-create-the-vault-and-identities-trust) `trust` command again, first dry,
   then with `--apply`. It gives the workflow's identity the role **Cost Management Reader** back.
3. The issue closes itself after the next daily run that can read the cost. If it stays open, report it.

### The issue `expires: <target>`

The first deploy gives the VM an `expires` tag, 30 days later. From three days before that date `ph-ops` keeps this issue
open. After the date, **every** `ph-ops` run stops the VM. You can still start it with `ph-power`, but by day it runs for
two hours at most. Nothing is deleted, and each of these stops takes a backup first if the server is healthy.

The issue says `renew through an approved deployment`. **In this release a deployment does not change the date**: Terraform
keeps the first one (`time_static` in `hosting/paperclip-hermes/terraform/modules/host/main.tf`). No step that we have tested
renews it.

1. Report the issue as soon as it opens. Do not wait for the date.
2. Until there is a fix, start the VM when you need it, and expect the stop.

### The mails from Azure about a budget

They go to `operator_email`. The name of the budget says which one it is. If none arrives, look in your junk
mail: [Microsoft names the sender address](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-acm-create-budgets#configure-forecasted-budget-alerts)
that you can allow.

| Budget in the mail | Threshold | Meaning | Do |
| --- | --- | --- | --- |
| `<target>-rg` | 50 % actual | the server used half of its budget | compare with the day of the month |
| `<target>-rg` | 100 % forecast | it will probably reach its budget | use it less, or raise the budget on purpose. Expect a stop at 80 % |
| `<target>-subscription` | 70 % actual | the subscription used 70 % of the credit | look at **Cost analysis** |
| `<target>-subscription` | 85 % or 100 % actual | nearly all of the credit is used | stop the VM with `ph-power` yourself. With the default setting nothing else does it because of this mail |
| `<target>-subscription` | 100 % forecast | the credit will probably not last | as for `cost-forecast` |

If the subscription has a [spending limit](https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/spending-limit)
and the credit ends, Azure stops the VM until the next billing period. Storage becomes read-only: if the vault is in the
same subscription, you can still read the backups, but nothing can write a new one.

**If the VM is off and you do not know why:** look at the last `ph-ops` and `ph-cost-guard` runs. If neither stopped
it, look at the budgets of `<target-rg>` in the Azure portal, and at `shutdown_time`.
