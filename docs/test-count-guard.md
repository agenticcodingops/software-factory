# Test count guard

A test suite can pass without testing anything: it found no tests, it lost some of them, or it skipped the ones that
matter. The guard reads the reports that your test runners write, and fails when that happens. It is
[ci/count_tests.py](../ci/count_tests.py), the script that checks
[the suites of this repository](ci.md#test-counts), with a config file of your own.

## Use it in a workflow

Let each test runner write a report. Then call the action, also when a test step failed, so that the counts are shown:

```yaml
unit:
  runs-on: ubuntu-24.04
  permissions:
    contents: read
  steps:
    - uses: actions/checkout@<40-character SHA> # vX.Y.Z
      with:
        persist-credentials: false
    - run: python3 -m pytest --junitxml=reports/pytest.xml
    - run: bats --tap tests > reports/bats.tap
    - id: counts
      if: ${{ !cancelled() }}
      uses: agenticcodingops/software-factory/.github/actions/test-count-guard@<40-character SHA> # vX.Y.Z
      with:
        config: ci/test-suites.json
```

- **Pin the full commit SHA**, so that a new version of the guard cannot reach you without a change that you review.
- **The config file of this example comes from the change itself.** So a change can lower its own floor, and only a
  reviewer stops that. [ADR 0002](adr/0002-change-risk-tiers.md#decision-1-four-tiers-computed-from-paths), rule 5, asks
  for the floors of the base commit: see [Take the floors from the base commit](#take-the-floors-from-the-base-commit).
- The action needs Bash and Python 3.11 or later on the runner, and installs nothing.
- Start from a clean checkout. The guard cannot tell a new report from one that an earlier run left behind.

| Input | Content |
| --- | --- |
| `config` | Path of the config file. The default is `ci/test-suites.json`. |
| `suites` | Names of the suites to check, one on each line. Empty, the default, checks all of them. |
| `json-out` | Path for the JSON result. By default, a new file in the temporary directory of the runner. |

The output `result` is the path of the JSON result. It is also set when a suite failed, but not when the config is
wrong. Do not read an empty output as a pass.

### Take the floors from the base commit

On a pull request, check out the base commit into a folder of its own, and pass the config file from there. Put these
steps after the test steps, so that no test runner finds the tests in that folder:

```yaml
    - uses: actions/checkout@<40-character SHA> # vX.Y.Z
      if: ${{ !cancelled() }}
      with:
        ref: ${{ github.event.pull_request.base.sha }}
        path: base
        persist-credentials: false
    - id: counts
      if: ${{ !cancelled() }}
      uses: agenticcodingops/software-factory/.github/actions/test-count-guard@<40-character SHA> # vX.Y.Z
      with:
        config: base/ci/test-suites.json
```

- The paths in `reports` still start at your own checkout, not at `base`. Do not let a glob such as `**/*.xml` match a
  file in `base`.
- `github.event.pull_request` exists only for pull request events. For a push, use the config of the checkout.
- A new floor counts only after its merge. So add the config file before the check, and lower a floor in a pull request
  that you merge before the one that removes the tests.
- The workflow itself still comes from the change, unless a ruleset requires it from a reviewed commit. Without that, a
  change can also remove these steps, and rule 5 is not fully met.

## Config file

```json
{
  "version": 1,
  "suites": [
    {
      "name": "unit",
      "format": "junit",
      "reports": ["reports/pytest.xml"],
      "min_tests": 120,
      "must_run": ["tests.test_login.RootOnlyTests"]
    },
    {"name": "shell", "format": "tap", "reports": ["reports/*.tap"], "min_tests": 14}
  ]
}
```

| Key | Content |
| --- | --- |
| `name` | Letters, digits, spaces and `. _ / -`. It starts with a letter or digit, and does not end with a space. Each name is used once. |
| `format` | `junit` or `tap`. |
| `reports` | Paths or globs, relative to the checkout. `**` matches folders at any depth, but no hidden ones. |
| `min_tests` | The floor, at least 1. Take it from the counts in a CI log. |
| `must_run` | Optional. Test ids. An entry also covers every test below it, such as the tests of a class. `*` stands for any text, and every other character for itself. |
| `repeated_tests` | Optional. `true` allows the same test id in more than one report, for example when a suite runs once on each of two systems. Every run then counts. The default is `false`. |
| `ignore_totals` | Optional, for JUnit XML. `true` allows a report whose `tests` and `skipped` totals do not match its test cases. The default is `false`. |

A test id is `classname.name` in JUnit XML, and the description of the test in TAP. A TAP subtest is `test.subtest`.
A `must_run` entry names tests by these ids.
An unknown, missing or repeated key is an error.

## When it fails

A suite fails when:

- an entry of `reports` matches no file, or a report cannot be read,
- a JUnit report has a DOCTYPE, and so also when it declares an entity,
- the tests of a TAP report do not match its plan, a test has a wrong indent, or the run bailed out,
- a `testsuite` of a JUnit report declares more `tests` or more `skipped` tests than it holds,
- a `testsuite` without nested suites holds more tests than its `tests` declares: a retried test or a todo test does
  this,
- the same test id is in two reports, for example in a copy of a report,
- no tests ran: the message is `no tests ran`,
- fewer tests ran than `min_tests`,
- a `must_run` entry matches no test, or one of the tests that it matches was skipped, or
- a test failed, or the report counts a failure that belongs to no test.

**A skipped test did not run**, so it does not count toward the floor. These count as skipped: `ok` with
`# SKIP` or `# TODO` in TAP, and in JUnit XML a `skipped` element or the `status` that GoogleTest gives a disabled test.

**In TAP, `not ok` always fails**, also with `# SKIP` or `# TODO`. The guard cannot tell such a directive from a failed
test with that text in its name, because a runner such as Bats does not escape the `#`. TAP itself lets a `TODO` test
fail, so keep such tests out of the report or use JUnit XML. For Bats, use `bats --tap` or JUnit XML: its `tap13`
formatter writes a skipped test as `not ok`.

**TAP ids are only descriptions**, so two files with a test of the same name have the same id. Give each file a suite of
its own, or set `repeated_tests`. Two paths to the same file count once.

**pytest 9 counts each passed subtest in `tests`**, but writes no `testcase` for it. Set `ignore_totals` if your tests
use `subTest` or the `subtests` fixture.

**A retried test and a todo test fill the floor without running.** pytest-rerunfailures writes one `testcase` for each
try, and jest-junit writes a `test.todo` like a passed test. Both declare fewer tests than they hold, so the suite fails.
With `ignore_totals`, the report passes, and each of these `testcase` elements counts as a test that ran. A suite that
holds other suites is not checked for this, because Node declares only the direct children of a suite. Passed subtests
of pytest 9 raise the declared total and can hide retries: keep retries out of a suite that uses subtests, or name its
tests in `must_run`.

**For `node --test`, use the TAP reporter** (`--test-reporter=tap`). Its JUnit reporter leaves out the failure of a parent
test or of a hook, so the guard would pass a failed run.

**A TAP test with subtests** is replaced by its subtests. Otherwise one `ok` could hide that all of them were skipped.
Subtests must have an indent of 4 spaces, as TAP 14 asks. A test with another indent fails the suite. For a runner that
writes them in another way, use JUnit XML.

## What the guard cannot see

The guard compares a number with a floor. It does not see lost tests while the count stays at or above `min_tests`: for
example when new tests take the place of lost ones, or when the floor is far below the real count. Raise the floor as the
suite grows, and name the tests that matter in `must_run`.

## Output

The log has one line for each suite, then a line for each reason, and the verdict:

```text
unit: 118 passed / 121 total / 3 skipped / 0 failed (floor 120)
unit: 118 tests ran, fewer than the floor of 120 in ci/test-suites.json
test-count-guard: fail, 0 of 1 suites passed
```

The job summary has a table with the same numbers.

| Exit status | Meaning |
| --- | --- |
| 0 | Every suite passed |
| 1 | A suite failed |
| 2 | Wrong usage or config, or the result could not be written. Treat it as a failure |

The JSON result is a contract: a change that breaks readers gets a new `schema`.

| Key | Content |
| --- | --- |
| `schema` | `sf-test-count/1` |
| `suites[]` | `name`, `format`, `passed`, `total`, `skipped`, `failed`, `floor` (`min_tests`), `must_run_missing` (the entries that were skipped or are missing), `verdict` and `reasons` |
| `verdict` | `pass` or `fail` |

## Run it yourself

In your repository, with a checkout of this one next to it:

```sh
python3 ../software-factory/ci/count_tests.py --config ci/test-suites.json --json-out counts.json
```

`--suite NAME` checks one suite, and can be repeated.

**Next:** the [other checks for pull requests](README.md#use-only-the-checks-for-pull-requests) · [All documentation](README.md)
