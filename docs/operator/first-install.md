# Prepare a first install

On this page you prepare your accounts, your tools, GitHub, Azure and Tailscale. At the end, everything is ready for the server, but
the server does not exist yet. The A steps are here. The B steps on the [next page](first-deploy.md) create the server.

**Nobody has done these steps on a real server yet.** They come from the code and its tests. Where a step says **If you see**, only
a real install can show what happens: the note says what to look for and what to report. When something behaves differently, stop and report
it, and do not work around it.

You need, before anything else:

- **An organization on GitHub Enterprise.** Your configuration goes into a private repository, and each
  deployment waits there for an approval. In a private repository, GitHub offers
  [required reviewers](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)
  only with Enterprise. The bootstrap stops with a Free, Pro or Team plan.
- **One Azure subscription.** Two are recommended: then the backups and keys do not share a spending limit with the
  server. [A8](#a8-create-the-vault-and-identities-trust) says what is different with one.
- **Your budget numbers** from [Choose your budget](cost.md#check-your-budget-before-the-first-month). A2 asks for them.

Two decisions come before the first step, because they change what you need and what you type:

1. Who approves your changes: a second person, or you alone. See [Who approves a pull request](#who-approves-a-pull-request).
2. Whether an Azure budget may stop the server. This is the normal way, and it needs the Entra role Application Administrator. If you cannot get that role,
   read [Install without the budget webhook](#install-without-the-budget-webhook) now.

## What you do on this page

Do the steps in this order. "Bootstrap" is the script `sf-bootstrap.sh` that you run on your computer.

| Step | What it gives you | Where you work |
| --- | --- | --- |
| [Prerequisites](#prerequisites) | Accounts, keys and tools | GitHub, Azure, Tailscale, your computer |
| [A1](#a1-check-out-the-release) | The code of the release on your computer | Your computer |
| [A2](#a2-create-the-instance-directory) | A private folder for your configuration, and a [check](#check-before-you-create-anything) of your values | Your computer |
| [A3](#a3-create-the-instance-repository-init) | Your private instance repository | Your computer and GitHub |
| [A4](#a4-make-the-instance-directory-a-working-copy) | The folder connected to that repository | Your computer |
| [A5](#a5-fill-in-the-instance-configuration) | Your settings | Your computer |
| [A6](#a6-probe-the-workflow-refs-oidc-probe) | Proof of how GitHub names your workflows | Your computer and GitHub |
| [A7](#a7-create-the-cost-query) | The question about your costs that A8 asks Azure | Your computer |
| [A8](#a8-create-the-vault-and-identities-trust) | The vault, the state storage and the identities in Azure | Your computer |
| [A9](#a9-create-the-backup-key-age-key) | The key that opens your backups | Your computer and your password manager |
| [A10](#a10-federate-tailscale-tailscale) | Access to Tailscale for the workflows | Your computer and Tailscale |
| [A11](#a11-rulesets-and-the-merge-gate-rulesets) | Rules that protect `main` | Your computer and GitHub |
| [A12](#a12-commit-the-instance-configuration) | The settings of the server, on `main` | Your computer and GitHub |
| [A13](#a13-tailnet-baseline-and-hardening) | The strict network rules, on `main` | GitHub and Tailscale |

## Prerequisites

**For a company, or with personal data:** first read [Company data and AI providers](../site/company-data.md). It says which
contract, plan and region you need.

### Accounts and permissions

1. **GitHub.** An organization on **GitHub Enterprise**. `init` refuses Free, Pro and Team plans.
   You must be an organization owner, because `init` creates the private repository, sets its
   environments, its OIDC subject template and its Actions permissions.
   - Set a [GitHub usage alert](cost.md#set-a-github-usage-alert) on this day: the workflows use Actions minutes.
   - The organization's Actions policy must enable Actions for all repositories or for selected
     ones (then add the instance repository after `init` creates it).
   - If the policy allows only selected actions, it must allow
     `<source-repo>/.github/workflows/*@<release-sha>`. Also select **Allow actions created by GitHub**,
     or allow `actions/checkout@*`: the workflows themselves use `actions/checkout`.
2. **Azure.** Your own user login (not a service principal) with the **Owner** role on the
   vault subscription and on the target subscription. `trust` checks this with
   `az role assignment list` and refuses otherwise. A subscription with a monthly credit and a
   pay-as-you-go subscription both work: see `monthly_credit` in [A5](#a5-fill-in-the-instance-configuration).
   - **Some types of target subscription cannot pass the cost checks**, for example Azure for Students, Azure
     Sponsorship and classic CSP subscriptions: Microsoft's
     [list](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data#supported-microsoft-azure-offers)
     names all that have no cost data. `trust` (step A8) then always ends with a refusal, and no option skips it.
   - **Only the public Azure cloud works**, not [Azure Government](https://learn.microsoft.com/en-us/azure/azure-government/compare-azure-government-global-azure)
     or [Azure in China](https://learn.microsoft.com/en-us/azure/china/resources-developer-guide). They use other
     addresses, and the addresses of the public cloud are fixed in the code.
3. **Microsoft Entra ID**, in the target subscription's tenant: the **Application
   Administrator** role, to create the app registration for the budget alert webhook and give
   Azure Monitor's service principal a role on it (step A12 item 2). Microsoft's secure webhook
   procedure requires that role. After v0.11.0, you need the role only with the budget webhook, which is on by
   default. If you cannot get it, read [Install without the budget webhook](#install-without-the-budget-webhook)
   now: Azure then does not stop the server when it costs too much.
4. **Tailscale.** Admin of the tailnet the host will join, with MagicDNS and HTTPS certificates
   turned on (admin console, DNS page). You need the right to create API access tokens and to
   edit the policy file.
   - **Do you use Tailscale already? Consider a separate tailnet for this server**, because the setup changes the
     policy file for all your devices and then locks its editor ([A13](#a13-tailnet-baseline-and-hardening), item 2).
     A computer can [switch between tailnets](https://tailscale.com/docs/features/client/fast-user-switching), but it
     is connected to only one at a time.
5. **A computer in that tailnet**, signed in as `<tailnet-login>`. Only this login may reach the host,
   and you need it halfway through the first install and for every sign-in. It can be the machine that
   you use for the bootstrap. Install the Tailscale client on it and run `sudo tailscale up`.
   Expected: `tailscale status` lists the computer with your login. The computer also needs an OpenSSH
   client (`ssh`), because `tailscale ssh` starts it. On a Mac, install the **Standalone** Tailscale
   client from [pkgs.tailscale.com](https://pkgs.tailscale.com): the App Store build has no
   `tailscale ssh`.

   **On Windows**, install the [Windows client](https://tailscale.com/download/windows), and no client inside
   WSL: [Tailscale advises against both](https://tailscale.com/docs/install/windows/wsl2), and with a client only
   in WSL the browser on Windows cannot open the host's pages. Sign in from the Tailscale icon in the
   taskbar instead of with `sudo tailscale up`. Run every command of these guides that starts with `tailscale` in
   Windows PowerShell, on one line without a `\` at a line end. If such a command ends with `| jq ...`, leave that
   part out and read the whole output. Everything else stays in WSL.

### Application accounts

The first run on the next page stops once and asks for two secrets. Prepare these now. Keep the
two secrets in your password manager: they go only into a prompt on the host, never into a file, a
command argument, an issue or a workflow input.

1. **A second GitHub account**, `<machine-user>`. The agents act as the account that owns their token, so
   this must not be your own account. With your own token, the agents could do in the fixture repository
   what you may do, including any ruleset bypass that you have, and GitHub would not let you approve
   their pull requests, because they would be yours. There is no safe way to install with one account,
   also not if you work alone. This account can cost a second paid seat: GitHub bills
   [each member](https://docs.github.com/en/billing/reference/github-license-users) of an organization with a paid plan.
2. **The fixture repository**, `<fixture-repository>`: one GitHub repository that the agents may change.
   Use one that holds nothing you cannot lose.
   - Create it in an organization, and make `<machine-user>` a member of that organization. A
     fine-grained token does not work for an outside collaborator.
   - Give `<machine-user>` the **Write** role on the repository, never **Maintain** or **Admin**.
   - Give its default branch a ruleset that requires a pull request, approval of the latest push and
     your CI checks, and that lets only you update the branch. `<machine-user>` must not be on the
     bypass list, also not through a team or a role. You review and merge what the agents propose.
3. **A GitHub token for that repository.** Sign in to GitHub as `<machine-user>`, open **Settings**,
   **Developer settings**, **Personal access tokens**, **Fine-grained tokens** and create a token with:
   - the organization of `<fixture-repository>` as the resource owner (an organization owner may have to
     approve the token first);
   - an expiry of 30 days. The host refuses a token that has no expiry. Before it expires,
     [renew it](renewals.md#renew-the-github-token);
   - access to only `<fixture-repository>`;
   - the repository permissions **Contents**, **Issues** and **Pull requests**: read and write.
     **Metadata**: read is added for you.
4. **An API key for Hermes**, only if you install Hermes. Choose one provider. If you are not sure, take
   OpenAI. Azure OpenAI and Anthropic need a release later than v0.10.1. They have offline tests only: no
   live call is recorded yet.
   - **OpenAI.** Create an OpenAI API project with a monthly
     spend limit, and a key in that project. Turn on **Enforce a hard limit**: without it, the limit only
     warns, and [requests continue](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform). A ChatGPT subscription is not an API key.
   - **Azure OpenAI.** You need a resource whose address has the form `https://<name>.openai.azure.com`.
     Other forms of the address are not possible. Deploy a model there, and give the deployment the **same
     name as the model**: Hermes reads this name to choose the API. **Take a model whose name starts with `gpt-5`**,
     for example `gpt-5-mini`: Azure still has it, and lists its
     [retirement date](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule).
     For a name with `gpt-6`, this Hermes uses the Chat Completions API. OpenAI says that
     [tools do not work there with `gpt-6.1-terra`](https://developers.openai.com/api/docs/models/gpt-6.1-terra), and
     Hermes needs tools. This was not tried on Azure. Copy one of the two keys of the resource. The [deployment type](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/deployment-types)
     (Global, Data Zone or regional) decides where Azure processes your prompts. With a Global type, this
     can be any Azure region. The region of the server does not matter. This use can [stop the server](cost.md#what-stops-the-vm).
   - **Anthropic.** Prices depend on the model and can depend on the length of the prompt:
     [Claude Haiku 5.5](https://platform.claude.com/docs/en/models/haiku-5-5/overview) costs five times as
     much above 100,000 tokens. In the Claude Console, create a workspace with a monthly
     [spend limit](https://platform.claude.com/docs/en/manage-claude/workspaces#setting-workspace-limits). Then create an
     [API key that is scoped to this one workspace](https://platform.claude.com/docs/en/manage-claude/api-keys#scope).
     A key for the whole organization does not work, because Hermes does not name a workspace in its
     requests. An admin key or the login of a Claude plan is refused. The monthly
     [API credit](../adr/0003-hosting-options.md#plans-that-include-api-credit) of some Claude plans can
     pay for this key.
5. **A model name**, `<hermes-model>`, that this key may use. For Azure OpenAI, it is the name of your
   deployment. The install needs a name even without Hermes. It checks only the form of the name, so a
   model that the key cannot use fails later, when Hermes answers.

   **Providers retire models.** OpenAI shut down `gpt-5-mini`, the example in releases up to v0.11.0, on
   11 December 2026. Before you install, look for the name in your provider's list:
   [OpenAI](https://developers.openai.com/api/docs/deprecations),
   [Azure OpenAI](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule) or
   [Anthropic](https://platform.claude.com/docs/en/about-claude/model-deprecations). OpenAI lists only models that it
   retires, so it is good if yours is not in the list. If the date has passed or is near, take the replacement that the
   list names, but for Azure OpenAI only a name that starts with `gpt-5`. Compare the prices first. To change the model
   later, see [Change a host setting later](change-settings.md#change-a-host-setting-later).

### Local tools

Use a Linux machine for the bootstrap (the bootstrap uses Linux file locking). Install:

| Tool | Version | Used for |
| --- | --- | --- |
| Bash | any current | `sf-bootstrap.sh` |
| Python | 3.11 or later, with PyYAML | bootstrap and the handoff tool |
| Azure CLI (`az`) | current, from [Microsoft's package](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli-linux) | your Owner login |
| GitHub CLI (`gh`) | 2.81 or later, from [GitHub's own package](https://github.com/cli/cli/blob/trunk/docs/install_linux.md). The `gh` in Ubuntu's packages is too old | your own login, and the check of the release in A1 |
| Terraform | 1.17.2 exactly, from [HashiCorp](https://developer.hashicorp.com/terraform/install). `terraform version` shows it | trust stack |
| age (`age`, `age-keygen`) | current | backup key. `age-key` always makes a classic X25519 key, because the host's age cannot use the post-quantum keys that age 1.4 makes by default |
| curl, git, sha256sum, perl, jq | any current | checks in this guide |
| Tailscale client (on a Mac, not the App Store build) | current | SSH to the host after the join, on your computer in the tailnet |
| OpenSSH client (`ssh`, `ssh-keygen`) | any current | `tailscale ssh` starts `ssh`, on the same computer; `ssh-keygen` makes the key in A12 |

Then sign in:

```sh
az login
gh auth login --hostname github.com --git-protocol https --scopes workflow,admin:org
gh auth setup-git
git config --global user.name "<your name>"
git config --global user.email "<your e-mail address>"
```

Every commit shows this name and address. To keep your address private, use the one that ends with
`@users.noreply.github.com`: GitHub shows it under
[Settings, Emails](https://github.com/settings/emails).

Both scopes are required. With `workflow`, the bootstrap and your own pushes can write files under
`.github/workflows/`. With `admin:org`, the bootstrap can see the organization's plan and its Actions
policy (step A3) and its rulesets (step A11). If you are signed in already, add them with
`gh auth refresh --hostname github.com --scopes workflow,admin:org`. `gh auth setup-git` lets
`git push` use this login.

Expected: `gh api user --jq .login` prints `<operator-login>`, and `gh auth status` lists both
`workflow` and `admin:org` under the token scopes. `gh release verify --help` prints a help text that
starts with `Verify that a GitHub Release`; if it does not, `gh` is too old. The bootstrap refuses any
GitHub write when the signed-in user is not the operator.

## Who approves a review

Every "approve" of a `production` or `restore` review on this page and the next ones must be done by a login in `<reviewer-login>`. `init` sets both environments to exactly those
reviewers and, when there are two or more, turns on GitHub's "prevent self-review"
(`configure_environments` in `hosting/paperclip-hermes/bootstrap/bootstrap.py`), so the login that
started the run cannot approve it. Bootstrap starts its probe runs as `<operator-login>`, and you
dispatch the workflows yourself, so:

- one reviewer: that reviewer approves;
- two or more reviewers: a reviewer **other than the login that started the run** approves. If
  only you are available, the run waits; ask another reviewer.

### Who approves a pull request

**Make this decision before you start.** From step A11 on, a ruleset protects
`main` of the instance repository. Every pull request then needs an approval from somebody other than its
author. If it changes a file in `.github/` or `config/`, `bootstrap.json` or `renovate.json`, that must be
a login in `<reviewer-login>`. One exception: when `init` prints `MERGE MODE required-workflow`,
`<machine-user>` can approve a pull request that only moves the workflow callers to another release.
Bootstrap and your own pushes open pull requests as
`<operator-login>`, and
[GitHub does not let an author approve their own pull request](https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/approving-a-pull-request-with-required-reviews).
Choose one of these two ways:

- **With a second person (recommended, and the right choice for a team).** `<reviewer-login>` contains
  at least one login that is not `<operator-login>`. Nobody can bypass the rule. That second login:
  - needs the **Write** role on the instance repository. Give it as soon as A3 has created the
    repository; an organization owner has it already. If `init` in A3 stops while it sets the reviewers,
    give the role and run the same command again;
  - must not be `<machine-user>`. The agents hold a token of that account, and bootstrap refuses a
    reviewer as `--machine-user`.
- **If you work alone.** `<reviewer-login>` is exactly `<operator-login>`, and in A11 you add
  `--solo-operator`. You can then merge pull requests in the instance repository without an approval.
  Nobody else can: a change to `.github/`, `config/`, `bootstrap.json` or `renovate.json` by
  `<machine-user>` or any other account still needs your approval.

**What you give up if you work alone.** With `--solo-operator` you can merge your own pull request
without a second person. So a mistake, or somebody who controls your GitHub login, can change the
deployment configuration and nobody else has to agree. You still approve every `production` and
`restore` run yourself. Never give an agent your own GitHub login: it could merge too. If a second
person can review, do not use this option. You can
[change to two people later](#when-a-second-person-joins).

With only `<operator-login>` as reviewer and without `--solo-operator`, the install stops at A11 and
cannot go on.

### Review and merge

This is what "review and merge" means on all operator pages. Before A11 you can merge every pull request
yourself. From A11 on:

- **With a second person:** a login in `<reviewer-login>` that is not the author and did not push the
  last commit approves, then you merge.
- **If you work alone:** for a pull request that you or bootstrap opened, note its last commit, read the
  changes, resolve every conversation, then merge exactly that commit. If the pull request changes a
  file that the step does not name, stop: any account with the Write role can push to its branch.

  ```sh
  gh pr view <number> --repo <org>/<instance-repo> --json headRefOid --jq .headRefOid
  gh pr diff <number> --repo <org>/<instance-repo>
  gh pr merge <number> --repo <org>/<instance-repo> --squash --admin --match-head-commit <commit-sha>
  ```

  `--admin` uses your bypass, which skips every check of the ruleset, not only the approval. Always keep
  `--squash`. `--match-head-commit` refuses the merge if somebody pushed after you looked. When a step
  says that `ph-plan` must pass, wait for it: the bypass does not wait. If GitHub refuses the merge,
  stop and report the message; do not change the ruleset by hand.

  A pull request that another account opened, for example Renovate or `<machine-user>`, needs no
  bypass: note its last commit and read the changes in the same way, approve it, then run the merge
  command without `--admin`. Keep `--match-head-commit`: your account has the bypass, so do not count on
  the ruleset to stop a commit that is pushed after your approval. Do not push to such a pull request
  yourself, because the account that pushed last cannot approve it.

## Values you will use

Write these down before you start. Every command uses these placeholders.

| Placeholder | What it is | Where it comes from |
| --- | --- | --- |
| `<org>` | GitHub organization that will own the private instance repository | Your GitHub Enterprise organization |
| `<instance-repo>` | Name of the private instance repository, for example `sf-instance` | You choose it; `init` creates it |
| `<operator-login>` | Your own GitHub login | `gh api user --jq .login` |
| `<reviewer-login>` | One or more GitHub logins that approve `production` and `restore` runs, comma-separated | You choose. Include at least one login that is not `<operator-login>`, or use only `<operator-login>` if you work alone; see [Who approves a review](#who-approves-a-review). With two or more, nobody can approve their own run |
| `<machine-user>` | A separate GitHub account that owns the agents' token (required). It can also open pull requests in the instance repository (optional, step A11) | You create it; see [Application accounts](#application-accounts). For step A11, give it exactly the **Write** role on the instance repository |
| `<source-repo>` | The public source repository | `agenticcodingops/software-factory`, or a public fork: read [Forks](../../templates/instance/README.md#forks) first |
| `<release-tag>` | The release you install, in the form `vX.Y.Z` | [Releases page](https://github.com/agenticcodingops/software-factory/releases), or that of your fork; must be published, not a pre-release, and **later than v0.9.0**: v0.9.0 and earlier cannot complete a first install. A release of a fork must also contain the `source_repository` setting (in `hosting/paperclip-hermes/terraform/stacks/host/variables.tf`); without it the host fetches its kit from upstream |
| `<release-sha>` | The full commit SHA of that release | Step A1 |
| `<vault-subscription-id>` | Subscription for the vault: state, backups, Key Vault | Azure portal, Subscriptions |
| `<target-subscription-id>` | Subscription for the host; may equal the vault subscription: read step A8 first | Azure portal, Subscriptions |
| `<target>` | Short name of the host target, for example `pilot` (lowercase letters, digits, hyphens; not `drill`) | You choose |
| `<prefix>` | Instance prefix, 1-17 lowercase letters and digits; storage and Key Vault names derive from it | You choose. `<prefix>backups`, `<prefix>staging` and the Key Vault name `kv-<prefix>` must be unique in the whole of Azure, so take an uncommon one. `trust` checks these names before it creates anything (step A8) |
| `<region>` | Azure region, for example `uksouth` | You choose; it must be a [region with a pair](#choose-the-region) |
| `<target-rg>` | Resource group for the host, for example `rg-<prefix>-<target>` | You choose; never `rg-<prefix>-drill`. At most 90 letters, digits, `-`, `_` and `.`, with no `.` at the end. No parentheses: Azure allows them, but this product refuses them |
| `<state-account>` | Storage account name for Terraform state, 3-24 lowercase letters and digits | You choose; unique in the whole of Azure, like the names above |
| `<instance-dir>` | Absolute path of your private instance directory, outside the public checkout | Step A2 |
| `<fixture-repository>` | The one GitHub repository that the agents work in, as `owner/name` | You create it; see [Application accounts](#application-accounts) |
| `<hermes-model>` | The model that Hermes uses, for example `gpt-6.1-terra`. For Azure OpenAI, the name of your deployment | You choose; see [Application accounts](#application-accounts) |
| `<tailnet-login>` | Your Tailscale login as it appears in the policy file, in lowercase, for example `<name>@github` or `<name>@example.com` | Tailscale admin console, Users page |

### Choose the region

You cannot change the region after step A8. In Microsoft's
[list of regions](https://learn.microsoft.com/en-us/azure/reliability/regions-list), look for these two columns:

- **Paired region** must name a region, because the state and the backups use storage that Azure copies to the
  paired region. With `N/A` there, for example `polandcentral` or `italynorth`, step A8 refuses the region, also in
  its dry run, before it creates anything. Releases up to v0.11.0 do not check this, and the install then fails in step A8.
- **Programmatic name** is the value for `<region>`.

The region does not need availability zones. It must offer the size of the VM to your subscription. The
[check in A2](#check-before-you-create-anything) looks at this and at the paired region. If its line `VM size` says
`NOT KNOWN`, do what the line says, and run the check again before step A8. If you install a release that
does not have the check, do item 2 of [B1](first-deploy.md#b1-before-you-dispatch) before step A8.

## How the setup works

### The private instance repository

The public repository holds code only. Everything that names your subscriptions, tenants,
identities and hosts lives in a private instance repository that `init` creates in `<org>`.
Its main files:

| File | Written by | Holds |
| --- | --- | --- |
| `bootstrap.json` | bootstrap | `org`, `instance_repo`, `operator_login`, `reviewer`, `source_repo`, `release_sha`, vault coordinates and Terraform `backends` |
| `config/instance.tfvars.json` | you and bootstrap | prefix, region, pilot dates, credit, `workflow_refs`, tailnet settings, fixture repository, Hermes model, targets |
| `config/targets/<target>.json` | `trust` | the target's subscription, tenant, client IDs and status |
| `config/host-<target>.tfvars.json` | bootstrap and you | the host stack inputs |
| `config/tailnet/federation.json` | `tailscale` | the Tailscale federated identities |
| `config/tailnet/policy.hujson`, `config/tailnet/import.json` | you, from `ph-tailnet-import` | the tailnet policy baseline |
| `config/receipts/*.json` | bootstrap and you | public evidence: probe claims, rulesets, trust roles, destroy receipts |
| `.github/workflows/ph-*.yml` | `init`, `trust`, handoffs | thin callers pinned to one release SHA |

`source_repo` and `release_sha` are recorded on the first `init`; later runs refuse a different
`--source-repo`. The workflows read every file at the commit on `main`, never from your laptop,
so a local change has no effect until it is merged. To change the release during the install, see
[Change to a later release before A8](#change-to-a-later-release-before-a8).

Bootstrap never runs Git. It reads and writes plain files in `<instance-dir>` (for example
`bootstrap.json`, `config/instance.tfvars.json`, `config/receipts/*.json`), and it changes the
repository only through the GitHub API: the bootstrap pull requests it opens and the variables it
sets. The workflows read every file from `main`. So the files bootstrap writes locally reach the
workflows only when you commit them through a pull request, and bootstrap reads only what is in
`<instance-dir>`. This guide therefore makes `<instance-dir>` a Git working copy of the instance
repository (step A4): you commit bootstrap's output through reviewed pull requests. From step A12,
item 6, on, you pull `main` after every merge, before the next bootstrap command, so the files
bootstrap reads are the ones on `main`. Do not pull between A4 and that item: it is not needed there,
because bootstrap compares its files with `main` through the GitHub API.

Every bootstrap mode is a **dry run** unless you add `--apply`. Run each command once without
`--apply`, read what it would do, then run it again with `--apply`. A successful `--apply` ends
with a line like `{"mode": "trust", "success": true, "temporary_roles_removed": true}`. A failure
ends with `REFUSED: <reason>` and exit code 1. Some refusals are expected; the steps below say
which.

## Part A: bootstrap

### A1. Check out the release

1. Clone the public repository and check out the release you install:

   ```sh
   git clone https://github.com/<source-repo>.git software-factory
   cd software-factory
   git checkout <release-tag>
   git rev-parse '<release-tag>^{commit}'
   ```

2. Write down the 40-character SHA that the last command prints. It is `<release-sha>`.

   Expected: `git status` shows `HEAD detached at <release-tag>`, or `Not currently on any branch.` when you cloned with
   the command of the README. Both are right. Every later `sf-bootstrap.sh`
   command must be this checkout's script: `init` copies the callers from the checkout that holds
   the script (`bootstrap.py` finds it from its own path, not from your current directory).

3. Check that GitHub recorded this tag and commit when the release was published
   ([gh release verify](https://cli.github.com/manual/gh_release_verify)):

   ```sh
   gh release verify <release-tag> --repo <source-repo>
   ```

   Expected: `Resolved tag <release-tag> to sha1:<release-sha>`, with the SHA from item 2, and then
   `Release <release-tag> verified!`. Stop if the SHA differs or the command fails. Only
   `unknown command "verify"` says nothing about the release: your `gh` is too old. Update it
   ([Local tools](#local-tools)) and run the command again.

   The install uses this checkout, not the kit archive on the release page. If you also want the archive,
   check its checksum and its provenance first: [Verify a kit archive](../ci.md#verify-a-kit-archive).

### A2. Create the instance directory

1. Create a private directory outside the public checkout:

   ```sh
   mkdir -m 700 -p <instance-dir>
   export SF_INSTANCE_DIR=<instance-dir>
   ```

2. While still in the public checkout, set `B` to the script's **absolute** path in the shell you
   run the commands from. The steps below write `"$B"`, quoted, so that a path with spaces still
   works; and A4 changes to `<instance-dir>`, where a relative path would fail with
   `No such file or directory`:

   ```sh
   B="$PWD/hosting/paperclip-hermes/bootstrap/sf-bootstrap.sh"
   test -x "$B" && echo "$B"
   ```

   Expected: the absolute path, starting with `/`. If you open a new shell later, set `B` and
   `SF_INSTANCE_DIR` again before the next bootstrap command.

### Check before you create anything

You now have every value for one command that looks for the usual problems. Run it before A3, because A3 creates the
first thing. It only reads: it creates, registers and writes nothing, and it has no `--apply`. Releases up to v0.11.0
do not have this command: go on with A3.

You need these numbers too. You write the same ones in [A5](#a5-fill-in-the-instance-configuration) and
[A12](#a12-commit-the-instance-configuration) later:

| Option | What it is |
| --- | --- |
| `--hours` | How many hours a day the server will run: at most 14, or 24 for a server with [`always_on`](always-on.md). For 24, take the three amounts from [Budget for a server that runs 24 hours a day](cost.md#budget-for-a-server-that-runs-24-hours-a-day). The check then counts with `"override_cost": true`, which that page tells you to set |
| `--currency` | The billing currency of the target subscription, for example `GBP`. The three amounts below are in this currency |
| `--monthly-credit`, `--headroom` | `monthly_credit` and `headroom` in A5 |
| `--pilot-monthly-cap` | `pilot_monthly_cap` in A12. [Choose your budget](cost.md#check-your-budget-before-the-first-month) says how to choose it |
| `--vm-size` | Only if you do not want `Standard_B4as_v2`, the size for both apps |
| `--override-cost` | Only if you will write `"override_cost": true` in the host file in A12, for example because your credit is small. It has no value. `headroom` then does not lower the budget of the server: see [Choose your budget](cost.md#check-your-budget-before-the-first-month). It is not the input `override_cost` of a `ph-deploy` run |
| `--no-budget-webhook` | Only if you will [install without the budget webhook](#install-without-the-budget-webhook). It has no value. The command then says which protection is missing, and refuses `--hours 24` |

```sh
"$B" check --org <org> --operator-login <operator-login> --vault-subscription <vault-subscription-id> \
  --subscription <target-subscription-id> --location <region> --prefix <prefix> --state-account <state-account> \
  --hours 8 --currency GBP --monthly-credit 150 --headroom 80 --pilot-monthly-cap 80
```

Expected: `READ` lines, then one line for each point, then `CHECK: <n> OK, 0 FAILED, <n> NOT KNOWN. ...`.

- `OK`: nothing to do.
- `FAILED`: the line says what to do. Do it, and run the command again. It ends with `REFUSED` and exit code 1 until no line fails.
  A line about the cost also shows the status and the error code of Azure, for example `(403, AuthorizationFailed)`. Give them when you report it.
- `NOT KNOWN`: the point could not be read. **This does not mean that it is good.** The line says if this is normal
  now, and what to do. Azure can also be too busy for the cost data: wait a few minutes and run the check again.
  In a new subscription, Azure has no cost forecast, and it may refuse to show the names until step A8
  has registered its services. It may also refuse to show the VM size and the vCPU quota. **Clear these two before step A8**,
  because you cannot change the region after it: the line `VM size` gives you an `az vm list-skus` command. The command
  registers `Microsoft.Compute` in your subscription and creates no resource. Then run the check again.

The check cannot see everything. It does not look at your Entra role, at Tailscale or at the
Actions policy of the organization (the dry run in A3 does that). The budget line knows only the price of the server, not its disks and not
what else the subscription pays for. An `OK` is true only for now: somebody can take a name one minute later. If one
subscription is both vault and target and has a spending limit, read [A8](#a8-create-the-vault-and-identities-trust) about
`--accept-vault-risk` first.

### A3. Create the instance repository (`init`)

1. Dry run:

   ```sh
   "$B" init --operator-login <operator-login> --org <org> --instance-repo <instance-repo> \
     --reviewer <reviewer-login> --source-repo <source-repo> --release-sha <release-sha>
   ```

   Expected: `READ` lines, then `DRY-RUN: create missing template files, ...`. A
   `REFUSED: Verified GitHub Enterprise required` line means the organization is not on
   Enterprise: stop. If the line says instead that GitHub did not show the plan or the Actions policy,
   your login has no `admin:org` scope, or you are not an owner of `<org>`: fix that as in
   [Local tools](#local-tools) and run the command again.

2. Run the same command with `--apply` at the end.

   Expected: it creates the private repository, sets the environments `plan`, `ops`, `production`
   and `restore`, prints `MERGE MODE operator-only` and
   `NOTICE no valid rulesets receipt: ...`, then ends with
   `REFUSED: Merge bootstrap pull request from sf-bootstrap-<hex> into main, then rerun the same command`.
   This refusal is expected.

3. Open the pull request it names in `<org>/<instance-repo>`, review the files (ten callers,
   `renovate.json`, `config/instance.tfvars.json`, `.github/CODEOWNERS`, `AGENTS.md`, the editor
   schemas in `schemas/` with `.vscode/settings.json`, and `optional/claude.yml`) and merge it.

   **Before you merge, let GitHub tell you about alerts.** Every alert of this product is an issue in this
   repository, and GitHub does not send you those by itself:

   1. Open `https://github.com/<org>/<instance-repo>`, select **Watch** at the top right, then **All Activity**.
   2. Open [your notification settings](https://github.com/settings/notifications). Under **Watching**, open the
      list, tick **Email** and save.

   The merge opens an issue, so it is also the test of this setting: see below. Everybody who must hear of an
   alert does the same with their own login.

   Expected before you merge: `ph-plan` runs on this pull request. Wait until it has finished. Its
   `plan` job is green, and the summary says `nothing planned: main names no target yet`. Its `latch` job
   is **red on this pull request only**: it looks for `.github/CODEOWNERS` on `main`, and this pull
   request is the one that adds the file. Merge anyway. The run also opens one pinned issue titled
   `Status`. Leave it open: the workflows write their latest results there.

   Expected: merging starts a push run of `ph-deploy`. It stops with `default-target-missing`
   (its `push-check` job prints `push-check: default-target-missing`) and opens one issue titled
   `push-target-ambiguous: all`. No deploy job starts. This is expected. GitHub sends you a mail about this
   issue within a few minutes. If no mail comes, look in the spam folder and check the two settings above
   again. Then close the issue.

   From now on `ph-host-monitor` runs every 15 minutes. Its runs should be green during the
   whole install, although there is no host yet. The `Status` issue says what is still missing, for example
   `no target on main yet`.

   **If you see** an issue titled `Workflow shape suspect`, `group-squat-suspect: all`,
   `Merge gate missing` or `merge-gate-missing: all` at any time in this guide, stop and do not merge
   anything. The pull requests of this guide do not cause them. Report the text of the issue. Only a fork
   as `<source-repo>` is different: from step B6 on, `ph-plan` then opens `Workflow shape suspect` for the
   ops callers ([Forks](../../templates/instance/README.md#forks)).

4. Run the same `init ... --apply` command again.

   Expected: it stages the probe caller `.github/workflows/sf-bootstrap-probe.yml` and ends with
   the same "Merge bootstrap pull request" refusal. Merge that second pull request.

5. Run the same `init ... --apply` command a third time.

   Expected: `Probe dispatched on main. Inspect its run ID; no federation is enabled yet.`, then
   `REFUSED: Setup incomplete: rerun init --probe-run RUN after both production and restore are waiting for review`.

6. Find the run ID and wait until the run waits for its review:

   ```sh
   gh run list --repo <org>/<instance-repo> --workflow sf-bootstrap-probe.yml --limit 1 \
     --json databaseId,status --jq '.[] | "\(.databaseId) \(.status)"'
   ```

   Expected: `<run-id> waiting`. Repeat the command until you see `waiting`. Before that it prints another
   word, for example `queued` or `in_progress`.

7. **Do not approve it yet.** Run the same `init ... --apply` command with
   `--probe-run <run-id>` added.

   Expected: `Reviewer gates verified. Approve the harmless probe, then run oidc-probe --probe-run RUN to collect claims.`
   If it says `Harmless probe did not wait for both reviewer gates`, wait one minute and run it again: the
   two jobs may not have started yet. If it still says so while item 6 prints `waiting`, the environments
   are not protected: stop and report.

8. Have the probe run approved by an eligible reviewer (see
   [Who approves a review](#who-approves-a-review): with two or
   more reviewers, not `<operator-login>`, because `init` started this run as you). The reviewer
   opens the run page, selects **Review deployments**, ticks **production** and **restore**, then
   selects **Approve and deploy**. Wait until the run succeeds. If **Review deployments** shows
   no environment you can tick, you are not an eligible reviewer for this run.

9. Collect its claims:

   ```sh
   "$B" oidc-probe --probe-run <run-id> --apply
   ```

   Expected: success line; `<instance-dir>/config/receipts/oidc.json` now exists.

### A4. Make the instance directory a working copy

1. Attach the directory to the repository without overwriting the files bootstrap wrote:

   ```sh
   cd <instance-dir>
   git init -b main
   git remote add origin https://github.com/<org>/<instance-repo>.git
   git fetch origin
   git reset origin/main
   git ls-files --deleted -z | xargs -0 git restore --
   git branch --set-upstream-to=origin/main main
   git status
   ```

   Use `git reset` exactly as written: `--hard` would delete your configuration. The `git restore`
   line writes the files that exist only on GitHub, such as the workflow callers and
   `.github/CODEOWNERS`, and leaves your own files alone. Without it, your next commit would delete
   them. The last `git branch` line lets `git pull` work.

   Expected: `git status` lists `bootstrap.json`, `config/receipts/` and a modified
   `config/instance.tfvars.json` (bootstrap rewrites it in compact JSON), and no deleted file.

2. Keep the local ledgers out of Git. Create `<instance-dir>/.gitignore` with:

   ```text
   .bootstrap.lock
   assignments.json
   locks.json
   probe-pending.json
   probe-request.json
   cost-query.json
   migration.json
   pilot-closure.json
   recovery/
   terraform-run-*/
   *.new-*
   config/age-pending.json
   ```

   These are bootstrap's working files on your machine: its lock, the role-assignment and
   storage-lock recovery ledgers, the pending probe nonce, the cost query, a Terraform recovery
   copy, its temporary Terraform trees and write files. No workflow reads them. Commit
   everything else bootstrap writes: `bootstrap.json` and everything under `config/` (the
   workflows read `bootstrap.json`, `config/instance.tfvars.json`, `config/targets/`,
   `config/host-*.tfvars.json`, `config/tailnet/` and `config/receipts/` from `main`).

### A5. Fill in the instance configuration

Bootstrap wrote `<instance-dir>/config/instance.tfvars.json` on one line. Make it readable first:

```sh
cd <instance-dir>
python3 -m json.tool config/instance.tfvars.json > instance.tmp && mv instance.tmp config/instance.tfvars.json
```

Then edit the file. Keep the other keys, and set the keys below (the values shown are examples). Each key may be in the
file only once. If you open `<instance-dir>` as a folder in VS Code, it marks a value
that has a wrong form while you type. It does not mark a key that you forgot or misspelled, so compare
the keys with this list:

```json
{
  "prefix": "<prefix>",
  "location": "<region>",
  "state_account_name": "<state-account>",
  "pilot_end_date": "2027-06-30T00:00:00Z",
  "monthly_credit": 150,
  "headroom": 80,
  "billing_period_start_day": 1,
  "mode": "baseline",
  "hardening_applied": false,
  "tailnet_operator_login": "<tailnet-login>",
  "non_operator_login": null,
  "isolation_destinations": ["tag:example:22"],
  "fixture_repository": "<fixture-repository>",
  "hermes_model": "<hermes-model>"
}
```

Now let the bootstrap write what it knows already: `workflow_refs`, `vault_mode` and the file `cost-query.json`. The
first command changes nothing. Read its `SET` lines, then run it with `--apply`:

```sh
"$B" settings --vault-subscription <vault-subscription-id> --subscription <target-subscription-id>
"$B" settings --vault-subscription <vault-subscription-id> --subscription <target-subscription-id> --apply
```

Expected: six `SET` lines for `workflow_refs`, each with `@<release-sha>` at its end, and the lines for `cost-query.json`.
With one subscription for both, also a `NOTICE` and `vault_mode = "same-subscription"`.

- `FILL IN ...`: the bootstrap does not know this value. Do what the line says and run the command again.
- `REFUSED: Nothing was written, because a value that is there differs ...`: the line names the value and what the
  bootstrap expects. It never replaces your value: correct the wrong one by hand.
- `config/instance.tfvars.json is not valid JSON: line <n>, column <n>. ...`: look at that place, or just before it,
  for a missing or an extra comma, quote or bracket.
- `config/instance.tfvars.json has the key "<key>" twice. ...`: keep the one with your values.

Releases up to v0.11.0 do not have this command. Then, or if you do not want to use it, do steps 1 and 2 of
[Settings by hand](../../hosting/paperclip-hermes/bootstrap/README.md#settings-by-hand).

What each value means:

- `pilot_end_date`: after this date backup retention becomes Locked. Use a real future date.
- `monthly_credit`: the subscription's monthly credit, in its billing currency. If the subscription has no
  credit (pay-as-you-go), write the most that the whole subscription may cost in one billing period,
  everything else in it included. This number is a real limit: `ph-deploy` refuses, and the workflows stop
  the server, when the costs come near it. It must be greater than 0.
- `headroom`: ph-deploy refuses `headroom` when the forecast credit headroom is below this number. So
  `monthly_credit` must be at least this number plus the cost of the whole subscription in a month.
- `billing_period_start_day`: day of the month your billing period starts, 1-28.
- `mode`, `hardening_applied`: stay `"baseline"` and `false` until the hardening PR (A13).
- `tailnet_operator_login`: your **Tailscale** login as `name@domain`, the only user who may reach
  the host. Copy the login shown for you on the
  [Users page](https://login.tailscale.com/admin/users) of the Tailscale admin console. If you sign
  in to Tailscale with GitHub it is `<github-login>@github`, for the GitHub account you use there,
  which can differ from the one `gh` uses
  ([Tailscale: policy syntax](https://tailscale.com/kb/1337/policy-syntax)). It is not
  `operator_login` in `bootstrap.json`, which stays your bare GitHub login. Import, plan,
  policy-lint and deploy refuse `instance-setting-missing` while it is absent or has another form.
- `non_operator_login`: a second real tailnet login that must be denied access to the host, or
  `null` if there is none.
- `isolation_destinations`: a provisional, non-empty list. You replace it in A13 with a sample
  of every other tag, user and `host:port` in your imported policy.
- `fixture_repository`, `hermes_model`: the values from [Application accounts](#application-accounts).
  They are not secrets. Every target of the instance uses the same two values. Put them only in this
  file: `ph-deploy` does not read them from the host file. The first install writes them to the host
  and refuses `instance-setting-missing` while one is absent or has another form. Later runs do not
  change them on the host.
- `hermes_provider`, `hermes_azure_resource`: optional, and not in the example above. **Leave both out for
  OpenAI.** For Azure OpenAI, add both. `hermes_azure_resource` is only the `<name>` in
  `https://<name>.openai.azure.com`, not the address:

  ```json
  "hermes_provider": "azure-openai",
  "hermes_azure_resource": "example-ai",
  "hermes_model": "gpt-5-mini",
  ```

  For Anthropic, add only the first one:

  ```json
  "hermes_provider": "anthropic",
  "hermes_model": "claude-haiku-5-5",
  ```

  They follow the same rules as `hermes_model`. **Releases up to v0.10.1 do not know these two keys.** They
  ignore them and install Hermes for OpenAI. Never write the API key in this file.
- `workflow_refs`: the exact reusable workflows Azure will trust, at full SHAs. The ops refs come later
  (step B6). The `ph-teardown` refs are here so that you can [remove the server](teardown.md) later.

### A6. Probe the workflow refs (`oidc-probe`)

1. Dry run, then apply:

   ```sh
   "$B" oidc-probe
   "$B" oidc-probe --apply
   ```

   Expected: the apply stages a new `sf-bootstrap-probe.yml` and ends with the
   "Merge bootstrap pull request" refusal. Review and merge that pull request.

2. Run `"$B" oidc-probe --apply` again.

   Expected: `Probe dispatched on main. ...`.

3. Have an eligible reviewer approve the run, as in A3 step 8 (the `production` jobs wait for
   review; `plan` jobs do not). Wait for success.

4. Collect it:

   ```sh
   "$B" oidc-probe --probe-run <run-id> --apply
   ```

   Expected: success line. A refusal naming `Probe nonce/issuer/audience mismatch` or
   `Probe sub does not bind exact workflow ref` means the claims differ from the design: stop and
   report the line.

Repeat A6 every time you change `workflow_refs`.

### A7. Create the cost query

The command in [A5](#a5-fill-in-the-instance-configuration) has written `<instance-dir>/cost-query.json` for your current
billing period. Only `trust` reads it, also in its dry run, for the headroom line that it prints. The file stays local, and
`ph-deploy` computes its own forecast.

**Whenever you run `trust` in a new billing period, make the file again.** Releases up to v0.11.0 do not have the command
`settings`. Then, or if you do not want to use it, do not delete the file. Change its two dates
[by hand](../../hosting/paperclip-hermes/bootstrap/README.md#settings-by-hand).

With a later release, delete the file first, because `"$B" settings` refuses to replace it:

```sh
rm "$SF_INSTANCE_DIR/cost-query.json"
"$B" settings --apply
```

If a new release came out since A3, you can still [change to it](#change-to-a-later-release-before-a8) here, before A8.

With a typing mistake in the file, `trust` refuses `cost-query.json is not valid JSON: line <n>, column <n>. ...`.

### A8. Create the vault and identities (`trust`)

1. Dry run:

   ```sh
   "$B" trust --vault-subscription <vault-subscription-id> --target <target> \
     --subscription <target-subscription-id> --resource-group <target-rg> --location <region>
   ```

   **If `<vault-subscription-id>` equals `<target-subscription-id>`**, `vault_mode` in `config/instance.tfvars.json` must be
   `same-subscription`. The command in A5 has written it for a new install. Without it, `trust` refuses
   `vault_mode and selected subscriptions disagree`; with it and two different subscriptions it refuses the same way.
   An instance that was installed with v0.11.0 or earlier still has `separate-subscription` there. Change it by hand, or add
   `--vault-mode same-subscription` to this command and to every later `trust` command: the option replaces the value of
   the file for one run only. With `same-subscription`, `trust` also reads the subscription's spending limit:

   ```sh
   az rest --method get --url "https://management.azure.com/subscriptions/<target-subscription-id>?api-version=2022-12-01" --query subscriptionPolicies.spendingLimit -o tsv
   ```

   - `Off` or `CurrentPeriodOff`: nothing more is needed.
   - `On`: `trust` refuses `Spending-limited same-subscription vault refused; --accept-vault-risk required`.
     With a spending limit on, exhausted credit can make the vault (state, backups, Key Vault)
     unavailable together with the VM (bootstrap README, `trust`). Prefer a separate
     vault subscription. Add `--accept-vault-risk` only if you accept that risk; it, too, is needed
     on every later `trust` run.

   Expected: `READ` and `APPLY` lines listing provider registrations, the vault group
   `rg-<prefix>-vault`, the state account and the Terraform apply. Nothing is changed. If the last
   line is a refusal with `Azure gave no forecast`, the dry run is still complete: read
   [When Azure has no cost forecast yet](#when-azure-has-no-cost-forecast-yet), then go on with step 2.

   The command also checks that nobody else has the names of your storage accounts and your key vault. In a
   subscription that has not used storage or Key Vault before, the dry run cannot check them yet. It
   says so (`DRY-RUN: register the providers, then refuse if a storage account name or the key vault name is
   already taken in Azure`), and step 2 makes the check before it creates anything.

2. Run the same command with `--apply`.

   Expected, in order: provider and `EncryptionAtHost` registrations (this can take 15
   minutes), the state account and its lock, a wait for your new temporary role (`WAITING for the new
   Azure role to work`, up to 12 minutes; the same `READ` line repeats, so leave it running), a
   Terraform apply of the trust stack (it runs with
   `-auto-approve`: the dry run is your review), a no-diff plan, a `terraform` line with `init` for the
   `tailnet` state and one for the `host` state (they create these two states, which are still empty), then
   `vCPU headroom: [...]` and `Cost headroom: <number>`, and the success line.
   `trust` does not refuse a low vCPU number. Compare it now as in item 2 of
   [B1](first-deploy.md#b1-before-you-dispatch), and ask Azure for more if it is too low.

   Before the apply you see `Terraform works now and prints nothing. This can take several minutes. Do not stop it
   and do not close this window`. Do not press Ctrl+C, close the window or let the computer sleep.
   If you did press Ctrl+C, you see `INTERRUPTED: Terraform saves its state and releases the lock now.`
   Wait until the command ends, up to 10 minutes. Then run the same command again.

   The first `trust` makes `<target>` the trust home. It can never change.

3. Check the new files: `config/targets/<target>.json` (status `active`) and
   `config/receipts/trust-deallocator-roles.json`.

If the command ends with another line than this step expects, look for it in [When `trust` stops](#when-trust-stops).

### A9. Create the backup key (`age-key`)

Every backup is encrypted, and only this one key opens it. The key is never on the host, in Azure or in
GitHub. You keep it, in two parts:

- a **key file**: the private key, encrypted;
- its **passphrase**.

**Without both parts no backup can ever be restored.** Nobody can make them again for you. Neither part is
of use without the other.

`key-file.py` makes the key file and proves that it opens. The plain key is never written to a disk and
never shown on the screen. You need `age` and `age-keygen` (see "Local tools") and your password manager,
open and unlocked. Do not record or share the screen during this step.

1. Set `K` to the program, which is in the same folder as `"$B"`, and `F` to the new key file. The key file
   must be outside every Git repository; the program refuses a folder inside one:

   ```sh
   K="$(dirname "$B")/key-file.py"
   mkdir -m 700 -p "$HOME/sf-backup-key"
   F="$HOME/sf-backup-key/backup-key-1.age"
   test -x "$K" && echo "$K"
   ```

   Expected: a path that starts with `/`.

2. Dry run. It makes no key:

   ```sh
   "$B" age-key --custody operator --escrow-cmd "'$K' store '$F'"
   ```

   Expected: a line that starts with `DRY-RUN: age-keygen in memory`.

3. Run it for real:

   ```sh
   "$B" age-key --custody operator --escrow-cmd "'$K' store '$F'" --apply
   ```

   You see these questions. Nothing appears on the screen while you type or paste an answer:

   1. `Enter passphrase (leave empty to autogenerate a secure one):` Press Enter. The program `age` then
      shows a passphrase of ten words: `age: using autogenerated passphrase "..."`.
   2. `Wrote .../backup-key-1.age. Save the passphrase in your password manager now.` Make an entry
      named `Software Factory backup key 1` (the number of the file). Save the words there, without the
      quotes. In the terminal, copy with Ctrl+Shift+C and paste with Ctrl+Shift+V. Ctrl+C alone can stop the
      step.
   3. `Enter passphrase:` Copy the passphrase **from the password manager** and paste it here. This proves
      that you saved the right one. You have three attempts.

   Expected: `key-file: The file opens and holds the key.`, then
   `Public recipient: age1...; fingerprint: <64 hex>` and the success line.
   `config/instance.tfvars.json` now holds `age_recipient` and `age_fingerprint`, and the repository
   variables `AGE_RECIPIENT` and `AGE_FINGERPRINT` exist.

4. Attach the key file to the same password manager entry. If your password manager takes no files, copy the
   whole text of the file into a note in the entry, with the `BEGIN` and `END` lines (`cat "$F"` shows it;
   it is encrypted). In WSL, `cd "$HOME/sf-backup-key" && explorer.exe .` opens the folder in Windows.
   Write the public recipient in the entry too. Then close this terminal window, because it still shows the
   passphrase, and open a new one. There, set `B` and `SF_INSTANCE_DIR` (A2) and `K` (item 1) again, and change
   to `<instance-dir>`.

5. Prove that the **stored copy** opens. Download the file from the password manager to a new folder, or paste
   the note into a new file, and run:

   ```sh
   "$K" check /absolute/path/to/the-downloaded-file \
     "$(jq -r .age_recipient "$SF_INSTANCE_DIR/config/instance.tfvars.json")"
   ```

   Enter the passphrase from the password manager. Expected: the public recipient, then
   `key-file: The file opens and holds the key you named.` If it stops with `not a public recipient`, nothing
   was checked: set `SF_INSTANCE_DIR` (A2) and run it again. Any other last line means that this copy cannot
   restore your backups: repeat item 4.

   The key file in `$HOME/sf-backup-key` can stay there. It is encrypted, and it is a second copy.

Repeat item 5 whenever you want to be sure, for example twice a year and after you change the password manager.
It changes nothing. On a computer without this repository, `age --decrypt <key-file> | age-keygen -y` does the
same: it asks for the passphrase and prints the public recipient. Never leave out the part after `|`, because
the first part alone prints the private key.

**If item 3 fails.** The reason is on a line that starts with `key-file: STOPPED:` or `REFUSED:`. No backup uses
the new key yet, so nothing is lost. Correct the cause and run the command of item 3 again. If it succeeds, go on
with item 4. If it stops with `No new key was generated`, an earlier attempt left an unfinished key. The bootstrap
keeps its public part in `config/age-pending.json`. Choose one way:

- **You are not sure, or you cannot open the key file: start again.** This is always safe here, because the
  command refuses if the key is already recorded or published:

  ```sh
  "$B" age-key --discard-pending --apply
  F="$HOME/sf-backup-key/backup-key-2.age"
  ```

  Then repeat item 3 with this new file name. The program never replaces a file, so take the next number if you
  start again once more. Delete the older key files and their passphrases after item 5 succeeds with the new one,
  so that you never mix them up. If the command
  says that the key is already recorded or published, keep its file and repeat item 3 with the first file name.

- **The key file exists and you have its passphrase: go on with the same key.** It asks for the passphrase
  twice, once to read the key and once to check the file:

  ```sh
  "$B" age-key --custody operator --escrow-cmd "'$K' store '$F'" --key-cmd "'$K' read '$F'" --apply
  ```

### A10. Federate Tailscale (`tailscale`)

1. In the Tailscale admin console, DNS page, confirm MagicDNS and HTTPS certificates are on.
2. Define the two tags in the live policy file **now**, before this step and before the baseline
   import. The production identity is created with the tag `tag:pc-deployer` (bootstrap,
   `tailscale` mode), and Tailscale refuses a tag that the policy file does not define: "To apply
   a tag, it must already exist in the tailnet policy file"
   ([Tailscale: tags](https://tailscale.com/kb/1068/tags)). The bootstrap README's advice to
   "finish the separate hardening PR and retry" does not work for this tag: the hardening PR is
   applied by the first `ph-deploy` run, which logs in to Tailscale with this production
   identity. In the admin console, **Access controls** page, add this to the policy file and
   save it:

   ```json
   "tagOwners": {
     "tag:pc-deployer": ["<tailnet-login>"],
     "tag:pcpilot": ["tag:pc-deployer"]
   }
   ```

   These are exactly the owners policy-lint requires (`tools/policy-lint.py`: `tag:pcpilot` owned
   by exactly `tag:pc-deployer`, `tag:pc-deployer` by exactly the operator; but see the
   operator-login gap in A13 step 5), and
   `tag:pc-deployer` must own `tag:pcpilot` so that the production identity can create the
   host's join key tagged `tag:pcpilot`. The baseline import in A13 then carries them, and the
   hardening PR keeps them. The full order is: these tag owners, A10, A11, A12, the baseline
   import PR (A13 step 1), the hardening PR (A13 steps 2-4), then the first deploy, which applies
   the hardening.

   **If you see** `Tailscale did not create <name>` in step 5, check that the tags are saved and that
   you are an admin of the tailnet, then do steps 4 and 5 again. If it comes back, or if you see
   `Tailscale federation readback mismatch in <name>: <fields>`, stop and report the whole line. It
   names the fields that differ and holds no secret.
3. Print the subjects, for your record:

   ```sh
   "$B" tailscale --print-subject
   ```

4. Create a short-lived API access token (`tskey-api-...`) in the admin console, Keys page.
5. Pass it on standard input, never as an argument:

   ```sh
   read -rs TS_TOKEN
   printf '%s' "$TS_TOKEN" | "$B" tailscale --token-stdin --apply
   unset TS_TOKEN
   ```

   Expected: success line. `config/tailnet/federation.json` has entries named
   `sf-plan-phPlanR1`, `sf-plan-phTailnetImportR1`, `sf-production-phDeployR1` and
   `sf-production-phTeardownR1`, and matching `TAILSCALE_SF_...` repository variables exist. The
   token is revoked whether the step succeeds or fails. If it ends with
   `TOKEN CLEANUP FAILED`, revoke the token in the Keys page yourself.

### A11. Rulesets and the merge gate (`rulesets`)

Every workflow's Azure login refuses with `merge-gate-missing` until a valid
`config/receipts/rulesets.json` is on `main`, and only `rulesets --apply` writes that receipt.

First choose your way. The commands are different:

| Who can approve your pull requests? | Do you own `<source-repo>`? | Do this |
| --- | --- | --- |
| Nobody: you work alone | Yes or no | [If you work alone](#if-you-work-alone) |
| A second person | No, which is the normal case, or it is a fork | [If you do not own the source](#if-you-do-not-own-the-source) |
| A second person | Yes, and it is not a fork | [If you own the source](#if-you-own-the-source) |

After that, everybody does [Finish the last init](#finish-the-last-init).

`rulesets` writes five rulesets with your own `gh` login (bootstrap refuses any
GitHub write when the signed-in user is not `operator_login`):

| Ruleset | Written to | You need |
| --- | --- | --- |
| `public-repo`, `public-release-tags` | `<source-repo>` | admin of `<source-repo>` |
| `org-release-notes-gate` | the organization that owns `<source-repo>` | owner of that organization |
| `org-merge-gate` | `<org>` | owner of `<org>` |
| `instance-repo` | `<org>/<instance-repo>` | admin (you created it) |

It saves the receipt only after all of them are written and read back. If the dry run stops
reading an organization's rulesets, check that `gh auth status` lists `admin:org`
([Local tools](#local-tools)) and run it again.

**Before you add `--apply`**, look at `"reviewer"` in `<instance-dir>/bootstrap.json`. It shows the
logins in use ([Who approves a review](#who-approves-a-review)):

- With a second person, it contains a login that is not `<operator-login>`, and that login has the
  Write role on the instance repository. The ruleset has no bypass, so afterwards you cannot merge your
  own pull requests alone.
- If you work alone, it is exactly `<operator-login>`, and you use the commands under [If you work alone](#if-you-work-alone).

To change the logins, run the A3 `init ... --apply` command again with all logins in `--reviewer`, and
merge its pull request before you go on here.

#### If you work alone

Use these commands, also when you own `<source-repo>`:

```sh
"$B" rulesets --source-repo <source-repo> --release-sha <release-sha> --external-source --solo-operator
"$B" rulesets --source-repo <source-repo> --release-sha <release-sha> --external-source --solo-operator --apply
"$B" rulesets --check
"$B" init --apply
```

Expected: `EXTERNAL SOURCE: only instance-repo is managed; ...` and
`SOLO OPERATOR: <operator-login> can merge pull requests in <org>/<instance-repo> without an approval; nobody else can`.
Then `--check` prints `instance-repo: match` and `solo-operator: match`. The last `init` ends with the
"Merge bootstrap pull request" refusal: that is step 1 of [Finish the last init](#finish-the-last-init).

- Bootstrap records the choice in `bootstrap.json` and in `config/receipts/rulesets.json`. Later runs
  need no flag, and `rulesets --check` reports `drift` if somebody adds, removes or changes the bypass.
  If a later `rulesets` run refuses `record different solo operator choices`, find out who changed
  `bootstrap.json` before you add a flag.
- Bootstrap refuses the option without `--external-source`. The organization-wide merge gate asks for
  an approval too, and nobody can bypass that gate. If you own `<source-repo>`, protect it by hand: see
  the [rulesets README](../../hosting/paperclip-hermes/rulesets/README.md#applying-the-public-repository-payloads-by-hand).
- The two notes under [If you do not own the source](#if-you-do-not-own-the-source), on the merge mode and on the source's owner, are true for you
  too.

Then go on at [Finish the last init](#finish-the-last-init) and leave out `--machine-user <machine-user>`.
Step 7 applies to you only in the case its last paragraph names.

**If you see** `rulesets --solo-operator --apply` fail while it writes the ruleset, that is, after a line
that starts with `APPLY gh api --method`: stop and report it, and do not add a bypass by hand. No live
install has used this option yet.

#### If you do not own the source

This is for you if you install from the public repository of another organization, which is the normal case, or from a fork, and a second
person reviews. Use `--external-source`. The merge gate accepts only `agenticcodingops/software-factory`: with a fork as its
source it would refuse every pull request of the instance, and nobody can bypass it.

```sh
"$B" rulesets --source-repo <source-repo> --release-sha <release-sha> --external-source
"$B" rulesets --source-repo <source-repo> --release-sha <release-sha> --external-source --apply
"$B" rulesets --check
"$B" init --apply
```

It writes only the `instance-repo` ruleset, so you need no rights on `<source-repo>` and no fork.
If you own the fork, protect it by hand: see the
[rulesets README](../../hosting/paperclip-hermes/rulesets/README.md#applying-the-public-repository-payloads-by-hand).
Expected: `EXTERNAL SOURCE: only instance-repo is managed; ...`, then one `instance-repo: match`
line from `--check`. Bootstrap records the choice, so later runs need no flag. Two things differ
from owning the source:

- The merge mode is always `operator-only`: a login in `<reviewer-login>` other than the author must
  approve every change to the workflow callers, unless you chose `--solo-operator`. The
  organization-wide merge gate needs a workflow from your own organization.
- The source's owner protects its branches and release tags, not you. Your callers pin a full
  commit SHA, so a tag that moves later cannot change what you run. Read the release notes before
  each upgrade.

Then go on at [Finish the last init](#finish-the-last-init) and leave out `--machine-user <machine-user>`.
Step 7 applies to you only in the case its last paragraph names.

#### If you own the source

This is for you if you own `<source-repo>`, it is not a fork, and a second person reviews. Follow the
[rulesets rollout](../../hosting/paperclip-hermes/rulesets/README.md#rollout), steps 4 to 9. The
commands are:

```sh
"$B" actions-policies
"$B" actions-policies --apply
"$B" actions-policies --check
"$B" rulesets --source-repo <source-repo> --release-sha <release-sha> --release-team <team-slug>
"$B" rulesets --source-repo <source-repo> --release-sha <release-sha> --release-team <team-slug> --apply
"$B" rulesets --check
"$B" init --machine-user <machine-user> --apply
```

If `<machine-user>` gets no role in the instance repository, leave out `--machine-user <machine-user>`: run `"$B" init --apply`, here
and everywhere below in this step. Bootstrap then uses the `operator-only` merge mode.

`actions-policies` needs admin of `<source-repo>`. GitHub blocks `pull_request_target` workflows in
public repositories by default, so without this policy the release-notes gate cannot start. Do not
run `rulesets --apply` until its `--check` passes: that step makes the gate required, and a required
gate that cannot start blocks every merge. Expected:
`software-factory-release-notes-gate-event: match` and
`release-notes-gate startup: ok (<run URL>)`. If the second line says `startup_failure` or
`no completed run`, open or edit a pull request to `main` of `<source-repo>`, wait until its
"Release notes gate" run ends, and check again. If a `NOTICE` says `blocked by the active policy`,
an owner at the level it names must allow `pull_request_target` for the gate there first. These commands have not run against the live GitHub
API yet; the [policy README](../../hosting/paperclip-hermes/actions-policies/README.md) lists what
is assumed.

Expected: `rulesets --check` reports five `match` lines. Without `--release-team` the
`public-release-tags` ruleset is skipped: `--check` then prints `public-release-tags: skipped`
and refuses `Rulesets check did not match all five payloads; pass --release-team SLUG to check public-release-tags`,
although the receipt was written and `init` still runs in operator-only merge mode.

#### Finish the last init

The last `init` does more than publish the receipt. Every `init --apply` without `--probe-run`
that gets past its pull request dispatches a new reviewer probe and rewrites
`config/receipts/bootstrap.json` with `"gates_verified": false` (`init` in
`hosting/paperclip-hermes/bootstrap/bootstrap.py`). Until you verify the gates again,
`oidc-probe` and `tailscale` (and `trust`, which runs the same check) refuse
`init reviewer probe must be verified first`. Finish it now, in the same shell:

1. `"$B" init --machine-user <machine-user> --apply`. Expected: it stages
   `config/receipts/rulesets.json` and `.github/CODEOWNERS` and ends with the
   "Merge bootstrap pull request" refusal. [Review and merge](#review-and-merge) that pull
   request. Do not run `git pull` before A12 item 6: git would refuse with `untracked working tree files would
   be overwritten by merge`, because `config/receipts/rulesets.json` is in your directory but not committed there yet.
2. Run the same command again. Expected: it stages the initial probe caller
   `.github/workflows/sf-bootstrap-probe.yml` again (A6 replaced it on `main`) and ends with the
   same refusal. Review and merge it the same way.
3. Run the same command again. Expected: `Probe dispatched on main. ...`, then
   `REFUSED: Setup incomplete: rerun init --probe-run RUN after both production and restore are waiting for review`.
4. Find the run ID and wait until the command prints `waiting`, as in A3 step 6. Do not approve it yet.
5. Run the same command with `--probe-run <run-id>` added. Expected:
   `Reviewer gates verified. Approve the harmless probe, then run oidc-probe --probe-run RUN to collect claims.`
   `config/receipts/bootstrap.json` now has `"gates_verified": true`.
6. Have an eligible reviewer approve the run, as in A3 step 8, so it does not stay waiting.
   **Do not** run `oidc-probe --probe-run` for this run: that would replace the claims A6 put in
   `config/receipts/oidc.json` with this probe's only, and the next `trust` or `tailscale` would
   refuse `Owner allowlist differs from real probe claims; re-probe before federation`. If you
   did, repeat A6.

7. **Only if these runs print `MERGE MODE required-workflow`, or a `NOTICE` that the clearance is
   missing (last paragraph).** For `required-workflow` (you passed `--release-team`, set a
   machine user, and every merge-gate check passed; `merge_mode` in `bootstrap.py`): A3 wrote
   the merge-gate clearance variable `SF_MERGE_GATE_CLEARANCE` in `operator-only` mode, and
   `init` never replaces an existing clearance. Steps 2-3 then print
   `NOTICE clearance mode differs from CODEOWNERS mode or is not canonical: logins refuse until sf-bootstrap.sh gate-clear`
   (`first_clearance`), and every workflow's Azure login refuses until you run `gate-clear`.
   Run it now, after both pull requests have merged and while `"$B" rulesets --check` still
   reports `org-merge-gate: match` (the command refuses
   `merge gate window is open; restore the rule or re-run init --apply first` while the
   org-merge-gate ruleset is not active):

   ```sh
   "$B" gate-clear
   ```

   Read every `REVIEW commit <sha>` line (the commits to `.github/workflows` and CODEOWNERS since
   the old clearance; each must be one you reviewed and merged in this guide) and any
   `REVIEW latch ...` line, and confirm you wrote the old value (bootstrap's A3 run did). Then
   apply with the SHA the dry run prints in `DRY-RUN: confirm with --confirm <sha> --apply`:

   ```sh
   "$B" gate-clear --confirm <sha> --apply
   ```

   Expected: `CLEARANCE ...` and `NEXT: the monitor resolves the merge-gate-missing alert on its next clean run`.
   If it refuses `the new anchor carries a latch status; wait for the next commit`, or names a
   commit you do not recognise, stop and report. Run it as `<operator-login>`, never as the
   machine user (it refuses `gate-clear must not run as the machine user`).

   With `MERGE MODE operator-only`, skip this step unless `init` printed
   `NOTICE SF_MERGE_GATE_CLEARANCE missing; restore it only with sf-bootstrap.sh gate-clear`. An
   earlier `init` then failed or was interrupted while it wrote the first clearance, and every
   workflow's Azure login refuses until you run the two `gate-clear` commands above. Run them after
   the pull requests have merged, because they need the published receipt. No machine user is
   needed. There is no old clearance, so the review covers the whole history of `main`.

If step 5 says `Harmless probe did not wait for both reviewer gates`, do what A3 step 7 says.
A12 then commits the new `config/receipts/bootstrap.json` with the rest of the configuration.

### A12. Commit the instance configuration

1. Check the Terraform backends in `<instance-dir>/bootstrap.json`. `trust` wrote all three (A8);
   change nothing if the `backends` object reads like this:

   ```json
   "backends": {
     "trust": {"...": "..."},
     "tailnet": {"storage_account_name": "<state-account>", "resource_group_name": "rg-<prefix>-vault",
                 "subscription_id": "<vault-subscription-id>", "tenant_id": "<vault-tenant-id>", "key": "tailnet.tfstate"},
     "host-<target>": {"storage_account_name": "<state-account>", "resource_group_name": "rg-<prefix>-vault",
                       "subscription_id": "<target-subscription-id>", "tenant_id": "<target-tenant-id>", "key": "host-<target>.tfstate"}
   }
   ```

   Take `<vault-tenant-id>` and `<target-tenant-id>` from `vault_tenant_id` and
   `target_tenant_id` in `config/instance.tfvars.json` (`trust` wrote them). The workflows
   (`plan.backend_settings` in `hosting/paperclip-hermes/tools/sfwf/plan.py`, used by `ph-plan`,
   `ph-tailnet-import` and `ph-deploy`) check each entry and refuse
   `instance-setting-missing` unless:
   - it has exactly the keys `storage_account_name`, `resource_group_name`, `subscription_id`,
     `tenant_id` and `key`, all non-empty strings (`container_name` may be added, and must then be
     `tfstate`);
   - `tailnet` names the vault subscription and tenant;
   - `host-<target>` names the **target** subscription and tenant, even though its state lives in
     the vault's state account.

   They also name the file and the setting that is wrong, for example `backends.tailnet.key in bootstrap.json`.
   They name two settings if their values must be the same but are different. Releases up to v0.11.0 name only
   `backends.<name>`.

   The `key` is the blob name in the `tfstate` container. Any unique name works; use the names
   above, and never change a key after its first use: `trust` keeps an entry that exists. The host entry naming the target subscription works with state in the vault
   subscription: the backend uses Microsoft Entra authentication on the storage data plane
   (`use_azuread_auth`), so Terraform reaches `<state-account>.blob.core.windows.net` by name and
   does not look the account up in that subscription. This guide assumes the vault and target
   subscriptions are in the same tenant. **If you see** `terraform-failed` at the host `init`
   with two different tenants, stop and report it.

2. Create `<instance-dir>/config/host-<target>.tfvars.json`. The bootstrap writes the values that it knows, for example the
   ones that must be the same as in `config/instance.tfvars.json`, and the repository variable of item 3. Read the dry run,
   then run it with `--apply`:

   ```sh
   "$B" settings --target <target>
   "$B" settings --target <target> --apply
   ```

   Expected: `SET` lines, then one `FILL IN` line for each value that only you know. Add these values below the first `{` of
   the file. This is an example. The list after it says what each value means:

   ```json
   "ssh_public_key": "ssh-ed25519 AAAA... you@example",
   "operator_email": "<an inbox you read>",
   "alert_application": {"object_id": "<app-object-id>", "identifier_uri": "api://<app-id>", "monitor_application_id": "<azns-app-id>"},
   "pilot_monthly_cap": 80,
   "timezone": "UTC",
   ```

   Then run the first command again. Expected: `Nothing to write: ...` and no `FILL IN` line. `REFUSED` means the same as in
   [A5](#a5-fill-in-the-instance-configuration). Releases up to v0.11.0 do not have it.
   Then, or if you do not want to use it, copy the whole file from step 3 of
   [Settings by hand](../../hosting/paperclip-hermes/bootstrap/README.md#settings-by-hand).

   - `ssh_public_key`: Azure requires one for the VM's administrator. Create a key pair with
     `ssh-keygen -t ed25519 -f ~/.ssh/sf-<target>` and paste the one line of `~/.ssh/sf-<target>.pub`.
     Never paste the other file, the private key. This guide does not use the key again: you reach the
     host over Tailscale SSH.
   - `pilot_monthly_cap`: the most that the host's resource group may cost in a month, in the currency of
     `monthly_credit`. The budget is this number or `headroom`, whichever is lower, but at least 5. Do not
     leave it out: Terraform would use 35, but `ph-cost-guard` has no default and every run of it would fail.
   - `headroom`: the credit that must stay unused. `ph-deploy` refuses when the cost forecast of the whole
     subscription leaves less than this. It also limits the budget, so give it the same value as
     `pilot_monthly_cap`. Use the same `headroom` in `config/instance.tfvars.json`.
   - `monthly_credit`: the most that the whole subscription may cost in a month, this server included. Use
     the same value as in `config/instance.tfvars.json` ([A5](#a5-fill-in-the-instance-configuration)).
   - The example values are in pounds. They give a budget of 80, which lasts a full month with both apps and 8 hours
     of use a day. In another currency, or for more hours, choose your own values: read
     [Choose your budget](cost.md#check-your-budget-before-the-first-month) first. With a budget that is too low, Azure
     stops the server before the end of the month, and sends a mail to
     `operator_email`.
   - `timezone`: the IANA name of your time zone, for example `"Europe/London"`, or `"UTC"`. Give
     `shutdown_time` and `backup_time` in that zone; they follow its daylight saving time.
     `ph-deploy` refuses `shutdown-window` within 150 minutes of `shutdown_time`.
     Prefer the current name of a zone, for example `Asia/Kolkata` and not `Asia/Calcutta`. Azure
     accepts some old names that Ubuntu does not have, and the host then refuses the install with
     `install-settings-refused`.
   - `shutdown_time` and `timezone` must be the same in this file and in `config/instance.tfvars.json`,
     or a first install refuses `schedule-mismatch`: change both files together. A `timezone` that only this file
     has is fine.
   - `backup_time` must be at least 45 minutes before `shutdown_time`. The host itself does not read
     it: its nightly backup always starts 45 minutes before `shutdown_time`. Only the first install
     writes the schedule to the host. If you change it later, Azure follows your change, but the
     host's backup timer does not. Then also edit `/etc/paperclip-hermes/config.json` on the host and
     run `sudo /opt/software-factory/current/sfctl configure-host` there.
   - `always_on` is optional, and this example leaves it out. With `"always_on": true` the server runs 24 hours a day.
     This is not supported yet, because nobody has run it on a real server. Finish the install with the normal daily stop first:
     `ph-deploy` refuses a first install with this setting. Then
     read [Run it 24 hours a day](always-on.md). The setting works only in this
     file, not in `config/instance.tfvars.json`.
   - `apps` is optional. Without it you get both apps. For one app, add `"apps": ["paperclip"]` or
     `"apps": ["hermes"]` to this file. The `apps` key in `config/instance.tfvars.json` does not
     change what is installed.
   - `budget_webhook` is optional, and this example leaves it out: the webhook is then on. Only if you cannot get the
     role Application Administrator, do what [Install without the budget webhook](#install-without-the-budget-webhook)
     says, and skip `alert_application`.
   - `alert_application` describes the Entra app that protects the budget webhook. The host
     stack's action group `<target>-deallocate` calls the deallocator Logic App as a **secure
     webhook**, and the Logic App accepts a token only if its issuer is
     `https://sts.windows.net/<target-tenant-id>/`, its audience is `identifier_uri` and its
     `appid` is `monitor_application_id` (`terraform/modules/guardrails/webhook.tf`). Create the app
     once, in the target tenant, after A8. First copy `<azns-app-id>`, the fixed application ID of
     Azure Monitor's **AzNS AAD Webhook**, from the script in Microsoft's
     [secure webhook](https://learn.microsoft.com/azure/azure-monitor/alerts/action-groups#secure-webhook)
     section ("Required. Do not change."); this guide does not print it because the repository's
     deny-list rejects every literal GUID. Then, from the release checkout:

     ```sh
     az login --tenant <target-tenant-id>
     python3 hosting/paperclip-hermes/tools/alert-app.py --tenant <target-tenant-id> --prefix <prefix> \
       --monitor-application-id <azns-app-id>
     python3 hosting/paperclip-hermes/tools/alert-app.py --tenant <target-tenant-id> --prefix <prefix> \
       --monitor-application-id <azns-app-id> --apply
     ```

     The first run changes nothing. Expected from the second: an `"alert_application": {...}` line;
     copy it into this file. It is safe to run again if it stops partway. It creates the app
     `sf-<prefix>-budget-webhook` with one app role, assigns that role to Azure Monitor, and adds no
     owner and no credential. It keeps version 1 access tokens, although Microsoft's page suggests
     version 2, because the Logic App checks the version 1 issuer and the `appid` claim. Both runs
     refuse, and change nothing, if an app with that name has a credential, version 2 tokens or
     another identifier URI: check who uses that app, and report it.

     **If you see** the first deploy's `host apply` fail while creating the action group
     `<target>-deallocate` with an error that says the caller must own the Entra application,
     stop and report it. Microsoft's page says the identity that creates a secure webhook action
     must be an owner of the app; here that would be the `id-sf-deploy` managed identity. Do not
     add it as an owner without a decision, because an owner can add credentials to the app.

3. The command of item 2 has set the repository variable `SF_RECEIPT_ACCOUNT` too. Only if you did not use it, set the
   variable yourself:

   ```sh
   gh variable set SF_RECEIPT_ACCOUNT --repo <org>/<instance-repo> --body <prefix>backups
   ```

4. Commit everything on a branch and open a pull request:

   ```sh
   cd <instance-dir>
   git switch -c chore/instance-config
   git add -A
   git status
   git commit -m "chore: instance configuration"
   git push origin chore/instance-config
   gh pr create --repo <org>/<instance-repo> --base main --head chore/instance-config --fill
   ```

   Before committing, check that `git status` lists no ledger file from A4 and no `deleted:` line. If
   it lists a deleted file, stop: run `git restore --staged --worktree -- <file>` for it first.

5. [Review and merge](#review-and-merge) it. `ph-plan` runs on the PR and still says
   `nothing planned: main names no target yet`, because it reads the targets from `main`. From this merge
   on it makes real plans, also every night. Such a run may fail until both pull requests of A13 are merged;
   read its job summary for the reason. The merge starts a push `ph-deploy` run that
   refuses `default-target-missing` as in A3: close the new alert issue.

6. Pull `main` into `<instance-dir>` before any later bootstrap command:
   `git switch main && git pull`.

Leave `default_target` unset in `config/instance.tfvars.json` during this guide (the template
does not set it). A merge to `main` that changes `config/**` (except `config/receipts/**`) or the
`ph-deploy` caller starts a push run of `ph-deploy`, which picks its target from the changed files
(`hosting/paperclip-hermes/tools/sfwf/pushresolve.py`):

- Any changed path other than `config/targets/<target>.json` and `config/host-<target>.tfvars.json`
  is instance-wide and means `default_target`. Unset, the run stops at `push-check` with
  `push-check: default-target-missing` and opens `push-target-ambiguous: all`; close the issue. In this
  guide that also happens after both merges of A13 and after the merge of B6 step 4.
  With it set, the run is a production deploy of that target, waiting for approval.
- A merge that changes **only** `config/targets/<target>.json` and/or
  `config/host-<target>.tfvars.json` names `<target>` itself, so it starts a production deploy of
  `<target>` even with `default_target` unset. It waits for `production` approval: reject it
  unless you meant it. In this guide only a fix from
  [B4](first-deploy.md#b4-when-the-run-stops) can do this, when it changes nothing but the host file.

### A13. Tailnet baseline and hardening

1. Import the live baseline. Follow
   [Importing the tailnet baseline](../../templates/instance/README.md#importing-the-tailnet-baseline)
   exactly: dispatch `ph-tailnet-import`, recreate the two files on branch `sf/tailnet-import`,
   check both SHA-256 hashes, open the PR, let `ph-plan` pass, then
   [review and merge](#review-and-merge) it.

   Before you merge, compare every value under `settings` in `config/tailnet/import.json` with the
   Tailscale admin console (the settings pages, and the DNS page for HTTPS certificates). An empty
   `acls_external_link` is normal: it means that no link is set. If another value differs, for example
   `network_flow_logging_on` is `false` although flow logs are on, do not merge: stop and report it.

   Expected: `ph-plan` on that PR reports no resource diff and lists policy-lint findings
   without failing.

   If `ph-tailnet-import` fails, its summary says why. When it names a scope, do steps 4 and 5 of
   [A10](#a10-federate-tailscale-tailscale) again, bring the changed `config/tailnet/federation.json`
   to `main` through a pull request, and dispatch the workflow again. If step 5 does not change that
   file, the scopes are not the reason: stop and report the summary. When it says that HTTPS
   certificates read as off, turn them on first (admin console, DNS page).

2. Write the hardening PR on a new branch. Edit `config/tailnet/policy.hujson`, with ASCII characters
   only:
   - keep the `tagOwners` from A10;
   - add the grant `{"src": ["<tailnet-login>"], "dst": ["tag:pcpilot"], "ip": ["tcp:22", "tcp:443", "tcp:9443"]}`;
   - remove or narrow every existing grant or ACL whose `src` or `dst` is `*`, `autogroup:member`
     or `autogroup:tagged` in a way that covers `tag:pcpilot`. A new tailnet has one rule that allows
     everything, from `*` to `*`. **Replace it, do not only delete it:** from the first deploy on, Tailscale blocks
     every connection that no rule allows, also between your own devices. This grant keeps the devices of the
     people in your tailnet connected with each other, and does not cover the server:
     `{"src": ["autogroup:member"], "dst": ["autogroup:member"], "ip": ["*"]}`. Devices with a tag, subnet
     routes and exit nodes that you use need their own rules. The first deploy also locks the policy editor in
     the admin console; if you lock yourself out, see [You are locked out](break-glass.md);
   - add no grant whose source is `tag:pcpilot`;
   - remove `funnel` from `nodeAttrs`, if it is there. Tailscale adds it when somebody turns on
     [Funnel](https://tailscale.com/docs/features/tailscale-funnel). policy-lint always refuses it, and
     without it nobody in your tailnet can use Funnel;
   - add the SSH rule `{"action": "check", "src": ["<tailnet-login>"], "dst": ["tag:pcpilot"], "users": ["admin"]}`.
     Only you sign in for this, at most about every 12 hours; agents and workflows are not affected.
     To sign in more often, add a shorter period such as `"checkPeriod": "1h"` to the rule, which needs
     the Tailscale [Premium or Enterprise plan](https://tailscale.com/pricing);
   - add `tests`, which Tailscale runs each time it gets the policy:
     - `{"src": "<tailnet-login>", "accept": ["tag:pcpilot:22", "tag:pcpilot:443", "tag:pcpilot:9443"]}`;
     - `{"src": "tag:pcpilot", "deny": [...]}`, with every entry of `isolation_destinations` (item 3) in the list;
     - `{"src": "<non-operator-login>", "deny": ["tag:pcpilot:22", "tag:pcpilot:443", "tag:pcpilot:9443"]}`, only if
       you set `non_operator_login`.

     A destination in a test is one tag, user, host alias or IP address that exists, and one port. `*`, a port
     range and an address range such as `10.0.0.0/8` are not allowed there;
   - add `sshTests`: `{"src": "<tailnet-login>", "dst": ["tag:pcpilot"], "check": ["admin"]}`.

3. In the same PR, edit `config/instance.tfvars.json` and set these three keys:

   ```json
   "mode": "hardening",
   "hardening_applied": true,
   "isolation_destinations": ["tag:<other-tag>:<port>", "<user>@<domain>:<port>", "<host-alias>:<port>"]
   ```

   `isolation_destinations` is a sample of every other tag, user and `host:port` in the policy. If your tailnet
   has no other tag, user or host alias, use the deployer tag and your own login:
   `["tag:pc-deployer:22", "<tailnet-login>:22"]`. Do not keep `tag:example:22` from A5: Tailscale refuses a test
   with a tag that the policy does not define.
   `hardening_applied` is an instance setting that you commit, in this reviewed PR, before the
   first install; no workflow writes it. `ph-deploy` reads both keys from
   `config/instance.tfvars.json` on `main` and refuses the first install with
   `tailnet-not-hardened` unless `mode` is `hardening` and `hardening_applied` is `true`
   (`apply_tailnet` in `hosting/paperclip-hermes/tools/sfwf/deploy.py`). The first install then
   applies this hardened policy, and before any join key exists `deploy.verify_applied_policy`
   reads the policy back from Tailscale through a second, never-applied tailnet plan and
   requires no diff and the bytes that passed enforcing lint (live check
   [Q-D](live-checks.md#q-d-tailnet-policy-read-back)). That read-back is the evidence the
   Terraform README's "attestation" refers to; the join key is issued only after it.

4. Run policy-lint in `<instance-dir>` and fix every finding it lists, because `ph-plan` does not
   show them:

   ```sh
   python3 "$(dirname "$B")/../tools/policy-lint.py" config/tailnet/policy.hujson --operator <tailnet-login>
   ```

   Expected: `policy-lint (enforcing): 0 finding(s)`. Then open the PR. `ph-plan` must pass
   policy-lint in **enforcing** mode before you [review and merge](#review-and-merge) it.

   `ph-plan` also asks Tailscale to check the policy, and policy-lint does not run the `tests`. If the
   summary of the run says `tailnet: terraform-failed: ...` and `Invalid ACL`, Tailscale refused the policy. The text after
   `Invalid ACL` is Tailscale's reason, for example the test that failed. Correct
   `config/tailnet/policy.hujson` on the same branch, run policy-lint again, commit and push. If the summary says
   `tailnet: terraform-failed` without `Invalid ACL`, the policy is not the reason: run `ph-plan` again once,
   then report the summary.

5. If the enforcing lint reports `unknown or unsupported selector`,
   `tagOwners: tag:pc-deployer requires exactly [...]` or
   `only the operator may reach tag:pcpilot`, compare the logins. `tailnet_operator_login` in
   `config/instance.tfvars.json` ([A5](#a5-fill-in-the-instance-configuration)) and
   `<tailnet-login>` in `tagOwners`, the grant, the SSH rule and the tests must be exactly the same
   `name@domain` value. `operator_login` in `bootstrap.json` is your GitHub login and plays no part
   here. Release v0.8.0 and earlier have no `tailnet_operator_login` and cannot pass this step:
   install a later one.

The preparation is done. Go on with [Create the server](first-deploy.md).

## Only when you need it

These parts are not steps of a normal install. The steps above send you here when one of them applies.

### Install without the budget webhook

Only for releases after v0.11.0. The budget webhook lets an Azure budget stop the server. It is the only part that needs the
Entra role Application Administrator. Keep it if you can get the role, also if a colleague runs `alert-app.py` for you.

**What is missing without it:**

- No Azure budget stops the server. The budgets only send their mails to `operator_email`.
- A stop because of cost then depends on GitHub Actions alone: `ph-ops` and `ph-cost-guard`. If GitHub Actions does not run,
  nothing stops the server because of its cost. Azure still stops it every day at `shutdown_time`.
- [`always_on`](always-on.md) is not possible: `ph-plan` and `ph-deploy` refuse it with
  `always_on needs the budget webhook`.

**For a new server**, add this line to `config/host-<target>.tfvars.json`, without quotes around `false`. Leave out the line
`alert_application`, and do not run `alert-app.py`:

```json
"budget_webhook": false,
```

Expected in `ph-plan`: `<target>: budget_webhook is false: no Azure budget stops the server, ...`.

**To turn it off on a server that exists**, or on again later:

1. If the server has `always_on`, turn that off first, and let `ph-deploy` finish. Then Azure stops the server every day before
   the webhook goes. Do not make both changes at once.

   **Not during an upgrade.** If the server had v0.11.0 or older, first finish the upgrade to a later release, with
   [step 7](upgrade.md#7-finalize). Then add only the line `budget_webhook`, and keep the line `alert_application`. v0.11.0 and older
   releases need it for a rollback, and for [a server that you make from one of their backups](restore.md#cases-1-and-2-make-a-replacement-server).
   If your pull request removes it, `ph-plan` warns you.

   Change the line in a pull request. To turn the webhook on, remove the line, run `alert-app.py` again
   ([A12](#a12-commit-the-instance-configuration), item 2) and replace `alert_application` with the line that it prints. Do
   not keep an old value: it can name an app that somebody deleted, and no check finds that.
2. Read the output of `ph-plan`. When you turn the webhook off, exactly three lines that start with `module.guardrails` end
   with `delete`: `module.deallocator...`, `azurerm_role_assignment.deallocator` and `module.action_group["deallocate"]...`.
   The two budgets have `update`, because their mails lose one receiver. If anything else has `delete`, do not merge, and
   report it.
3. Merge it, and let `ph-deploy` run to its end with `host` in `stacks`. You do not need `override_replace`. The server, its
   disk and the mails stay.
4. Do not [park or destroy](teardown.md) the server between the merge and the end of that run: `ph-teardown` refuses a plan
   that also has this change. Do not change the setting while the server is parked.
5. Keep the Entra app `sf-<prefix>-budget-webhook`. It has no credential, and all servers of this instance in the same tenant
   share it. If you delete it while another server uses it, no Azure budget stops that server, and no check reports it.
   Delete it only when you [remove everything](remove-everything.md#6-the-app-registration-for-the-budget-alert).

### When `trust` stops

Find the text of the last line here. Running the same command again is safe: it goes on where it can.

- `Azure cannot give you the name <name>: it is already taken. ...`: somebody else in Azure has this name. Change it
  in `config/instance.tfvars.json`: `state_account_name` for the state account, `prefix` for a name that contains
  the prefix. Write the new value in your list of [values](#values-you-will-use) too, because later steps use it.
  If an earlier `trust --apply` already created the state account, a new prefix also needs a new
  `state_account_name`. Then run the dry run again.
- `The region <region> has no paired region, ...`: choose another region ([Choose the region](#choose-the-region)). Write it
  as `location` in `config/instance.tfvars.json` and in your list of [values](#values-you-will-use), and use it for
  `--location`. This run has created nothing.

  Did you run `trust --apply` in this region before, with a release up to v0.11.0? Then that run created the group
  `rg-<prefix>-vault` in the old region, and a later run would use it. Before you run again, look into the group:

  ```sh
  az resource list --resource-group rg-<prefix>-vault --subscription <vault-subscription-id> --query "[].id" -o tsv
  ```

  If this prints `ResourceGroupNotFound`, there is nothing to delete. If it prints nothing, the group is empty. Delete it:

  ```sh
  az group delete --name rg-<prefix>-vault --subscription <vault-subscription-id>
  ```

  If it prints a resource, do not delete the group. Stop and report the line.
- `Azure does not list the region <region> ...`: compare `location` in `config/instance.tfvars.json` with the column
  **Programmatic name** of the list of regions.
- `Azure did not give its list of regions, ...`: Azure did not answer. This run has created nothing. Run the same command
  again.
- `A new Azure role does not work yet`: wait a few minutes and run the same command again. The run removed its
  temporary roles, so the next run waits again. To let it wait longer, add `--attempts 100 --retry-delay 15`
  (25 minutes).
- `EncryptionAtHost registration has not completed`: run the same command again later. Azure continues the
  registration by itself.
- `Unfinished assignment ledger: run cleanup --apply before resuming`, or `Unrestored storage locks: run cleanup
  --apply before resuming`: an earlier run was cut off and could not clean up. Run `"$B" cleanup --apply`. It
  removes the temporary roles and puts back the storage locks of that run. Then run the same command again.
- `The Terraform state tfstate/<name> is locked ...`: see
  [When a Terraform state is locked](#when-a-terraform-state-is-locked).
- `Terraform could not save the state of the <stack> stack. The file <path> is the only copy of what Terraform has
  just created. ...`: **stop.** Do not delete, share or commit that file: without it, nobody can manage
  what Terraform has just created. Report the text of the message, but not the file. Every bootstrap command except
  `cleanup` now refuses with `The recovery folder of the private directory holds an errored.tfstate file: ...`. That
  is intended, until a person who knows Terraform has recovered the state.
- `az operation failed (diagnostics withheld; may contain secrets)`, or the same with `terraform`: before this
  text, bootstrap removes its temporary roles. So ignore the lines with `az role assignment delete` and `az role assignment list`
  at the end. The last line before them that starts with `READ` or `APPLY` shows the command that failed. Run the same bootstrap command once more. If it
  stops at the same line, report that line. If it starts with `READ az`, you can run that `az` command
  yourself to see Azure's error. Never run an `APPLY` line by hand.
- `Verified cost forecast and monthly_credit required for cost headroom: ...`: see
  [When Azure has no cost forecast yet](#when-azure-has-no-cost-forecast-yet).

### When a Terraform state is locked

While Terraform works, it locks its state, so that no second run changes the same things. A run that was killed, for
example because the computer lost power, leaves the lock behind. The lock never ends by itself. The next run
refuses `The Terraform state tfstate/<name> is locked (lock ID <id>). Another run uses it now, or an earlier run was
cut off. ...`.

**First be sure that nothing uses the state.** If you remove the lock of a run that still works, two runs can
damage the state.

1. No other bootstrap command runs, on any computer.
2. No workflow of the instance repository runs:

   ```sh
   gh run list --repo <org>/<instance-repo> --status in_progress
   gh run list --repo <org>/<instance-repo> --status queued
   ```

   Expected from both: `no runs found`. If a command lists a run, wait until that run has finished, and run both
   commands again. `ph-host-monitor` starts every 15 minutes and is short.

   Also do not approve a run that waits for a review until you have finished here.
3. Give yourself a role that may change the lock:

   ```sh
   az account set --subscription <vault-subscription-id>
   ME="$(az ad signed-in-user show --query id -o tsv)"
   SCOPE="/subscriptions/<vault-subscription-id>/resourceGroups/rg-<prefix>-vault"
   az role assignment create --assignee-object-id "$ME" --assignee-principal-type User \
     --role "Storage Blob Data Contributor" --scope "$SCOPE"
   ```

   The role is on the resource group, because Azure does not let you remove a role from the storage account
   while the account has its delete lock.
4. Remove the lock. `<state-file>` is the name after `tfstate/` in the message, for example `trust.tfstate`:

   ```sh
   az storage blob lease break --account-name <state-account> --container-name tfstate \
     --blob-name <state-file> --auth-mode login
   ```

   Expected: `0`. A new role can need up to 10 minutes. Until then the command says that you do not have the
   required permissions: wait and run it again. If it says that there is no lease on the blob, the lock
   is gone already: go on.
5. Remove the role again:

   ```sh
   az role assignment delete --assignee "$ME" --role "Storage Blob Data Contributor" --scope "$SCOPE"
   ```

6. Run the same bootstrap command again. The killed run may have created something that the state does not know. If
   the command now stops with `terraform operation failed`, stop and report it.

### When Azure has no cost forecast yet

`trust` ends with `Verified cost forecast and monthly_credit required for cost headroom: ...`. This is the
last check. With `--apply`, everything else is finished and saved by then.

- `... set monthly_credit`: add `monthly_credit` ([A5](#a5-fill-in-the-instance-configuration)) and run the
  same command again.
- `... Azure is busy`: wait a few minutes and run the same command again. The rest of `trust` is finished, also here.
- `... Azure refused the forecast request`: this is not the normal answer of the first week. Check
  `cost-query.json` ([A7](#a7-create-the-cost-query)), above all its dates, and
  that your network works. The rest of `trust` is finished, also here. If the request is still refused, report it with the
  code of Azure in the line, for example `(403, AuthorizationFailed)`.
- `... Azure gave no forecast`, and the target subscription already has costs from more than a week ago:
  check `cost-query.json` ([A7](#a7-create-the-cost-query)), above all its dates, and run the same command
  again.
- `... Azure gave no forecast`, and the target subscription is new or has no costs yet: this is normal.
  Microsoft
  [says](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/cost-management-error-codes)
  to wait 48 hours for a newly created subscription, and one week from the first charges for a forecast.
  In an empty subscription no charges start before the host exists, so waiting alone does not help. Do step 3 of [A8](#a8-create-the-vault-and-identities-trust), then go on with [A9](#a9-create-the-backup-key-age-key). Every later `trust` run, also
  the one in [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step), ends with
  the same refusal until Azure has a forecast.

Without a forecast, the first deployment stops too, with `cost-authz`. You then have two choices:

- **Wait**, if the subscription already has costs from other resources: a week after the first of them.
- **Deploy with the existing override.** First look at the costs of this subscription in the Azure portal
  (**Cost Management**, **Cost analysis**) and be sure that the monthly credit is enough for the host. Then
  add `-f override_cost=true` to the `gh workflow run ph-deploy.yml` command in
  [B2](first-deploy.md#b2-dispatch-and-approve). It switches off only the cost check of that
  one run, also if Azure has a forecast by then and it is too high. The log of the run says what was skipped.
  It gives you no credit and removes no spending limit, and the host costs money from then on.
  Use it for each `ph-deploy` run until Azure has a forecast, and not after that.

Until Azure has a forecast, the daily checks cannot read one either. They fail and keep the issue
`cost-forecast: <target>` open with `Azure has no cost forecast for this subscription. ...`. That is expected in
the first week or so after the host starts. If it stays longer, report it. In the first 48 hours of a new
subscription the issue can also say `Forecast malformed or unavailable`. After that, report this text.

### Change to a later release before A8

Use this only when a new release is published after A3, and before you run `trust` with `--apply` in A8. If you have not done
[A4](#a4-make-the-instance-directory-a-working-copy) yet, do it first: item 3 needs the working copy. Azure and Tailscale
trust nothing yet, so there is nothing to undo there. Leave the pull requests that you merged as they are.
After A8 this is not enough: use the steps in [When the run stops](first-deploy.md#b4-when-the-run-stops) or, for a finished install,
[Install a later release](upgrade.md).

`init` with a new `--release-sha` does **not** change the ten callers that are on `main`. It prints a `NOTICE` that names them.
So move them first.

1. In the public checkout, get the new release, as in A1:

   ```sh
   git fetch --tags
   git checkout <new-tag>
   git rev-parse '<new-tag>^{commit}'
   gh release verify <new-tag> --repo <source-repo>
   ```

   The third command prints `<new-sha>`. Stop if the last command shows another SHA or fails. If the Actions policy of `<org>` allows only
   selected actions, allow `<source-repo>/.github/workflows/*@<new-sha>` too.
2. Look at the changes of the template: `git diff <release-tag> <new-tag> -- templates/instance`. If a file outside `schemas/` changed,
   make the same change in item 3, but keep each `uses:` line until the command there changes it.
3. Change the files in one pull request:

   ```sh
   cp templates/instance/schemas/*.json <instance-dir>/schemas/
   cd <instance-dir>
   git fetch origin
   git switch --no-track -c chore/release-<new-tag> origin/main
   for f in .github/workflows/ph-*.yml; do
     sed -i.bak -E 's|(uses: <source-repo>/\.github/workflows/ph-[a-z-]+\.yml)@[0-9a-f]{40} # v[0-9.]+$|\1@<new-sha> # <new-tag>|' "$f"
     rm "$f.bak"
   done
   sed -i.bak 's|#<release-tag>"|#<new-tag>"|' renovate.json && rm renovate.json.bak
   git add .github/workflows renovate.json schemas
   git diff --cached --stat
   ```

   Expected: ten `ph-*.yml` files and `renovate.json`, with one changed line each, and perhaps files in `schemas/`. If you changed another
   file because of item 2, add it by its name: `git add <file>`. Do not use `git add -A` here, and do not add `config/instance.tfvars.json`:
   your values of A5 are not ready for `main`.
4. Commit and push:

   ```sh
   git commit -m "chore: move to <new-tag>"
   git push origin chore/release-<new-tag>
   gh pr create --repo <org>/<instance-repo> --base main --head chore/release-<new-tag> --fill
   ```

   Expected: `ph-plan` is green and says `nothing planned: main names no target yet`. [Review and merge](#review-and-merge). The merge starts a
   run of `ph-deploy` that stops with `default-target-missing`: close its issue. Then run `git switch main && git pull`.
5. Do all of [A3](#a3-create-the-instance-repository-init) again with `<new-sha>`. This time `init` opens one pull request, which changes only
   `sf-bootstrap-probe.yml`. There must be no `NOTICE` that names callers.
6. If `config/instance.tfvars.json` has the key `workflow_refs`, delete that key with its whole value, and nothing else. Then run the
   `settings` command of [A5](#a5-fill-in-the-instance-configuration) again, first dry, then with `--apply`. Expected: six `SET` lines with `@<new-sha>`.
7. Go on with [A6](#a6-probe-the-workflow-refs-oidc-probe). From now on, `<release-tag>` and `<release-sha>` mean the new release on every page.

### When a second person joins

Do this only if you used `--solo-operator` and somebody else can now review. Keep the order: the first
pull request makes the new person a code owner, and you still need the bypass to merge it.

1. Give the new person the **Write** role on the instance repository. It must not be `<machine-user>`.
2. Run `"$B" init --reviewer <operator-login>,<other-login> --apply`.
   Expected: a `NOTICE the operator can still merge without an approval: ...` line, then the "Merge
   bootstrap pull request" refusal. [Review and merge](#review-and-merge) it as a person who works alone.
3. Turn the option off, and check it:

   ```sh
   "$B" rulesets --no-solo-operator --apply
   "$B" rulesets --check
   ```

   Expected: one `instance-repo: match` line and no `solo-operator` line.
4. Run `"$B" init --apply` and follow the list in [A11](#a11-rulesets-and-the-merge-gate-rulesets)
   again from step 1. From now on the other person approves your pull requests and every `production` or
   `restore` run that you started.
5. Commit `bootstrap.json` and `config/receipts/` as in [A12](#a12-commit-the-instance-configuration),
   steps 4 to 6, on a new branch, for example `chore/second-reviewer`. Until this is merged, `main` still
   records you as the only reviewer, and a later `init` from a fresh copy would use that.

**Next:** when all steps from A1 to A13 are done, [Create the server](first-deploy.md)
