# Operator pages: which page to read when

**Nobody has installed this product on a real server yet.** These pages come from the code and its tests. When a step
behaves differently, stop and report it.

## The first install, in this order

| Step | Page |
| --- | --- |
| 1. Choose your budget. You need the numbers in A5 and A12 | [Cost](cost.md#check-your-budget-before-the-first-month) |
| 2. Prepare your accounts and run the bootstrap | [First install](first-install.md) |
| 3. Create the host, sign in, hand off the scheduled workflows | [First deploy](first-deploy.md) |
| 4. Prove that it works, before you put real data on it | [Live checks](live-checks.md): Q-D, C1, P1, the restore drill and the self-tests |
| 5. Prove that the alerts work | [Alert drills](alert-drills.md) |
| 6. Prepare for a lost login | [Break glass](break-glass.md#prepare-now-before-you-need-this-page) |

## Later

| When | Page |
| --- | --- |
| A run is red, a command stops, or you do not know what a message means | [When something goes wrong](troubleshooting.md) |
| A deploy run stops | [When the run stops](first-deploy.md#b4-when-the-run-stops) |
| The server is off, or you want to start it | [Start the host again](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step), at the end of B6 |
| An issue with the label `ops-alert` opens | [Alert issues](alerts.md): the meaning of each one, and whether it closes by itself |
| A mail or an issue about cost arrives | [Cost](cost.md#what-each-alert-means-and-what-to-do) |
| The issue `expires: <target>` opens, about 27 days after the last deploy | [Renew the server's expiry date](first-deploy.md#renew-the-servers-expiry-date) |
| The issue `host-off: <target>` opens | [What to do](cost.md#the-issue-host-off-target) |
| The issue `host-update: <target>` opens | [If an update of Docker or Tailscale fails](first-deploy.md#if-an-update-of-docker-or-tailscale-fails) |
| You want the server on 24 hours a day (not supported yet) | [Run the server 24 hours a day](first-deploy.md#run-the-server-24-hours-a-day) |
| The GitHub token expires soon | [Renew the GitHub token](first-deploy.md#renew-the-github-token) |
| You want another time zone, stop time or model | [Change a host setting later](first-deploy.md#change-a-host-setting-later) |
| You want a bigger or a smaller server | [Change the size](first-deploy.md#change-the-size) |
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
- `<...>` is a value that you fill in: see [Values you will use](first-install.md#values-you-will-use).
