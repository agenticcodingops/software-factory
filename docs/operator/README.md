# See all the steps

This page shows the whole install in order, and then the page for every later task. **Nobody has installed this product on a real server
yet.** The pages come from the code and its tests. When a step behaves differently, stop and report it.

## The first install, in this order

The picture shows the steps from the preparation to the checks, and where you work. The table links to the page of each step.

![Seven steps from top to bottom. 1, on your computer: prepare with steps A1 to A13. 2, on GitHub: approve run 1. It ends red, and this is expected. 3, on the server: enter two secrets. 4, on GitHub: approve run 2. It ends green. 5, in your browser: sign in. 6, on GitHub: allow the ops workflows within 24 hours after run 2. 7: do the live checks, and only then use real data.](../images/first-install.svg)

| Step in the picture | What you do | Page |
| --- | --- | --- |
| Before step 1 | Choose your budget. Step A2 asks for these numbers, and you write them down in A5 and A12 | [Choose your budget](cost.md#check-your-budget-before-the-first-month) |
| 1 | Prepare your accounts and tools, and run the preparation script | [Prepare a first install](first-install.md) |
| 2 to 4 | Approve run 1, enter two secrets, approve run 2 | [Create the server](first-deploy.md) |
| 5 | Sign in and connect the agents | [First sign-in](first-deploy.md#first-sign-in) |
| 6 | Allow the ops workflows, within 24 hours after run 2. From then on the server stops every day | [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step), then [Start and stop the server](start-and-stop.md) |
| 7 | Check the network rules in both logs, finish the install, prove that only approved workflows get access, open a real backup | [Prove that it works](live-checks.md) |
| 7, while you wait | Make three real alerts open | [Prove that the alerts work](alert-drills.md) |
| 7, while you wait | Prepare for a lost login | [Prepare now](break-glass.md#prepare-now-before-you-need-this-page) |
| 7, about 5 days after the last deployment | Run the self-tests. Only when all checks have passed, use data that you can lose | [Run the self-tests](live-checks.md#run-the-self-tests) |

## Later

| When | Page |
| --- | --- |
| A run is red, a command stops, or you do not know what a message means | [Fix a server problem](troubleshooting.md) |
| A deploy run stops | [When the run stops](first-deploy.md#b4-when-the-run-stops) |
| The server is off, or you want to start or stop it | [Start and stop the server](start-and-stop.md) |
| An issue with the label `ops-alert` opens | [Understand an alert](alerts.md): the meaning of each one, and whether it closes by itself |
| A mail or an issue about cost arrives | [What each cost alert means](cost.md#what-each-alert-means-and-what-to-do) |
| The issue `expires: <target>` opens, about 27 days after the last deploy | [Renew the server's expiry date](renewals.md#renew-the-servers-expiry-date) |
| The issue `host-off: <target>` opens | [What to do](cost.md#the-issue-host-off-target) |
| The issue `host-update: <target>` opens | [If an update of Docker or Tailscale fails](automatic-updates.md#if-an-update-of-docker-or-tailscale-fails) |
| You want the server on 24 hours a day (not supported yet) | [Run it 24 hours a day](always-on.md) |
| The GitHub token expires soon | [Renew the GitHub token](renewals.md#renew-the-github-token) |
| You want another time zone, stop time or model | [Change a host setting later](change-settings.md#change-a-host-setting-later) |
| You want a bigger or a smaller server | [Change the server size](change-size.md) |
| You install a newer release | [Install a later release](upgrade.md) |
| The new release does not work, and you want the old one back | [Go back to the old release](upgrade.md#go-back-to-the-old-release), at once: it is possible for 24 hours only |
| You want to know if a temporary role or tag stayed behind in Azure | [Look for roles and tags that stayed behind](live-checks.md#look-for-roles-and-tags-that-stayed-behind) |
| The server is gone, or its data is bad | [Get a working server back](restore.md) |
| You cannot reach the server, or you lost a login | [You are locked out](break-glass.md) |
| You want to move the server to another subscription | Not possible yet: `ph-move` stops at its first phase. The design is in [Moving a target](../../hosting/paperclip-hermes/bootstrap/README.md#moving-a-target) |
| You want to move the vault with the backups and keys | Not possible yet: do not start it, because its last check cannot pass. The design is in [Vault migration](../../hosting/paperclip-hermes/bootstrap/README.md#vault-migration) |
| You want to stop paying | [Remove the server](teardown.md) |
| You tried the product and want nothing of it left | [Remove everything](remove-everything.md) |
| A release turns on a feature that is off now | [Features that are switched off](before-flags.md) |

## How to report

[Open an issue](https://github.com/agenticcodingops/software-factory/issues/new/choose) at `<source-repo>`. **That repository is public.**
Report a weakness that somebody could attack in private instead: see the [security policy](../../SECURITY.md).
These rules hold wherever a page says "report", and for every **Report back** box:

- Never write the URL of a run, an issue or a pull request of your instance repository, also when a page asks for it. It contains
  the names of your organization and your private repository. Write the name of the workflow or the title, and the date and time.
- Replace names, addresses, logins and IDs of Azure, GitHub and Tailscale with `<...>`.
- Never send a secret, a key, a token or the content of your data.

## Words that all pages use

| Word | Meaning |
| --- | --- |
| Host, server | The same thing: the Azure VM with the applications. |
| Target | The short name of a host in the configuration. |
| Instance repository | Your own private repository with the configuration. |
| Tailnet | Your private Tailscale network. Only its members reach the server. |
| Ops workflows | The four that run after the install: `ph-ops`, `ph-power`, `ph-cost-guard` and `ph-backup-verify`. |
| Caller | A short workflow file in your instance repository that starts a workflow of this project at one exact release. |
| Handoff | The step after an install or an upgrade in which you allow the ops workflows of that release. |
| Finalize | The last step of an install or an upgrade. After an upgrade, you cannot go back to the old release any more. |
| Park | Remove the server and keep its data disk. This release cannot bring a parked server back. |
| Fenced | The status of an old server that must stay off, because another server does its work. |

`<...>` is a value that you fill in: see [Values you will use](first-install.md#values-you-will-use). Two values exist only
after run 1 of the install:

- `<host-dns-name>` is the name of the server in your tailnet, for example `<target>.<tailnet>.ts.net`. It is on the **Machines**
  page of the Tailscale admin console, at the machine with the tag `tag:pcpilot`.
- `<vm-id>` is the ID of the VM in Azure. Get it with
  `az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv`.

**Next:** [Choose your budget](cost.md)
