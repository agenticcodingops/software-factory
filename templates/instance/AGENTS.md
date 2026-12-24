# Instructions for AI agents

This repository is a private instance of
[software-factory](https://github.com/agenticcodingops/software-factory). It holds the settings, the
tailnet policy and thin workflow callers of one deployment. The code is in the public repository.

This file is guidance: it enforces nothing. Enforcement lives in CODEOWNERS, in the rulesets and in the
required reviewers of the GitHub environments. If one of them refuses your change, stop and tell the
operator. Do not look for a way around it.

## Files

| Path | What it is | Who changes it |
| --- | --- | --- |
| `config/instance.tfvars.json` | Settings of the instance | The operator or you, through a pull request; bootstrap |
| `config/host-<target>.tfvars.json` | Terraform inputs of one host | The operator or you, through a pull request |
| `config/tailnet/` | The tailnet policy and its identities | Only when the operator asks |
| `bootstrap.json`, `config/targets/`, `config/receipts/` | Records and evidence | Bootstrap, or a workflow that prints the exact content. Never write them from memory |
| `.github/workflows/ph-*.yml` | Callers, each pinned to one release | Renovate and the deploy handoff. Edit a `uses:` line by hand only when the operator asks |
| `schemas/`, `.vscode/settings.json` | JSON Schemas of the files above, for editors | Copied from the release |

## Before you propose a change

1. Check the file against its schema in `schemas/`. An editor such as VS Code does this while you type.
   A schema checks only the form of each value.
2. Open a pull request. `ph-plan` runs on every change to `config/` or `.github/`. It is the real check:
   read its job summary and correct what it reports.
3. Say in the pull request which target it changes. Merging a change to `config/` (except
   `config/receipts/`) starts a `ph-deploy` run.

## Limits

- Do not merge, dispatch a workflow or approve a deployment unless the operator asks you to.
- Never run `sf-bootstrap.sh`. Only the operator runs it, with their own logins.
- Put no secret in a file, an issue, a pull request or a workflow input.
- Copy nothing from this repository into a public one. Its names, IDs and logins are private.

## Public documentation

The links show the newest version. Your callers name the release you run: open the page at that tag.

- [Install guide](https://github.com/agenticcodingops/software-factory/blob/main/docs/operator/first-install.md):
  every setting and what it means.
- [Instance template](https://github.com/agenticcodingops/software-factory/blob/main/templates/instance/README.md):
  the callers, their triggers and upgrades.
- [Workflow contracts](https://github.com/agenticcodingops/software-factory/blob/main/hosting/paperclip-hermes/tools/README.md):
  what each workflow reads, refuses and writes.
- [Bootstrap](https://github.com/agenticcodingops/software-factory/blob/main/hosting/paperclip-hermes/bootstrap/README.md):
  what only the operator runs.
- [Design](https://github.com/agenticcodingops/software-factory/blob/main/docs/adr/0001-azure-deployment.md).
