# Shared workflow runtime

`sf-workflow.py` and `sfwf/` use Python's standard library only. Every CLI inserts
its own tools directory before package imports because [isolated Python](https://docs.python.org/3/using/cmdline.html#cmdoption-I)
omits the script directory and user site-packages. Configuration is never read
from the runner's working tree.

## Self checkout and caller context

[The canonical fragment](../workflows/self-checkout.yml) is a bare steps list.
Jobs inherit literal `SF_WORKFLOW` from job env; step a has exactly
`SF_JOB_CONTEXT: ${{ toJSON(job) }}` and
`SF_GATE_CLEARANCE: ${{ vars.SF_MERGE_GATE_CLEARANCE }}` in that order.
It verifies four workflow fields, including the full immutable workflow ref,
and outputs repo and SHA. Step b checks out this repository under `sf/` with
credentials persistence disabled. OIDC jobs add step c, `self-verify`, which
compares those fields with the GitHub-issued `job_workflow_ref` and
`job_workflow_sha` before credential use. Missing fields refuse.
See [job context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context),
[job environment inheritance](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#env),
[reusable workflow configuration](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations)
and [OIDC](https://docs.github.com/en/actions/reference/security/oidc).
`print_context` prints one `SF_JOB_CONTEXT` line; `print_claims` prints one
`SF_OIDC_CLAIMS` line, never the bearer token.

The login table is identity-specific:

| Workflow | Identity | Accepted events |
|---|---|---|
| ph-plan | plan | pull_request with default-branch base; schedule or workflow_dispatch on default branch |
| sf-merge-gate | plan | pull_request with default-branch base |
| ph-tailnet-import | plan | workflow_dispatch on default branch |
| Every other pair | its held identity | schedule, workflow_dispatch or push on default branch |

Non-PR SHAs must be reachable from the default branch, verified with the
[compare API](https://docs.github.com/en/rest/commits/commits#compare-two-commits).
The [contents API](https://docs.github.com/en/rest/repos/contents#get-repository-content)
reads `config/instance.tfvars.json` and `config/targets/<name>.json` from the
caller repository at that verified `GITHUB_SHA`, with the job's `GITHUB_TOKEN`
and raw JSON Accept header. HTTP errors and malformed objects raise ConfigError.
Every job supplies `GITHUB_TOKEN: ${{ github.token }}` through job env.
Targets use the bootstrap schema: `subscription_resource_id`,
`resource_group_name`, `location`, `status`, `tenant`, `client_ids.vault`,
`client_ids.target`, `role_home_target`, `plan_inputs`, `authorization` and
`ops_workflow_refs`. Only `status == active` is active. Mint has no target twin.

## Static caller grammar

Run names follow `ph-<op> <target|all|push> <action|run>`; displayed job names
follow `<caller job> / <called job>`, for example `target-demo / host`,
`run / host` and `target-demo / rebuild`.

`callers.parse(text, caller)` accepts only the four basenames below and returns
CallerJob objects containing target, pinned uses, permissions and zero-based,
half-open line spans. Header text is exactly `callers.header(caller)`.
Dispatch target is optional string; ph-power declares a required start/stop
choice; ph-backup-verify declares optional boolean delegation_probe, default
false. Permissions are explicit block mappings. All job keys are ordered
`if`, `permissions`, `uses`, `with`; no aliases, anchors, flow style, tabs or CR.
The literal source repository is fixed. The four canonical job bodies are
[recorded together](tests/fixtures/policy/ops-caller-stanza.yml).

| Caller | Ordered with entries |
|---|---|
| ph-ops.yml | target: demo |
| ph-cost-guard.yml | target: demo |
| ph-power.yml | target: demo; action: `${{ inputs.action }}` |
| ph-backup-verify.yml | target: demo; delegation_probe: `${{ inputs.delegation_probe == true }}` |

The boolean comparison is false for null schedule inputs; dispatch preserves
boolean inputs. See [expression operators](https://docs.github.com/en/actions/reference/workflows-and-actions/expressions#operators)
and [inputs context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#inputs-context).
The monitor caller is deliberately excluded; PR3 checks its line diff.

## Assumptions for live probes

- P12: hosted reusable jobs expose all four `toJSON(job)` workflow fields. The
  documented job context does not establish them; missing values fail closed.
- P16: `vars.SF_MERGE_GATE_CLEARANCE` reaches both instance-called reusable jobs
  and ruleset required-workflow runs. The latter is undocumented. An empty
  clearance latches in PR3. [Variables](https://docs.github.com/en/actions/reference/workflows-and-actions/variables)
  are caller-repository data and never become shell or expression text.
- The caller job's GITHUB_TOKEN can read raw caller repository contents at the
  verified SHA from a reusable workflow. An HTTP failure refuses configuration.
