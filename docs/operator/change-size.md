# Change the size of the server

**Before you begin:** the install is finished, also [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) and B7.
Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use); `<host-dns-name>` and `<vm-id>` are in
[Words that all pages use](README.md#words-that-all-pages-use).

Make the server bigger for busy days and smaller for quiet days. One `ph-deploy` run does it, with your approval. Your data stays.

**No size change has run on a real Azure server yet.** It has offline tests only. Do the
[live check](live-checks.md#change-the-size-and-go-back) first, while the server holds only test data.

| Size | vCPU | Memory | For |
| --- | --- | --- | --- |
| `Standard_B2as_v2` | 2 | 8 GiB | one app. The default for one app |
| `Standard_B4as_v2` | 4 | 16 GiB | both apps. The default for both |
| `Standard_B8as_v2` | 8 | 32 GiB | busy days, for example many agent runs at the same time |

The numbers are from [Microsoft's page](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/basv2-series).
Nobody has measured yet how much the apps need. You can also use other sizes of the families Basv2,
[Dasv5](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv5-series) and
[Easv5](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/easv5-series), for example
`Standard_D8as_v5`. All other sizes are refused, because the server needs an x64 processor, a SCSI data disk and at least 8 GiB.

**The apps are away while it runs.** The run first takes a backup, which stops the apps for a short time. Then it turns the server off,
changes the size and starts it again. Nobody has measured how long this takes. After the start, the run waits up to about 20 minutes for a
healthy server. If the new size does not work, it goes back to the old size, and this takes the same time again.

Before you begin:

- The install, or the last upgrade, must be finished, also its [finalize](upgrade.md#7-finalize). Do an upgrade and a size change in two runs.
- Your `ph-deploy` workflow file must know the input `vm_size`. If you installed with v0.10.1 or earlier, do
  [Add the input to an existing installation](#add-the-input-to-an-existing-installation) once.
- If the server is off, start it with [`ph-power`](start-and-stop.md#start-it). Otherwise the run turns it off again at its end.

## 1. Check the Azure quota

You can skip this for a smaller size of the same family.

```sh
az vm list-usage --location <region> --subscription <target-subscription-id> -o table
az vm list-skus --location <region> --size Standard_B8as_v2 --subscription <target-subscription-id> -o table
```

In the first list, look at two rows: `Total Regional vCPUs`, and the family of the new size, for example `BASv2`. Subtract `CurrentValue`
from `Limit`. This is what is free. Your server counts already,
[also when it is off](https://learn.microsoft.com/en-us/azure/virtual-machines/quotas):

- **In the same family**, both rows need the difference. From `Standard_B4as_v2` (4) to `Standard_B8as_v2` (8), 4 must be free.
- **In another family**, the row of that family needs all vCPUs of the new size. `Total Regional vCPUs` needs the difference.

The second command must show the size with `None` under **Restrictions**, or only with `type: Zone`. If the quota is too low,
[ask Azure for more](https://learn.microsoft.com/en-us/azure/quotas/per-vm-quota-requests) first.

## 2. Allow the sizes, once

In `<instance-dir>`, list the sizes that you accept in `config/host-<target>.tfvars.json`. **The size that the server has now must be in the
list too**, or you cannot go back to it:

```sh
git switch main && git pull
git switch -c chore/vm-sizes
```

```json
"allowed_vm_sizes": ["Standard_B2as_v2", "Standard_B4as_v2", "Standard_B8as_v2"],
```

```sh
git add config
git commit -m "chore: allow VM sizes for <target>"
git push origin chore/vm-sizes
gh pr create --repo <org>/<instance-repo> --base main --head chore/vm-sizes --fill
```

Expected: `ph-plan` is green. Then [review and merge](first-install.md#review-and-merge). The merge starts a `ph-deploy` run. The list does
not need it: reject it, or approve it if you also want to renew the [expiry date](renewals.md#renew-the-servers-expiry-date). Do not leave it open,
because the next run waits behind it.

## 3. Change it

1. Check the [budget for a bigger server](cost.md#budget-for-a-bigger-server). If it is too low, Azure or a workflow stops the server
   before the end of the month.
2. Check that it is more than 150 minutes before `shutdown_time`, and that nobody works with the apps.
3. Dispatch, with the new size:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f vm_size=Standard_B8as_v2
   ```

   Until Azure has a cost forecast, add `-f override_cost=true`.
4. **Read the cost before you approve.** Open the run. The job `resolve` has written the cost to the summary, below the list of jobs: the price
   per hour and for 30 days of the configured size (`vm_size`, or the default) and of the size that you ask for, then your budget and your
   `monthly_credit`. The prices are in US dollars and without the disks. Your budget is in the currency of your subscription: if that is not US dollars,
   convert the prices first. A line with `WARNING` means that the new size is too expensive for your limits. `price unavailable` does not stop the run.
5. Approve it as in [B2](first-deploy.md#b2-dispatch-and-approve).

   Expected in the log of the `deploy` job, between other lines:

   | Line | Meaning |
   | --- | --- |
   | `VM size: Standard_B8as_v2, from the input vm_size of this run` | the size that this run wants |
   | `mode: reapply` | the release stays the same |
   | `pre-upgrade backup: ok` | the backup is done. Without it, the size does not change |
   | `VM size: changing Standard_B4as_v2 to Standard_B8as_v2; the host is off for some minutes` | the change begins |
   | `VM size: Standard_B8as_v2; the host is healthy` | the server runs on the new size |
   | `host applied`, then `health: healthy` | Terraform agrees, and the apps work |
   | `expires: renewed to <date>; ...` | the [expiry date](renewals.md#renew-the-servers-expiry-date) is 30 days after this run |

   If the server has this size already, there is no line `VM size: changing`, and the server stays on.
6. Check the number of processors. Expected: `8`.

   ```sh
   tailscale ssh admin@<host-dns-name> nproc
   ```

**To go back**, do the same with `-f vm_size=Standard_B4as_v2`. Nothing does this for you on a timer.

**Later runs keep the size** while it is in `allowed_vm_sizes`. They say
`VM size: Standard_B8as_v2 is kept, because the server has it now and allowed_vm_sizes lists it; ...`. If you take the size out of the list,
the next approved `ph-deploy` run changes the server back to `vm_size`, or to the default for your apps, and `ph-plan` says so before.

## The other way: change `vm_size` by pull request

Use this if you want one fixed size and no `allowed_vm_sizes`. Do step 1, then set the size in `config/host-<target>.tfvars.json`:

```json
"vm_size": "Standard_B8as_v2",
```

`ph-plan` shows the change and the cost lines on the pull request. The merge starts a `ph-deploy` run: approve it. It changes the size in the
same safe order.

**With `allowed_vm_sizes`, this does nothing** while the size of the server is in the list: that size is kept. Use the input then.

## If the run stops with `resize-failed`

The run also opens the issue `deploy-failed: <target>` with the same text. The text begins with the reason. The data disk is not touched.

| The text says | What to do |
| --- | --- |
| `The host runs on the old size ...` | The apps work as before. If you changed `vm_size` on `main`, set it back in a pull request: otherwise each later `ph-deploy` run tries again. Check the quota as in step 1. If it is enough, Azure has no free capacity for this size now: try again on another day, or use another size |
| `the host was not healthy before the size change, so this run did not change the size ...` | You asked for an upgrade and a new size in one run. Do the upgrade first: dispatch without `vm_size`. If you changed `vm_size` on `main`, set it back to the size in the text first. Change the size when the upgrade is finished |
| `The host runs on the old size ..., but it is not healthy` | Run `tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl health`, and report what it says |
| **`THE HOST IS OFF`** or `THE HOST DOES NOT RUN` | **The apps are away until you act.** Check the quota, then start the server with [`ph-power`](start-and-stop.md#start-it). The text has the exact command, and the size that Azure shows now. If it does not start, dispatch `ph-deploy` with another size, as in step 3, for example the one that worked before. Without `allowed_vm_sizes`, change `vm_size` on `main` instead. The run turns the server off again at its end, because it was off: then start it with `ph-power` |

After the next good run, close the issue by hand if it is still open.

**If you cancel the run** while it changes the size, the server can stay off, on the old or the new size. The issue `host-run-cancelled: <target>` says so.
Dispatch the same command again. A server that was off when this run began is off again at its end, so start it with `ph-power` then. The issue has the exact command.

## Add the input to an existing installation

Only for an installation that began with v0.10.1 or earlier. No workflow and no update tool adds the input for you.

**First [install a later release](upgrade.md), up to and with its [finalize](upgrade.md#7-finalize).** GitHub
[refuses](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onworkflow_callinputs) every `ph-deploy` run if your file passes
an input that the installed release does not know. This is also why the input must not be there while you may still go back to the old release.

1. In `<instance-dir>`, start a branch:

   ```sh
   git switch main && git pull
   git switch -c chore/vm-size-input
   ```

2. In `.github/workflows/ph-deploy.yml`, add these three lines below the block `finalize_handoff:` that is under `inputs:`. Keep the spaces:

   ```yaml
         vm_size:
           required: false
           type: string
   ```

   Add this line at the end of the file, below `finalize_handoff: ...`:

   ```yaml
         vm_size: ${{ inputs.vm_size }}
   ```

   The first line of each block starts with six spaces.
3. Copy the new schema, so that your editor knows the setting. `B` is the variable of [A2](first-install.md#a2-create-the-instance-directory), and
   the public checkout is at the new release:

   ```sh
   cp "$(dirname "$B")/../../../templates/instance/schemas/host.tfvars.schema.json" schemas/
   ```

4. Commit, push and open a pull request:

   ```sh
   git add .github/workflows/ph-deploy.yml schemas
   git commit -m "chore: add the vm_size input"
   git push origin chore/vm-size-input
   gh pr create --repo <org>/<instance-repo> --base main --head chore/vm-size-input --fill
   ```

   Expected: `ph-plan` is **red** and opens the issue `Workflow shape suspect`. This is right: it reports each change to a workflow file that is more
   than a new release. Compare your file with the template:

   ```sh
   diff "$(dirname "$B")/../../../templates/instance/.github/workflows/ph-deploy.yml" .github/workflows/ph-deploy.yml
   ```

   Expected: only the line with `uses:` differs. Then [review and merge](first-install.md#review-and-merge), and close the issue. The merge starts a
   `ph-deploy` run that stops with `default-target-missing`: close its alert issue too.

**Next:** [What the server costs](cost.md) · [Operator pages](README.md)
