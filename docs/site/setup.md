# Setup

> **Snapshot, not current status.** This page records the repository at [`f8a6577`](https://github.com/agenticcodingops/software-factory/commit/f8a6577) on 2026-11-30. Some statements are now out of date. For example, release [v0.1.0](https://github.com/agenticcodingops/software-factory/releases/tag/v0.1.0) was published on 2026-12-06, and quotes attributed to the README come from its earlier text. For current status, see the [README status table](../../README.md#status).

There are three setups: the repository checks, the kit's container suite, and the operator bootstrap. Deployment itself is not available: "this scaffold is not deployable" ([README](../../README.md)).

Marks used below:

- **CI-proven**: the same commands ran green in a recorded GitHub Actions run.
- **Not verified**: no run or test in this repository proves the step.

These commands were not rerun on a clean machine when this page was written. Each "CI-proven" mark rests on the cited run.

## 1. Repository checks

Platform: Linux amd64 ([README, Local checks](../../README.md#local-checks)). CI uses `ubuntu-24.04` ([ci.yml](../../.github/workflows/ci.yml)).

Versions, as CI pins them:

| Tool | Version | Source |
| --- | --- | --- |
| Python | 3.11 | [ci.yml](../../.github/workflows/ci.yml) |
| Node | 24.22.3 | [ci.yml](../../.github/workflows/ci.yml) |
| Terraform | 1.17.2 | [.terraform-version](../../.terraform-version) |
| actionlint | 1.7.7 | [ci/install-tools.sh](../../ci/install-tools.sh) |
| TFLint | 0.66.0 | [ci/install-tools.sh](../../ci/install-tools.sh) |
| gitleaks | 8.30.1 | [ci/install-tools.sh](../../ci/install-tools.sh) |
| Docker Compose (standalone) | 5.8.1 | [ci/install-tools.sh](../../ci/install-tools.sh) |
| PyYAML, pytest, Hypothesis, jsonschema, ruamel.yaml, Checkov, zizmor | 6.0.3, 8.4.2, 6.177.1, 4.26.0, 0.19.1, 3.4.11, 1.16.3 | [ci/requirements.txt](../../ci/requirements.txt) |
| markdownlint-cli2, release-please, renovate | 0.24.2, 17.1.3, 45.1.0 | [package.json](../../package.json) |

`install-tools.sh` checks each download against a pinned SHA-256 ([ci/install-tools.sh](../../ci/install-tools.sh)).

Also install ShellCheck, Bats, jq, curl, unzip and Git ([README, Local checks](../../README.md#local-checks)). CI installs ShellCheck and Bats with `apt-get` ([ci.yml](../../.github/workflows/ci.yml)).

Commands, from the [README](../../README.md#local-checks):

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r ci/requirements.txt
npm ci --ignore-scripts --no-audit --no-fund
bash ci/install-tools.sh /tmp/software-factory-bin
export PATH="/tmp/software-factory-bin:$PATH"
bash ci/check.sh
```

**CI-proven.** CI runs `ci/install-tools.sh` and `bash ci/check.sh` with the versions above. Run [46358009102](https://github.com/agenticcodingops/software-factory/actions/runs/46358009102) on `main` at [`dcb7555`](https://github.com/agenticcodingops/software-factory/commit/dcb75555169cb6bdd31428b27678b09c596dc9e6), 2026-11-30, ended with "All repository checks passed."

Notes:

- The kit unit tests use `sudo` when not run as root ([ci/check.sh](../../ci/check.sh); [README](../../README.md#local-checks)).
- **Not verified:** the README states a minimum of Docker Compose v2.33.1 for the unit-test profile matrix. CI runs Compose 5.8.1, which meets that minimum ([README](../../README.md#local-checks); [ci/install-tools.sh](../../ci/install-tools.sh)). No run here tests the stated minimum of 2.33.1.
- **Not verified:** the README venv step. CI installs the Python requirements without a venv ([ci.yml](../../.github/workflows/ci.yml)).
- After regenerating the npm lock file, run `python3 ci/normalize-npm-lock.py` ([README](../../README.md#local-checks)).

## 2. Kit container suite (`kit-e2e`)

Needs root, Docker with Compose, `age`, and Python with the requirements file ([ci/kit-e2e.sh](../../ci/kit-e2e.sh); [ci.yml](../../.github/workflows/ci.yml)). CI uses Python 3.12 for this job ([ci.yml](../../.github/workflows/ci.yml)). On Ubuntu and Debian, `python3 -m venv` needs the `python3-venv` package, so the first command below installs it; the venv in section 1 needs it too.

```sh
sudo apt-get install -y age python3-venv
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r ci/requirements.txt
sudo env "PATH=$PATH" bash ci/kit-e2e.sh
```

Use a disposable host with no live `paperclip-hermes` project. The suite creates and deletes that project and its volumes ([kit README, Local verification](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).

**CI-proven.** Run [46358009199](https://github.com/agenticcodingops/software-factory/actions/runs/46358009199) on `main` at `dcb7555`, 2026-11-30, reported "8 passed in 603.09s".

**Not verified:** the venv creation and activation steps above. CI uses `actions/setup-python` without a venv ([ci.yml](../../.github/workflows/ci.yml)).

**Not verified:** the legacy `tests/e2e-backup-restore.sh` drill. The kit README says its fixture must be migrated before it can run again ([kit README](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).

## 3. Operator bootstrap

Run on the operator's Linux device with their own `az login` and `gh auth login`. Install Bash, Python 3.11+ with PyYAML, Azure CLI, GitHub CLI, Terraform at `.terraform-version`, curl and age ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md)). The README gives no versions for Azure CLI, GitHub CLI, curl or age.

- Every mode is a dry run unless `--apply` is given ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md)).
- Pass `--instance-dir` (or `SF_INSTANCE_DIR`), an absolute path outside the public checkout ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md)).
- `init` needs a verifiable GitHub Enterprise organization and refuses Free, Pro and Team ([bootstrap README, step 1](../../hosting/paperclip-hermes/bootstrap/README.md#configuration-and-modes)).
- Order: `init`, approve the probe and run `oidc-probe`, `trust`, `age-key`, then `tailscale` and `rulesets` ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md#configuration-and-modes)).

**CI-proven, offline only.** The Bats suite runs every external CLI as a fail-closed local fake. Run 46358009102 reported `1..104` for it. The README states: "These are offline implementation checks, not live approval, token exchange, restore or cloud authorization evidence" ([bootstrap README, Acceptance evidence](../../hosting/paperclip-hermes/bootstrap/README.md#acceptance-evidence)).

**Not verified:** any live bootstrap run against Azure, GitHub or Tailscale. This repository records none.

## 4. Deploying Paperclip and Hermes

**Not available.** The `ph-*` workflows are not on `main` ([issue 7](https://github.com/agenticcodingops/software-factory/issues/7)). The ADR lists the planned workflows and their gates ([ADR 0001, Workflows](../adr/0001-azure-deployment.md#workflows)).
