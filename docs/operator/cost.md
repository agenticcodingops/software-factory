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
total, and 12 hours every day about £67. [ADR 0003](../adr/0003-hosting-options.md) uses newer prices and comes to about £40
for 8 hours. Plan with the higher number until your first real bill.

These costs are **not** in the Azure budgets: OpenAI, your Claude and ChatGPT plans, GitHub and Tailscale. Set a
limit at OpenAI yourself, and turn on **Enforce a hard limit** there. Without it, the limit only warns, and
[requests continue](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform).

**GitHub Actions costs money too in a private repository.** `ph-host-monitor` runs two jobs every 15 minutes, day and night, and GitHub
[counts at least one minute for each job](https://docs.github.com/en/billing/reference/actions-runner-pricing). That is about
5,760 minutes, or about 35 US dollars, a month at the list price of $0.006 a minute. The other workflows add a little. GitHub
Enterprise Cloud
[includes 300 US dollars a month](https://docs.github.com/en/billing/concepts/product-billing/github-actions), for all
repositories of the organization together. When that is used up, GitHub can stop all workflows, for example
because of a budget. **Then no workflow stops the server, backs it up or sends an alert.** Only `shutdown_time` and
the Azure budgets still work. So look at the Actions usage and budget of `<org>` now, and once a month.

To pay less than the "off" price, you must [remove the host](teardown.md#destroy-the-host).

## Check your budget before the first month

The budget of the host's resource group is the lower of `pilot_monthly_cap` and `headroom`, rounded down, but at least 5.
Both are in `config/host-<target>.tfvars.json` ([A12](first-install.md#a12-commit-the-instance-configuration)). Azure
stops the VM when 80 % is spent, and again at 100 %.

If you write `"override_cost": true` in that file, `headroom` does not count: a cap of 80 and a headroom of 50 then give a
budget of 80, not 50. The input `override_cost` of a `ph-deploy` run does not change the budget. It only skips the
`headroom` check of that run.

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

- `headroom` is also the credit that must stay free: `ph-deploy` refuses with `headroom` when the forecast of the
  whole subscription leaves less than that.
- `monthly_credit` is the most that the whole subscription may cost in a month. It must be at least `headroom` plus that
  forecast. For example, a server that costs 50 and a headroom of 80 need at least 130, plus everything else in the
  subscription. The example has 150, so about 20 is left for the vault and everything else.
- When that forecast is above 95 % of `monthly_credit`, the workflows stop the VM too. With 150 that is 142.50, far above
  the cost of this server alone.

## What stops the VM

| Who | When | Tries a backup first? | What you see |
| --- | --- | --- | --- |
| `ph-host-monitor` through `ph-power`, or `ph-ops` every two hours from 07:00 to 23:00 UTC | the VM ran for `daily_run_hours` | yes | nothing: this is the normal stop |
| `ph-ops`, at the same times | **30 days after the last `ph-deploy` run that ended well**: the date in the VM's `expires` tag has passed | yes | the issue `expires: <target>`, from three days before. See [below](#the-issue-expires-target) |
| `ph-ops`, at the same times | the cost forecast is above 95 % of `monthly_credit` | yes | the issue `cost-forecast: <target>` |
| `ph-cost-guard`, every day at 07:00 UTC | the forecast is above 95 %, or a limit below is near | yes | for the forecast, the issue. For a limit, only the line `cost thresholds: ...` in the run |
| The Azure budget of the resource group | 80 % and 100 % of the budget are spent. At 80 %, not during maintenance (see below) | **no** | **no mail and no issue** ([#186](https://github.com/agenticcodingops/software-factory/issues/186)). The VM is off |
| The Azure budget of the subscription | 85 % and 100 % of `monthly_credit` are spent | **no** | a mail only, and no stop, until `billing_month_verified` is `true`. The default is `false` |
| Azure's schedule | `shutdown_time` | **no** | the issue `dead-man: <target>` until a workflow stops the VM the next time |

**"Yes" is not a guarantee.** If the backup fails, or the server does not answer, the workflow stops the VM all the same.
Nothing is deleted: the data stays on the disk, but the newest changes are in no backup. The run is then red. After a failed
backup you also see the issue `backup-failed: <target>`. Start the server with `ph-power`: this takes a new backup. If the
run is green, close the issue. If not, report it.

`ph-cost-guard` compares the real cost with 80 % and 100 % of the first budget and 85 % and 100 % of the second. It
acts some days early, because Azure reports cost late (`thresholds` in
`hosting/paperclip-hermes/tools/sfwf/ops.py`).

**During maintenance**, Azure does not stop the VM at 80 % of the first budget or 85 % of the second. Maintenance is the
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
4. Wait. The issue closes itself after a daily run with a low enough forecast, or in the next billing period.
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

1. Check that `monthly_credit`, `pilot_monthly_cap`, `headroom` and `billing_period_start_day` (1 to 28) are set
   ([A5](first-install.md#a5-fill-in-the-instance-configuration), A12).
2. If they are, wait for the next daily run. In the first 48 hours of a new subscription, Azure can answer no cost question at all:
   then wait until they are over. If it still fails after that, report it.
3. Until it works, look at **Cost analysis** yourself.

### The issue `cost-authz: <target>`

Azure refused to show the cost to the workflow. Nothing is known about your spending, and this check stops nothing. The
Azure budgets and the daily stop still work.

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
two hours at most. Nothing is deleted, and each of these stops takes a backup first if the server is healthy.

Run the command in the issue and approve the run. The steps are in
[Renew the server's expiry date](first-deploy.md#renew-the-servers-expiry-date).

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
it, look at the budgets of `<target-rg>` in the Azure portal, and at `shutdown_time`.
