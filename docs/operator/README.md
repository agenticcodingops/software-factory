# Operator pages: which page to read when

**Nobody has installed this product on a real server yet.** These pages come from the code and its tests. When a step
behaves differently, stop and report it.

## The first install, in this order

The boxes say where you work. The words on the arrows say what must be true before you go on.

```mermaid
flowchart TD
    A["Your computer: accounts, tools, budget,<br/>and your instance repository<br/>First install, up to A5"] --> B["Your computer: create the vault and<br/>the identities, connect Tailscale<br/>First install, A6 to A13"]
    B -->|"ph-plan is green"| C["GitHub: approve run 1<br/>First deploy, B1 to B3"]
    C -->|"the run ends red: expected"| D["The server, over Tailscale:<br/>enter two secrets<br/>First deploy, B3a"]
    D --> E["GitHub: approve run 2<br/>First deploy, B3a"]
    E -->|"the run ends green"| F["Your browser: sign in<br/>First deploy, B5"]
    F -->|"within 24 hours after run 2"| G["GitHub: allow the ops workflows<br/>First deploy, B6"]
    G --> H["Live checks, then real data"]
```

| Step | Page |
| --- | --- |
| 1. Choose your budget. You need the numbers in A5 and A12 | [Cost](cost.md#check-your-budget-before-the-first-month) |
| 2. Prepare your accounts and run the bootstrap | [First install](first-install.md) |
| 3. Create the host, sign in, hand off the scheduled workflows | [First deploy](first-deploy.md) |
| 4. Prove that it works, before you put real data on it | [Live checks](live-checks.md): does the server's Tailscale policy match (Q-D), close the install (C1), no access for a workflow that is not approved (P1), open a real backup (restore drill), and the self-tests |
| 5. Prove that the alerts work | [Alert drills](alert-drills.md) |
| 6. Prepare for a lost login | [Break glass](break-glass.md#prepare-now-before-you-need-this-page) |

## Later

| When | Page |
| --- | --- |
| A run is red, a command stops, or you do not know what a message means | [When something goes wrong](troubleshooting.md) |
| A deploy run stops | [When the run stops](first-deploy.md#b4-when-the-run-stops) |
| The server is off, or you want to start or stop it | [Start and stop the server](start-and-stop.md) |
| An issue with the label `ops-alert` opens | [Alert issues](alerts.md): the meaning of each one, and whether it closes by itself |
| A mail or an issue about cost arrives | [Cost](cost.md#what-each-alert-means-and-what-to-do) |
| The issue `expires: <target>` opens, about 27 days after the last deploy | [Renew the server's expiry date](renewals.md#renew-the-servers-expiry-date) |
| The issue `host-off: <target>` opens | [What to do](cost.md#the-issue-host-off-target) |
| The issue `host-update: <target>` opens | [If an update of Docker or Tailscale fails](automatic-updates.md#if-an-update-of-docker-or-tailscale-fails) |
| You want the server on 24 hours a day (not supported yet) | [Run the server 24 hours a day](always-on.md) |
| The GitHub token expires soon | [Renew the GitHub token](renewals.md#renew-the-github-token) |
| You want another time zone, stop time or model | [Change a host setting later](change-settings.md#change-a-host-setting-later) |
| You want a bigger or a smaller server | [Change the size](change-size.md) |
| You install a newer release | [Install a later release](upgrade.md) |
| The new release does not work, and you want the old one back | [Upgrade, step 5](upgrade.md#5-check-the-applications), at once: it is possible for 24 hours only |
| You want to know if a temporary role or tag stayed behind in Azure | [Look for roles and tags that stayed behind](live-checks.md#look-for-roles-and-tags-that-stayed-behind) |
| The server is gone, or its data is bad | [Restore](restore.md) |
| You cannot reach the server, or you lost a login | [Break glass](break-glass.md) |
| You want to move the server to another subscription | Not possible yet: `ph-move` stops at its first phase. The design is in [Moving a target](../../hosting/paperclip-hermes/bootstrap/README.md#moving-a-target) |
| You want to move the vault with the backups and keys | Not possible yet: do not start it, because its last check cannot pass. The design is in [Vault migration](../../hosting/paperclip-hermes/bootstrap/README.md#vault-migration) |
| You want to stop paying | [Teardown](teardown.md) |
| You tried the product and want nothing of it left | [Remove everything](remove-everything.md) |
| A release turns on a feature that is off now | [Before a flag is turned on](before-flags.md) |

## How to report

[Open an issue](https://github.com/agenticcodingops/software-factory/issues/new/choose) at `<source-repo>`. **That repository is public.**
Report a weakness that somebody could attack in private instead: see the [security policy](../../SECURITY.md).
These rules hold wherever a page says "report", and for every **Report back** box:

- Never write the URL of a run, an issue or a pull request of your instance repository, also when a page asks for it. It contains
  the names of your organization and your private repository. Write the name of the workflow or the title, and the date and time.
- Replace names, addresses, logins and IDs of Azure, GitHub and Tailscale with `<...>`.
- Never send a secret, a key, a token or the content of your data.

## Words that all pages use

- **Host** and **server** are the same: the Azure VM with the applications.
- **Target** is the short name of a host in the configuration.
- **Instance repository** is your own private repository with the configuration.
- **Tailnet** is your private Tailscale network. Only its members reach the server.
- **Ops workflows** are the four that run after the install: `ph-ops`, `ph-power`, `ph-cost-guard` and `ph-backup-verify`.
- **Caller** is a short workflow file in your instance repository that starts a workflow of this project at one exact release.
- **Handoff** is the step after an install or an upgrade in which you allow the ops workflows of that release.
- **Finalize** is the last step of an install or an upgrade. After an upgrade, you cannot go back to the old release any more.
- **Park** means: remove the server and keep its data disk. This release cannot bring a parked server back.
- **Fenced** is the status of an old server that must stay off, because another server does its work.
- `<...>` is a value that you fill in: see [Values you will use](first-install.md#values-you-will-use). Two values come only after
  the install:
  - `<host-dns-name>` is the name of the server in your tailnet, for example `<target>.<tailnet>.ts.net`. It is on the **Machines**
    page of the Tailscale admin console, at the machine with the tag `tag:pcpilot`.
  - `<vm-id>` is the ID of the VM in Azure. Get it with
    `az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv`.

[All documentation](../README.md)
