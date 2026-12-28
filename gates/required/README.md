# One required status

A required status in GitHub has two weak points. A required status from a workflow with an `on.pull_request.paths` filter stays pending
for ever when the filter does not match. And a job that its `if:` skips reports success. Both are in
[GitHub's troubleshooting page](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks).

[sf-required.yml](../../.github/workflows/sf-required.yml) solves both. It is a reusable workflow that judges the other jobs of the
workflow that calls it. Make it the only required status of a repository. It always reports a result, and it passes only
when every job passed or could not apply to the change.

## Call it

```yaml
name: CI
on:
  pull_request:
  push:
    branches: [main]
permissions: {}
jobs:
  scope:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
    outputs:
      skip: ${{ steps.scope.outputs.skip }}
    steps:
      - uses: actions/checkout@<40-character SHA> # vX.Y.Z
        with:
          persist-credentials: false
          fetch-depth: 2
      - id: scope
        uses: agenticcodingops/software-factory/.github/actions/sf-scope@<40-character SHA> # vX.Y.Z
        with:
          scopes: '{"e2e":{"paths":["src/**","e2e/**"],"reason":"no source or e2e path changed"}}'
  unit:
    # your steps
  e2e:
    needs: [scope]
    if: ${{ !cancelled() && !contains(needs.scope.outputs.skip, '"e2e"') }}
    # your steps
  sf-required:
    needs: [scope, unit, e2e]
    if: ${{ always() }}
    permissions:
      contents: read
    uses: agenticcodingops/software-factory/.github/workflows/sf-required.yml@<40-character SHA> # vX.Y.Z
    with:
      needs: ${{ toJSON(needs) }}
      expected: '["scope","unit","e2e"]'
      scopes: '{"e2e":{"paths":["src/**","e2e/**"],"reason":"no source or e2e path changed"}}'
```

- Pin the full commit SHA, for the workflow and for the action.
- **Keep `if: ${{ always() }}` on the calling job.** Without it, GitHub skips the check when a job before it fails.
- Give a scope every path that can affect the job. Include the local workflows, actions and scripts that the job uses.
- Use a job-level `if:` to skip a suite. Do not use `on.<event>.paths` or `paths-ignore`: a workflow that does not
  start reports nothing.
- GitHub names the status `<calling job> / <job in the called workflow>`, which is
  `sf-required / sf-required` for this example. Take the exact name from your first run before you put it in a ruleset.

| Input | Content |
| --- | --- |
| `needs` | Always `${{ toJSON(needs) }}` |
| `expected` | JSON list of the jobs that must pass. It must be the same set as `needs` of the calling job |
| `scopes` | Optional. JSON object: job id to `paths` (globs) and `reason`. A job with no scope may never be skipped |
| `exempt` | Optional. JSON object: job id to the reason why this check does not judge the job |

Globs work as in the [risk map](../../risk-map/README.md#globs).

## Rules

| Result of a job | Verdict |
| --- | --- |
| `success` | Pass |
| `skipped` | `not applicable: <reason>` when the job has a scope, the event is `pull_request`, and no changed file matches the scope. Otherwise it fails |
| `failure`, `cancelled`, or anything else | Fail, also when the scope does not match |

- On every event except `pull_request`, every suite applies.
- Every suite also applies when:
  - the changed files cannot be listed;
  - the change edits the calling workflow file, which holds the steps of the jobs and their scopes;
  - the change touches a symbolic link or a submodule, because it can also change files that no path names;
  - the base branch has a [risk-map.json](../../risk-map/README.md) that has no rule for a changed file, or that cannot
    be read ([ADR 0002](../../docs/adr/0002-change-risk-tiers.md), item a).
- A deleted file counts, and so do both names of a renamed file.
- The check also fails when:
  - `needs` or `expected` is empty, or the two sets differ;
  - `scopes` or `exempt` names a job that does not exist;
  - a job of the calling workflow is in neither `expected` nor `exempt`;
  - an expected job sets `continue-on-error` to anything but `false`: GitHub reports `success` for such a job when it
    fails. An exempt job can set it;
  - no job, more than one job, or a job from another repository's copy uses `sf-required.yml`;
  - the calling workflow file cannot be read for certain. It accepts the usual block style. Under `jobs:`, it refuses
    flow mappings, anchors, aliases, merge keys and quoted keys, with `cannot verify job list` and the line number.

The log and the job summary list every job, for example:

```text
scope: success
unit: success
e2e: not applicable: no source or e2e path changed
sf-required: 3 jobs, 2 passed, 1 not applicable, 0 failed
sf-required: pass
```

## The scope action

[sf-scope](../../.github/actions/sf-scope/action.yml) lists the jobs that the change cannot affect, so that they need not
start. Its output `skip` is a JSON list. Write the condition as in the example: a job runs unless its id is in the list.
If the scope job fails or gives no output, the list is empty and every suite runs.

The judge does not read this output. It decides again from the changed files, so a wrong scope makes the check fail and
never pass.

## Limits

- On a pull request, GitHub runs the calling workflow as the change has it. A change can edit the call, the scopes, the
  exempt list or the steps of a job. Every suite then applies, but a reviewer must still look at such a change. This is
  why workflow files are T3 in ADR 0002.
- The check knows only the jobs of its own workflow file. Call it once for each workflow, and require each status.
- It sees the result of a job, not what the job ran. A job that runs no tests can still succeed, and so can
  a job with a failed step that sets `continue-on-error`.

## Tests

`ci/check.sh` runs the tests in [tests/](tests/). The
[self-test workflow](../../.github/workflows/sf-required-selftest.yml) calls `sf-required.yml` as a consumer does, on pull
requests, on `main` and by hand. Its `planted` job runs the unit tests, which give the judge's script bad input. That job is exempt
from the check, so a failure there shows only as its own red status.

**Next:** [the other checks for your repository](../../docs/README.md#use-only-the-checks-for-pull-requests)
