# Read a gate result

The `checks` job writes `gate-result.json` and uploads it as `gate-result-<head_sha>`.
A failed check, missing suite record, or failure to write or upload the result makes the job fail.
A failed run can still have a file. A null value means unknown and provides no evidence of success.

The [post-deploy record](post-deploy.md) comes from the deployment run. Match it to the gate result by repository and head SHA, then check the target and deployed digest. Each run publishes its own artifact.

## Fields in version 1

The [schema](../factory/schemas/gate-result.v1.json) lists the allowed keys and values.

| Field | Meaning |
| --- | --- |
| `schema_version`, `repository` | Version 1 and the owner/name of the repository running CI. |
| `head_sha`, `tested_sha` | On a pull request, these identify the proposed head and the merge commit that CI tested. On other events both identify the tested commit. |
| `base_sha` | The first parent of the PR merge commit, the merge group base, or the commit before a push. With no base or an empty diff, CI classes the whole tree. |
| `event`, `run`, `generated_at` | Event name, run ID, attempt and workflow ref, and time in UTC. |
| `tier`, `tier_source` | Effective risk tier, SHA-256 of the map used, and matched rule numbers. With a base, CI uses its map. An unmatched path gets T3. If the base map has expired or fails validation, CI records T3, its digest and an empty rule list. Git errors fail the job. |
| `checks_outcome` | Job status after the existing required checks and count download. The kit-e2e and kit-bootstrap jobs and the vulnerability scan have no suite rows. Scope policy may skip them. Success here does not prove that they ran. |
| `suites` | One row for each suite in the test-count guard. Each has an `id`, a `required` flag, an `outcome`, and a `level`. |
| `tests_passed`, `tests_failed`, `tests_skipped`, `tests_total` | Counts from the guard. A pass needs positive passing tests, a known total and zero failures. A suite that never reported is unproven. |
| `seed`, `log_digest` | Sampling seed and optional SHA-256 of the suite log. |
| `not_applicable_reason`, `risk_map_rule` | Explanation and matched rule number for an inapplicable suite. All four counts must be null. Version 1 refuses this outcome on T3. |
| `red_green` | Status, outcome, test IDs, base SHA and job URL. It is null here. The advisory job runs independently of the required checks. |
| `mutation` | Status, outcome, killed, survived, timeout, total, score and floor in percent, seed and allowlist digest. It is null here. This CI run does not run diff mutation. |
| `artifacts` | Names and SHA-256 digests of supporting artifacts, including the coverage archive when uploaded. |
| `verdict`, `reasons` | Computed pass or fail, and reasons for failure. At least one required suite must pass. A required failure, error or unproven suite fails the result. |

Exhaustive evidence covers every case in a finite set. Bounded evidence covers the cases up to a limit.
Here the bound is the suite selected by CI. Its count measures test cases, including a property test as one case.
Sampled evidence covers a selection and needs a seed.

A red-green pass needs test IDs, a base SHA and a job URL. For a mutation pass, report only
mutants in the score denominator. Omit accepted equivalents and build or runtime errors.
Count all remaining undetected mutants as survived, including ignored mutants and those without coverage.
The total is killed + survived + timeout. The score is 100 × (killed + timeout) / total,
rounded down to two decimal places. It must meet the floor.

Each count record carries the attempt of its producer job. The writer compares it with the attempt
exported by that job. A full rerun needs fresh records from all three producers. A rerun of failed jobs
can use an earlier record from a successful producer whose job was carried forward.
A missing record or attempt mismatch leaves the suite unproven and fails the gate.

## Check the source first

Use a trusted checkout for the checker. A file in the PR tree, a comment or a worker report has no provenance.
Find the run through the API. Check the repository, event, exact head and workflow path.
Look up the PR directly. Its entry in the run can be empty after merge. Inspect the workflow
revision and its scripts against the version you trust. This repository runs code from the proposed change.
The workflow path alone cannot authenticate that code.

The advisory red-green job can fail while the required `checks` job passes. Require the latest
`checks` job to have completed successfully. Use the attempt in which it really ran. Rerunning red-green
alone increases the run attempt without producing a new gate result. The API then lists the old `checks` job
again, with the new attempt number and the old start time. So the command takes the newest start time, and the
first attempt that has it.

```sh
set -eu
repo=OWNER/REPO
pr=PR_NUMBER
sha=EXPECTED_HEAD_SHA
gh api "repos/$repo/pulls/$pr" | jq -e --arg sha "$sha" '.head.sha == $sha'
gh api "repos/$repo/actions/workflows/ci.yml/runs?head_sha=$sha&event=pull_request" \
  --jq '.workflow_runs[] | [.id,.run_attempt,.path,.head_sha] | @tsv'
run=VERIFIED_RUN_ID
gh api "repos/$repo/actions/runs/$run" | jq -e --arg sha "$sha" --arg repo "$repo" '
  .repository.full_name == $repo and .head_sha == $sha and .event == "pull_request"
  and .path == ".github/workflows/ci.yml" and .status == "completed"'
attempt=$(gh api --paginate --slurp "repos/$repo/actions/runs/$run/jobs?filter=all&per_page=100" |
  jq -er '[.[].jobs[] | select(.name == "checks")] | (map(.started_at) | max) as $start
    | map(select(.started_at == $start)) | min_by(.run_attempt)
    | select(.status == "completed" and .conclusion == "success") | .run_attempt')
gh api --paginate "repos/$repo/actions/runs/$run/artifacts" \
  --jq '.artifacts[] | [.name,.expired,.digest] | @tsv'
gh run download "$run" -R "$repo" -n "gate-result-$sha" -D evidence
file=evidence/gate-result.json
python3 hosting/paperclip-hermes/tools/gate-result.py check \
  --expect-repo "$repo" --expect-sha "$sha" "$file"
jq -e --argjson run "$run" --argjson attempt "$attempt" '
  .event == "pull_request" and .run.id == $run and .run.attempt == $attempt' "$file"
tested=$(jq -er .tested_sha "$file")
base=$(jq -er .base_sha "$file")
gh api "repos/$repo/git/commits/$tested" | jq -e --arg base "$base" --arg head "$sha" '
  [.parents[].sha] == [$base, $head]'
```

Require one unexpired artifact with the expected name. Compare its workflow ref with the reviewed workflow.
The final command requires exactly two parents, in order. Reject missing evidence.
Use `--require-tier-at-most T1` when the consumer may act only on T0 and T1.
The checker validates the v1 fields and recomputes the verdict. Signing the result is a possible later step.
