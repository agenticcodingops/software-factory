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

- **Pin the full commit SHA**, so that a change cannot pick its own guard. The config file does come from your checkout:
  a change can lower a floor, and a reviewer sees that in the diff.
- The action needs Bash and Python 3.11 or later on the runner, and installs nothing.
- Start from a clean checkout. The guard cannot tell a new report from one that an earlier run left behind.

| Input | Content |
| --- | --- |
| `config` | Path of the config file. The default is `ci/test-suites.json`. |
| `suites` | Names of the suites to check, one on each line. Empty, the default, checks all of them. |
| `json-out` | Path for the JSON result. By default, a new file in the temporary directory of the runner. |

The output `result` is the path of the JSON result. It is also set when a suite failed, but not when the config is
wrong. Do not read an empty output as a pass.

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
| `name` | Letters, digits, spaces and `. _ / -`. Each name is used once. |
| `format` | `junit` or `tap`. |
| `reports` | Paths or globs, relative to the checkout. `**` matches folders at any depth, but no hidden ones. |
| `min_tests` | The floor, at least 1. Take it from the counts in a CI log. |
| `must_run` | Optional. Test ids. An entry also covers every test below it, such as the tests of a class. `*` stands for any text, and every other character for itself. |

A test id is `classname.name` in JUnit XML, and the description of the test in TAP. A TAP subtest is `test.subtest`.
An unknown, missing or repeated key is an error.

## When it fails

A suite fails when:

- an entry of `reports` matches no file, or a report cannot be read,
- a JUnit report has a DOCTYPE, and so also when it declares an entity,
- the tests of a TAP report do not match its plan, or the run bailed out,
- no tests ran: the message is `no tests ran`,
- fewer tests ran than `min_tests`,
- a `must_run` entry matches no test, or one of the tests that it matches was skipped, or
- a test failed, or the report counts a failure that belongs to no test.

**A skipped test did not run**, so it does not count toward the floor. These count as skipped: `SKIP` and `TODO` in TAP,
also after `not ok`, and in JUnit XML a `skipped` element or the `status` that GoogleTest gives a disabled test.

**A TAP test with subtests** is replaced by its subtests. Otherwise one `ok` could hide that all of them were skipped.
Only subtests with an indent of 4 spaces are read, as TAP 14 asks. For a runner that writes them in another way, use
JUnit XML.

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
