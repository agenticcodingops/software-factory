# Add required CI to a repository

This template gives your default branch one required GitHub Actions check. The check reads the result of every job in the caller.
Use a Linux, macOS or WSL terminal with Git, Python 3 and the GitHub CLI. You need write access to the repository.
The last step needs a repository administrator.

## Prepare the base branch

1. Clone your application repository and open a terminal in its root folder. Run `git remote -v` and check the repository name.
   Clone software-factory beside it. Choose a reviewed factory release that contains all three workflows listed below.
   Set `template=../software-factory/templates/consumer` in this terminal.
2. Create a branch with `git switch -c prepare-ci`. Look in `"$template/risk-maps"`.
   Choose the JSON file for your application type. For example, run `cp "$template/risk-maps/api.json" risk-map.json` for an API.
   Edit its path lists to match your files. Remove unused globs. Keep auth, deploy, migrations, apply, workflows and gate policy at T3.
   Unmatched files are T3. The [risk map guide](../../risk-map/README.md) explains how to check your map.
3. Run `mkdir -p ci` and `cp "$template/test-suites.json" ci/test-suites.json`. Fill its two placeholders from the table.
   Use the count from a good run for `min_tests`. Add one entry per suite. See the [guard guide](../../docs/test-count-guard.md).
   Use a test command that creates fresh reports and exits with an error on failure. Keep reports out of Git.
4. If you scan application code, copy the scanner release's [example scan-config.yaml](https://github.com/agenticcodingops/auto-code-scanning/blob/v3.1.7/examples/app-repo/scan-config.yaml)
   to the root of your repository. Set `languages.csharp.enabled` and `languages.typescript.enabled` for the languages you use.
   Keep `ci.sarif.category_prefix` set to `scan-`. Check that code scanning is available in your repository.
5. Append the text in [AGENTS.testing.md](AGENTS.testing.md) to your AGENTS.md. Review the [mutation configuration](../../ci/diff-mutation.md#config-file)
   if your Python tests need dependencies or a custom test folder. See the [red-green guide](../../hosting/paperclip-hermes/tools/README.md#red-then-green) for adapters and setup.
6. Run `git add -p` for edits and `git add` with each new file name. Review `git diff --cached`.
   Commit with `git commit -m "ci: prepare test policy"` and push with `git push -u origin prepare-ci`.
   On GitHub open **Pull requests → New pull request**, select your branch and merge after review.
   These files must reach the default branch first because the gates read policy from the base commit.

## Install the caller

1. Switch back to your default branch, run `git pull --ff-only` and create a branch with `git switch -c add-consumer-ci`.
   Run `mkdir -p .github/workflows`.
2. Pick a scanner profile. Use `iac` for Terraform, `app` for C# or TypeScript/JavaScript, `both` for both, and `none` otherwise.
   Only choose an IaC profile for a repository with Terraform. The selector removes unused jobs from the caller and the required list.
   For example, run `python3 "$template/select_scanners.py" app > .github/workflows/sf-ci.yml`.
   The two scanners run in sequence in the combined profile because they share an upstream concurrency group.
3. Open the generated file in your editor. Replace every token in double braces from the table below.
   Keep GitHub expressions that start with a dollar sign. Use single-line values. For a longer test command, call a script in your repository.
4. Commit and push as in the previous section. Open a pull request. Under **Checks**, open the run for its head.
   Verify that the test counts match your suite and the last check is named `sf-required / sf-required`.
   Merge the caller once its checks pass.
5. Give the administrator [ruleset.json](ruleset.json). In the application repository on GitHub, open **Settings → Rules → Rulesets → New ruleset → Import a ruleset**.
   Select the JSON file, check the default branch and status name, then save the active rule.
   Open the rule again and check that it requires only the observed status from GitHub Actions.

### Placeholders

| Token | Replacement |
| --- | --- |
| `{{DEFAULT_BRANCH}}` | Default branch name from the repository's Code tab. |
| `{{SF_RELEASE_SHA}}` | Full 40-character commit SHA for the chosen software-factory release. |
| `{{SF_RELEASE_VERSION}}` | Its version tag. |
| `{{ACS_RELEASE_SHA}}` | Full commit SHA for the reviewed auto-code-scanning release. |
| `{{ACS_RELEASE_VERSION}}` | Its version tag. The scanner interfaces here are from v3.1.7. |
| `{{CHECKOUT_SHA}}` | Full commit SHA of the reviewed actions/checkout release. |
| `{{CHECKOUT_VERSION}}` | Its version tag. |
| `{{TEST_COMMAND}}` | Shell command that installs test dependencies and writes the test report. |
| `{{REPORT_PATH}}` | Report path relative to the application root, such as reports/unit.xml. |
| `{{REPORT_FORMAT}}` | junit or tap. |
| `{{CLOUD_PROVIDER}}` | aws, azure or gcp for an IaC profile. |
| `{{TERRAFORM_DIRECTORY}}` | Terraform folder relative to the repository root. |

To find a release commit in a clone of its repository, fetch the tags and run `git rev-parse 'TAG^{commit}'` with the chosen tag.
For a bump, review the release changes, replace every occurrence of the old SHA and its version comment in one pull request, then check that run.

## What the checks require

The risk job compares commits with the pinned factory script. The test job runs the pinned count guard on the consumer's reports.
Both use separate factory and consumer folders. The mutation and red-green workflows read the base map and decide inside their jobs whether evidence is due.
They publish a reason below T2. Red-green judges pull requests. Mutation currently supports Python.
Unsupported code needs a reviewed path-specific exception or a supported adapter.
The aggregate calls `sf-required.yml` with the expected IDs and the actual job results. An unexpected skip fails.

Each job reads repository contents. Scanner jobs also read Actions run metadata and write security events to upload SARIF.
The IaC scanner additionally writes pull request comments. The app scanner makes no such request in its jobs at v3.1.7.
Fork tokens can have fewer rights. Check the scanner result before enabling the rule.

The ruleset blocks deletion and force pushes, requires resolved conversations and allows squash merges only.
Strict checks require an up-to-date branch. Nobody can bypass the rule.
Unlike the factory's public repository payload, it asks for zero approvals and no code-owner review so that one operator can adopt it.
Review coverage for T2 and T3 is separate evidence. Review edits to the caller itself because a pull request can change its own jobs.

## Planned

The gate-result contract (issue 74) will define a shared result per head SHA.
