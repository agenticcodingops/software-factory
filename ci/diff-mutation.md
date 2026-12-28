# Measure the tests of a change

A test can run a line of code and still not notice when that line is wrong. For example, your code says `if total > 100:`, and somebody
changes it to `if total >= 100:`. If all tests still pass, no test checks an order of exactly 100.

This check looks for such gaps in a pull request. It makes many small changes of this kind, called mutants, in the code that the pull request changes, and runs the
tests against each one. A mutant that no test notices is a survivor. The share of the mutants that the tests notice is the score. The check fails when
the score is too low.

It looks only at code in risk tiers T2 and T3, and each tier has its own floor. It is item d, `diff-mutation`, of
[ADR 0002](../docs/adr/0002-change-risk-tiers.md). It is separate from the weekly [guard mutation run](guard-mutation.md) of this repository.

## What you need

- A GitHub repository with code in one of these languages:

  | Language | Tests | Tool |
  | --- | --- | --- |
  | Python | run with pytest | mutmut |
  | JavaScript or TypeScript that Node 24 can run without a build | run with `node --test` | StrykerJS. Read [JavaScript and TypeScript](#javascript-and-typescript) first |

  If you have both, call the check [once for each](#python-and-javascript-in-one-repository). There is no adapter for C#, so a changed T2 or T3
  C# file fails.
- A [risk map](../risk-map/README.md) on the base branch of that repository.

## Call it

1. Add this workflow. Take the SHA and the tag of the release that you use:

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

2. Open a pull request that changes code. The job runs the tests many times, so it can take long: it stops after 45 minutes if you do not change
   `timeout-minutes`.
3. Read the job summary. It has the verdict, the score, the survivors, and the changed code that no mutant checks:

   | Verdict | Meaning | What to do |
   | --- | --- | --- |
   | `pass` | The score is high enough, and nothing else failed | Read the listed code: the score says nothing about it |
   | `fail` | The score is too low, or another rule of [Counts and score](#counts-and-score) failed | Write a test that notices the survivor. If no test can, see [Accepted survivors](#accepted-survivors) |
   | `not_applicable` | The change has no code that this check judges. The job succeeds | Nothing. The summary says why |

Keep these rules:

- Pin the full commit SHA. The workflow checks out the gate's code at that same commit, never the caller's copy.
- Call it on `pull_request`. It runs the tests of the change. It refuses `pull_request_target` and `workflow_run`. It
  needs no secret and only `contents: read`; pass it nothing more.
- The job always ends with a result. `not_applicable` succeeds, and the job summary says why.
- **Decide on the conclusion of the job**, not on the JSON file or the outputs alone. See [Trust](#trust).
- To make it part of one required status, put the job in `needs` and `expected` of [sf-required](../gates/required/README.md).

## Most important limits

- **The gate finds weak tests. It cannot stop tests that are written to deceive it.** Review changed tests like code: see [Trust](#trust).
- A high score is not proof of good tests. A run can be a sample, and some changed code has no mutants at all.
- Python tests must call the code in the same process. A Python test that starts another process proves nothing here.

[Limits](#limits) has the full list. The rest of this page is the reference: the inputs, the config file, the rules and the result file.

## Inputs and outputs

| Input | Content |
| --- | --- |
| `config` | Config file. Default `ci/diff-mutation.toml` |
| `risk-map` | Risk map. Default `risk-map.json` |
| `base-sha`, `head-sha` | Full commit SHAs. The defaults come from the `pull_request` event; any other event must give both |
| `seed` | Seed of the sample. Default: the head SHA |
| `python-version` | Python that runs the tests |
| `node-version` | Node for Stryker and the tests. The fixtures use Node 24.22.3 |
| `javascript-setup` | Optional shell command that installs the consumer's local `node_modules`. For example, `npm ci --ignore-scripts` |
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

[accepted_survivors]              # mutants that no test can detect
"shop.price.x_refund__mutmut_1#c8467931" = "For an amount of 0, both conditions give 0."

[accepted_unmutated]              # changed code that mutmut cannot mutate
"src/shop/price.py::fee" = "The decorator only stores results. The checkout tests cover the fee."
"src/shop/app.py::create_app.order" = "A handler inside create_app(). The order tests call it."
"src/shop/price.py::<module>" = "Constants. The price list tests compare each one."
"src/shop/users.py::is_member#1f0c2a9b" = "One line with isinstance(). The user tests try every type."

[accepted_removals]               # methods that may go, although their class stays
"src/shop/price.py::Shop.close" = "The shop is always open now. Nothing calls it."
```

- The policy comes from the base commit: everything except `python`, and also the risk map. A change to it counts only for later
  pull requests, so a change cannot relax its own check.
- An exception that the change adds does not help this change. This holds for `test_files`, `exclude` and the three `accepted_` lists.
  The report lists it under "takes effect later". Merge it first, in a pull request of its own. An entry that the change removes stops
  counting at once.
- `python` comes from the head commit. It decides which tests run and with which options. Review it like code.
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
| Deleted file | Not mutated, "code removed" |
| `test_files` matches | Not mutated |
| `exclude` matches | Not mutated |
| Symbolic link or submodule | Fail |
| Dependency file of the risk map, and only versions and digests changed | Not mutated |
| No adapter for the language | Fail |
| The file cannot be parsed | Fail |
| Only comments, docstrings or layout changed | Not mutated |
| Anything else | Each changed part is judged, see below |

"Only layout" means that Python reads the same program from both commits, in the same order. A function that moved to another place counts
as changed. A changed comment that steers a tool, such as `# noqa` or `# type: ignore`, also counts as a change of code. A changed
docstring does not, although a program can read its own docstrings.

If every path is "not mutated", the verdict is `not_applicable`, and the result names the case and the reason for each path.

### JavaScript and TypeScript

Use registered `node:test` tests that Node discovers with `node --test`. The gate supports
`.js`, `.mjs`, `.cjs`, `.ts`, `.mts` and `.cts` files that Node can run directly.
Node 24 strips TypeScript annotations. It cannot run enums that need emitted JavaScript or resolve `tsconfig` paths.
ES module imports of local files need a file extension. Projects that need a build, JSX, Yarn Plug'n'Play, Jest and Vitest
need other adapters. Exclude their paths with a reason in the base map or gate config and run their native suite.
Python setup still runs with the rights of the job, so one run of the gate does not test Python and Node code together. A repository with
both languages calls the gate twice, see [Python and JavaScript in one repository](#python-and-javascript-in-one-repository).

For each changed range, the gate copies the committed source to an empty folder and passes
`--mutate source.ts:start-end` (with the actual suffix) to the pinned Stryker CLI.
The JSON reporter gives the mutation locations and IDs. The built-in command runner
runs `true` only to produce this plan. It cannot count tests or measure coverage.
The gate reads the plan before it runs consumer setup or tests. It rejects unexpected files,
source, locations and statuses. It merges touching ranges and rejects lone CR, U+2028 and U+2029 in either version.
Git and the parser agree on line numbers for LF and CRLF files.

The pinned Babel parser compares both versions. Changes only to comments or layout have no mutants. When the old version cannot
be parsed, for example because the change repairs it, all of its lines count as code. A new version that cannot be parsed fails.
Imports and type-only declarations without mutants are listed. A change with only these parts is `not_applicable`.
For other changed code, a line without its own mutant is listed at T2. At T3 the gate puts counters into such lines and runs the tests
once more. Each part that begins on the line and can be skipped must have run, in any test process and in any copy of the module.
Otherwise the line fails. Such parts are a statement, an arm of `? :`, the right side of `||`, `&&`, `??` and of `??=`, a default value,
a class field, a computed name of a method, the variables, condition and update of a loop, the body of a function, and a line
that begins inside an expression after a part that can throw. So a line after a call that throws counts as not run, and so does the first line of a
function that no test calls. `(ran)` still does not mean that a test checks the result of the line.
A changed line where a multiline mutant starts counts as touched. Its span alone gives no credit to a different line.
A change of code with zero mutants fails in both tiers unless a reviewed entry covers it. The failure prints the key, such as
`path::line#anchor`, for `accepted_unmutated` on the base branch.

Where code went and no code came in its place, the gate lists each removed statement or line with `removed: true` and mutates
the lines before and after it. This is also so when a comment now stands there, or when a new block comment goes around the code. Code
that comes out of a block comment counts as changed code. When such a neighbour has a mutant that no test
detects, the change can fail for a test that was missing before. When the neighbours have no mutants, the removal is only listed.
A test of the neighbours cannot show what the removed code did. Code that a change replaces with other code is not listed as removed,
so also review removals in the diff.

A moved bracket or semicolon can change what the lines around it do, and no mutant shows that. When unchanged lines are no longer inside
the same unchanged block, or a line with only brackets changes the program by itself, that line is listed at T2 and fails at T3. The
brackets of a new `if` or a new function do not count. Indent the lines that moved, so that the diff shows them as changed code, or add
the key that the failure prints to `accepted_unmutated` first. When the same line stands inside and after a block, Git can match the wrong
one, and an honest change can then look like a moved bracket.

The gate installs the tool outside the project with `npm ci --ignore-scripts`.
It gives Stryker its own config, no plugins, no ignorers and only the JSON reporter.
It keeps static mutants and leaves type checks alone. Neither a consumer Stryker config,
`.npmrc`, Babel config nor `package.json` controls the plan. A file containing
`Stryker disable` is refused, also inside a string. The parser preserves the contents of strings and templates when comparing code.
A JavaScript comment-only change needs the pinned parser. A change with no JavaScript or TypeScript in scope needs no npm install.

The job needs Linux with working user namespaces. On Ubuntu the workflow installs Bubblewrap, allows user namespaces for
`/usr/bin/bwrap` if AppArmor blocks it, and probes it. Consumer setup runs in a separate copy with network access.
The gate copies local `node_modules` directories back to the same committed workspace directories. Relative links within
the installed tree still work. Dependencies linked to an external store and packages created only during setup are unsupported.
Tests get a fresh project copy, private processes, an empty home, a local account and localhost. They have no external network.
They cannot write to the gate checkout or its result directory. A report planted in
the project is never used. A failed or empty original test run stops the gate.

Each sampled mutant runs between two controls on the same instrumented source.
The gate fixes one mutation switch in the source for that run. There is no active
mutant ID in the environment. The reporter reads events in the parent test runner.
At least one registered test must pass on a control. A file that just loads, or only
skipped or todo tests, cannot satisfy it. A registered test that fails counts as a kill when both controls pass: it throws, also in
a callback, it leaves a rejected promise, or it passes its own time limit or that of the test or suite around it. Give a test that waits for a
callback or an event a `timeout`: without one, a mutant that never calls back can hang the run and counts as a timeout of the gate.
The summary names each mutant that timed out or broke the tests, and the log shows what the tests said.
File load failures, failed hooks and crashes outside a test count as runtime errors. Node ignores a failing todo test.
A failed control prints a bounded diagnostic with the file, test name and message in the job log. A suite that passes every mutant leaves every one survived.
Without per-test coverage, an untested mutant is also reported as survived.

A survivor key is `path::js#anchor-change`. The anchor hashes the first source line. An older release of this workflow refuses a
configuration with such a key, so take these keys out in a change of its own before you go back to one.
For equal lines in a file the anchor also has a short digest of the two lines with text above and below, such as `~550c4ed0`. When these
are equal too, it ends with the number of the line and how many there are, such as `~550c4ed0~1of2`. So a new line cannot use an entry
that was accepted for an equal one. A change of the lines around an equal line ends its entry, and the gate reports it as stale.
An entry belongs to the text, not to the function around it: code that moves with the same text around it keeps its entry. Remove
the entry in the same change, and add the new key when the gate prints it for a later change of that line.
A change of only the comment on a line also changes its key: put the new key in place of the old one in the same change.
The second digest covers the mutator, replacement, columns and source lines.
Moving a line that has no equal leaves the key unchanged. Changing it can make a reviewed entry stale.
The gate checks keys anchored on added or removed lines and keys for deleted files.
It refuses ambiguous keys. Review the tests. A test can read its source or deliberately
throw when it recognizes a mutant. A test that compares the source text of a function
or the value of `NODE_OPTIONS` fails with the counters. A process that a test starts with Node's `--permission` cannot count, so lines
that run only there are `(not run)`. A line that begins with a private name, such as `.#key` after `need()` is always
`(not run)`: put it on the line before.
StrykerJS reads each file as a module. A CommonJS file with a `return` outside of a function or an old octal number such as `0644` cannot
be read: write that line in another way, or exclude the file.
Node finds the names of `module.exports = { a, b }` in the source text. When the change touches that list, StrykerJS puts a switch
around it, and `import { a }` in a test then fails before the first mutant. Use `createRequire` or the default import in that test.
The control runs consumer code. A test that deliberately interferes with the counters or executes code just to count it
can make that evidence misleading. Review the tests at T3.

The upstream references describe [configuration and mutation ranges](https://stryker-mutator.io/docs/stryker-js/configuration/),
the [JSON schema](https://github.com/stryker-mutator/mutation-testing-elements/blob/master/packages/report-schema/src/mutation-testing-report-schema.json),
the [Jest runner](https://stryker-mutator.io/docs/stryker-js/jest-runner/) and
the [Vitest runner](https://stryker-mutator.io/docs/stryker-js/vitest-runner/).

#### Python and JavaScript in one repository

Call the workflow once for each language. Each call has its own config, which excludes the other language with a reason, and its own
artifact name. Require both jobs. A change in one language then ends as `not_applicable` in the other job.

```yaml
jobs:
  mutation-python:
    permissions: {contents: read}
    uses: agenticcodingops/software-factory/.github/workflows/sf-diff-mutation.yml@<40-character SHA> # vX.Y.Z
    with:
      config: ci/diff-mutation-python.toml
      artifact-name: diff-mutation-python
  mutation-javascript:
    permissions: {contents: read}
    uses: agenticcodingops/software-factory/.github/workflows/sf-diff-mutation.yml@<40-character SHA> # vX.Y.Z
    with:
      config: ci/diff-mutation-javascript.toml
      artifact-name: diff-mutation-javascript
      javascript-setup: npm ci --ignore-scripts
```

The Python config excludes `**/*.js`, `**/*.ts` and the other suffixes that you use, the JavaScript config excludes `**/*.py`. See
[Config file](#config-file).

#### Time

The local Cloud run took the times below, including tool installation where needed.
CI runs these scenarios in parallel. Package downloads and runner load affect the times.

| Scenario | Seconds |
| --- | ---: |
| `typescript` | 48.9 |
| `javascript` | 40.0 |
| `js-weak` | 49.1 |
| `js-none` | 28.1 |
| `js-disable` | 0.8 |
| `js-red` | 30.7 |
| `js-empty` | 29.0 |
| `js-forged` | 42.1 |
| `js-comment` | 23.7 |
| `js-accepted` | 43.4 |
| `js-stale` | 40.9 |
| `js-setup` | 47.5 |
| `javascript-weak` | 37.7 |
| `js-vip-uncovered` | 29.9 |
| `js-vip-covered` | 40.4 |
| `js-registered` | 74.4 |
| `js-deletions` | 28.1 |
| `js-layout` | 19.6 |
| `js-separator` | 0.9 |
| `js-workspace` | 41.9 |
| `js-types-only` | 17.4 |

### Parts without mutants

mutmut mutates only some code. The gate asks mutmut itself what it can mutate, and judges every other changed part apart:

| Changed part | T2 | T3 |
| --- | --- | --- |
| Function that mutmut cannot mutate: with a decorator other than `staticmethod` or `classmethod`, in a nested class or an `if`, or with a name that mutmut skips, such as `__new__`. Also inside another function, at any depth, such as a wrapper with `@wraps` or a handler in an app factory | Fails | Fails |
| Changed line of a function that [no mutant checks](#lines-that-no-mutant-checks), when no test runs it | Listed | Fails |
| The same, when mutmut skips the code that changed, such as `isinstance()` | Listed | Fails |
| The same, any other line: the tests run it, but nothing shows that they check it | Listed | Listed |
| `isinstance()` or `len()` call [removed](#lines-that-no-mutant-checks) from a function that still exists | Listed | Fails |
| Default of a parameter, or decorator inside a function, [removed](#lines-that-no-mutant-checks) | Listed | Fails |
| Code outside a function: a constant, a class attribute, the parents of a class, a statement, the order of statements | Listed | Fails |
| Method removed from a class that still exists | Listed | Fails |
| Import, or the first line of a new class without a decorator | Listed | Listed |
| Function that mutmut can mutate, but with nothing to mutate, such as `return value` | Listed | Each changed line is judged as above |
| Other removed code: a function, a class, a file | Listed | Listed |

- The only way past "fails" is an entry with a reason in `accepted_unmutated` or `accepted_removals` **of the base commit**. The report
  prints the key to use. The key is the path, `::` and the name, or `<module>` for all code of the file outside functions. The name of
  a function inside another one has both names, such as `create_app.order`. No entry counts for a path that no rule of the risk map matches.
- The key for lines also has a digest of the statements on them, such as `may_delete#a27e0188`. It covers these lines only. Another changed
  line of the function, or the same line with another type in its `isinstance()`, has another key. For code that mutmut skips, the digest also
  has the statements that lost such code, so an entry for one replacement covers no other. An entry without a digest covers no line.
- The key for a removed call has a digest too, of all statements of the function with an `isinstance()` or `len()` call, before and after the
  change. So an entry covers that one removal, and the next one needs its own. The key for a removed default has a digest of all defaults of
  parameters with that name in that function, and the key for a removed decorator one of all decorators of functions or classes with that name,
  before and after the change. So an entry for one of two wrappers with the same name does not cover the other.
- Any other entry stays valid for every later change to that code, and nothing reports an entry that is no longer needed. Remove it when it has done
  its work, above all an entry for `<module>`.
- A change with changed code but **no mutant at all** fails in both tiers, also when every part is only "listed". So does a tier with a
  changed function but no mutant.
- Read the lists in the report: the score says nothing about that code. The verdict line gives the number of parts, and names removed code.

### Lines that no mutant checks

mutmut leaves much code alone. The gate compares each changed line of a function with the places that the mutants change, also when the
function has no mutant at all, and lists a line in these two cases:

- No mutant touches the line. Typical lines are `if user.admin:`, `return user.name`, `raise PermissionError`, `except KeyError:`,
  `for item in items:`, `with lock:`, `pass`, an import inside a function, and a parameter with the default `None`.
- mutmut skips code on the line that changed, also when a mutant touches the rest of it. It skips a call of `isinstance()` or `len()`
  with its arguments, a default that is not a plain name, number or string, and a decorator inside a function. For example, a mutant
  removes the `not` of `if not isinstance(user, Account):`, but no mutant changes `Account`. The gate compares this code with the same
  function before the change, in order. So two calls that change places also count as changed, and the gate lists at least one of them.

At T3, a line of the second case always fails. A line of the first case fails when no test runs it, and is only listed when one does. So
`if user.locked:` and the `raise PermissionError` below it need a test that gets to each of them, but no entry.

**A removed `isinstance()` or `len()` call** also fails at T3, whether or not a mutant touches its line. When
`isinstance(user, Account) and isinstance(user, LimitedAccount)` loses its second half, the tests can still kill every mutant of the rest.
The gate names the function that lost the call. Only a call with the same name and the same first argument takes the place of another one,
so a new `len(log)` does not hide that `isinstance(user, Account)` went. A removal includes fewer calls in place of more, such as one
`isinstance()` with two types instead of two calls, and a call that went to another function. It does not include a call that only moved
within the function, a change of layout, or a call that went together with the function around it. The gate also names a call that went in the same
change as the decorator that kept mutmut out of the function.

**A removed default or decorator** also fails at T3, because no mutant shows that it went. The gate names its function or class. A change of layout
is no removal, and neither is a default or a decorator that went together with its parameter, its function or its class.

- A default of a parameter, also of a lambda: `limit=None` that becomes `limit`, or a default that mutmut skips, such as `kinds=(Account, Owner)`,
  that becomes a plain name, number or string that was a part of it, such as `kinds=Account`. Any other new default, such as `items=[]` that
  becomes `items=None`, is no removal: the gate judges its line, as above.
- A decorator inside a function, such as `@wraps(function)` above a wrapper. When mutmut still skips the function below it, the gate names that
  whole function instead. For a class, a new or changed decorator, such as `@dataclass(frozen=True)` in place of `@dataclass`, is no removal: the
  gate lists its line.

**How the gate knows which lines run.** Before the mutants, it runs the selected tests once without a mutant, under the `coverage` package that
mutmut brings. It ignores the coverage settings of the repository. It does this only for a T3 file with such a line. A line that it is
not sure about counts as not run:

- No record. The tests failed in that run, or the data is missing or cannot be read, for example because a `conftest.py` ends pytest with
  `os._exit()`. All these lines then fail, and the report says that they count as not run, and why.
- A line that only an import runs: the first lines of a function, with its defaults, count only when a test also calls the function.
- A second statement on a line, such as `if user.locked: raise PermissionError`, `with lock: user.admin`, `check(); user.admin` or a function
  on one line. The record has only the line, so it proves only the first statement. Give each statement a line of its own. A later
  line of the same statement does prove it, and a second statement that does nothing, as in `class Locked(Exception): pass`, needs no proof.
- Code that Python drops, such as the block below `if False:`.

These never count as a changed line: a comment, a blank line, a docstring, a type hint, a line with only brackets or with brackets after a
keyword (`return (`), `else:`, `try:`, `finally:`, `@staticmethod`, `@classmethod`, and the name and the parameter names of a function. A
`global` or `nonlocal` line is listed and never fails.

**How often this fails at T3.** In 421 functions of this repository, judged as if all their code were new, 70% have a line that no mutant
checks, and 38% fail: 25% have code that mutmut skips, such as `isinstance()` or `len()`, and 17% have a line that no test runs in
process. `ci/tests/diff_mutation_share.py` counts them. New T3 code with `isinstance()` or `len()` needs an entry in the base commit first.

## How a mutant is tested

mutmut makes the mutants, and its first run finds the tests of each function. After that the gate starts the tests itself:

1. A control run: the tests of the function, without a mutant.
2. One mutant: the same command, on the same file with that one mutant in it. Only a failing test counts as `killed`.
3. The control run again, and so on, until every mutant ran between two control runs.

**Every run starts from the exported files:** the files of the head commit, what pip built from them, and the mutmut settings of the gate.
The gate deletes its copy of the repository before each run and makes a new one, so a run never finds a file that an earlier run added,
changed or deleted. A snapshot that the test writes when it is missing, and that nobody committed, therefore detects nothing.

**If a control run fails, the gate fails.** A test that also fails without a mutant proves nothing about the mutant. This happens when a test
needs an earlier test, is unstable, or leaves something behind outside the repository that breaks the next run, such as a folder in `/tmp`. The message says
after which mutant it happened, and the log has the output. Use `tmp_path` and clean up in a fixture.

The gate does not use the results of `mutmut run`. In that run, all mutants inherit what the main process of mutmut left open, and there is no
run without a mutant to compare with. A test without any assertion could then "kill" every mutant.

This costs time: each mutant is two fresh pytest runs, one after another, each with a new copy of the repository. A copy of 500 files took
0.04 seconds. For a project with slow tests, limit `tests` to the unit tests.
A run without a mutant that takes `n` seconds gives each mutant `10 + 10 × n` seconds before it counts as a timeout.

## Counts and score

| Count | Meaning |
| --- | --- |
| `killed` | A test failed, so the tests notice the change |
| `timeout` | The tests did not end. This counts as detected, but a hang can also have another cause, so it is limited |
| `survived` | All tests passed |
| `no_coverage` | No test runs this code. Counts as a survivor |
| `compile_error`, `runtime_error` | The mutant could not be built, or something other than a failing test ended the run, such as a crash or a broken import. Not in the score |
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
- A changed part without mutants, or removed code, [fails](#parts-without-mutants).
- An entry of `accepted_survivors` that the change touches is stale.
- A [control run](#how-a-mutant-is-tested) failed.
- The gate, git, the risk-map checker, pip, mutmut or the unchanged tests failed, or the time limit passed.

Always read the score with its level: `exhaustive` means every planned mutant of the selected Python functions or JavaScript and TypeScript ranges
ran, `sampled` means N of M ran. The sample depends only on the seed and the mutants, so the same head commit gives the same sample. It
holds at least one mutant of each file.

## Accepted survivors

Some mutants do not change what the code does, so no test can detect them. Copy the key from the report, and give the reason on one
line. For Python, the key is the mutmut name and a digest of the mutation:

```text
shop.price.x_refund__mutmut_1#c8467931
```

- The key stays the same when lines move. It changes when the function gets mutants before this one, or when the mutated line changes.
- The digest is there because the number alone is not safe: after an edit, the same number can name another mutant, and the old reason
  would cover it.
- Only a survivor can be accepted. Code that no test runs cannot.
- The entry must be in the base commit. At T3, new code with a mutant that no test can detect therefore needs two pull requests: first
  the entry, then the code. The verdict line says how many mutants were accepted.
- An entry of the head commit is checked when the change touches its function, or removes its function or file. It is stale when no mutant has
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
| `selection`, `tool_versions` | What the tool can select (`function-scoped` for mutmut, `line-scoped` for Stryker), and the versions |
| `survivors[]` | `key`, `path`, `line`, `mutator`, `tier` and `outcome` |
| `undecided[]` | The same for each mutant that timed out or broke the tests |
| `accepted[]` | `key` and `reason` of each survivor that the base commit accepts |
| `later[]` | `list`, `entry` and `reason` of each exception that this change adds. None of them counted |
| `not_mutated[]` | `path`, `code`, `key` and `tier` of each changed part without mutants. `key` is the name for the list of accepted entries. `removed`: the code is gone. `accepted`: the reason in the base commit. `fails`: it failed the gate |
| `skipped[]` | Changed paths that were not mutated, with the case and reason |
| `trust` | What a pass does not prove, in one sentence. The job summary has it too |

## Limits

- mutmut works for each function. One changed line selects every mutant of its function, so old gaps in that function count too.
- mutmut does not change every kind of code. See [Parts without mutants](#parts-without-mutants).
- A line that the tests run is not a line that they check. At T3, `return user.name` with a test that calls the function and asserts nothing about
  the name is only listed. Read these lines in the review. A part of an expression that did not run does not show in the record when it shares
  its line with a part that ran: `user.admin` in `[user.admin for user in users]` with no users, the message of an `assert`, or what
  follows a call that raised. On a line of its own, it does. A test in another process, such as `pytest -n` or a command that the test starts, runs
  no line for the gate, so its lines fail. The same can happen when another tracer takes over, such as `pytest --cov`.
- An entry for lines names no place. It also covers the same statements when they come again, alone, in the same function.
  An entry for a removed call covers the same removal again, when the call came back in the same statement. An entry for a removed default or
  decorator does too, when the same one came back in the same place.
- A line counts as checked when a mutant changes anything in it, except for the code that mutmut skips. So another name on such a line is
  not listed: `if user.admin and total > 5:` has mutants of `and`, `>` and `5`, but none of `user.admin`. A call, an assignment or a
  condition over several lines counts for all its lines. In `limited = isinstance(user, Account)`, only the call is compared, not `limited`.
- These changes in a function are never listed: a removed line without an `isinstance()` or `len()` call, another order or name of the
  parameters, `else:` that becomes `finally:`, and a docstring or type hint that the program reads.
- A removed decorator of a function at the top level, or in a class there, is not listed when mutmut can mutate the function after the change.
  Its mutants then say nothing about the decorator. Read such a change in the review.
- A removed default or decorator is not listed when its parameter, function or class gets another name in the same change. Nothing then says
  which new one takes its place.
- A removed call is not listed when the gate has nothing to compare with: the file has a new name, Python cannot parse the version before the
  change, or mutmut could not mutate the function then for another reason than its decorator, for example because it was in an `if`.
- A change of layout can be listed. When a line is split or joined, or gets brackets, next to a real change in the same function, and no
  mutant touches it, it counts as changed.
- Files outside the repository stay. The gate does not clean `/tmp`, the home folder, a cache or a database between two runs. A test
  that writes its expected output there can still "detect" every mutant.
- Some careless changes still pass. At T2, a changed constant next to a tested function is only listed. At both tiers, a wrong import, a
  function with nothing to mutate that the tests run, a removed function or a changed docstring is only listed or skipped when other code has mutants. Excluded
  paths and accepted entries are not checked at all. A sample can miss a survivor.
- `# pragma: no mutate` has no effect here, and neither have the mutmut settings of the repository. Use `accepted_survivors`.
- Tests must call the code in process, and import it by its path from the repository root, `src/` or `source/`. The gate copies the
  files of the head commit to a folder without `.git`, so a test that needs the git history fails.
- A test that fails only now and then can still give a false kill, when both control runs around the mutant happen to pass.
- A mutant is a changed source file. A test that reads the source of the code it tests, for example to compare a digest, "detects" every
  mutant.

## Trust

The gate finds weak tests. It cannot stop tests that are written to deceive it. The Python tests of the change run with the rights of the job, and
the job result, the JSON result and the job summary all depend on what those tests do. What the gate does about it:

- It has its own code in memory before anything of the change runs, and it reads the exit status of each run itself.
- It never tells the tests that a mutant is active, or which one. They get no name, only a changed file.
- It removes the variables of the job, such as `GITHUB_OUTPUT`, from the environment of the tests. A Python test can still read them from its
  parent process, so this prevents accidents and is not a security boundary.
- Before each next run, and before it writes the result, it stops every process that the tests started, also one that left its process group.
  So a test that leaves a process behind cannot change the result later. This needs Linux.
- The job compares the result with a digest from the gate just before the upload, and fails if they differ.

What is left:

- A test can compare the source file with a stored copy and fail for every mutant.
- A Python test can write to the files of the job or of the gate while it runs, use `sudo` where the runner allows it, or start something outside the
  process tree, such as a container. A process that gets away like that could change the file between the check and the upload.

So review changed tests, `conftest.py` files, pytest settings and the `python` table like code, and let a merge tool read the conclusion of the
job. ADR 0002 also asks for reviewers at T2 and T3 for this reason.

## Run it locally

```sh
python3 -m venv /tmp/mutmut && /tmp/mutmut/bin/pip install -r ci/requirements-mutation.txt
python3 -I ci/diff-mutation.py --repo <repository> --base origin/main --head HEAD --tool-env /tmp/mutmut --output-dir /tmp/result
```

It needs Linux (on another system, use a container) and Python 3.11 or later. It reads commits, not the working tree. Without
`--tool-env`, the Python adapter makes a new environment and installs its requirements.
For Node projects, set `--javascript-setup` when tests need local dependencies.

## Tests and maintenance

- `python3 -m unittest discover -s ci/tests -v -k diff_mutation` runs the unit tests. They use recorded mutmut and Stryker output.
- [sf-diff-mutation-selftest.yml](../.github/workflows/sf-diff-mutation-selftest.yml) calls the reusable workflow with the real tools, on
  planted changes from [ci/tests/fixtures/diff-mutation](tests/fixtures/diff-mutation/scenarios.json): among others a strong test
  that must pass, and tests without assertions that must fail although they use a fixed port, leave a folder behind, need an earlier test
  or look for the active mutant. Others change a decorated function inside a function, a type in `isinstance()`, a default, or a line that no test
  runs, remove an `isinstance()` call, also next to a new `len()` call that the base commit accepts, or have a snapshot that nobody committed
  or no record of the lines. It runs on pull requests that touch the gate, weekly and by hand.
- To add a language, write an adapter for the interface in [adapters.py](diff_mutation/adapters.py), add it to `ADAPTERS` in
  `cli.py`, and add a strong and a weak scenario.
- To update Stryker, update its manifest and lock together. Check the generated mutation switch and run the live fixtures.
- To update mutmut, change `requirements-mutation.txt`, and record the answers of the tool again with
  `python3 ci/tests/diff_mutation_fixture.py record <tool environment>`. This also checks every scenario. `mutmut_plan.py` and the test list of
  each function use parts of mutmut that are not documented commands, such as the class that decides what to skip, so compare them with the new version.

**Next:** [One required status](../gates/required/README.md)
