# Verify a deployment and roll it back

Call [sf-post-deploy.yml](../.github/workflows/sf-post-deploy.yml) after a successful deploy.
Pass the digest you deployed and the different digest of the last known good release.
The caller must grant exactly `contents: read` and `issues: write` on the calling job.
GitHub checks both permissions at startup, even with `open_alert: false`.

```yaml
jobs:
  verify:
    needs: deploy
    permissions:
      contents: read
      issues: write
    uses: agenticcodingops/software-factory/.github/workflows/sf-post-deploy.yml@91d060e9de46d78ac1775809ae645d045efd5d91 # post-deploy v1
    with:
      target: staging
      environment: staging
      artifact_digest: ${{ needs.deploy.outputs.digest }}
      previous_digest: ${{ needs.deploy.outputs.last_good }}
      smoke_command: |
        actual=$(curl -fsS https://staging.example.com/health/digest)
        test "$actual" = "$SF_ARTIFACT_DIGEST"
      rollback_command: |
        curl --fail-with-body -X POST -H "Authorization: Bearer $SF_ROLLBACK_SECRET" \
          --data-urlencode "digest=$SF_PREVIOUS_DIGEST" https://staging.example.com/rollback
    secrets:
      rollback_secret: ${{ secrets.STAGING_ROLLBACK_TOKEN }}
```

Replace the example endpoints with your own. Both digests must start with `sha256:` followed by 64 lowercase hex digits.
Use 1 to 31 lowercase letters, digits or hyphens for the target. Start with a letter or digit.
Set `environment` to use the caller's protection rules. This workflow never approves environments.

## Commands and timing

The commands run with the caller's trust. Use reviewed commands and trusted events.
A clean process environment limits accidental disclosure. Both steps still run as the same runner user.
The working directory contains the pinned factory checkout in `sf/`. The caller's files are not checked out.
Bash runs each command with `-euo pipefail`. The command gets a system PATH,
`SF_ARTIFACT_DIGEST`, `SF_PREVIOUS_DIGEST`, `SF_TARGET`, `SF_PHASE` and a one-based `SF_ATTEMPT` within its phase.
The optional secrets `smoke_secret` and `rollback_secret` reach only their own steps as `SF_SMOKE_SECRET` and
`SF_ROLLBACK_SECRET`. Command output is discarded. The alert token belongs to a separate job.

| Input | Default | Range |
| --- | --- | --- |
| `smoke_attempts` | 5 | 1–20 |
| `smoke_interval_seconds` | 10 | 1–300 |
| `smoke_timeout_seconds` | 60 | 1–600 |
| `bake_seconds` | 300 | 0–3600 |
| `bake_interval_seconds` | 30 | 5–600 |

The first zero exit ends warm-up. After that the verifier waits between probes and runs a final smoke at the end of the bake window.
A zero window skips the bake. Exhausted retries or one failed bake probe starts rollback.
A timeout kills the command's process group and counts as exit 124. The same timeout bounds rollback.
Choose timings that leave room for rollback and upload within the six-hour job limit.

## Read the result

| Output `result` | Meaning |
| --- | --- |
| `passed` | Warm-up and bake passed. |
| `rolled-back` | Verification failed. The rollback command exited zero. |
| `rollback-failed` | Verification failed. Rollback failed or timed out. Inspect the target now. |
| `invalid` | Inputs failed validation. Neither command ran. |
| Empty | The run did not publish a complete result. Inspect the target now. |

The job fails on a failed deployment. Self-tests can set `fail_job_on_failure: false` to inspect a completed rollback.
Invalid inputs, interrupted runs and upload errors still fail or cancel the job.
The verifier tries rollback at most once in a job attempt. If the runner dies between smoke and rollback,
rollback may never start. If the runner dies during rollback, its effect is unknown. Inspect the target before starting another run or rerun.
With `open_alert: true` (default), the alert job links the run in an `ops-alert` issue, including when the result is missing.
If GitHub cannot start the job or deliver the issue, the run itself needs attention.

`gate_result_artifact` names the uploaded `post-deploy-<head_sha>-<target>` artifact. Use one verification per target and SHA in a run.
`rollback_count` reports the invocation count in the completed record. The [schema](../factory/schemas/post-deploy.v1.json)
includes each attempt and the counts for each phase. To check a downloaded record against the schema and recompute its result, run:

```sh
python3 -I hosting/paperclip-hermes/tools/sf-workflow.py post-deploy check post-deploy.json
```
