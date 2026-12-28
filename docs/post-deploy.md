# Verify a deployment and roll it back

Call [sf-post-deploy.yml](../.github/workflows/sf-post-deploy.yml) after a successful deploy.
Before replacing a healthy release, read its live digest and save it as a deploy job output.
Pass that digest as `previous_digest`. On a first deploy there may be no known good release.
The example skips verification on a first deploy or a redeploy of the same digest. In either case there is no smoke check or automatic rollback.
The caller must grant exactly `contents: read` and `issues: write` on the calling job.
GitHub checks both permissions at startup, even with `open_alert: false`.

```yaml
jobs:
  verify:
    needs: deploy
    if: needs.deploy.outputs.last_good != '' && needs.deploy.outputs.last_good != needs.deploy.outputs.digest
    permissions:
      contents: read
      issues: write
    uses: agenticcodingops/software-factory/.github/workflows/sf-post-deploy.yml@<40-character SHA> # vX.Y.Z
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

Use the full commit SHA of a release that contains the workflow. Replace the example endpoints with your own. Both digests must start with `sha256:` followed by 64 lowercase hex digits.
Use 1 to 31 lowercase letters, digits or hyphens for the target. Start with a letter or digit.
Set `environment` to use the caller's protection rules. This workflow never approves environments.
A required review or wait timer on this job delays both verification and rollback while the new release is live.
Rejecting the review prevents both. For unattended rollback, leave `environment` empty or use a verification environment without a wait or required review.

## Commands and timing

The commands run with the caller's trust. Use reviewed commands and trusted events.
A clean process environment limits accidental disclosure. Both steps still run as the same runner user.
The working directory contains the pinned factory checkout in `sf/`. The caller's files are not checked out.
Bash runs each command with `-euo pipefail`. Each command gets a fresh `HOME` directory under `RUNNER_TEMP`. It is removed after the command ends.
Its `PATH` is `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`. It also gets
`SF_ARTIFACT_DIGEST`, `SF_PREVIOUS_DIGEST`, `SF_TARGET`, `SF_PHASE` and a one-based `SF_ATTEMPT` within its phase.
The optional secrets `smoke_secret` and `rollback_secret` reach only their own steps as `SF_SMOKE_SECRET` and
`SF_ROLLBACK_SECRET`. After each command, its output goes to the job log with runner commands disabled.
A public repository has a public job log. GitHub hides only values it knows as secrets. Keep credentials out of diagnostics.
The record, outputs, summary and alert contain no command output. The alert token belongs to a separate job.

| Input | Default | Range |
| --- | --- | --- |
| `smoke_attempts` | 5 | 1–20 |
| `smoke_interval_seconds` | 10 | 1–300 |
| `smoke_timeout_seconds` | 60 | 1–600 |
| `rollback_timeout_seconds` | 900 | 1–3600 |
| `bake_seconds` | 300 | 0–3600 |
| `bake_interval_seconds` | 30 | 5–600 |

The first zero exit ends warm-up. After that the verifier waits between probes and runs a final smoke at the end of the bake window.
A zero window skips the bake. Exhausted retries or one failed bake probe starts rollback.
Exit 126 (cannot execute) or 127 (command missing) counts as a failure too.
On timeout the verifier sends SIGTERM to the command's Linux session. After two seconds it sends SIGKILL to survivors,
including children in other process groups. Run commands in the foreground and keep children in that session.
A timeout counts as exit 124 even if a signal handler exits zero.
Before starting smoke, the verifier refuses timings that could take more than 355 minutes.
This budget includes retries, waits, the final bake probe, rollback and process cleanup. Five minutes remain for job setup and upload.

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
The verifier tries rollback at most once per job attempt. If the run is cancelled, the job times out, or the verifier or runner fails
between smoke and rollback, rollback does not start. If it stops during rollback, the effect is unknown.
Re-running the failed job runs smoke again and may run rollback again. A successful upload replaces the previous artifact.
A blind rerun is unsafe. Inspect the target first. Confirm that the target still runs the expected digest and that repeating rollback is safe. A newer deploy may already be live.
With `open_alert: true` (default), the alert job links the run in an `ops-alert` issue, including when the result is missing.
If GitHub cannot start the job or deliver the issue, the run itself needs attention.

`gate_result_artifact` names the uploaded `post-deploy-<head_sha>-<target>` artifact. Use one verification per target and SHA in a run.
`rollback_count` reports the invocation count in the completed record. The [schema](../factory/schemas/post-deploy.v1.json)
includes each attempt and the counts for each phase. To check a downloaded record against the schema and recompute its result, run:

```sh
python3 -I hosting/paperclip-hermes/tools/sf-workflow.py post-deploy check post-deploy.json
```
