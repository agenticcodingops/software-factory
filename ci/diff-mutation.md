# Diff mutation gate

Mutation testing changes code in many small ways and runs the tests against each change. A change that no test notices is
a survivor: the tests do not check that code. This gate does it on a pull request, only for the code that the pull request
changes in risk tiers T2 and T3, and compares the score with the floor of the tier. It is item d, `diff-mutation`, of
[ADR 0002](../docs/adr/0002-change-risk-tiers.md).

It supports Python, with mutmut. JavaScript and TypeScript (StrykerJS) and C# (Stryker.NET) have no adapter yet, so a
changed T2 or T3 file in those languages fails. The weekly [guard mutation run](guard-mutation.md) of this repository is separate.

## Call it

The repository needs a [risk map](../risk-map/README.md) on its base branch first.

```yaml
name: Diff mutation
on: pull_request
permissions: {}
jobs:
  diff-mutation:
    permissions:
      contents: read
    uses: agenticcodingops/software-factory/.github/workflows/sf-diff-mutation.yml@<40-character SHA> # vX.Y.Z
```

- **Pin the full commit SHA.** The workflow checks out the gate's code at that same commit, never the caller's copy.
- **Call it on `pull_request`.** It runs the tests of the change. It refuses `pull_request_target` and `workflow_run`. It
  needs no secret and only `contents: read`; pass it nothing more.
- The job always ends with a result. `not_applicable` succeeds, and the job summary says why.
- To make it part of one required status, put the job in `needs` and `expected` of [sf-required](../gates/required/README.md).

| Input | Content |
| --- | --- |
| `config` | Config file. Default `ci/diff-mutation.toml` |
| `risk-map` | Risk map. Default `risk-map.json` |
| `base-sha`, `head-sha` | Full commit SHAs. The defaults come from the `pull_request` event; any other event must give both |
| `seed` | Seed of the sample. Default: the head SHA |
| `python-version` | Python that runs the tests |
| `timeout-minutes` | Limit for the job, a whole number of at least 10. Default 45. The gate stops its tools 5 minutes earlier, so that a hang still gives a result |
| `artifact-name` | Name of the artifact. Default `diff-mutation-result`. Set it when one run calls the workflow twice |
| `self-test` | Only for the self-test in this repository. The workflow refuses it anywhere else |

The outputs are `verdict` (`pass`, `fail` or `not_applicable`), `score`, and `result-path`, the name of the JSON file in the artifact.

## Config file

Everything is optional except `version`. A repository without the file gets the values of ADR 0002.

```toml
version = 1
max_mutants = 300                 # above this number, the gate runs a sample; at least 100
max_timeout_share = 0.20          # timeouts, as a share of the detected mutants; at most 0.20
test_files = ["tests/**"]         # changed files that are tests, so there is nothing to mutate

[floors]                          # percent; at least 70 and 85
T2 = 70
T3 = 85

[[exclude]]
paths = ["src/legacy/**/*.cs"]
reason = "No mutation tool for C# yet. The contract tests cover this folder."

[python]
requirements = ["requirements-dev.txt"]   # installed with pip, next to the pinned mutmut and pytest
tests = ["tests/unit"]                    # what pytest runs; default: what pytest finds
pytest_args = ["-p", "no:randomly"]

[accepted_survivors]
"shop.price.x_refund__mutmut_1#c8467931" = "For an amount of 0, both conditions give 0."
```

- **The policy comes from the base commit:** `max_mutants`, `max_timeout_share`, `test_files`, `floors` and `exclude`, as well as the
  risk map. A change to them counts only for later pull requests, so a change cannot relax its own check.
- **The rest comes from the head commit:** `python` and `accepted_survivors`. Review them like code. The report marks each accepted
  survivor that the change added.
- A value below the limits of ADR 0002, an unknown key or a wrong type fails the gate. It is never replaced by a default.
- Globs work as in the [risk map](../risk-map/README.md#globs).
- Prefer an exclusion of `diff-mutation` in the risk map over `exclude` here: other checks also read the risk map. Neither counts
  for a path that no rule of the risk map matches.

## What is mutated

The change is everything between the commit where the branch left its base and the head commit. The risk-map checker gives each path its
tier. For each changed T2 or T3 file, the first row that fits decides:

| Case | Result |
| --- | --- |
| The risk map excludes the path from `diff-mutation` | Not mutated |
| Deleted file | Not mutated |
| `test_files` matches | Not mutated |
| `exclude` matches | Not mutated |
| Symbolic link or submodule | Fail |
| Dependency file of the risk map, and only versions and digests changed | Not mutated |
| No adapter for the language | Fail |
| The file cannot be parsed | Fail |
| Only comments, docstrings or layout changed, or whole functions and classes were removed | Not mutated |
| Anything else | Mutated |

A changed comment that steers a tool, such as `# noqa` or `# type: ignore`, counts as a change of code.

If every path is "not mutated", the verdict is `not_applicable`, and the result names the case and the reason for each path.
If changed code gives **no mutants at all** in a file, the gate fails. When only part of the changed code of a file gets mutants, the
report lists the rest under "Changed code that got no mutants". Read that list: the score says nothing about that code.

## Counts and score

| Count | Meaning |
| --- | --- |
| `killed` | A test failed, so the tests notice the change |
| `timeout` | The tests did not end. This counts as detected, but a hang can also have another cause, so it is limited |
| `survived` | All tests passed |
| `no_coverage` | No test runs this code. Counts as a survivor |
| `compile_error`, `runtime_error` | The mutant could not be built, or something other than a test ended the run. Not in the score |
| `ignored` | The tool left the mutant out. Counts as not detected |
| `accepted_equivalent` | A survivor on the reviewed list. Not in the score |

```text
score        = (killed + timeout) / (total - accepted_equivalent - compile_error - runtime_error)
strict score =  killed            / (total - accepted_equivalent - compile_error - runtime_error)
```

The gate fails when one of these is true. T2 and T3 files are judged apart, each with its own floor.

- The score is below the floor: 70% for T2, 85% for T3. Shown scores are rounded down.
- At T3, a mutant survived and is not on the list.
- Timeouts are more than `max_timeout_share` of the detected mutants.
- More than 20% of the mutants failed to build or run. ADR 0002 does not name this limit. Without it, a run in which nearly every
  mutant crashed could pass on the few that did not.
- No mutant is left to score.
- An entry of `accepted_survivors` that the change touches is stale.
- The gate, git, the risk-map checker, pip, mutmut or the unchanged tests failed, or the time limit passed.

**A high score is not proof of good tests.** Always read it with its level: `exhaustive` means every mutant of the changed functions
ran, `sampled` means N of M ran. The sample depends only on the seed and the mutants, so the same head commit gives the same sample. It
holds at least one mutant of each file.

## Accepted survivors

Some mutants do not change what the code does, so no test can detect them. Copy the key from the report, and give the reason on one
line. The key is the mutmut name and a digest of the mutation:

```text
shop.price.x_refund__mutmut_1#c8467931
```

- The key stays the same when lines move. It changes when the function gets mutants before this one, or when the mutated line changes.
- The digest is there because the number alone is not safe: after an edit, the same number can name another mutant, and the old reason
  would cover it.
- Only a survivor can be accepted. Code that no test runs cannot.
- An entry is checked when the change touches its function, or removes its function or file. It is stale when no mutant has
  that key, or when the mutant no longer survives. Entries for other code are ignored, and so are mutants that the sample left out.

## Result file

`diff-mutation-result.json` has `schema_version` 1. A change that breaks readers gets a new number.

| Key | Content |
| --- | --- |
| `verdict`, `reason`, `problems` | The verdict, one line for a reader, and every reason to fail |
| `head_sha`, `base_sha`, `merge_base_sha` | The commits |
| `effective_tier` | The tier of the whole change, from the risk map |
| `tier`, `floor`, `score`, `strict_score` | The highest tier with mutants, and its numbers |
| `tiers` | The floor, scores and counts of each tier |
| `counts`, `files[]` | The counts with `total`, for the change and for each file |
| `level`, `mutants_run`, `mutants_planned`, `seed` | `exhaustive` or `sampled`, N, M and the seed |
| `selection`, `tool_versions` | What the tool can select (`function-scoped` for mutmut), and the versions |
| `survivors[]` | `key`, `path`, `line`, `mutator`, `tier` and `outcome` |
| `accepted[]` | `key`, `reason`, and `new` when this change added the entry |
| `not_mutated[]`, `skipped[]` | Changed code without mutants, and changed paths that were not mutated, with the case and reason |

## Limits

- **mutmut works for each function.** One changed line selects every mutant of its function, so old gaps in that function count too.
- **mutmut changes only functions and methods at the top level of a module.** It changes no constant, no class attribute, no nested class
  and no function with a decorator other than `staticmethod` or `classmethod`. A change to only such code fails, because nothing
  checked it. Exclude the path if that is acceptable.
- **`# pragma: no mutate` has no effect here,** and neither have the mutmut settings of the repository. Use `accepted_survivors`.
- **Tests must call the code in process,** and import it by its path from the repository root, `src/` or `source/`. The gate copies the
  files of the head commit to a folder without `.git`, so a test that needs the git history fails.
- **The tests of the change run in the same job as the gate.** The gate runs as one process that has its own code in memory before
  anything of the change runs, and it hides the files of the job from the tests. A hostile test can still forge its own mutation
  results, because mutmut runs the tests inside its own process. The gate shows weak tests. It is no protection against an attacker.

## Run it locally

```sh
python3 -m venv /tmp/mutmut && /tmp/mutmut/bin/pip install -r ci/requirements-mutation.txt
python3 -I ci/diff-mutation.py --repo <repository> --base origin/main --head HEAD --tool-env /tmp/mutmut --output-dir /tmp/result
```

It needs Python 3.11 or later and reads commits, not the working tree. Without `--tool-env`, it makes a new environment and installs the
requirements itself.

## Tests and maintenance

- `python3 -m unittest discover -s ci/tests -v -k diff_mutation` runs the unit tests. They use recorded mutmut output.
- [sf-diff-mutation-selftest.yml](../.github/workflows/sf-diff-mutation-selftest.yml) calls the reusable workflow with the real tool, on
  planted changes from [ci/tests/fixtures/diff-mutation](tests/fixtures/diff-mutation/scenarios.json): among others a strong test
  that must pass and a weak one that must fail. It runs on pull requests that touch the gate, weekly and by hand.
- **To add a language,** write an adapter for the interface in [adapters.py](diff_mutation/adapters.py), add it to `ADAPTERS` in
  `cli.py`, and add a strong and a weak scenario.
- **To update mutmut,** change `requirements-mutation.txt`, compare the statuses in `mutmut_adapter.py` with mutmut's `stats.py`, and record
  `ci/tests/fixtures/diff-mutation-mutmut.json` again. `mutmut_plan.py` uses a function that is not part of mutmut's documented commands.
