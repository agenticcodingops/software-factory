# Add required CI to a repository

This template gives your default branch one required GitHub Actions check. The check reads the result of every job in the caller.
Use a Linux, macOS or WSL terminal with Git, Python 3 and the GitHub CLI. You need write access to the repository.
Branch rulesets need a public repository or GitHub Pro, Team or Enterprise. An administrator applies the rule in the last step.

## Prepare the base branch

1. Clone your application repository and open a terminal in its root folder. Run `git remote -v` and check the repository name.
   Clone software-factory beside it. Choose a reviewed gate release with sf-required, sf-red-green and sf-diff-mutation.
   Set `template=../software-factory/templates/consumer` in this terminal.
2. Create a branch with `git switch -c prepare-ci`. Look in `"$template/risk-maps"`.
   Choose the JSON file for your application type. For example, run `cp "$template/risk-maps/api.json" risk-map.json` for an API.
   Match the paths to your layout. Keep the T3 rules for trust, deployment and policy. Add the matching names and capital letters used by your project.
   Add a rule for each uncovered file. A path with no rule is T3 and cannot use an exclusion.
   A T2 or T3 file that is not Python, shell, JavaScript or TypeScript also needs an entry in `exclusions`, or each change to it is red. The map has entries
   for the usual languages, settings and images. For these files only the test count and the review protect a change.
   If Bats or pytest tests cover a program in one of these languages, move its paths to the entry that excludes only `diff-mutation`.
   The map also excludes JavaScript and TypeScript, because most projects use Jest or Vitest, which the mutation check does not support. If your tests run with
   `node --test` on Node 24, change the entry of those paths so that it excludes only `red-green`. When these tests need packages, also add
   `javascript-setup: npm ci --ignore-scripts` under `with:` of the `diff-mutation` job after you install the caller.
3. For a repository with tests, run `mkdir -p ci` and create `ci/test.sh` now. Have it install test dependencies, run the suite and write a fresh JUnit or TAP report.
   It must return an error if the suite fails. Run `bash ci/test.sh` locally and keep reports out of Git.
   Copy `"$template/test-suites.json"` to `ci/test-suites.json`. Fill in the report format and path.
   Set `min_tests` to the count from a good run. Add one entry per suite. See the [guard guide](../../docs/test-count-guard.md).
   Skip this step only for a process or docs repository with no code to test.
4. If you scan application code, copy the scanner release's [example scan-config.yaml](https://github.com/agenticcodingops/auto-code-scanning/blob/v3.1.7/examples/app-repo/scan-config.yaml)
   to the root of your repository. Set `languages.csharp.enabled` and `languages.typescript.enabled` for the languages you use.
   Keep `ci.sarif.category_prefix` set to `scan-`.
5. Append the text in [AGENTS.testing.md](AGENTS.testing.md) to your AGENTS.md. Review the [mutation configuration](../../ci/diff-mutation.md#config-file)
   if your Python tests need dependencies or a custom test folder. If your code is in `src/`, set `pythonpath = ["src"]` under
   `[tool.pytest.ini_options]` in `pyproject.toml`, and import without `src.`: the mutation tool refuses module names that start with it. See the [red-green guide](../../hosting/paperclip-hermes/tools/README.md#red-then-green) for adapters and setup.
6. Run `git add -p` for edits and `git add` with each new file name. Review `git diff --cached`.
   Commit with `git commit -m "ci: prepare test policy"` and push with `git push -u origin prepare-ci`.
   On GitHub open **Pull requests → New pull request**, select your branch and merge after review.
   These files must reach the default branch first because the gates read policy from the base commit.

## Install the caller

1. Switch back to your default branch, run `git pull --ff-only` and create a branch with `git switch -c add-consumer-ci`.
   Run `mkdir -p .github/workflows`.
2. Choose `iac` for Terraform, `app` for C# or TypeScript/JavaScript, `both` for both, or `none` for other code.
   For a text-only repository with the `process-docs` map, pick `process-docs`. It omits the tests and scanners.
   Switch to a code profile and add test policy before adding scripts. Keep `process/` for text.
   Run the selector, for example `python3 "$template/select_scanners.py" app > .github/workflows/sf-ci.yml`.
   Check code scanning access for both scanners. If it is unavailable, add `upload-sarif: false` under `with` in each selected scanner job.
   For IaC, `allow-sarif-upload-errors: true` also lets optional delivery fail while keeping the scan required.
3. Fill the tokens from the table. Keep GitHub expressions that start with a dollar sign.
   Use `bash ci/test.sh` for the test command. Red-green uses pytest for `test_*.py` and `*_test.py`, including unittest classes.
   It uses Bats for `*.bats`. Change `adapters` for other names or layouts. In `setup`, install any missing runners and test dependencies on both sides.
   Keep the project itself out of setup so the base run imports base code.
4. Stage the caller. From your repository root run:

   ```sh
   python3 ../software-factory/risk-map/risk_map.py --check-map --require-full-cover
   ```

   Stage new files first so Git lists them. Fix every `NO RULE` line. Read `rule N` as the Nth entry in `rules`, counting from 1.
   Remove only unused T0 to T2 globs and their unused entries in `exclusions` or `dependency_files`. Remove empty entries.
   Keep T3 globs and the exclusions for those paths, even when they match nothing yet.
   Exit 0 means full cover and no dead globs. Exit 1 is expected for retained unused globs.
   Proceed only if all tracked files have a rule and every remaining diagnostic names an intentionally retained glob.
   Merge policy edits separately on the base branch first.
5. Commit and open the caller pull request. Verify the counts (if the profile has tests) and `sf-required / sf-required` on its head. Merge when green.
   Before applying the ruleset, open a trial pull request with a real behaviour change and a matching test.
   Check the counts, tier, both evidence verdicts and green aggregate on that head. A text-only repository uses a real text edit.
6. Give the administrator [ruleset.json](ruleset.json). In the application repository on GitHub, open **Settings → Rules → Rulesets → New ruleset → Import a ruleset**.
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

The risk and count jobs run pinned factory scripts. Red-green and mutation use the base map. Their summaries explain inapplicable changes.
The aggregate compares the job results with the expected IDs. An unexpected skip fails.

Each job reads repository contents. Both scanners read Actions metadata and write security events for SARIF.
IaC also needs pull request write access for comments. Fork pull requests still get a scan, with no IaC comment.
Fork token permissions can restrict uploads. When both scanners are selected they run in sequence because they share a concurrency group.

The ruleset blocks deletion and force pushes, requires resolved conversations and allows squash merges only.
Strict checks require an up-to-date branch. Nobody can bypass the rule.
Unlike the factory's public repository payload, it asks for zero approvals and no code-owner review so that one operator can adopt it.
Review coverage for T2 and T3 is separate evidence. Review edits to the caller itself because a pull request can change its own jobs.

## When red-green or mutation is red

- No test changed: add a test that fails on the base and passes on the head.
- Only a comment or a docstring changed: no test can prove it. Put it in a pull request that also has a proving test.
- Code was only moved or renamed: set `refactor_allowed` on its rule in the base map first. Start the title with `refactor:` and a space,
  and change a test that passes on both sides. See the [red-green guide](../../hosting/paperclip-hermes/tools/README.md#red-then-green).
- Mutation says `failed to collect stats`: check the `pythonpath` advice in "Prepare the base branch".
- No runner found the test: check its file name, adapter and setup.
- No adapter supports the language: run its native suite and check the map's extension rules.
- A dependency changed: check its rule, its entry in `dependency_files` and its exclusion. Quote the affected suite counts.
- A file has no rule: classify it. An exclusion works only for a matched path and must be on the default branch first.

## Not included

The template does not write a [gate result](../../docs/gate-result.md). Only the CI of this repository writes that file today.
