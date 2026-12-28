# Limits

> Compared with the code on 2026-12-28, at commit [`5037355`](https://github.com/agenticcodingops/software-factory/commit/50373551), after release v0.12.0. For current status, see the [README status table](../../README.md#status).

Read this page before you install. It says what this project does not do yet. If a company's data or personal data will reach the agents, read [Company data and AI providers](company-data.md) too.

## What it does not do yet

**Nothing has run on a real server.** No part of the Azure deployment has run against a real Azure subscription, a live instance repository or a tailnet ([README](../../README.md#status)). The kit is tested in containers on a CI runner. The rest is tested only offline, with fakes. [SECURITY.md](../../SECURITY.md) says that no production deployment is supported yet. Treat a first install as a pilot, with data that you can lose.

**You need a release later than v0.9.0.** v0.9.0 and earlier cannot complete a first install ([Values you will use](../operator/first-install.md#values-you-will-use)).

**These features are switched off.** Their code is in the repository, but a constant in the code keeps each one off until its live check is done ([Before a flag is turned on](../operator/before-flags.md)). The workflows stop with a named refusal instead.

| What you cannot do yet | What happens | Issue |
| --- | --- | --- |
| Restore a backup with a workflow | `ph-restore phase=restore` refuses `restore-fetch-unavailable` | [123](https://github.com/agenticcodingops/software-factory/issues/123) |
| Let the workflows manage a restored or rebuilt host again | `ph-deploy` refuses `restore-required` | [124](https://github.com/agenticcodingops/software-factory/issues/124) |
| Delete the host's tailnet device automatically | A teardown leaves the device, and [you delete it by hand](../operator/teardown.md#delete-the-tailnet-device-by-hand) | [125](https://github.com/agenticcodingops/software-factory/issues/125) |
| Move a host to another subscription | `ph-move` refuses at its first phase, before it changes anything ([Moving a target](../../hosting/paperclip-hermes/bootstrap/README.md#moving-a-target)) | [139](https://github.com/agenticcodingops/software-factory/issues/139) |
| Finish a move of the vault | The last phase, verify, refuses, because it needs the same restore step. Do not start a vault move | [123](https://github.com/agenticcodingops/software-factory/issues/123) |

What this means for you:

- **Backups are made and checked, but no workflow can restore one yet.** The kit README describes a [restore by hand](../../hosting/paperclip-hermes/kit/README.md#restore-on-a-prepared-fresh-host) on a prepared fresh host. CI tests the kit's restore commands in containers. Nobody has done it on a real host.
- **Do not park a host that you want back.** A parked host cannot be brought back into service in this release ([Park instead of destroy](../operator/teardown.md#park-instead-of-destroy)).
- **A destroy is final.** After you destroy a host that has a backup, the same target cannot be installed again in this release ([Destroy the host](../operator/teardown.md#destroy-the-host)).
- **Do not count on a backup for more than 45 days.** Azure has a rule to delete each backup 45 days after it was made, also when the host is gone and no newer backup exists ([storage.tf](../../hosting/paperclip-hermes/terraform/modules/trust/storage.tf), rule `expire-backups`). Nobody has checked yet that this rule works on protected files, and the documentation of Microsoft leaves it open. If it does not, the backups stay longer and cost a little more ([issue 248](https://github.com/agenticcodingops/software-factory/issues/248)).

Also missing:

- No workflow removes the vault. You remove it by hand, and nobody has tried the [steps](../operator/remove-everything.md) yet. Its backups are protected against deletion for 30 days, and its storage keeps costing a little until then.
- There is no SBOM. Releases after v0.9.0 have a build provenance attestation; earlier ones have none ([Verify a kit archive](../ci.md#verify-a-kit-archive)).
- No tool checks that two different bots reviewed a pull request. A numeric review count cannot do it ([rulesets README](../../hosting/paperclip-hermes/rulesets/README.md)).
- Committing the ruleset payloads changes no GitHub setting. For an instance, bootstrap `rulesets --apply` sends them ([first install, A11](../operator/first-install.md#a11-rulesets-and-the-merge-gate-rulesets)).

## Controls that remain open

These checks need a real deployment, so they are still open:

- ADR 0001 lists six kit controls as Open until passing evidence is linked: pinned image digests, no public inbound ports, containers blocked from the Azure metadata services, no VM managed identity, encrypted nightly backup with a write-only credential, and fenced restore ([ADR 0001, Context](../adr/0001-azure-deployment.md#context)). The code and its offline tests exist.
- The ADR's risk 13 keeps the first install, the handoff after an upgrade, the backup check before a stop, disk destruction and the vault move Open until acceptance evidence exists ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- The live denial test P1 has not run. It checks that a workflow which is not approved gets no access. The ADR says that offline success cannot replace it ([ADR 0001, WP6 amendment](../adr/0001-azure-deployment.md#architecture)).
- Tailscale: minting keys for an owned tag through a federated identity, creating federated identities through the API, and the read-only and settings scopes are unverified ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- Budgets: whether forecast alerts drive action groups, and whether `BillingMonth` works for the offer, are unverified ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- Paperclip image provenance and tag immutability are unconfirmed: upstream signs its `master` images, not its release images ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).

The operator guide collects the checks that a first install can settle: [Live checks](../operator/live-checks.md) and [Alert drills](../operator/alert-drills.md).

## Known constraints in the design

What you must have:

- **GitHub Enterprise.** `init` refuses Free, Pro and Team ([Accounts and permissions](../operator/first-install.md#accounts-and-permissions)). A private repository can enforce required reviewers only on that plan ([GitHub: required reviewers](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#required-reviewers)).
- **A second GitHub account for the agents**, also when you work alone ([Application accounts](../operator/first-install.md#application-accounts)).
- **A Linux shell for the bootstrap**, for example WSL ([Local tools](../operator/first-install.md#local-tools)). The repository checks also need Linux amd64 ([Local checks](../ci.md#local-checks)).

What the design does not cover:

- **One Entra tenant for a vault move.** The new vault must be in the same tenant as the old one and as every active host ([Vault migration, Run order](../../hosting/paperclip-hermes/bootstrap/README.md#run-order)). Hosts can be in at most one tenant other than the vault's ([Moving a target](../../hosting/paperclip-hermes/bootstrap/README.md#moving-a-target)).
- **By default it is not a 24/7 service.** The host stops every day: soon after it has run for `daily_run_hours` (8 in the template, 14 at most), or at `shutdown_time` if that comes first. If the normal stop is missed, `ph-ops` stops the host as a backstop: up to two hours late by day and up to eight hours late at night, plus the time the run needs, unless `shutdown_time` comes earlier. No schedule starts it again: you do that with `ph-power` ([First deploy, B6](../operator/first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step); [ops.py](../../hosting/paperclip-hermes/tools/sfwf/ops.py)).
- **A mode for 24 hours a day exists, but it is not supported yet.** The setting `always_on` has only offline tests. It has never run on a real Azure server, and its live check is open ([issue 211](https://github.com/agenticcodingops/software-factory/issues/211)). Also with this mode ([Run the server 24 hours a day](../operator/first-deploy.md#run-the-server-24-hours-a-day)):
  - the apps pause every night for the backup. Nobody has measured for how long;
  - the host stops, and stays off, when nobody approves a renewal within 30 days, or when a cost limit is reached. If a `ph-ops` run cannot read the settings from GitHub, it uses the daily stop and can stop the host too. No workflow starts it again; `ph-ops` only opens the issue `host-off`;
  - when GitHub Actions does not run, there is no check of the backups, no stop at the expiry date and no alert, and `shutdown_time` no longer protects you. Only the Azure budgets still act ([what you lose](../operator/cost.md#when-github-actions-does-not-run)).
- **Changing the size of the host has never run on a real Azure server.** One approved run can do it, since v0.11.0. The apps are away meanwhile, and nobody has measured for how long. If Azure cannot provide the new size, the run goes back to the old one. If that fails too, the host stays off until you start it. Only x64 sizes of the families Basv2, Dasv5 and Easv5 are accepted ([Change the size](../operator/first-deploy.md#change-the-size); [issue 212](https://github.com/agenticcodingops/software-factory/issues/212)).
- **The host can reboot at about 04:00 local time**, only when a security update needs it. Since v0.12.0, it skips the night while a backup, a restore or an upgrade runs. This is true for all hosts, and it has not been tested on a real server ([details](../operator/first-deploy.md#the-server-can-reboot-at-night)).
- **Docker and Tailscale update by themselves once a day**, since v0.12.0. This is offline-tested only, not on a real Azure server. A new Docker version restarts the apps, and it can be newer than the one that we tested. After a failed update nothing goes back to the old version: `ph-ops` opens an issue ([details](../operator/first-deploy.md#docker-and-tailscale-update-by-themselves)).
- **Only the same release can finish an interrupted first install** ([First deploy, B4](../operator/first-deploy.md#b4-when-the-run-stops)).
- **Six host settings stay as installed.** After the install, no workflow changes `timezone`, `shutdown_time`, `fixture_repository`, `hermes_model`, `hermes_provider` or `hermes_azure_resource` on the host ([Change a host setting later](../operator/first-deploy.md#change-a-host-setting-later)).
- **Azure OpenAI and Anthropic for Hermes have offline tests only.** Both exist since v0.11.0. No live call is recorded yet. With a GPT-6 model on Azure OpenAI, the tools of Hermes may not work ([issue 304](https://github.com/agenticcodingops/software-factory/issues/304)) ([Application accounts](../operator/first-install.md#application-accounts); [issue 225](https://github.com/agenticcodingops/software-factory/issues/225)).
- **A rollback to v0.10.1 or older works only when Hermes uses OpenAI.** With another provider, the host refuses it until you go back to OpenAI ([Change the provider of Hermes](../operator/first-deploy.md#change-the-provider-of-hermes)).
- **You renew the agents' GitHub token by hand** every 30 days, in two places ([Renew the GitHub token](../operator/first-deploy.md#renew-the-github-token)).
- **If you lose the backup key, nobody can ever read your backups.** Keep it in your password manager as the guide says ([first install, A9](../operator/first-install.md#a9-create-the-backup-key-age-key)).
- **A fork works only in part.** The merge gate, the monitor's write gate, the caller parser and the Renovate preset recognise only the original repository ([Forks](../../templates/instance/README.md#forks)).
- **Fixes to the host agent do not reach an existing VM.** The agent is fixed when the VM is created, so a fix needs a rebuild ([host bootstrap README](../../hosting/paperclip-hermes/terraform/modules/host/bootstrap/README.md#release-provenance-and-follow-ups)).

Risks that the design accepts:

- If you work alone and choose `--solo-operator`, you can merge your own pull requests without a second person ([Who approves a review](../operator/first-install.md#who-approves-a-review)).
- The stop by an Azure budget takes no backup first. You get a mail, and `ph-ops` opens an issue ([What stops the VM](../operator/cost.md#what-stops-the-vm)).
- Cost data lags 8 to 24 hours, and up to about 72. A budget alert is "a coarse guard, not a precise one" ([ADR 0001, Context](../adr/0001-azure-deployment.md#context)). The ADR's cost table is UK retail estimates, not measured bills ([ADR 0001, Cost guardrails](../adr/0001-azure-deployment.md#cost-guardrails)).
- Without the budget webhook (`budget_webhook` is `false`, since v0.12.0), no Azure budget stops the VM: you only get mails. A stop because of cost then depends on GitHub Actions alone. `always_on` is refused. The webhook is on by default, and it is the only part that needs the Entra role Application Administrator ([Install without the budget webhook](../operator/first-install.md#install-without-the-budget-webhook)).
- The Logic App that stops the VM on a budget alert can still act in the short moment after a maintenance run starts ([ADR 0001, Cost guardrails](../adr/0001-azure-deployment.md#cost-guardrails)).
- Terraform changes cannot be rolled back automatically, so destructive plans are refused before apply ([ADR 0001, decision 10](../adr/0001-azure-deployment.md#decisions)).
- The ops workflows have unattended root on each VM, limited to that host's approved release and, for at most 24 hours after an upgrade, the one before it ([ADR 0001, Risks](../adr/0001-azure-deployment.md#risks-and-open-questions)).
- Vault custody puts the long-term `age` key in runner memory during a restore. It is opt-in; the template uses operator custody ([ADR 0001, decision 8](../adr/0001-azure-deployment.md#decisions)).
- The deny-list "does not prove that a tree is free of secrets" ([SECURITY.md](../../SECURITY.md)).

## Known exposure in the kit

- Hermes binds its API (8642) and dashboard (9119) to `0.0.0.0`. Code in the SSH sandbox can reach both over plain HTTP, bypassing Caddy. The kit says to treat code in this pilot as trusted and confine it to the fixture repository ([kit README, Connections](../../hosting/paperclip-hermes/kit/README.md#connections-and-image-pins)).
- A restore does not bring back OAuth logins, the Claude sign-in, unpushed sandbox worktrees, browser profiles, host packages, tailnet enrolment or cloud resources ([kit README, What is not recovered](../../hosting/paperclip-hermes/kit/README.md#what-is-not-recovered)).
- The container test runs Paperclip, PostgreSQL and Caddy. It also starts Hermes with fake keys, next to an idle sandbox ([test_containers.py](../../hosting/paperclip-hermes/kit/e2e/test_containers.py)). It makes no call to a model and runs no Hermes command over SSH in the sandbox. Upgrade, backup and restore of an install with Hermes are covered by unit tests only ([kit README](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).
- A real host gets the newest Docker packages at install time ([bootstrap.sh](../../hosting/paperclip-hermes/kit/bootstrap.sh)). The container test installs the same packages on the day it runs ([install-host-docker.sh](../../ci/install-host-docker.sh)), so a host that is installed later can still get versions that CI has not tested.
- The legacy combined backup and restore drill cannot run until its fixture is migrated ([kit README](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).

## Open issues that matter to a user

All of these were open on 2026-12-28. The link shows the state now.

| Issue | What it means |
| --- | --- |
| [123](https://github.com/agenticcodingops/software-factory/issues/123) | Turn on the restore of a backup by workflow, after its live checks |
| [124](https://github.com/agenticcodingops/software-factory/issues/124) | Let the workflows manage a restored host again, after the operator's decision |
| [125](https://github.com/agenticcodingops/software-factory/issues/125) | Turn on the automatic delete of the tailnet device |
| [139](https://github.com/agenticcodingops/software-factory/issues/139) | What a move to another subscription still needs |
| [93](https://github.com/agenticcodingops/software-factory/issues/93) | Follow-ups for the vault move |
| [211](https://github.com/agenticcodingops/software-factory/issues/211) | The mode for 24 hours a day: what must be proven on a real server |
| [212](https://github.com/agenticcodingops/software-factory/issues/212) | Changing the size of the host: what must be proven on a real server |
| [186](https://github.com/agenticcodingops/software-factory/issues/186) | The stop by an Azure budget takes no backup. The missing mail is solved in the code |
| [187](https://github.com/agenticcodingops/software-factory/issues/187) | After the first deploy, `ph-tailnet-import` cannot repair the policy of the tailnet. [Break glass](../operator/break-glass.md) has another way, which nobody has tried on a real tailnet |
| [200](https://github.com/agenticcodingops/software-factory/issues/200) | No workflow deletes a server that another one replaced. The status `fenced` alone does not stop every start: [the restore guide](../operator/restore.md#cases-1-and-2-make-a-replacement-server) also locks the old server and rejects its waiting runs |
| [280](https://github.com/agenticcodingops/software-factory/issues/280) | Two risks that the operator of this project must accept or change: new versions of actions, Terraform and npm packages have no waiting time, and a hacked server could hide that its backups stopped |
| [283](https://github.com/agenticcodingops/software-factory/issues/283) | Install, upgrade, rollback, park and destroy must be proven on a real server |
| [284](https://github.com/agenticcodingops/software-factory/issues/284) | The restore of an old backup after a change of the backup key, and a vault move, must be proven on real Azure |
| [248](https://github.com/agenticcodingops/software-factory/issues/248) | Find out if Azure really deletes a protected backup after 45 days |
| [304](https://github.com/agenticcodingops/software-factory/issues/304) | With Azure OpenAI and a GPT-6 model, the tools of Hermes may not work |
| [177](https://github.com/agenticcodingops/software-factory/issues/177) | More checks for hosts that install from a fork |
| [10](https://github.com/agenticcodingops/software-factory/issues/10) | WP9: the rest of the documentation |
| [12](https://github.com/agenticcodingops/software-factory/issues/12) | Tracking issue. WP10 and WP12 to WP16 are tracked outside this repository |

## Licence

MIT License ([LICENSE](../../LICENSE)). [PROVENANCE.md](../../PROVENANCE.md) says where the code came from.

**Next:** [Company data and AI providers](company-data.md), or [Cost](../operator/cost.md) · [All documentation](../README.md)
