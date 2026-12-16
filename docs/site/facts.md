# Site facts sheet

Each row is one plain-English claim. The source is a committed file that states it. UNKNOWN means the repository does not support publishing the claim.

| id | claim | source file path | line or heading |
| --- | --- | --- | --- |
| status | version.txt is 0.7.1, the changelog's latest release is 0.7.1 on 2026-12-15, and the README status table describes this tree, including commits after that release. | `README.md` | `## Status` |
| install | On Linux amd64, after the documented tools are installed, a newcomer runs `bash ci/check.sh`. The commands that prepare that run are in the CI page. | `docs/ci.md` | `## Local checks` |
| kit | The repository contains a hardened Docker Compose kit for one Ubuntu host: Paperclip, PostgreSQL, Hermes, Caddy and an isolated tool sandbox. Its status label is Implemented. | `README.md` | `## Status` |
| ci | CI runs the kit's unit tests and the repository checks through `bash ci/check.sh` on every push and pull request. Its status label is Implemented. | `README.md` | `## Status` |
| kit-e2e | `kit-e2e` runs a container upgrade rollback and a cross-version restore. Its status label is Implemented. | `README.md` | `## Status` |
| azure | Terraform modules and the trust, host and tailnet stacks are in the repository and are tested only offline. The README labels them Pilot and says this repository contains no evidence of a live Azure deployment. | `README.md` | opening paragraphs; `## Status` |
| pins | The kit README records image index digests for Paperclip, Hermes, PostgreSQL and Caddy. CI requires exact version pins for root providers and registry modules, and a full commit for Git modules. | `hosting/paperclip-hermes/kit/README.md`; `docs/ci.md` | `## Connections and image pins`; exact version pins |
| mock-plans | Azure code is tested with mock providers. `check-mock-plans.py` inspects verbose Terraform test JSON for secret resources and network and storage invariants. | `hosting/paperclip-hermes/tools/check-mock-plans.py` | module docstring |
| approve | `ph-deploy`'s deploy job sets `environment: production`. ADR 0001 proposes that an operator approve a production deployment in that environment. This repository has not run that approval against a live subscription. | `.github/workflows/ph-deploy.yml`; `docs/adr/0001-azure-deployment.md` | `environment: production`; `## Decisions` |
| diagram | The current diagram groups the Compose kit, CI including its mock plans, the separate kit-e2e workflow, the offline Azure stacks, and the proposed production approval. Its arrows are stage groups, not job dependencies. | `docs/site/how-it-works.md` | `## Current flow` |
| unknown-alpha | UNKNOWN: the repository does not say "Alpha testing in progress" or "not ready for beta". The status table uses Implemented, Pilot, Proposed and Not started. | `README.md` | `## Status` |
| unknown-live-azure | UNKNOWN: no file in this repository records a live Azure apply, a passing production approval, or a measured pilot outcome. | `README.md` | opening paragraphs |
