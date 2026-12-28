# Read a gate result

The `checks` job writes `gate-result.json` and uploads it as `gate-result-<head_sha>`.
A failed check, missing suite record, or failure to write or upload the result makes the job fail.
A failed run can still have a file. A null value means unknown and provides no evidence of success.

## Fields in version 1

The [schema](../factory/schemas/gate-result.v1.json) lists the allowed keys and values.

| Field | Meaning |
| --- | --- |
| `schema_version`, `repository` | Version 1 and the owner/name of the repository running CI. |
| `head_sha`, `tested_sha` | On a pull request, these identify the proposed head and the merge commit that CI tested. On other events both identify the tested commit. |
| `base_sha` | The first parent of the PR merge commit, the merge group base, or the commit before a push. With no base or an empty diff, CI classes the whole tree. |
| `event`, `run`, `generated_at` | Event name, run ID, attempt and workflow ref, and time in UTC. |
| `tier`, `tier_source` | Effective risk tier, SHA-256 of the map used, and matched rule numbers. With a base, CI uses its map. An unmatched path gets T3. |
| `checks_outcome` | Job status after the existing required checks and count download. This includes the scope decisions for the kit and vulnerability jobs. |
| `suites` | One row for each suite in the test-count guard. Each has an `id`, a `required` flag, an `outcome`, and a `level`. |
| `tests_passed`, `tests_failed`, `tests_skipped`, `tests_total` | Counts from the guard. A pass needs positive passing tests, a known total and zero failures. A suite that never reported is unproven. |
| `seed`, `log_digest` | Sampling seed and optional SHA-256 of the suite log. |
| `not_applicable_reason`, `risk_map_rule` | Explanation and matched rule number for an inapplicable suite. Version 1 refuses this outcome on T3. |
| `red_green` | Status, outcome, test IDs, base SHA and job URL. It is null here. The advisory job runs independently of the required checks. |
| `mutation` | Status, outcome, killed, survived, timeout, total, score and floor in percent, seed and allowlist digest. It is null here. This CI run does not run diff mutation. |
| `artifacts` | Names and SHA-256 digests of supporting artifacts, including the coverage archive when uploaded. |
| `verdict`, `reasons` | Computed pass or fail, and reasons for failure. A required failure, error or unproven suite fails the result. |

Exhaustive evidence covers every case in a finite set. Bounded evidence covers the cases up to a limit.
Here the bound is the suite selected by CI. Its count measures test cases, including a property test as one case.
Sampled evidence covers a selection and needs a seed.

## Check the source first

Use a trusted checkout for the checker. A file in the PR tree, a comment or a worker report has no provenance.
Find the run through the API. Check the repository, PR number, event, exact head SHA, workflow path, successful
conclusion and current attempt. Inspect the workflow revision and its scripts against the version you trust.
This repository runs code from the proposed change. Its workflow path alone cannot authenticate that code.

```sh
repo=OWNER/REPO
sha=EXPECTED_HEAD_SHA
gh api "repos/$repo/actions/workflows/ci.yml/runs?head_sha=$sha&event=pull_request" \
  --jq '.workflow_runs[] | [.id,.run_attempt,.path,.head_sha,.conclusion] | @tsv'
run=VERIFIED_RUN_ID
gh api "repos/$repo/actions/runs/$run"
gh api "repos/$repo/actions/runs/$run/artifacts" \
  --jq '.artifacts[] | [.name,.expired,.digest] | @tsv'
gh run download "$run" -R "$repo" -n "gate-result-$sha" -D evidence
python3 hosting/paperclip-hermes/tools/gate-result.py check \
  --expect-repo "$repo" --expect-sha "$sha" evidence/gate-result.json
```

Require one current artifact with that name. Match its run ID, attempt, tested commit and workflow ref to the verified run.
Reject missing evidence. Use `--require-tier-at-most T1` when the consumer may act only on T0 and T1.
The checker validates the v1 fields and recomputes the verdict. Signing the result is a possible later step.
