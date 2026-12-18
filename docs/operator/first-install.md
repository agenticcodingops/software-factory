# First install of a Paperclip and Hermes host on Azure

This guide takes you from an empty Azure subscription to one healthy host that has joined your
tailnet. Follow the steps in order. Each step does one thing, says what you should see and says
what to do if you see something else.

The guide has four parts:

- This page: prerequisites and the bootstrap.
- [First deploy](first-deploy.md): the first `ph-deploy` run, its log, and the ops handoff.
- [Live checks](live-checks.md): checks built into the first install and its first upgrades,
  with what to report back.
- [Teardown](teardown.md): how to remove the host if you want to stop paying for it.
- [Before a flag is turned on](before-flags.md): steps for later. They are **not** needed for the
  first install.

Steps marked **(check: ...)** are steps where the code did not settle the exact action. Do the
step as written, then report what you saw, so the step can be corrected.

## Values you will use

Write these down before you start. Every command uses these placeholders.

| Placeholder | What it is | Where it comes from |
| --- | --- | --- |
| `<org>` | GitHub organization that will own the private instance repository | Your GitHub Enterprise organization |
| `<instance-repo>` | Name of the private instance repository, for example `sf-instance` | You choose it; `init` creates it |
| `<operator-login>` | Your own GitHub login | `gh api user --jq .login` |
| `<reviewer-login>` | One or more GitHub logins that approve `production` and `restore` runs, comma-separated | You choose; with two or more, nobody can approve their own run |
| `<machine-user>` | A separate GitHub account for agents (optional for the first install) | You create it |
| `<source-repo>` | The public source repository | `agenticcodingops/software-factory` |
| `<release-tag>` | The release you install, for example `v0.8.0` | [Releases page](https://github.com/agenticcodingops/software-factory/releases); must be published, not a pre-release |
| `<release-sha>` | The full commit SHA of that release | Step A1 |
| `<vault-subscription-id>` | Subscription for the vault: state, backups, Key Vault | Azure portal, Subscriptions |
| `<target-subscription-id>` | Subscription for the host; may equal the vault subscription | Azure portal, Subscriptions |
| `<target>` | Short name of the host target, for example `pilot` (lowercase letters, digits, hyphens; not `drill`) | You choose |
| `<prefix>` | Instance prefix, 1-17 lowercase letters and digits; storage names derive from it | You choose; must make `<prefix>backups` and `<prefix>staging` globally unique |
| `<region>` | Azure region, for example `uksouth` | You choose |
| `<target-rg>` | Resource group for the host, for example `rg-<prefix>-<target>` | You choose; never `rg-<prefix>-drill` |
| `<state-account>` | Storage account name for Terraform state, 3-24 lowercase letters and digits | You choose; globally unique |
| `<instance-dir>` | Absolute path of your private instance directory, outside the public checkout | Step A2 |
| `<tailnet-login>` | Your Tailscale login as it appears in the policy file | Tailscale admin console, Users page |

## Prerequisites

### Accounts and permissions

1. **GitHub.** An organization on **GitHub Enterprise**. `init` refuses Free, Pro and Team plans.
   You must be an organization owner, because `init` creates the private repository, sets its
   environments, its OIDC subject template and its Actions permissions.
   - The organization's Actions policy must enable Actions for all repositories or for selected
     ones (then add the instance repository after `init` creates it).
   - If the policy allows only selected actions, it must allow
     `<source-repo>/.github/workflows/*@<release-sha>`.
2. **Azure.** Your own user login (not a service principal) with the **Owner** role on the
   vault subscription and on the target subscription. `trust` checks this with
   `az role assignment list` and refuses otherwise.
3. **Microsoft Entra ID.** Rights to create an app registration for the budget alert webhook
   (step A15 item 7), for example the Application Developer role.
4. **Tailscale.** Admin of the tailnet the host will join, with MagicDNS and HTTPS certificates
   turned on (admin console, DNS page). You need the right to create API access tokens and to
   edit the policy file.

### Local tools

Use a Linux machine (the bootstrap uses Linux file locking). Install:

| Tool | Version | Used for |
| --- | --- | --- |
| Bash | any current | `sf-bootstrap.sh` |
| Python | 3.11 or later, with PyYAML | bootstrap and the handoff tool |
| Azure CLI (`az`) | current | your Owner login |
| GitHub CLI (`gh`) | current | your own login |
| Terraform | 1.17.2 exactly | trust stack |
| age (`age`, `age-keygen`) | current | backup key |
| curl, git, sha256sum, perl, jq | any current | checks in this guide |
| Tailscale client | current | SSH to the host after the join |

Then sign in:

```sh
az login
gh auth login --hostname github.com
```

Expected: `gh api user --jq .login` prints `<operator-login>`. The bootstrap refuses any GitHub
write when the signed-in user is not the operator.

### The private instance repository

The public repository holds code only. Everything that names your subscriptions, tenants,
identities and hosts lives in a private instance repository that `init` creates in `<org>`.
Its main files:

| File | Written by | Holds |
| --- | --- | --- |
| `bootstrap.json` | bootstrap, plus you (backends) | `org`, `instance_repo`, `operator_login`, `reviewer`, `source_repo`, `release_sha`, vault coordinates and Terraform `backends` |
| `config/instance.tfvars.json` | you and bootstrap | prefix, region, pilot dates, credit, `workflow_refs`, tailnet settings, targets |
| `config/targets/<target>.json` | `trust` | the target's subscription, tenant, client IDs and status |
| `config/host-<target>.tfvars.json` | you | the host stack inputs |
| `config/tailnet/federation.json` | `tailscale` | the Tailscale federated identities |
| `config/tailnet/policy.hujson`, `config/tailnet/import.json` | you, from `ph-tailnet-import` | the tailnet policy baseline |
| `config/receipts/*.json` | bootstrap and you | public evidence: probe claims, rulesets, trust roles, destroy receipts |
| `.github/workflows/ph-*.yml` | `init`, `trust`, handoffs | thin callers pinned to one release SHA |

`source_repo` and `release_sha` are recorded on the first `init`; later runs refuse a different
`--source-repo`. The workflows read every file at the commit on `main`, never from your laptop,
so a local change has no effect until it is merged.

Bootstrap writes into `<instance-dir>`. This guide makes `<instance-dir>` a Git working copy of
the instance repository, so every change goes through a reviewed pull request. **(check: the
bootstrap README says configuration goes "through review" and that you "pull the merged branch
before any later sf-bootstrap.sh command", but it does not say in so many words that the
instance directory is a clone of the instance repository.)**

Every bootstrap mode is a **dry run** unless you add `--apply`. Run each command once without
`--apply`, read what it would do, then run it again with `--apply`. A successful `--apply` ends
with a line like `{"mode": "trust", "success": true, "temporary_roles_removed": true}`. A failure
ends with `REFUSED: <reason>` and exit code 1. Some refusals are expected; the steps below say
which.

## Part A: bootstrap

### A1. Check out the release

1. Clone the public repository and check out the release you install:

   ```sh
   git clone https://github.com/agenticcodingops/software-factory.git
   cd software-factory
   git checkout <release-tag>
   git rev-parse '<release-tag>^{commit}'
   ```

2. Write down the 40-character SHA that the last command prints. It is `<release-sha>`.

   Expected: `git status` shows `HEAD detached at <release-tag>`. Run every later
   `sf-bootstrap.sh` command from this checkout: `init` copies the callers from it.

### A2. Create the instance directory

1. Create a private directory outside the public checkout:

   ```sh
   mkdir -m 700 -p <instance-dir>
   export SF_INSTANCE_DIR=<instance-dir>
   ```

2. Set `B=hosting/paperclip-hermes/bootstrap/sf-bootstrap.sh` in the shell you run the commands
   from (the steps below write `$B`).

### A3. Create the instance repository (`init`)

1. Dry run:

   ```sh
   $B init --operator-login <operator-login> --org <org> --instance-repo <instance-repo> \
     --reviewer <reviewer-login> --source-repo <source-repo> --release-sha <release-sha>
   ```

   Expected: `READ` lines, then `DRY-RUN: create missing template files, ...`. A
   `REFUSED: Verified GitHub Enterprise required` line means the organization is not on
   Enterprise: stop.

2. Run the same command with `--apply` at the end.

   Expected: it creates the private repository, sets the environments `plan`, `ops`, `production`
   and `restore`, prints `MERGE MODE operator-only` and
   `NOTICE no valid rulesets receipt: ...`, then ends with
   `REFUSED: Merge bootstrap pull request from sf-bootstrap-<hex> into main, then rerun the same command`.
   This refusal is expected.

3. Open the pull request it names in `<org>/<instance-repo>`, review the files (ten callers,
   `renovate.json`, `config/instance.tfvars.json`, `.github/CODEOWNERS`) and merge it.

   Expected: merging starts a push run of `ph-deploy`. It stops with `default-target-missing`
   (its `push-check` job prints `push-check: default-target-missing`) and opens one issue titled
   `push-target-ambiguous: all`. No deploy job starts. This is expected: close the issue.

4. Run the same `init ... --apply` command again.

   Expected: it stages the probe caller `.github/workflows/sf-bootstrap-probe.yml` and ends with
   the same "Merge bootstrap pull request" refusal. Merge that second pull request.

5. Run the same `init ... --apply` command a third time.

   Expected: `Probe dispatched on main. Inspect its run ID; no federation is enabled yet.`, then
   `REFUSED: Setup incomplete: rerun init --probe-run RUN after both production and restore are waiting for review`.

6. Find the run ID and wait until the run shows **Waiting**:

   ```sh
   gh run list --repo <org>/<instance-repo> --workflow sf-bootstrap-probe.yml --limit 1
   ```

7. **Do not approve it yet.** Run the same `init ... --apply` command with
   `--probe-run <run-id>` added.

   Expected: `Reviewer gates verified. Approve the harmless probe, then run oidc-probe --probe-run RUN to collect claims.`
   If it says `Harmless probe did not wait for both reviewer gates`, the environments are not
   protected: stop and report.

8. Approve the probe run: open the run page, select **Review deployments**, tick
   **production** and **restore**, then select **Approve and deploy**. Wait until the run
   succeeds.

9. Collect its claims:

   ```sh
   $B oidc-probe --probe-run <run-id> --apply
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
   git status
   ```

   Expected: `git status` lists `bootstrap.json`, `config/receipts/` and a modified
   `config/instance.tfvars.json` (bootstrap rewrites it in compact JSON). Nothing is lost.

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
   config/age-pending.json
   ```

   These files are working state of the bootstrap on your machine, not configuration
   **(check: the bootstrap README does not list which files to commit)**.

### A5. Fill in the instance configuration

Edit `<instance-dir>/config/instance.tfvars.json`. Keep the keys already there and add these
(the values shown are examples):

```json
{
  "prefix": "<prefix>",
  "location": "<region>",
  "state_account_name": "<state-account>",
  "pilot_end_date": "2027-06-30T00:00:00Z",
  "monthly_credit": 150,
  "headroom": 20,
  "billing_period_start_day": 1,
  "mode": "baseline",
  "hardening_applied": false,
  "non_operator_login": null,
  "isolation_destinations": ["tag:example:22"],
  "workflow_refs": {
    "plan": {
      "phPlanR1": "<source-repo>/.github/workflows/ph-plan.yml@<release-sha>",
      "phTailnetImportR1": "<source-repo>/.github/workflows/ph-tailnet-import.yml@<release-sha>"
    },
    "deploy": {
      "phDeployR1": "<source-repo>/.github/workflows/ph-deploy.yml@<release-sha>",
      "phTeardownR1": "<source-repo>/.github/workflows/ph-teardown.yml@<release-sha>"
    },
    "mint": {
      "phDeployR1": "<source-repo>/.github/workflows/ph-deploy.yml@<release-sha>",
      "phTeardownR1": "<source-repo>/.github/workflows/ph-teardown.yml@<release-sha>"
    }
  }
}
```

What each value means:

- `pilot_end_date`: after this date backup retention becomes Locked. Use a real future date.
- `monthly_credit`: the subscription's monthly credit, in its billing currency.
- `headroom`: ph-deploy refuses `headroom` when the forecast credit headroom is below this number.
- `billing_period_start_day`: day of the month your billing period starts, 1-28.
- `mode`, `hardening_applied`: stay `"baseline"` and `false` until the hardening PR (A13).
- `non_operator_login`: a second real tailnet login that must be denied access to the host, or
  `null` if there is none.
- `isolation_destinations`: a provisional, non-empty list. You replace it in A13 with a sample
  of every other tag, user and `host:port` in your imported policy.
- `workflow_refs`: the exact reusable workflows Azure will trust, at full SHAs. Entry names must
  start with a letter and contain only letters, digits, `_` and `-`. The ops refs come later
  (step B6). The `ph-teardown` refs are here so that [Teardown](teardown.md) works later.

### A6. Probe the workflow refs (`oidc-probe`)

1. Dry run, then apply:

   ```sh
   $B oidc-probe
   $B oidc-probe --apply
   ```

   Expected: the apply stages a new `sf-bootstrap-probe.yml` and ends with the
   "Merge bootstrap pull request" refusal. Review and merge that pull request.

2. Run `$B oidc-probe --apply` again.

   Expected: `Probe dispatched on main. ...`.

3. Approve the run (the `production` jobs wait for review; `plan` jobs do not). Wait for
   success.

4. Collect it:

   ```sh
   $B oidc-probe --probe-run <run-id> --apply
   ```

   Expected: success line. A refusal naming `Probe nonce/issuer/audience mismatch` or
   `Probe sub does not bind exact workflow ref` means the claims differ from the design: stop and
   report the line.

Repeat A6 every time you change `workflow_refs`.

### A7. Create the cost query

Create `<instance-dir>/cost-query.json`. `trust` posts it to the Azure Cost Management
[Forecast API](https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage) for the
target subscription and refuses if no rows come back. Example for the current month:

```json
{
  "type": "Usage",
  "timeframe": "Custom",
  "timePeriod": {"from": "2027-01-01T00:00:00+00:00", "to": "2027-01-31T23:59:59+00:00"},
  "dataset": {"granularity": "Daily", "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}}},
  "includeActualCost": true,
  "includeFreshPartialCost": false
}
```

Update the dates whenever you rerun `trust` in a new month.

### A8. Create the vault and identities (`trust`)

1. Dry run:

   ```sh
   $B trust --vault-subscription <vault-subscription-id> --target <target> \
     --subscription <target-subscription-id> --resource-group <target-rg> --location <region>
   ```

   Expected: `READ` and `APPLY` lines listing provider registrations, the vault group
   `rg-<prefix>-vault`, the state account and the Terraform apply. Nothing is changed.

2. Run the same command with `--apply`.

   Expected, in order: provider and `EncryptionAtHost` registrations (this can take several
   minutes), the state account and its lock, a Terraform apply of the trust stack (it runs with
   `-auto-approve`: the dry run is your review), a no-diff plan, then
   `vCPU headroom: [...]` and `Cost headroom: <number>`, and the success line.

   The first `trust` makes `<target>` the trust home. It can never change.

3. Check the new files: `config/targets/<target>.json` (status `active`) and
   `config/receipts/trust-deallocator-roles.json`.

If it refuses `Verified cost forecast and monthly_credit required for cost headroom`, the
Terraform apply has already run: fix `cost-query.json` or `monthly_credit` and rerun.
If it refuses with an `errored.tfstate` message, follow its `terraform state push` instruction
before anything else.

### A9. Create the backup key (`age-key`)

The backup key is an age key that never touches disk. You supply an **escrow adapter**: an
executable that reads the private key on standard input, stores it in your password manager,
reads it back, and prints **only** the public recipient (`age1...`) on standard output. Its
arguments must contain no secrets.

1. Run:

   ```sh
   $B age-key --custody operator --escrow-cmd /absolute/path/to/your-escrow-adapter
   $B age-key --custody operator --escrow-cmd /absolute/path/to/your-escrow-adapter --apply
   ```

   Expected: `Public recipient: age1...; fingerprint: <64 hex>`. `config/instance.tfvars.json`
   now holds `age_recipient` and `age_fingerprint`, and the repository variables
   `AGE_RECIPIENT` and `AGE_FINGERPRINT` exist.

2. Confirm in your password manager that the key is stored. Without it no backup can be
   restored.

### A10. Federate Tailscale (`tailscale`)

1. In the Tailscale admin console, DNS page, confirm MagicDNS and HTTPS certificates are on.
2. **(check: tag ownership.)** The production identity is created with the tag `tag:pc-deployer`,
   and Tailscale may refuse a tag nobody owns. Before this step, add these owners to the policy
   file in the admin console (Access controls page), exactly as the hardening PR will later
   contain them:

   ```json
   "tagOwners": {
     "tag:pc-deployer": ["<tailnet-login>"],
     "tag:pcpilot": ["tag:pc-deployer"]
   }
   ```

   The bootstrap README instead says to "finish the separate hardening PR and retry", but the
   hardening is applied by `ph-deploy`, which needs this identity. Report which way worked.
3. Print the subjects, for your record:

   ```sh
   $B tailscale --print-subject
   ```

4. Create a short-lived API access token (`tskey-api-...`) in the admin console, Keys page.
5. Pass it on standard input, never as an argument:

   ```sh
   read -rs TS_TOKEN
   printf '%s' "$TS_TOKEN" | $B tailscale --token-stdin --apply
   unset TS_TOKEN
   ```

   Expected: success line. `config/tailnet/federation.json` has entries named
   `sf-plan-phPlanR1`, `sf-plan-phTailnetImportR1`, `sf-production-phDeployR1` and
   `sf-production-phTeardownR1`, and matching `TAILSCALE_SF_...` repository variables exist. The
   token is revoked whether the step succeeds or fails. If it ends with
   `TOKEN CLEANUP FAILED`, revoke the token in the Keys page yourself.

### A11. Rulesets and the merge gate (`rulesets`)

Every workflow's Azure login refuses with `merge-gate-missing` until a valid
`config/receipts/rulesets.json` is on `main`. Follow the
[rulesets rollout](../../hosting/paperclip-hermes/rulesets/README.md#rollout), steps 4 to 9. The
commands are:

```sh
$B rulesets --source-repo <source-repo> --release-sha <release-sha> --release-team <team-slug>
$B rulesets --source-repo <source-repo> --release-sha <release-sha> --release-team <team-slug> --apply
$B rulesets --check
$B init --machine-user <machine-user> --apply
```

Expected: `rulesets --check` reports five `match` lines. The last `init` opens a bootstrap PR
with the receipt and CODEOWNERS; merge it and run `init --machine-user <machine-user> --apply`
again.

**(check: `rulesets` writes rulesets on the source repository and its organization. An adopter
who does not own `<source-repo>` cannot apply those; the repository does not describe that
case.)**

### A12. Commit the instance configuration

1. Add the Terraform backends to `<instance-dir>/bootstrap.json`. `trust` already wrote
   `backends.trust`; copy its `storage_account_name`, `resource_group_name` and `tenant_id`:

   ```json
   "backends": {
     "trust": {"...": "written by trust, keep as is"},
     "tailnet": {"storage_account_name": "<state-account>", "resource_group_name": "rg-<prefix>-vault",
                 "subscription_id": "<vault-subscription-id>", "tenant_id": "<vault-tenant-id>", "key": "tailnet.tfstate"},
     "host-<target>": {"storage_account_name": "<state-account>", "resource_group_name": "rg-<prefix>-vault",
                       "subscription_id": "<target-subscription-id>", "tenant_id": "<target-tenant-id>", "key": "host-<target>.tfstate"}
   }
   ```

   `ph-deploy` refuses `instance-setting-missing` unless `host-<target>` names the target's
   subscription and tenant, and `tailnet` the vault's. **(check: no file names the state keys;
   the key names above are a suggestion. When the vault and target subscriptions differ, it is
   unverified that the backend then finds the state account in the vault subscription.)**

2. Create `<instance-dir>/config/host-<target>.tfvars.json`:

   ```json
   {
     "name": "<target>",
     "resource_group_name": "<target-rg>",
     "subscription_resource_id": "/subscriptions/<target-subscription-id>",
     "location": "<region>",
     "rg_managed_by": "trust",
     "ssh_public_key": "ssh-ed25519 AAAA... you@example",
     "deallocator_role_id": "<deallocator_role_id from config/receipts/trust-deallocator-roles.json>",
     "operator_email": "<an inbox you read>",
     "tenant_id": "<target-tenant-id>",
     "alert_application": {"object_id": "<app object ID>", "identifier_uri": "<app ID URI>", "monitor_application_id": "<Azure Monitor sender app ID>"},
     "headroom": 20,
     "monthly_credit": 150,
     "timezone": "Europe/London",
     "shutdown_time": "2200",
     "backup_time": "2115"
   }
   ```

   - `timezone` is an IANA name. ph-deploy reads it to refuse runs within 150 minutes of
     `shutdown_time`; without it every run refuses `shutdown-window`.
   - `alert_application` describes an Entra app for Azure Monitor's secure webhook. **(check:
     the repository has no procedure for creating it; see
     [action groups](https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/action-groups)
     for the secure webhook setup.)**

3. Set the receipt account variable:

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

   Before committing, check `git status` lists no ledger file from A4.

5. Review and merge it. `ph-plan` runs on the PR; it may fail until the tailnet baseline exists
   (A13); read its job summary for the reason. The merge starts a push `ph-deploy` run that
   refuses `default-target-missing` as in A3: close the new alert issue.

6. Pull `main` into `<instance-dir>` before any later bootstrap command:
   `git switch main && git pull`.

Do not set `default_target` in `config/instance.tfvars.json` during this guide. With it set,
every merge that touches `config/**` or the `ph-deploy` caller starts a production deploy.

### A13. Tailnet baseline and hardening

1. Import the live baseline. Follow
   [Importing the tailnet baseline](../../templates/instance/README.md#importing-the-tailnet-baseline)
   exactly: dispatch `ph-tailnet-import`, recreate the two files on branch `sf/tailnet-import`,
   check both SHA-256 hashes, open the PR, let `ph-plan` pass, merge.

   Expected: `ph-plan` on that PR reports no resource diff and lists policy-lint findings
   without failing.

2. Write the hardening PR on a new branch. Edit `config/tailnet/policy.hujson`:
   - keep the `tagOwners` from A10;
   - add the grant `{"src": ["<tailnet-login>"], "dst": ["tag:pcpilot"], "ip": ["tcp:22", "tcp:443", "tcp:9443"]}`;
   - remove or narrow every existing grant or ACL whose `src` or `dst` is `*`, `autogroup:member`
     or `autogroup:tagged` in a way that covers `tag:pcpilot`;
   - add no grant whose source is `tag:pcpilot`;
   - add the SSH rule `{"action": "check", "src": ["<tailnet-login>"], "dst": ["tag:pcpilot"], "users": ["admin"]}`;
   - add `tests`: `<tailnet-login>` accepted to `tag:pcpilot:22`, `:443` and `:9443`;
     `tag:pcpilot` denied to every entry of `isolation_destinations`; the non-operator login
     denied, if you set one;
   - add `sshTests`: `{"src": "<tailnet-login>", "dst": ["tag:pcpilot"], "check": ["admin"]}`.

3. In the same PR, edit `config/instance.tfvars.json`: set `"mode": "hardening"`,
   `"hardening_applied": true`, and `isolation_destinations` to a sample of every other tag,
   user and `host:port` in the policy, in the form `tag:name:port`.

   **(check: the Terraform README calls `hardening_applied` "an attestation from the approved
   workflow's applied-policy receipt", but no workflow sets it. ph-deploy refuses the first
   install with `tailnet-not-hardened` unless it is `true`, and it is the first install's tailnet
   apply that applies the hardening.)**

4. Open the PR. `ph-plan` must pass policy-lint in **enforcing** mode. Fix every finding it
   lists, then merge.

5. Check `operator_login`: bootstrap passes `bootstrap.json`'s `operator_login` (your GitHub
   login) to policy-lint as the operator. **(check: if your tailnet login differs, for example
   `<operator-login>@github`, policy-lint may not recognise your grant. Report the lint output.)**

Next: [the first deploy](first-deploy.md).
