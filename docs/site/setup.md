# Setup

> Compared with the code on 2026-12-28, at commit [`5037355`](https://github.com/agenticcodingops/software-factory/commit/50373551), after release v0.12.0. For current status, see the [README status table](../../README.md#status).

There are four setups. Sections 1 and 2 are for people who change this repository. Sections 3 and 4 are for people who want to run Paperclip and Hermes on Azure. If you only want to install, go to the [first-install guide](../operator/first-install.md).

Marks used below:

- **CI-proven**: the same commands ran green in a recorded GitHub Actions run.
- **Not verified**: no run or test in this repository proves the step.

These commands were not rerun on a clean machine when this page was written. Each "CI-proven" mark rests on the cited run.

## 1. Repository checks

Platform: Linux amd64 ([Local checks](../ci.md#local-checks)). CI uses `ubuntu-24.04` ([ci.yml](../../.github/workflows/ci.yml)).

Versions, as CI pins them. The source file is right if this table differs:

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

Also install ShellCheck, Bats, jq, curl, unzip and Git. CI installs ShellCheck and Bats with `apt-get` ([ci.yml](../../.github/workflows/ci.yml)).

Commands, from [Local checks](../ci.md#local-checks):

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r ci/requirements.txt
npm ci --ignore-scripts --no-audit --no-fund
bash ci/install-tools.sh /tmp/software-factory-bin
export PATH="/tmp/software-factory-bin:$PATH"
bash ci/check.sh
```

When it worked, the last line is "All repository checks passed."

**CI-proven.** CI runs `ci/install-tools.sh` and `bash ci/check.sh --repository` with the versions above. Run [51684328340](https://github.com/agenticcodingops/software-factory/actions/runs/51684328340) on `main` at [`d4e2802`](https://github.com/agenticcodingops/software-factory/commit/d4e2802), 2026-12-24, ended with that line. CI runs the bootstrap's Bats tests in a second job, `Bootstrap tests`, with `bash ci/check.sh --bootstrap-tests`. Without an option, the script runs both parts.

Notes:

- The kit unit tests use `sudo` when not run as root ([ci/check.sh](../../ci/check.sh)).
- **Not verified:** the README states a minimum of Docker Compose v2.33.1 for the unit-test profile matrix. CI runs these tests with the `docker compose` of the GitHub runner, 2.38.2 on 2026-12-24 ([README](../../README.md#local-checks)). No run here tests version 2.33.1 itself. The standalone Compose 5.8.1 in the table serves only the release-notes gate and its tests ([release-notes-gate.py](../../ci/renovate/release-notes-gate.py)).
- **Not verified:** the venv step. CI installs the Python requirements without a venv ([ci.yml](../../.github/workflows/ci.yml)).
- After regenerating the npm lock file, run `python3 ci/normalize-npm-lock.py` ([Local checks](../ci.md#local-checks)).

## 2. Kit container suite (`kit-e2e`)

Needs root, Docker with Compose, `age`, and Python with the requirements file ([ci/kit-e2e.sh](../../ci/kit-e2e.sh); [ci.yml](../../.github/workflows/ci.yml)). CI uses Python 3.12 for this job. On Ubuntu and Debian, `python3 -m venv` needs the `python3-venv` package, so the first command below installs it; the venv in section 1 needs it too.

```sh
sudo apt-get install -y age python3-venv
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r ci/requirements.txt
sudo env "PATH=$PATH" bash ci/kit-e2e.sh
```

Use a disposable host with no live `paperclip-hermes` project. The suite creates and deletes that project and its volumes ([kit README, Local verification](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).

**CI-proven.** The `kit-e2e` job of run [51684328340](https://github.com/agenticcodingops/software-factory/actions/runs/51684328340) on `main` at `d4e2802`, 2026-12-24, reported "10 passed in 698.28s".

A separate workflow runs the nightly backup 30 times in a row every week ([Weekly soak run](../ci.md#weekly-soak-run)). Its first run on `main`, [51684331548](https://github.com/agenticcodingops/software-factory/actions/runs/51684331548), passed on 2026-12-24.

**Not verified:** the venv creation and activation steps above. CI uses `actions/setup-python` without a venv ([ci.yml](../../.github/workflows/ci.yml)).

**Not verified:** the legacy `tests/e2e-backup-restore.sh` drill. The kit README says its fixture must be migrated before it can run again ([kit README](../../hosting/paperclip-hermes/kit/README.md#local-verification-without-external-credentials)).

## 3. Operator bootstrap

The bootstrap connects your GitHub organization, your Azure subscriptions and your tailnet. Follow [First install, Part A](../operator/first-install.md#part-a-bootstrap), which has every command in order. This section is only a summary.

- Run it in a Linux shell, with your own `az login` and `gh auth login`. The tools and versions are in [Local tools](../operator/first-install.md#local-tools).
- Every mode is a dry run unless `--apply` is given ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md)).
- Pass `--instance-dir` (or `SF_INSTANCE_DIR`), an absolute path outside the public checkout ([bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md)).
- `init` needs a verifiable GitHub Enterprise organization and refuses Free, Pro and Team ([Accounts and permissions](../operator/first-install.md#accounts-and-permissions)).
- Order: `check`, `init`, `settings`, approve the probe and run `oidc-probe`, `trust`, `age-key`, `tailscale`, `rulesets`, then `settings --target` for the new server ([Part A](../operator/first-install.md#part-a-bootstrap)).

**CI-proven, offline only.** The Bats suite runs every external CLI as a fail-closed local fake. Run 51684328340 reported `1..194` for it. The bootstrap README names the test for each requirement ([Acceptance evidence](../../hosting/paperclip-hermes/bootstrap/README.md#acceptance-evidence)).

**Not verified:** any live bootstrap run against Azure, GitHub or Tailscale. This repository records none.

## 4. Deploying Paperclip and Hermes

Follow [First deploy](../operator/first-deploy.md) after the bootstrap. A first install is two runs of `ph-deploy`, each with its own approval. The first run stops on purpose and ends red. You then enter two secrets on the host, and the second run finishes the install.

You need a release later than v0.9.0. v0.9.0 and earlier cannot complete a first install ([Values you will use](../operator/first-install.md#values-you-will-use)).

**Not verified:** the whole deployment. The workflows are tested offline only, and nobody has installed a real host yet. Read [Limits](limits.md) first, and see [Teardown](../operator/teardown.md) for how to remove the host, and [Remove everything](../operator/remove-everything.md) for the rest.

**Next:** [CI, local checks and releases](../ci.md) · [All documentation](../README.md)
