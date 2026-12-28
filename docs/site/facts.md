# Site facts sheet

> **This page is not a guide.** It is for people who write about this project: each claim has the file that supports it. If you want to use the product,
> begin with the [README](../../README.md). Compared with the files on 2026-12-28. For current status, see the [README status table](../../README.md#status).

Each row is one plain-English claim. The source is a committed file that states it. UNKNOWN means the repository does not support publishing the claim.

| id | claim | source file path | line or heading |
| --- | --- | --- | --- |
| status | The README status table describes the tree that it is in, including commits after the last release. The version of the last release is in `version.txt`, and its date is in the changelog. | `README.md`; `version.txt`; `CHANGELOG.md` | `## Status` |
| install | On Linux amd64, after the documented tools are installed, a newcomer runs `bash ci/check.sh`. The commands that prepare that run are in the CI page. This checks the repository. To install a host on Azure is a different task, with its own guide. | `docs/ci.md`; `docs/operator/first-install.md` | `## Local checks`; `## Prerequisites` |
| kit | The repository contains a hardened Docker Compose kit for one Ubuntu host: Paperclip, PostgreSQL, Hermes, Caddy and an isolated tool sandbox. Its status label is Implemented. | `README.md` | `## Status` |
| ci | CI runs the kit's unit tests and the repository checks through `bash ci/check.sh` on every push to `main` and every pull request. Its status label is Implemented. | `README.md`; `.github/workflows/ci.yml` | `## Status` |
| kit-e2e | `kit-e2e` runs a container upgrade rollback and a cross-version restore. Its status label is Implemented. | `README.md` | `## Status` |
| azure | Terraform modules and the trust, host and tailnet stacks are in the repository and are tested only offline. The README labels them Pilot and says this repository contains no evidence of a live Azure deployment. | `README.md` | opening paragraphs; `## Status` |
| pins | The kit README records image index digests for Paperclip, Hermes, PostgreSQL and Caddy. CI requires exact version pins for root providers and registry modules, and a full commit for Git modules. | `hosting/paperclip-hermes/kit/README.md`; `docs/ci.md` | `## Connections and image pins`; exact version pins |
| mock-plans | Azure code is tested with mock providers. `check-mock-plans.py` inspects verbose Terraform test JSON for secret resources and network and storage invariants. | `hosting/paperclip-hermes/tools/check-mock-plans.py` | module docstring |
| approve | `ph-deploy`'s deploy job sets `environment: production`, and the bootstrap sets required reviewers on that environment. ADR 0001 says that an operator approves each production deployment there. This repository has not run that approval against a live subscription. | `.github/workflows/ph-deploy.yml`; `docs/operator/first-install.md`; `docs/adr/0001-azure-deployment.md` | `environment: production`; `## Who approves a review`; `## Decisions` |
| diagram | The current diagram groups the Compose kit, CI including its mock plans, the separate kit-e2e job, the release, the Azure stacks that are tested only offline, and the production approval. Its arrows are stage groups, not job dependencies. | `docs/site/how-it-works.md` | `## Current flow` |
| unknown-alpha | UNKNOWN: the repository does not say "Alpha testing in progress" or "not ready for beta". The status table uses Implemented, Pilot, Proposed and Not started. | `README.md` | `## Status` |
| unknown-live-azure | UNKNOWN: no file in this repository records a live Azure apply, a passing production approval, or a measured pilot outcome. | `README.md` | opening paragraphs |

[All documentation](../README.md)
