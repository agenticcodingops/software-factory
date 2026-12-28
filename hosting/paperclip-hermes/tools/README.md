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
and outputs repo and SHA. Owner and repository components made only of dots
are refused before any outputs are written. Step b checks out this repository under `sf/` with
credentials persistence disabled. OIDC jobs add step c, `self-verify`, which
compares those fields with the GitHub-issued `job_workflow_ref` and
`job_workflow_sha` before credential use. Missing fields refuse.
See [job context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context),
[job environment inheritance](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#env),
[reusable workflow configuration](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations)
and [OIDC](https://docs.github.com/en/actions/reference/security/oidc).
`print_context` prints one `SF_JOB_CONTEXT` line; `print_claims` prints one
`SF_OIDC_CLAIMS` line, never the bearer token. In sf-merge-gate.yml a failure to get
the claims is only a warning, so ref-bump-check still runs.

The login table is identity-specific:

| Workflow | Identity | Accepted events |
|---|---|---|
| ph-plan | plan | pull_request with default-branch base; schedule or workflow_dispatch on default branch |
| sf-merge-gate | plan | pull_request with default-branch base |
| ph-tailnet-import | plan | workflow_dispatch on default branch |
| Every other pair | its held identity | schedule, workflow_dispatch or push on default branch |

Every configuration SHA must be reachable from the default branch, verified with the
[compare API](https://docs.github.com/en/rest/commits/commits#compare-two-commits).
The [contents API](https://docs.github.com/en/rest/repos/contents#get-repository-content)
reads `config/instance.tfvars.json` and `config/targets/<name>.json` from the
caller repository at the verified PR `pull_request.base.sha` for PR events
(never the head or merge SHA), or verified `GITHUB_SHA` for other events,
with the job's `GITHUB_TOKEN`
and raw JSON Accept header. HTTP errors and malformed objects raise ConfigError.
Every job supplies `GITHUB_TOKEN: ${{ github.token }}` through job env.
Targets use the bootstrap schema: `subscription_resource_id`,
`resource_group_name`, `location`, `status`, `tenant`, `client_ids.vault`,
`client_ids.target`, `role_home_target`, `plan_inputs`, `authorization` and
`ops_workflow_refs`. Only `status == active` is active. Mint has no target twin.
Every tailnet lint and plan takes the operator from `tailnet_operator_login` in
`config/instance.tfvars.json` (`name@domain`; missing or malformed refuses with
`instance-setting-missing`), never from `bootstrap.json` `operator_login`, the GitHub login.

## Static caller grammar

Run names follow `ph-<op> <target|all|push> <action|run>`, and an automatic
ph-power stop appends a space and `session-<start run id>`; displayed job names
follow `<caller job> / <called job>`, for example `target-demo / host`,
`run / host` and `target-demo / rebuild`. The resolve job of ph-move also names its
two targets: `run / resolve demo to sample`.

`callers.parse(text, caller, source=callers.SOURCE)` accepts only the four basenames below and returns
CallerJob objects containing target, pinned uses, permissions and zero-based,
half-open line spans. Header text is exactly `callers.header(caller)`, or for
ph-power the pre-session `callers.LEGACY_HEADERS` text until bootstrap restages
it (issue 107); `callers.binds_session(text)` is true only for the current
header, and ph-host-monitor sends `session` only then.
Caller [schedules](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule)
use UTC and follow ADR 0001 lines 407, 409 and 410: ops uses
`0 7-23/2 * * *`, cost guard `0 7 * * *`, backup verify `0 7 * * 0`.
The ADR specifies daily/weekly frequencies without times; 07:00 UTC and Sunday
are explicit assumptions. ph-power remains dispatch-only. Empty schedule inputs
render run names as `ph-<op> all run`.
Dispatch target is optional string; ph-power declares a required start/stop
choice and an optional string `session` (the run id of the ph-power start an
automatic stop ends; ph-power reads it from the dispatch event and refuses any
value other than a decimal run id, or a session with `start`); ph-backup-verify declares optional boolean delegation_probe, default
false. Permissions are explicit block mappings. All job keys are ordered
`if`, `permissions`, `uses`, `with`; no aliases, anchors, flow style, tabs or CR.
The source is a validated literal owner/repository name; forks pass it by keyword.
The default source remains unchanged. The four canonical job bodies are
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

### Instance template callers

`templates/instance/.github/workflows/` holds the ten non-ops callers (PR13); bootstrap stages the
four ops callers per target with `ops_stanza`, the text `ops_callers` built before. Each template
caller has top-level `permissions: {}` and one job `run` whose permissions are the union of the
reusable workflow's job permissions (rule C6), and it pins
`agenticcodingops/software-factory/.github/workflows/<same basename>` at the all-zero SHA with a
placeholder tag; `bootstrap.render_template` replaces both with the verified release, and
`renovate/default.json` keeps this repository's Renovate off `templates/**`.

| Caller | Triggers (cron in UTC) | Required dispatch inputs | Extra permissions beyond the common set |
|---|---|---|---|
| ph-deploy | push to main on `config/**` (not `config/receipts/**`) and the caller; dispatch | none | none |
| ph-restore | dispatch | phase (`restore.PHASES`) | none |
| ph-vault-move | dispatch | phase (fence, barrier-check, switch, verify) | `contents: write` |
| ph-teardown | dispatch | mode (`teardown.MODES`) | none |
| ph-plan | pull_request on `config/**`, `.github/**`; `0 6 * * *` | none | `statuses: write` |
| ph-tailnet-import | dispatch | none | none |
| ph-move | dispatch | phase (`move.PHASES`) | none |
| ph-rotate-age | dispatch | target, fingerprint | none |
| ph-selftest | dispatch | target | `contents: write` |
| ph-host-monitor | `*/15 * * * *`; dispatch | none | `actions: write`, `statuses: write`; no `pull-requests` |

The common set is `actions: read`, `contents: read`, `id-token: write`, `issues: write`,
`pull-requests: read` and `statuses: read`. Dispatch inputs reach the runtime through the event
(`ops.event_input`), not only through `with:`, so every caller dispatch input carries the reusable
input's exact name and `with:` passes it as `${{ inputs.<name> }}` (booleans as
`${{ inputs.<name> == true }}`); `ops.park_dispatch` and bootstrap's ph-rotate-age and ph-vault-move
dispatch bodies send only those names. Run names follow rule C1: `ph-<op> ${{ inputs.target }} run`
for callers with a target input, otherwise `ph-<op> all run`. A push ph-deploy run renders an empty
target, which `monitor.NAME` cannot parse; the monitor maps such a run to every target (fail-safe)
for cancellation alerts and queue accounting only. The approval reaper cancels a waiting run only
when a waiting job resolves to the blocked target (`monitor.resolved`: a `target-<name>` job, or a
`run` job under a title naming an active target); otherwise, as for a push ph-deploy or a
`ph-move all run`, it only reports the run in the Status issue.
The monitor runs every 15 minutes and on dispatch instead of on `workflow_run` (PR6 deviation P-E):
the trusted-context table accepts only schedule, dispatch and push for it.
Its queue count holds only runs of the ops and production files that take a host group, and it reads
jobs only for those. A pending run of such a file whose target is unknown counts for every target.
It uses one run listing per pass to find what is already covered, and always lists the runs again
just before a dispatch. A cancelled `ph-power` stop without a session is requested again until a
later stop without a session succeeds, at most 3 failed attempts since the newest cancelled one. A
session stop does not count, because it can succeed and leave the host running. A start of the target
requested after it prevents the retry: a successful start closes the alert, a start still in flight
only holds the retry back, and one that did not succeed leaves a `stop-outstanding` alert, because the
host may be running. `ph-ops` and `ph-cost-guard` runs that failed are not retried.

The monitor requests a session stop for every `ph-power` start whose host job ran, also when the start
failed, at `daily_run_hours` after that job began. So a start that fails after the boot is still stopped
on time, and a repeated start does not postpone the stop. A start cancelled in the queue or refused
before its host job ran gets no stop. `ph-power` then reads the receipts: a start that wrote none owns
no session, so its stop run ends green with `session-unopened`, unless the host is due by its own
limits. If the host is due within 45 minutes, the start may have booted it and lost its receipt: the run
then stops the host or fails with `session-not-due`, and the monitor's next attempts stop it. It fails
with `session-unverified` when a start or stop receipt is unreadable or invalid. If the VM booted more
than 45 minutes after its start job began and the receipt was lost, the stop run ends green while the
host still runs, and the `ph-ops` backstop stops it. The same happens when ARM gives no start time and
`ph-ops` first saw that VM more than 45 minutes after the start job began.

`ph-ops` writes one start receipt with `observed: true` for a running VM when ARM gives no start time and
no start receipt of this VM is open, for example after a start in the portal. The runtime limits then
count from that first sight. An observed start opens no session, and an earlier `ph-power` receipt goes
before it, so it never postpones a stop.

A host with `"always_on": true` in `config/host-<t>.tfvars.json` runs 24 hours a day (issue 211).
`config.always_on_value` is the only decision: a JSON `true` in the host file of a target that is not a drill.
Every other value, a file that cannot be read and the same key in `config/instance.tfvars.json` keep the daily
stop. Terraform would convert the string `"true"` to a bool, so each workflow that plans the host stack takes its
variables from `config.load_host_variables` or `config.host_variables`, never from the raw file. For such a host:

- `ph-ops` stops it only for its `expires` date or the cost forecast. `ph-cost-guard` and the operator's own stop
  do not change. The monitor requests no session stop, and a session stop that still arrives ends green with
  `stop: skipped: always-on`.
- `stop_due_at` in a start receipt is 30 days after the start, and nothing stops the host at that time. `ph-ops`
  writes a new observed start when the newest open one is over 30 days old, because receipts older than 47 days are
  not read. After `always_on` is turned off, the next `ph-ops` run stops a host that has run over 14 hours.
- The dead-man limit is at least 26 hours, because two nightly backups are 25 hours apart when the clock goes back.
  Over the limit, `ph-ops` takes one backup itself, but only in its duty window, in normal mode, with a good backup
  credential and with no unfinished operation on the host. A failed one opens `backup-failed` and not `dead-man` too.
  `ph-backup-verify` accepts a day without a backup if the two backups around it are within the same limit. If the second
  one came later, but early enough to be the catch-up (at most 18 hours over the limit, and under 46), it prints a line.
  Any other missed day is a finding. A stop without a backup leaves `dead-man` when a later backup exists.
- `host-off` is open while the host exists and does not run. No workflow starts it again.
- `ph-plan` estimates 24 hours a day. `ph-plan` and `ph-deploy` refuse the setting without `operator_email` and the
  three values of `alert_application`, and with `budget_webhook` false. `ph-deploy` also refuses it before the first install and the handoff of the ops
  callers are complete, and a VM that `ph-restore` or `ph-move` makes keeps the daily shutdown until a later `ph-deploy`,
  because until then no ops workflow is sure to stop it. `ph-deploy` still refuses from 150 minutes before `shutdown_time`, because the
  nightly backup starts 45 minutes before it.

Receipts are read newest first, for at most 20 minutes. Those not read by then count as unreadable, so a
slow vault does not use up the time that a stop needs.

A stop sends a failed deallocation request once more and reads the power state ten times, 30 seconds apart.
When Azure answers slowly, no further read begins after 10 minutes. If
the VM is still not deallocated, the run fails and opens `stop-outstanding`. The alert says when the
applications are already stopped, and the next run that finds the VM deallocated closes it. If the
request completed but no read worked, the run writes the stop receipt and ends red. A stop of a host that
did not answer is still reported as a stop without a backup if a receipt shows an earlier one of this VM.
A run that started a stopped VM itself, for example ph-deploy or ph-rotate-age, stops it again in the same
way, also when the pre-stop backup or its receipt failed (`deploy.restore_power`). It writes no stop receipt
if the VM never started.

A start repeated with GitHub's "Re-run jobs" keeps its run id, so all its attempts share one session. The
monitor reads the jobs of every attempt and gives each its own deadline. A session stop counts only for
deadlines before it was requested, and an operator stop only for attempts that began before it. When the
stop for an earlier attempt finds that a later one opened the session, and more than 45 minutes are left,
it ends green with `session-repeated`, and the monitor asks again at the later deadline. With 15 to 45
minutes left the run fails with `session-not-due`, and the monitor's next attempts stop the host.

Squat detection covers every workflow, not only the `ph-*` callers, because a concurrency group is
repository-wide and any workflow can name an `sf-host-*` group. So a PR that adds or edits another
workflow gets a red advisory ph-plan and a `group-squat-suspect` alert, and so does an active run of
such a workflow from a branch. This is by design: review the file, then close the alert.

Files that bootstrap stages are the exception in ph-plan (`squat.staged`), because the first install
would otherwise open an alert for each of them. The exception looks only at the content, so it is the
same on a new and on an installed instance:

- A new template caller passes only if it equals the template of the release that runs the check and is
  pinned to that commit.
- `sf-bootstrap-probe.yml` passes only if every line follows the bootstrap generator, with
  `probe_only: true`, and every pin is that release or an earlier commit of the same source.

One changed byte brings the alert back. The monitor has no such exception.

ph-plan does not open `merge-gate-missing` for the very first bootstrap pull request. A missing
CODEOWNERS file is not enough for that: `main` must also have no file in `.github/` or `config/` and no
`bootstrap.json`, and the clearance variable must not exist. The credential-free latch job does not know
this case, so it fails on that one pull request.

While `main` names no target and no commit on it ever held a file in `config/targets/`, ph-plan and
ph-host-monitor end green with a line that says so. The monitor also accepts missing ops callers, as long
as no commit on `main` ever held one of the four and `workflow_refs` names no ops ref. It then only
reports. If the targets or the callers are removed later, both workflows fail.

The monitor closes `merge-gate-missing` when the gate is as configured, the rulesets receipt is on
`main`, the clearance fits and there is no latch status. It cannot read pull requests, so it does not
repeat the history check of a login. The closing text says to run `gate-clear` if a login still refuses.

ph-plan reads `mode`, `hardening_applied`, `tailnet_operator_login`, `non_operator_login` and
`isolation_destinations` from the trusted base, also on a pull request. A PR that changes one of them
does not show the effect in its tailnet plan; the first plan after the merge does. The policy text and
`config/tailnet/import.json` do come from the PR head. A missing or malformed host file on the base
leaves that host unplanned with a `no base values` line; the other stacks are still planned.

ph-tailnet-import writes the live policy and the tailnet settings unredacted to its job summary, so
that you can copy them into the two files. It assumes a private instance repository: in a public one,
anyone could read them.

`templates/instance/optional/claude.yml` repeats the pinned `uses:` lines of this repository's
`.github/workflows/claude.yml`; `test_instance_fixture.py` ties them, so a Renovate bump of the root
file fails CI until the template copy is updated by hand in the same PR.

## Assumptions for live probes

- P12: hosted reusable jobs expose all four `toJSON(job)` workflow fields. The
  documented job context does not establish them; missing values fail closed.
- P16: `vars.SF_MERGE_GATE_CLEARANCE` reaches both instance-called reusable jobs
  and ruleset required-workflow runs. The latter is undocumented. An empty
  clearance refuses logins and appends no latch status. [Variables](https://docs.github.com/en/actions/reference/workflows-and-actions/variables)
  are caller-repository data and never become shell or expression text.
- The caller job's GITHUB_TOKEN can read raw caller repository contents at the
  verified SHA from a reusable workflow. An HTTP failure refuses configuration.

## Workflow policy and lint exception E1

`check-workflows.py` retains the tree-wide immutable pin/explicit permissions
checks and invokes `workflow_policy.py` for `ph-*` reusable workflows,
sf-merge-gate and template callers. Rules a-n and p-s implement trigger,
permissions, environments, identity allowlists, probe isolation, host locks,
exact opening bytes, entry-point restrictions and latch plumbing. C1-C6 enforce
thin callers and the exact union of called permissions. It passes before any
ph-* workflow exists. No later workflow is implemented here.

Rule h resolves Python string bindings within each function and its enclosing
scopes. It conservatively keeps all assigned values within a scope, so a later
GET assignment cannot hide a possible POST to a pull request endpoint. A
separate function's GET-only calls remain permitted.
Defaults and decorators use the enclosing scope; methods do not inherit class
attribute bindings as local names. `global` and `nonlocal` assignments bind the
declared owner's scope, and lookups follow each enclosing scope's declarations.
Residual: values are tracked only for plain assignments. A path bound through a
for or comprehension target, unpacking, walrus, `+=` or `with ... as` is unknown,
so a call on it is not seen as a pull request endpoint unless the raw-text check
finds POST and /pulls on one line. An unknown method still fails closed.

Host jobs need resolve, set the resolved SF_TARGET and hold exactly
`group: sf-host-${{ needs.resolve.outputs.target }}`, `cancel-in-progress: false`,
`queue: max`. Hostless/probe jobs hold no group except the exact
`sf-host-monitor`, cancel false block on ph-host-monitor's monitor job.
[Concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)
is a static check: job context exposes no concurrency field. There is no runtime
concurrency-group check. Host jobs never depend on another host job.

Rule n indents every nonempty fragment line to the job's step column and compares
opening bytes, including quoting, key order, comments and whitespace. PR3 may call
`workflow_policy.register_hook(name, job=..., opening=..., runs=[...])` to register
its classify and gate openings and their rule-q run text. Hooks work only in
sf-merge-gate.yml. They never loosen selfref.CHECK for ph-* files.

E1 is the sole new exception: `.github/actionlint.yaml` contains only a paths
entry for `.github/workflows/ph-*.yml` and the diagnostic regex
`unexpected key "queue" for "concurrency"`. Remove E1 once actionlint supports
queue. Offline actionlint 1.7.7 confirms path scoping and accepts both self-step
env expressions (P5b). See [configuration](https://github.com/rhysd/actionlint/blob/main/docs/config.md),
[issue 657](https://github.com/rhysd/actionlint/issues/657) and
[issue 705](https://github.com/rhysd/actionlint/issues/705).
zizmor has two exceptions in `zizmor.yml`: the artipacked entry `claude.yml:41` and E2
(`release-notes-gate.yml:3`, dangerous-triggers). P6 (PR13, zizmor 1.16.3): the CI command
`zizmor --offline --strict-collection .` collects the ten template callers and reports nothing on
them, so E3 is absent. A scratch `workflow_run` on the template monitor or `pull_request_target`
on the template ph-plan is reported as dangerous-triggers, so either needs a trusted-context
change and a P6 re-run. See [zizmor configuration](https://docs.zizmor.sh/configuration/).
Renovate's additive [managerFilePatterns](https://docs.renovatebot.com/configuration-options/)
covers the fragment; its bare list has two-space indentation so Renovate 45.1.0
can extract the checkout line. Rule n preserves those bytes and adds only the
relative job indentation. Ordinary checkout updates include both workflow and
fragment with identical new versions and digests; gate streams stay separate.

### Expected host jobs

| Files | Host jobs |
|---|---|
| ph-deploy | `deploy` |
| ph-ops, ph-power, ph-cost-guard, and every other single-host-job file | `host` |
| ph-restore | `rebuild`, `restore` |
| ph-vault-move | `fence`, `verify` (barrier-check and switch are hostless) |
| ph-move | `prepare`, `fence`, `restore`, `authorize`, `release-source`, `cutover`, `decommission` |
| ph-backup-verify, ph-plan, ph-tailnet-import, ph-host-monitor | none (hostless) |

A phase-conditioned host job's ID is the phase; every other host job is `host`
and has no name key. ph-deploy's single host job is `deploy`, matching
`azure.PIN_JOBS`; workflow-policy rule c enforces it.

## Host command and initialization contract

The owner is `wp6/host-agent`, merged in PR #25 for issue 7. Consume the checkout's
[contract.json](../terraform/modules/host/bootstrap/contract.json) at runtime;
see its [machine contract and ordering](../terraform/modules/host/bootstrap/README.md).
The agent has exactly recipient, fetch SHA with optional --prepare-only, and
status. It works without a kit checkout. Agent timeoutInSeconds exceeds each
contract maximum; exit outcomes come from the contract. Readiness maps running
or unknown cloud-init to retry-later; error, missing key or unavailable agent
to agent-unavailable; a digest mismatch refuses. `runcmd.require_source` refuses `source-mismatch`
before each agent fetch and each `sfctl upgrade`, and once before an upgrade changes anything, when the host's `source` is not the verified
`workflow_repository` (an agent from before this setting reports none and counts as upstream); Terraform always gets that repository as `source_repository`.
The re-authorization of a restored host and `ph-move phase=authorize` make that first check before they deliver a
credential, take a backup or upgrade. If the run had started the VM, its cleanup still starts the services and tries the
backup before the stop. Recipient reads always use the
agent. No delivery-recipient kit entry exists in this runtime.

All kit commands use `/opt/software-factory/current` (`$KIT` below), the link to the
active kit directory, and validated argv, never downloaded scripts. Full initialization is exactly
`bash $KIT/bootstrap.sh --non-interactive /data`. Timer configuration is exactly
`$KIT/sfctl configure-host`. Neither accepts --prepare-only; preparation belongs
to the agent's fetch. The remaining allowlist mirrors the merged sfctl,
backup.sh and restore.sh interfaces. `sfctl configure-install`, which writes the settings of a first
install, is allowed only in normal mode, with all seven flags in the order of `runcmd.INSTALL_SETTINGS`
and without ciphertext. For another provider of Hermes than OpenAI, `--hermes-provider` follows, and for
`azure-openai` then `--hermes-azure-resource` (`runcmd.INSTALL_PROVIDER_SETTINGS`). `RunCommand.run` also refuses a `--target` that is not its own and a `--vm-id`
that is not the live VM. A test keeps the patterns equal to the kit's. Recovery allows only status, health,
set-backup-credential followed by a canary, rollback, recover and the exact
pre-stop backup with a required stop-operation-id and optional paired target
and full ARM VM resource ID. Initialization is forbidden in recovery.

[Managed Run Command](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command-managed)
resources are deleted in finally; protected parameters require Ciphertext.
Self-test 1 sends `sf-echo-check`: one fixed script (`runcmd.ECHO_SCRIPT`) that only searches `/var/lib/waagent` for its own
protected parameter, a random dummy value. It prints a SHA-256 and a result code, never the value.
Azure can end the operation minutes after the script, so the create call waits 10 minutes longer than the
script may run (`runcmd.GRACE`). If the call still fails, the result is read once more, and a script that
still runs is waited for until the same limit. A result that began before the call is refused.
The CLI takes the parameter as one `ciphertext=<base64>` item; it does not read JSON there. The named
protected `ciphertext` is read from its environment variable and base64
decoded into command stdin. A cleanup failure after an instanceView result keeps
that command's exit code/output and sets `CommandResult.cleanup_failed`; callers
must handle the leftover resource without repeating the completed command.
The wrapper also emits an ERROR record through the `sfwf.runcmd` logger with
the target and resource name. It appears on stderr by default and remains
visible when agent, kit-status or health helpers return parsed output. Callers
can route that record to an alert or Status line; reconcile deletion without
repeating the completed command. Logging uses the standard library's
[logging API](https://docs.python.org/3/library/logging.html).
A cleanup failure without a result remains `RunCommandTransportError`.
The health parser reads one JSON object line. A completed failed command or no
JSON produces None; ARM/timeout/missing-instanceView transport failures raise
RunCommandTransportError.

`host_initialized(status, resource_id, timeCreated)` returns backup only for a
successful data backup with the full matching ARM ID (case-insensitive),
completed at or after this VM's creation. A completed restore at or after
creation returns restore if the backup test fails; all other states return
None. The restore result is transient: a canary rewrites last-op and an upgrade
journal rewrites it without a backup. Callers must turn restore into backup via
a data backup with --vm-id before any canary, upgrade or non-data backup.
A retained disk's pre-rebuild backup cannot initialize a newly created VM.

## Recipient pinning protocol

The sf-delivery-recipient tag is the sole authority for encryption of SAS,
Tailscale join keys and restore read SAS. VM/tag write belongs only to deploy
(and its tenant twin) and the subscription Owner. Ops and restore have SF Host
Operator (read/start/deallocate/runCommands); the deallocator can only
deallocate. Root on the current instance is outside the model. A CURRENT tag's
writer is not checked: within the model only deploy writes it. Activity Log
checks are defence in depth against Owner/out-of-run commands and external
VM-only writers. They are not a substitute for this role model.

Tag values are strictly `<age recipient>;vm=<properties.vmId>`: lowercase age
alphabet and a normalized lowercase GUID, 102 characters. CURRENT means the
GUID equals the live vmId. Another GUID or malformed value is STALE; missing
is ABSENT. The ARM resource ID is stable across a rebuild and cannot bind a
recipient. Every delivery requires CURRENT and the same agent recipient;
anything else raises RecipientMismatch and delivers nothing. See the
[VM GET schema](https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/get)
and [RG VM listing](https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/list).
Exactly one VM is required; no VM signals fresh render; two VMs refuse.

`pin_recipient(target, host_apply, now=...)` derives its operation from verified
OIDC job workflow, GITHUB_JOB and environment. Only ph-deploy/deploy/production,
ph-restore/rebuild/production and ph-move/prepare/production are permitted.
The latter pins to_target and uses its deploy twin. The host/target guard and
this job's HostApplyResult run/attempt/job stamp are checked before ARM reads.
Nothing from an earlier job is accepted. The caller supplies completed
installation lookup and intended kit_commit to host_apply.

A CURRENT tag never repins. Read agent status and recipient, compare, then
return kept only while the phase is unfinished: no approved SHA/completion
record for first-install; no destination approval for prepare; for rebuild,
current is null, or current equals the intended fetch SHA and kit status is
uninitialized for this VM. Rebuild only calls sfctl when current is set.
Phase completion refuses with the operation's upgrade/no-rebuild/already-
authorized guidance. This branch never reads Activity Log.

ABSENT or STALE reads status S1, recipient, status S2. The JSON bytes must be
identical. Running/unknown cloud-init retries without alert; cloud-init error
or a missing delivery key is agent-unavailable. Unsafe keys and other failed
pristine fields are recipient-unproven. No sfctl runs on this branch.

B1 requires a saved plan create/replacement, successful apply, changed or absent
pre-vmId, and live vmId equal to the immediate post-apply result. B2 handles
every other case: an unfinished first install/prepare, proven creation and all
subsequent VM/child events, and age at most 168 hours. Rebuild has no kit-status
precondition on B2. No run-attempt counter or receipt authorizes pinning.

Concurrent tag changes permit at most two re-entries, each taking fresh read
watermarks. Continued changes refuse with `recipient-unproven`.

`clear_recovery_tags(target, approved=..., recovery_sha=..., recovery_until=...)`
is the public writer that removes `sf-recovery-sha` and `sf-recovery-until`
(issue 83 P-L), beside `set_protocol_tags`, `set_maintenance` and
`pin_recipient`. Only the verified ph-deploy/deploy/production job may call it
(`azure.RECOVERY_REMOVER_JOBS`; ph-move's authorize writes no recovery tags).
It refuses `tags-changed` unless `sf-approved-sha` equals `approved` and every
present recovery tag equals its expected value, deletes only the present
name=value pairs through the private `_delete_tags` (`az tag update --operation
Delete`), and reads the VM back: same `vmId`, approved unchanged, no recovery
key left. It returns `absent` when neither tag exists. An expired
`sf-recovery-until` is accepted, because removal only removes authority.
`deploy.clear_recovery` re-reads the tags, the four caller entries at main's
live head (`deploy.main_callers`: one freshly resolved main commit, not the
dispatch commit that `deploy.caller_entries` reads) and the host health right
before calling it, and refuses `tags-changed` unless every entry is at the
approved SHA. `move.main_callers` delegates to the same function.

Both require pristine P: cloud_init done, delivery_key ok, current null,
checkouts empty, truncated false, last null and the expected agent SHA-256.
B1's expected digest is the fresh saved plan digest and must equal the checkout
contract. B2 derives it from the custom_data bytes accepted by plan-guard in
this job: strict base64 outer decoding, LF UTF-8, exactly one fixed agent path,
exact gz+b64 encoding and an unquoted, unwrapped base64 content line, then
strict decoding, gunzip and hashing. No receipt digest is used. P relies on
agent/host integrity: unreadable last.json can report null and a failed install
scan can report empty checkouts. It is not tamper evidence.

B2 queries every Activity Log page from creation minus 5 minutes through now,
filtered on the destination RG. It keeps Administrative and Policy events for
the exact VM ID or a case-insensitive VM child prefix, counting all statuses,
including Failed. A Succeeded VM write by the configured target deploy appid
within creation minus 5 to plus 60 minutes is mandatory. Any deploy event is
permitted except Policy/Maintenance. Power start/deallocate/powerOff/restart is
permitted for anyone. Run commands require deploy; rebuild/prepare also permit
configured ops/restore. All other events refuse. Extensions, Policy,
Maintenance and patch operations name Policy DeployIfNotExists, Defender for
Cloud, Azure Monitor Agent and Update Manager in recovery guidance.

An HTTP error (including 403), malformed event, bad nextLink or exhaustion of
three Retry-After-bounded throttling retries is recipient-unproven with reason
activity-log-unavailable, never retry-later. A complete query missing creation
retries only when the VM is under 30 minutes old. Other failures use
recipient-unproven with remove-the-host / rebuild-again / teardown-and-prepare
operation guidance. No tag is written on refusal.

The write merge-updates only sf-delivery-recipient and reads it back. A changed
or mismatched readback refuses; an observed concurrent CURRENT pin returns to
the CURRENT branch. Success returns pinned-new or pinned-resume with vmId and
recipient fingerprint. Mint-holding jobs write audit-only
`receipts/<target>/pin-<vmId>.json` with op, run, attempt and branch.
Residual audit risk: the recipient tag is committed and verified before the
receipt upload. An interrupted job or failed upload can leave a current pin
without a receipt; the CURRENT branch validates the recipient and unfinished
phase but does not repair that receipt. Uploads are create-only, and re-entry
cannot reconstruct the original writer's run, attempt or pinning branch.
Blindly uploading again could fail on an existing receipt or attribute the pin
to the wrong run. Safe reconciliation needs a separate missing-record check
and an explicit repair record format; it is deferred. Receipts are audit data,
never an authorization control.

### Host plan and custom_data preservation

host_plan passes ARM protocol tags unchanged, sets allow_disk_destroy false
outside the authorized teardown path, runs prerequisites before production
plans, uses -lock=false for plan environment and runs the merged plan-guard
CLI before apply. Only explicit override_replace adds its override flag.
The merged renderer must authorize an isolated destroy tree first.

`expires` passes through in the same way. `deploy.renew_expiry` moves it to 30 days later, through
`azure.set_expires`, which only the ph-deploy/deploy/production job may call. It is the last step of
an upgrade, a deployment at the same release, a finalize, a completed rollback, a re-authorization and a
first install, and it also runs at the planned stop for the secrets. A refused run does not renew, nor
does a rollback that ends `rollback-handoff-pending`. ph-rotate-age, ph-move and ph-restore deploy no
release, so they do not renew either; a VM that ph-move or ph-restore creates gets its first date from
Terraform. When the write or its readback fails, the run ends `deploy-failed` before the handoff
manifest, and the next dispatch repeats the write. plan-guard refuses a plan that changes or removes the
date. ph-ops raises `expires` from three days before the date, and also when the tag is missing,
unreadable or more than 31 days ahead; it stops the host once the date has passed.

Fresh hosts plan null custom_data with render_for_new_vm true, writing an
audit-only `receipts/<target>/render-<run_id>-<attempt>.json` before apply when
holding mint. Rebuild holds no mint. Existing hosts with receipt bytes plan
those exact bytes with the flag false (result source label render-record).
Existing hosts without a receipt try this SHA's render, then render records
newest first; every candidate passes the merged plan-guard before use.
Accepted bytes and their extracted digest return for the caller's step-3
receipt. A forged record cannot change an existing VM fingerprint through
plan-guard. No accepted candidate gives Re-run failed jobs at the interrupted
SHA or rebuild guidance. ARM VM absent from host state refuses orphan-vm;
there is no import.

The host state is the only other source of an existing VM's bytes. The VM resource does not hold them:
AVM 0.22.1 sends them to Azure in `sensitive_body`, which is write-only. The host module also keeps the
accepted bytes in `module.host.terraform_data.invariants`. Every tool that needs them from the state calls
`terraform.stored_custom_data`: ph-plan, self-test 7, guard 5 of ph-deploy and ph-teardown.
It compares them with the VM's first `replace_triggers_external_values` entry, which is AVM's SHA-256
fingerprint of the VM's bytes. When the bytes are missing, malformed or from another VM, it refuses and never
prints them. Only a parked target may have the bytes without a VM. ph-teardown renders new bytes only when
the state has no VM.

`ci/check-terraform.sh` runs these readers on the mocked plans and states of the pinned modules (see
[`check-mock-plans.py`](check-mock-plans.py), `reader_findings`). It also checks that every Terraform address
that the tools name exists there. When an AVM update renames a resource, this check fails.

Speculative rendering is a deliberate deviation from bootstrap README step 1:
in the same initialized host directory, one never-applied plan uses
-refresh=false, -lock=false, null custom_data, render_for_new_vm true and empty
protocol_tags. Read exactly module.host.terraform_data.invariants change.after.input,
reject missing/unknown values, and delete the plan. It is never applied or
passed to plan-guard. Python never reimplements Terraform's templatefile or
base64gzip.

### VM size

`config.VM_SIZE` is the list of sizes that a host can use: Basv2, Dasv5 and Easv5 from 8 GiB. The host schema and the
Terraform validations hold the same pattern. `allowed_vm_sizes` in `config/host-<t>.tfvars.json` is optional (issue 212). It
lists the sizes that the ph-deploy input `vm_size` accepts and that a later run keeps. It is not a Terraform variable.

`config.wanted_size` is the only decision: the input, else the size that the VM has now if the list names it, else `vm_size`,
else the default of the host module. Every workflow that plans the host stack for a target with a VM takes its variables from
`config.sized_variables`, so no run sets the old size back. Without the list and the input the variables do not change.
A live size that is not in the list goes back to `vm_size`, and ph-plan says so.

The resolve job of ph-deploy checks the input before anyone approves the run, and prints what the configured and the requested
size cost beside the budget of the host and `monthly_credit` (`deploy.resolve_size`). ph-plan prints the same lines when the
planned size is not the size now or not the configured one. Prices are in USD, the settings in the billing currency.
The input is refused with `finalize_handoff`, without the stack `host`, before the install is finished and approved, and in the
modes rollback and resume. One exception: when the host starts only with the size of the input (`deploy.prepare`, below), the
input has done its work, and a resume goes on.

`deploy.resize` runs in the modes upgrade and reapply, after the pre-upgrade backup and before the host apply, and only when the
sizes differ. First it looks at the health of the host. In the mode upgrade, a host that is not healthy is not switched off: the
run refuses with `resize-failed`, because the upgrade can be the repair. In the mode reapply the new size can be the repair, so
the run goes on and names the earlier state if the change fails. Then:

1. Deallocate the VM and confirm it.
2. Ask Azure which sizes this VM can use.
3. Write the size with a PATCH that holds nothing else (`azure.set_size`).
4. Start the VM, wait until it runs, and wait until the host is healthy (ten looks, 30 seconds apart). A start request that
   failed is no evidence that the VM is off, so the power state decides. A look without an answer counts as not healthy yet.

When a step fails, `deploy.go_back` writes the old size again if a write was tried, starts the VM and waits for health. The run ends
with `resize-failed`, and its `deploy-failed` alert says which size the host runs on. When going back fails too, the alert says
that the host is off, which size Azure shows, and the command that starts it.

A host that does not start on its size cannot reach that step. `deploy.prepare` then deallocates it, writes the wanted size if it
is another one, and starts it once more. It never tries a third time.

Receipts: a resize writes no stop receipt when the host runs again, so its session and its deadlines go on. If the host stays off,
the run writes one stop receipt that names the backup of this run as enough (`initialized: false`), and `ph-ops` reports no stop
without a backup. A cancelled run does the same when the VM was confirmed off and its start was not yet requested. Known limit: a
cancel during the deallocation or the start request writes no receipt, because the power state is not known. If the host is then
off, `ph-ops` can report a stop without a backup. All host
workflows share one concurrency group, and the maintenance tag is renewed before the resize, before going back and after it.

### Fenced target

`"status": "fenced"` in `config/targets/<t>.json` means: the server of this target must stay off (docs/operator/restore.md, ph-move).

- `resolve` refuses it with `target-fenced`. `ph-ops` and `ph-cost-guard` pass, and `ph-power` only with `action=stop`.
- `resolve` reads the file at the commit of the run. So `azure.start`, the start of `ph-power` and the apply in `terraform.host_apply` read
  it once more on the default branch (`config.refuse_fenced`), with the `contents: read` that each job already has. This stops a run that
  waited for an approval, a re-run and `ph-restore phase=rebuild`. Only `ph-move phase=decommission` may start a fenced VM, for its last backup.
- When GitHub does not give the file in three tries, a start goes on: a server in use must not stay off because of an outage, and the lock
  in Azure still holds a fenced VM. An apply that creates a VM refuses with `main-unreadable`: no lock protects a new VM.
- `ph-ops` sends no command to the host and does not stop it (`ops.fenced_ops`). It opens `fenced-running` when the VM is not off.
- When the VM is off or gone and its last start has no stop receipt, `ph-ops` writes one with the time of its own run (`ops.observe_stop`).
  So `ph-backup-verify` counts the days until then as days that the VM ran, and no later day. Without the resource group, `az vm list`
  fails. That does not prove that the VM is gone, so `ph-ops` writes no receipt and its run is red.
- `ph-backup-verify` accepts that no backup is left only if `receipts/<t>/` has the receipt of a good data backup, of any age
  (`backupcheck.backed_up_before`).

### Restore and teardown

`ph-restore` is two separately dispatched and separately approved runs.
`phase=rebuild` (job `rebuild`, environment `production`, identity deploy, no
mint) applies the host stack in restore mode, pins the delivery recipient with
the merged pin protocol, fetches the job's own verified workflow SHA through the
host agent before any sfctl call (P-H: the backup's kit commit is checked out by
the restore phase), and rejoins the tailnet with a production join key.
`phase=restore` (job `restore`, environment `restore`, identities deploy and
restore) reads the backup blob's metadata, sets maintenance, starts a deallocated
VM, re-checks the pin, checks out the backup's `kit_commit`, generates an
ephemeral key, stages the re-encrypted backup under the instance's custody,
encrypts a 1 h read SAS to the pinned recipient only, runs
`restore.sh --fenced` with the host's own tailnet name (`sfctl tailnet-node`;
`restore-hostname-unknown` when the host does not report one), and checks health
with messaging off. Messaging comes on only with `unfence=true` and a healthy host.

Dispatch the same `phase=restore` again after any failure. What it does depends on
what the host records:

- The host already holds this backup (`last-restore.json` names the backup, blob and VM, and
  says that the restore was activated), and `sfctl restore-check` confirms that its volumes
  still exist: only the steps after the import run (messaging, health, the `restore-pending`
  alert).
- The host holds another restored backup, one without a record, one restored by hand without
  `--activate`, or a record whose volumes are gone: `host-restored`, before anything on the
  host changes. Clear the host (kit README, "Clear a restore", which ends with
  `sfctl restore-clear`) and dispatch again.
- A restore was cut off: the run fences it with `sfctl recover`. Cut off before its
  import, the restore then runs normally. Cut off during it, the run refuses
  `restore-unresolved`: clear the host (kit README, "Clear a restore") and dispatch again.
- A restore or backup is still running: `restore-unresolved`. Wait for it.

The run deletes the one-use key and the staged archive after every failure, also when it
lost contact with `restore.sh`. A cancelled run does not: it has only seconds, and uses them to
end the maintenance and to open `host-run-cancelled`. A NOTICE line says when the two may remain;
the next restore removes them first. No host command outlives the maintenance deadline: it is renewed before a
command that could need more, and each command stops 25 minutes before it (so
`restore.sh` has at most 95 minutes).

A rebuild creates a VM only when none exists or resumes a VM its own
interrupted run created: the merged plan-guard refuses a VM replacement even
with `--override-replace` (P-B). To replace a damaged VM, park it first:
`ph-teardown target=<t> mode=park confirm=<rg>`, then
`ph-restore phase=rebuild target=<t> blob=<blob>`, then
`ph-restore phase=restore target=<t> blob=<blob>`. A rebuild that finds a
CURRENT pin and a finished host refuses `phase-finished` with that guidance.
The kept data disk still holds the old Docker state. The rebuild's `fetch --prepare-only`
renames it to `/data/retained-<UTC time>` and deletes nothing (kit README, "A data disk kept from
the old host"). A successful restore says so on its summary; the operator removes it by hand
after the first successful data backup of the restored host.

After a vault switch, dispatch an older backup under its original name. The run reads it under
the name that `config/migration/map.json` gives; the restore evidence keeps the original name.

Nothing time-bounds the gap between the two runs. op.lock exists only during an
upgrade, backup or restore, maintenance expires after at most 2 h, and approval
of the restore run has no deadline. The rebuilt host has no kit checkout and no
post-timeCreated backup, so ops.host_state classifies it as uninitialized, and
the ph-ops, ph-power, ph-cost-guard, ph-deploy, ph-rotate-age, ph-selftest and
fence jobs refuse credential, backup and test duties on it. Approve the restore
run promptly.

Custody. Under `custody=operator` the run prints
`sf restore-assist --backup-account ACCOUNT --staging-account STAGING --blob <blob> --version <version> --staging-blob restore/<t>-<run>-<attempt> --ephemeral-recipient <recipient> --key-cmd EXECUTABLE --apply`
(every value filled in except `EXECUTABLE`, the operator's own key command) and
polls `restore-staging` for up to 60 minutes. Under `custody=vault` it
re-encrypts on the runner only with `accept_runner_exposure=true`, reading the
identity from Key Vault into a kernel pipe and checking it through `age` (no
`age-keygen`). The staging blob is bound to the run (`<target>-<run>-<attempt>`).

`ph-teardown` holds `sf-host-<target>` and runs one host job (`host`,
`production`, identities deploy and mint). `mode=park`: final backup through
the kit credential when the host is initialized (skipped with a line when it is
not), stop the VM, write a `park-pending-<run>-<attempt>` record (a failed write
refuses `park-record-failed` and deletes nothing), apply a plan that only deletes the
VM, OS disk, NIC, NSG, network and public IP, verify that the protected data
disk is the only disk left, and write a park receipt. When the run stops after the apply
(`park-receipt-failed`, or a cancelled run), the next `mode=park` finds no VM, repeats the same
checks and writes the receipt from the pending record. It does so only when Azure's Activity
Log is readable, shows the deletion of the parked VM and shows no VM created, started or changed since the record. The
disk must have been last in use more than 30 minutes ago, and at most 2 minutes after that deletion; otherwise it refuses `park-receipt-incomplete` and writes nothing
(`teardown.unproven_park`). When the apply itself stopped after Azure deleted the VM, the state still lists the rest. The
next `mode=park` then first makes the same checks, plans again and deletes the rest (`teardown.finish_park`). That plan may
delete only the addresses and resource IDs in `deletes` of the pending record (parks by v0.11.0 or earlier recorded none),
and plan-guard runs without `--override-replace`, so it may not delete a VM. Until that receipt exists, a destroy refuses the backup of an older park. `mode=destroy`: typed
`confirm_destroy=DESTROY <t>`, a fresh (under 24 h) final backup or the park's
`backup_receipt` whose blob hash is re-verified, an authorization record, an
open `disk-unprotected` marker, a zero-delete preparatory apply of the merged
render-host tree (`allow_disk_destroy=true`), the destroy plan and apply, the
tailnet cleanup, and the resolved marker. A destroy stopped before any change
resolves the marker; one interrupted later re-applies protection, and when that
fails the urgent `disk-unprotected` alert stays open: ordinary operations must
not run for that target until an approved ph-teardown re-applies protection or
resumes the destroy (the block is alert-only; no workflow reads the alert).
A destroy interrupted after the data disk was deleted (the destroy apply
failing part-way, or the tailnet cleanup or removal checks failing after it)
has no protection left to restore: it resolves the marker and raises
`teardown-failed` naming the operator's steps (a run cancelled after the destroy apply only prints
them, and leaves the marker open), because no workflow resumes it
(a re-run refuses with no VM and no park receipt) and no destroy receipt or
manifest is written. The operator removes the remaining host resources and the
tailnet device by hand and records the outcome for review with the run's
`receipts/<t>/destroy-auth-<run>-<attempt>.json`. When only the last step fails, the target is
destroyed but has no destroy receipt: the run refuses `destroy-record-failed` and prints a manifest that names the
authorization instead.

After a vault switch, a destroy of a parked target verifies the copy of its final backup: the committed migration map
gives the new name, and `config/receipts/vault-move.json` the version and the hash of the copy, which must
equal the kit receipt's (`teardown.stored_backup`). The authorization names what was verified.

First install in two runs. `deploy.install_settings` checks the settings before anything changes in
Azure: `instance-setting-missing: <key>` for an absent or malformed value, `schedule-mismatch` when
`shutdown_time` or `timezone` differs between the instance file and the host file. `fixture_repository`,
`hermes_model` and the optional `hermes_provider` and `hermes_azure_resource` are read from
`config/instance.tfvars.json` only. For OpenAI, the last two send no flag. The run waits up to 45 checks, one a
minute, for a new host before `retry-later`. After the fetch, `sfctl configure-install` writes the
settings (`install-settings-refused` when the host does not accept them), before a SAS or a join key
exists. Every resumed run before the approval tag repeats it, then `bootstrap.sh` and the first backup, so that
the host and its backup have the settings that are on `main` now. A resumed run delivers a new SAS unless the newest valid `sas-*` receipt of this VM, by the
checks of `ph-ops`, lasts more than 72 hours. It mints no second join key for a host that already runs in
the tailnet, and stops with `install-settings-refused` when Tailscale reports neither that nor a
logged-out host. After the join the run
stops with `operator-secrets-required` while a secret is missing: it prints one `sfctl secret set` command
per missing secret and the dispatch command, raises no alert and leaves the VM on. The next approved run
finishes the install. From the join on, a first install that stops for any reason leaves the VM on until the
daily shutdown, because the operator needs the host and `ph-power` refuses it until it is approved.
`tailnet-hostname-unknown` means that the host joined earlier but is logged out now. The two refusals
`install-settings-refused` and `tailnet-hostname-unknown` open `deploy-failed`.

The last three steps of a first install are the `sf-approved-sha` tag, the handoff manifest and the
`install-complete-*` record. A run that stops between them is finished by the next one
(`deploy.interrupted_install`): it checks health, ports and tags again, renews a SAS that ends within 72
hours and writes no tag. It applies no stack and no host setting. When all four caller entries already name this release, the
handoff is merged: the run writes only the missing record and goes on as a re-apply or a finalize. This holds only
while every phase record names this VM and this release, the record is absent, and nothing shows an upgrade,
a restore, a re-authorization or a move fence.

Docker keeps the containers stopped when a workflow starts a VM after a pre-stop backup. So a run that needs
the applications runs `sfctl start-services` after its refusals, also on a VM that already ran, because an
earlier run may have stopped before this step: ph-deploy, the final backup of ph-teardown, and the fence and
authorize phases of ph-move. A run that deallocates the VM again with a pre-stop backup, for example
ph-rotate-age, ph-vault-move or a refused ph-deploy, runs it right before that backup. ph-restore
`phase=rebuild` leaves the containers as they are. Recovery mode does not need the command, because
`sfctl rollback` starts the services; only a repeated rollback whose kit part already ran uses it. A kit without that command, a kit that refuses, or a host that does
not answer this command only gets a line in the log. On a restored host whose messaging is off, where the
kit refuses, the re-authorization and the authorize phase run `sfctl messaging off` instead, which starts the
whole stack and keeps messaging off.

A rebuilt or restored VM gets no `configure-install`, so its `/etc/paperclip-hermes/config.json` lacks
`target` and the new `vm_id`, and its unattended backups refuse. That must be solved before
`REAUTHORIZE_RESTORED`, `JOIN_RECEIPT_WRITER` or `STAGED_FETCH` is turned on.

Host that never held data (issues 133 and 159). The workflow starts the applications only after the join and after
the operator set the secrets. When a first install stops before that, there is nothing to back up, and `mode=destroy`
removes the host without a final backup. The approval, the typed
confirmation, the marker and every plan check stay the same. It needs all of:

- a step-3 receipt `install-<vmGuid>.json` for this VM whose `new_data_disk` is the Azure
  `uniqueId` of the data disk that exists now. It is recorded only when one apply created both the
  VM and the empty disk, so rebuilt, restored and moved hosts, resumed creates, replaced disks and
  installs by a release before this one do not qualify; and no `sf-approved-sha` tag;
- no receipt of the target that shows data: an `initialized` or later phase, a completed install, any
  backup (a canary too), a stop of an initialized host, or a receipt of a kind the check does not know
  (`deploy.never_held_data`; receipts never expire). The join receipts, `install-joining-<vmGuid>.json`
  (written before the join key is issued) and the `joined` phase, count as data too, except for this VM when
  its host answers as below, and for VMs that an earlier destroy removed with that proof. The receipts, the
  disk and that the VM is still stopped are read again before each apply;
- a host that itself proves that it was never used (`teardown.never_used`). In `sfctl status`,
  `last-op`, `last-backup`, `service-op`, `last-restore` and `join-started` must all be null (see the next point
  for a joined host): a restore that failed or was cut off counts as data. The kit writes `join-started` to the data disk just before
  every join, so it also covers a ph-restore rebuild, which has no mint identity and writes no receipt.
  `docker-volumes` must be `false`: any volume means that somebody started the stack, and null means that
  Docker did not answer. A kit that does not report one of these keys (v0.9.0 or earlier) does not qualify;
- for an install that went on to the join, receipts and a host that agree. People can reach such a host over the
  tailnet and run the kit's `bootstrap.sh` by hand, so the receipts alone prove nothing, and a host that does not answer
  refuses. It needs `install-joining-<vmGuid>.json` that names this VM, the `delivered` phase, and, once the
  `joined` phase exists, a `join-started` record on the host. A `join-started` record without the joining receipt
  still refuses. The run records the host's tailnet node if no run did, asks the host a second time right before it stops
  the VM, and refuses if the VM runs again before an apply. A started application always leaves a Docker volume, so
  somebody would have to delete the data by hand to pass;
- when there is no kit to ask, a clean Activity Log (`teardown.clean_log`): since the VM was
  created, only the deploy and ops identities ran commands on it or changed it. This covers a host whose kit
  was never prepared and a host that does not answer, which qualifies only before its agent was pinned. A
  serial console session, a command by a person or by the restore identity, an unreadable log or a VM
  older than the log's 90 days refuses. Azure adds events to the log with a delay of some minutes, so the run
  stops the VM and waits up to 20 minutes until the log shows that stop (`teardown.log_shows_stop`). If it
  does not, a destroy refuses and leaves the VM stopped, and a park does not record the disk as empty. The
  destroy reads the log again before each apply. That Azure publishes events in order is an assumption.

Never start or restore the kit by hand on a host that has not joined: it can then no longer be removed
without a backup.

Anything else refuses, mostly with `backup-receipt-required`, before any Terraform change or
deletion. The run may already have started a stopped VM to read its status, and leaves it running unless it
waited for the Activity Log. Once the applications were started, finish the
install at its own release; the host then takes a normal final backup, and the target cannot be installed again after its
destroy. `bootstrap.sh` turns on the backup timer before it builds the images, so a nightly backup that fails after a
failed bootstrap also leaves `last-op` and refuses. If it cannot finish, removal
is the operator's decision, by hand. No other release finishes a first install: ph-deploy refuses
`install-sha-changed`, and the host must be removed first, which helps only while it has no backup. A park of a joined first install records no `empty_disk`, so
its disk cannot be destroyed by a workflow: destroy it instead. A host parked before the join is destroyed the same way, with
no `backup_receipt`, when its park receipt holds `empty_disk`: `never_used` (the park made the host checks
above; a park by v0.9.0 has no such field and does not qualify), the disk's `uniqueId` and Azure's
`LastOwnershipUpdateTime`, which must both be unchanged. A rebuild after the park attaches the disk and
changes the time. The destroy receipt records `uninitialized` instead of `backup` and
`tailnet_device: never-joined` (there is no device to delete), or `operator-pending` when the host had started to
join: the run and its `teardown-failed` alert then name the device, and ph-deploy
accepts a new first install on the target once the VM and the data disk are gone. Choose one: reinstall,
or commit the manifest and run `trust --remove-target`. The manifest names the target, not the VM, so
once a reinstall was dispatched never commit it, and remove it if it was staged. Bootstrap refuses
`--remove-target` while a VM exists in the target's resource group. A target whose resource group the
host stack owns (`rg_managed_by: host`) loses the group and its grants in the destroy: the Owner runs
`sf-bootstrap.sh trust` for it again before the reinstall.

Recovery after the `disk-unprotected` notice. The protection is the literal `prevent_destroy` of
the committed Terraform tree; Azure holds no lock. Only the rendered tree of the destroy run
lacked it, so no other workflow can plan the disk's deletion. Wait until the interrupted run has
ended, then check whether the VM and the data disk (the ID on the run's `destroy authorized`
line) still exist:

- VM present: dispatch the same destroy again without `backup_receipt`. It takes a new final backup. The first
  final backup left the applications stopped and nothing starts them again (`sfctl start-services` leaves them alone),
  so the kit reads the stopped services (`stopped_for_same_stop` in `kit/backup-restore.py`).
- VM gone, data disk present: a host that was parked before the destroy is dispatched again as before.
  Any other target refuses, also one that never held data: nothing proves that the disk was not
  attached and written after the interrupted run's checks, and network resources may remain. The disk stays, and deleting it
  and the rest is the operator's decision, by hand, after checking that the final backup is in the
  vault or that the run printed `the host never held data`. Deleting the disk in Azure leaves
  `module.host.azurerm_managed_disk.data` in the `host-<t>` state, and ph-deploy refuses `restore-required`
  until a reviewed state change removes it while no run holds the state lease. A host with a final
  backup cannot be installed fresh at all: it comes back through ph-restore.
- Data disk gone: finish by hand as above.

If the new run stops with `terraform-failed` before any plan, the cancelled run may still hold
the lease on the `host-<t>` state blob; make sure no run is active before breaking it. A completed
destroy closes the markers of the earlier interrupted runs too.

The destroy receipt is printed as a manifest the operator commits as
`config/receipts/destroy-<t>.json` through review (P-C: workflow_policy rules d
and i allow no push job after a host job). The summary then prints
`sf-bootstrap.sh trust --vault-subscription VAULT --target <t> --subscription TARGET --resource-group RG --location REGION --remove-target --role-home-target HOME --apply`.

Follow-ups, each a named fail-closed refusal or alert in this release:

- P-F (implemented): before the join, `deploy.verify_applied_policy` runs a
  second tailnet plan that is never applied and requires no diff and the linted
  policy bytes in the live ACL; the host then writes the join-tailnet policy
  receipt with `sfctl join-receipt` before any join key is minted. A drifted
  policy refuses `tailnet-policy-unverified`; a failed receipt write refuses
  `tailnet-join-receipt-unavailable` and the rebuild is resumable. Both open a
  `restore-failed` alert in ph-restore and a `deploy-failed` alert in ph-deploy.
- P-S (implemented, disabled until the operator accepts that a 1 h read SAS
  reaches the host encrypted, and live probes confirm the restore identity's
  blob-scoped user-delegation SAS and `/data/restore-staged` under the agent's
  data-mount checks; `restore.sh --activate` settled `sfctl messaging off` after a
  restore, issue 127):
  `restore.fetch_staged` has the host fetch the staged
  blob itself with `sfctl fetch-staged`, run from the agent-verified checkout of
  the workflow's SHA, with a 1 h read SAS for that one blob
  (`azure.blob_read_sas`) that reaches the host only encrypted to the pinned
  host delivery recipient (`sf-delivery-recipient`); the staged blob itself is
  encrypted to the ephemeral restore key. While `restore.STAGED_FETCH` is False the restore refuses
  `restore-fetch-unavailable` before the ephemeral key, and before it starts a stopped VM;
  a reviewed PR flips it.
- P-T (implemented, disabled until the operator approves main's four ops caller
  entries as the approval source for a restored VM): with
  `deploy.REAUTHORIZE_RESTORED` True, ph-deploy re-authorizes a rebuilt and
  restored VM of an approved installation (no `sf-approved-sha`, no recovery
  tags, no `install-complete-<vmGuid>` record) when all four caller entries name
  its SHA (otherwise `reauthorize-release-mismatch`): first data backup, kit at
  the release with its journal completed, port scan, then `sf-approved-sha`
  with readback, `install-complete-<vmGuid>`, and the `restore-pending` alert
  resolved. Every restore keys that alert by the VM's GUID, so a repeated restore updates the same alert;
  after a move's restore, `ph-move phase=authorize` resolves it. While the flag is False a restored VM carries no `sf-approved-sha`,
  the run raises `restore-pending`, ph-deploy refuses `restore-required`, and
  ph-ops only deallocates it. So no workflow takes its first data backup or
  upgrades it (ADR step 6) until a reviewed PR turns the flag on.
  The four entries must keep their release until `re-authorization complete`: when they
  move while a stopped run has left its upgrade unfinished, both releases refuse, and
  [Features that are switched off](../../../docs/operator/before-flags.md#keep-the-four-entries-until-the-re-authorization-is-complete)
  has the recovery (issue 124).
- P-U (implemented, disabled until a live probe under the production Tailscale
  credential confirms the token exchange, the device delete and the node fields
  of `tailscale status --json`): a first install records the joined node as
  `tailnet-node-<vmGuid>` (best effort; never fails the join), and with
  `teardown.DEVICE_DELETE` True a destroy deletes exactly the recorded nodes
  through `sfwf/tailscale.py` after verifying each one's node ID, tag, DNS
  name and host name, and reads each back absent. A record holds what a host reported about itself, so the
  host name comes from the reviewed `name` in `config/host-<t>.tfvars.json`: the live `hostname` must equal
  it, the DNS name must start with it (a number that Tailscale adds is allowed), and no other target may have the
  same name. Otherwise nothing is deleted (`device-unverified`). A run that deleted only some
  nodes names the ones that are gone. While the flag is False, and for a VM with
  no node record (a rebuilt VM, or one joined before this release), the destroy
  reports the device as `operator-pending` and raises `teardown-failed` with the recorded name and node ID
  and the address of the Machines page. `mode=probe-device` is the live probe (`tailscale.probe`): under the
  same identity, and with the flag False, it runs the exchange, reads each recorded node, and prints only
  status codes, field names and the result of each check. It starts nothing, runs no host command or Terraform, writes no
  receipt and never deletes. It refuses `tailnet-probe-failed`, or `tailnet-probe-inconclusive` when no
  VM runs or the VM has no node record.
- P-B: VM replacement is park then rebuild until plan-guard allows a
  single-run replacement.
- Destroy resume: a destroy interrupted after the data disk was deleted is
  finished by hand until ph-teardown can resume that state from the run's
  `destroy-auth` record (finish the destroy plan, the tailnet cleanup, the
  receipt and the manifest).
- `run_destroy_protocol` also serves the ph-move decommission job:
  `terraform.host_plan` accepts `ph-move.yml`/`decommission`/`production` on the
  disk destroy path (every other ph-move job still refuses), and its failures
  are reported as `ph-move phase=decommission`. Decommission refuses
  `move-prerequisites-unavailable` until `TAILNET_DEVICE_HELPER` and
  `CUTOVER_HOST_COMMANDS` are set, which needs a target-scoped recovery hold for
  the destroy window first (the flag-flip follow-up). It refuses a skipped fence,
  reads the vault fence receipt through `move._trusted_fence_receipts` (the
  committed manifest must name the newest trusted receipt, else
  `move-manifest-invalid`), and passes the fenced VM's ID and `vmId` as
  `expected_vm`, so the protocol refuses `vm-identity-changed` before any
  backup or deallocation if the live or parked VM is another instance.
  ph-teardown passes no `expected_vm`.

Live acceptance (operator, before real data goes on the server, except where
[Live checks that can wait](../../../docs/operator/live-checks.md#live-checks-that-can-wait)
gives a later date): teardown park and destroy with
injected failures between the preparatory apply and the destroy and during
partial destruction; key-rotation restore and restore with rebuild (blocked
while `restore.STAGED_FETCH` is False; P-F needs live probe Q-D of the ACL
readback); P19; L-pin; P3.

Move (`sfwf/move.py`, `sf-workflow.py resolve --move` and `move-<phase>`):
ph-move runs one host job per phase, and each holds the group of the target it
touches. It reads every input with `ops.event_input`, and prints the prepare,
fence, release and cutover manifests for the operator to commit (no push job). It reads
the source's approved SHA from main's caller entries at main's head
(`main_callers`), and a subscription's state with `GET subscriptions/{id}`
(`subscription_state`; the fence skips only for `Disabled`, `Deleted` and
`SubscriptionNotFound`). A committed manifest is absent only on a 404
(`config.ConfigMissing`); any other read failure refuses
`move-manifest-unreadable`. Prepare refuses `tailnet-join-receipt-unavailable`
before any Azure change while `move.JOIN_RECEIPT_WRITER` is False (the
flag-flip follow-up, after issues 97, 98 and 99; the kit writer `sfctl join-receipt` exists, issue 83 P-F), and a drill prepare also refuses `restore-fetch-unavailable` while
`restore.staged_delivery` is `None` (`restore.STAGED_FETCH` is False), so no
VM is provisioned that prepare cannot finish. The fence and restore refuse
`vault-move-in-progress` while a vault move is fencing or while the source and
destination select different backups accounts (`ops.account`). The fence needs
a `pre_stop_backup_window_minutes` of more than 5 minutes
(`move.DEALLOCATION_RESERVE`) and refuses `invalid-state` before it touches the
VM. It takes one pre-stop backup and checks its age again after writing the
backup record and just before the deallocation; a failed or stale backup
deallocates and refuses `fence-backup-failed` (re-dispatch the fence: the
writers stay stopped after a pre-stop backup, so a second one cannot run on the
same start). Release-source
refuses unless the final instance view shows exactly one power state,
`deallocated`. The Tailscale seams `device_holders` and
`delete_device` return `None` until a device helper exists, so release-source
reports `operator-pending`, cutover refuses `tailnet-device-list-unavailable`
and the fence refuses `move-prerequisites-unavailable`. The fence and cutover
also wait for `CUTOVER_HOST_COMMANDS`: the kit command that completes the upgrade
journal exists (`sfctl complete-upgrade`, issue 83 P-E), but the move's wiring
to it and a node rename seam, `rename_node`, remain, because
`sfctl set-hostname` only updates Compose. Until then cutover refuses
`cutover-host-commands-unavailable`; with them it refuses `handoff-unresolved`
while the upgrade journal awaits handoff and checks health before messaging on.
If messaging on or the health check after it fails, it tries to turn messaging
off. If that also fails it raises a `deploy-failed` alert, and the operator must
turn messaging off on the destination before starting the source. A failed
cutover is not proof that messaging is off. The new host's tailnet
name comes from the instance keys `tailnet_hostname` and `tailnet_domain`. A
drill target is valid only when it is the instance `drill_target` and its
target file has `is_drill: true`, `status: active`, the vault subscription and
`rg-<prefix>-drill` (`ops.drill_valid`); ph-ops stops a target that passes this
same check after 3 h of uptime (`ops.DRILL_CAP`). Prepare prices the drill at
12 h (`move.DRILL_HOURS`): the 3 h cap, the longest gap between ph-ops runs
(8 h overnight) and 1 h for the stop.

Move evidence (PR15; issues 97, 98 and 99 stay open until the flag flip):

- Release (issue 97). Release-source prints the RELEASE manifest
  `config/receipts/move-release-<from>.json` (`move.RELEASE_KEYS`,
  `release_manifest_valid`: the fence's run, attempt, backup ID, `fenced_at` and
  source SHA, and a `checked_at` at least `ACTIVITY_LAG` after `fenced_at`), only
  after a normal fence. That run deletes nothing. The next run finds the manifest
  on main (`_names_fence`), makes the checks again and deletes the device, so a
  run that dies after the deletion loses no proof (issue 139). Cutover reads it before any host change and again just before the first
  one; it refuses `move-manifest-missing` or `move-manifest-invalid` like any
  manifest and `move-release-invalid` when it does not name the committed fence
  or comes from the fence's own run. Cutover logs a destination that already
  holds the hostname and refuses `old-device-present` when two devices name it or
  when the source still owns a device.
- Fence receipts (issue 98). `_trusted_fence_receipts` lists
  `receipts/<from>/move-fence-<run>-<attempt>.json`, reads each one's oldest blob
  version (`az storage blob list --include v`, then `download --version-id`),
  requires a complete non-skipped fence record of the source whose stamp is its
  name's, and a run attempt that the GitHub API shows as a ph-move run whose job
  `run / fence` concluded `success` across `fenced_at` (`move.FENCE_JOB`, a
  live-probe assumption) and whose job `run / resolve <from> to <to>` names the
  receipt's two targets (`move.RESOLVE_JOB`). A successful fence run of an older
  release does not name them, so its receipt cannot be checked. A fence run that skips or re-prints creates its
  own receipt name too, with `fenced: false` (`move._no_fence`), so a host cannot
  fill the name of a successful run. Untrusted receipts are logged and alerted
  (`deploy-failed`, key `fence-receipt-untrusted-<name>`) and ignored; two
  trusted receipts that disagree refuse `fence-receipts-invalid`. A receipt
  that cannot be checked (blob or run unreadable, or content invalid) refuses
  `fence-receipts-invalid` too, because it may be the newest one (issue 139). It
  is ignored when GitHub answers that its run is no successful fence of this
  source (a 404 included), when Azure wrote the blob outside the time of that fence job, when
  a trusted fence is newer, or, in the fence, when the source runs. The fence
  re-prints the newest trusted receipt only while the source is deallocated and
  `_logged_start` finds no start since its final backup; otherwise a fresh fence
  runs. Inside `ACTIVITY_LAG` of `fenced_at` it refuses `source-state-unknown`,
  and a receipt for another destination refuses `phase-finished`. Authorize and
  decommission require the committed fence manifest to equal the newest trusted
  receipt's (`move-manifest-invalid`).
- Restore evidence (issue 99). A move restore refuses
  `restore-evidence-unsupported` before the ephemeral key when the backup's kit
  has no `last-restore` status key, passes `restore.sh --backup-id --blob --vm-id`
  (runcmd allows the three together only), and refuses
  `restore-failed` unless the kit's `last-restore.json` names them. ph-restore and
  ph-vault-move send the flags too when the backup's kit has the key. Authorize refuses `move-restore-unproven`
  on every non-drill path (proof `restore` or `backup`, the re-emission of a
  published SHA, and the final pass) unless the record names the fence backup on
  this VM after its creation. The fence refuses `restore-evidence-unsupported`
  before messaging off when the source's kit lacks the key, and
  `restore-activate-unsupported` when that kit lacks `restore-activate` (issue 139).

The run order is in the bootstrap README, under
[Moving a target](../bootstrap/README.md#moving-a-target).

### Residual risks

1. Out-of-model principals with VM or tag write can write a CURRENT tag directly; no check here stops it.
2. During the at most 168 h unpinned window, deploy (and for rebuild and move-prepare also ops and restore) can run commands as root on the fresh host; any principal holding those identities' rights is trusted.
3. P relies on agent and host integrity (6.4.P).
4. Tenants with Azure Policy DeployIfNotExists, Defender for Cloud auto-provisioning, Azure Monitor Agent or Update Manager writing to VMs cannot resume an interrupted pin; they recover through the B1 paths (remove the host and install again, a new rebuild, or teardown and prepare again).

## Notifications and merge-gate latch

No ph-* or gate decision reads an issue, label or comment as input. Closing,
editing or deleting an alert grants nothing. Only alerts.py and status.py call
the issues API; public notification functions return None. Alert markers are
`<!-- sf-alert kind= target= key= -->`, labeled ops-alert.
Ops kinds include `dead-man`, `backup-failed`, `backup-verify-failed`, `host-off`, `memory-kill` and `host-update`, and the
ph-deploy and ph-selftest kinds are `push-target-ambiguous`, `deploy-failed`,
`port-scan-open` and `selftest-failed`, and the ph-restore and ph-teardown kinds
are `restore-failed`, `restore-pending`, `teardown-failed` and
`disk-unprotected`; each uses that same marker format and deduplication, reopening and resolution rules.
`kit-soak-failed` is for this repository, not for an instance: [kit-soak.yml](../../../.github/workflows/kit-soak.yml) raises it.
`repository-rules` too: [rules-watch.yml](../../../.github/workflows/rules-watch.yml) raises it. All matching issues
are listed state=all, the lowest number is updated and reopened before duplicates
are closed with fixed text. A failed reopen leaves the open duplicate visible. Title/body/labels are rewritten, never merged with edited
notification text. Recipient-unproven requires a reason. Kit stderr generates
fixed text to avoid echoing possible host secrets. KINDS lists all 46 protocol
notification kinds, including display-only merge-gate-missing.

The text of `backup-failed` holds the time of the failure (`Failed at ...`). `ph-ops` closes the issue when the receipts have a
data backup of the same `vm_id` that completed after that time, and the failure is not older than the VM. Apart from the
marker, this time is the only thing that a workflow reads from the text of an alert, and it only closes that one issue. A time that
is missing or wrong keeps it open.

A key with a day, a stop or a backup ID closes with its own text when its record is too old to be read, but only in a run that could
read all receipts. For `dead-man` and a stop, there must also be a later backup. `ph-cost-guard` closes the cost alerts of a target
that has no VM, but not when Azure did not answer.

`memory-kill` comes from the key `memory` of `sfctl status`, which older kits do not have. `ph-ops` opens it while a count of
the last 7 days is above 0, and closes it when all three are 0 or when the VM is gone. Like every alert it is one issue without
comments: a new count rewrites the text, the same count writes nothing, and an issue closed by hand opens again. The count alone
cannot tell an old stop from a new one, so a closed issue is no answer to it. A count that is `null` or not a whole number in
range changes nothing. The check is not a duty: it never fails the run, also when the issue cannot be written.

`host-update` comes from the key `updates` of `sfctl status` in the same way. It opens for the results `failed` and `running` (older than one
hour, so cut off), for `unhealthy` while the host is still unhealthy, and for every other result when the last complete run is more than 14 days
old. While no run was complete, the 14 days count from the first run (`first_at`). A record without that time opens it at once, with a text
that does not speak of 14 days. The last rule needs a VM that has run for 2 hours: before that, or when the start is unknown, it changes
nothing. A newer `ok` or `postponed`, and a newer `unhealthy` on a host that is healthy again, close it. Everything else changes nothing.

`port-scan-open` with the key `ops` comes from `ops.port_scan`, the last step of a `ph-ops` run while the VM is on. The runner installs
nmap and scans only when the newest receipt `port-scan-<vmGuid>-<run>-<attempt>` is 7 days old or missing, and at most for 25 minutes.
Only a complete scan without an open port, of a server that is still on, writes that receipt and closes the alert. `ph-deploy` does the
same after its own scan. After every other result the next run tries again. It does not always scan: it skips the scan when the server
is off, when a stop or the end of the job is less than 30 minutes away, when the end of the job is not known, and when the address is
not known. The address is the tag `sf-public-ip`. Only `ph-deploy` writes it
(`deploy.store_address`), best effort: when an upgrade is finalized, at the end of a first install or a re-authorization, or in a run
at the approved release. An upgrade, a resume and `ph-move phase=authorize` scan, but do not store the address, because a rollback is
still possible then: `ph-deploy` up to v0.11.0 refuses a server that has the tag, and so does `ph-teardown mode=destroy` up to v0.12.0.
The tag exists because the ops identity cannot read network resources, and an address from the host or from a receipt could be forged:
the backup credential of the host can create receipts. Forged receipts can stop this scan for as long as root on the host writes them, and Status then shows their date as the last
scan. The scans of `ph-deploy` and `ph-selftest` read no receipt. A due scan that is skipped or not complete fails the run only when no
receipt of the last 14 days exists and the VM is older than that. Three cases do not count for this limit: the server is off; the
address is not known before the finalize, or while the approved release is another one; and the scan receipts cannot be read. In the
last case the dead-man check of the same run normally fails, because it lists the same container with the same login.

Status has one issue, re-pinned on every update with
[pinIssue](https://docs.github.com/en/graphql/reference/mutations#pinissue).
Each writer/target owns a full section. ph-selftest has three writers, one for each job (`selftest.SECTIONS`). A section is delimited by
`<!-- sf-status writer=<workflow> target=<name|all> -->` and
`<!-- /sf-status -->`. Outside text is dropped; pin refusal is recorded in the
body. Another writer's section is preserved as display data only when updates
are sequential. Alert and Status matching requires github-actions[bot] authorship
and an exact first-line marker. Human issues and embedded copied markers are
never rewritten. Alert text/reasons escape HTML comment starts. Status text
rejects both opening and closing section delimiters before making API calls.

A check of `ph-ops`, `ph-power`, `ph-cost-guard` or `ph-backup-verify` that fails writes `<check>: failed: <cause>`. The cause
is the outcome and the reason of a `WorkflowError`, each one only when it has nothing but words, or the status of an HTTP error,
or else the type of the exception. It never holds the text of an exception, host stderr or guidance.

Residual risk: Status updates are read-modify-write without an atomic Issues API
compare-and-swap. Each update reads the issue again and merges its section once
more when it is missing or different, at most 3 writes in all. A concurrent
write after that check can still lose a section, and two writers can create
duplicates; the next update repairs duplicates, and each writer's next run
repairs its own section. Adding a shared writer concurrency group would conflict with rule c's
host and hostless group model; this needs a later design decision. Status remains
display data only. Bot authorship also does not authenticate subsequent edits by
repository collaborators. See [issue updates](https://docs.github.com/en/rest/issues/issues#update-an-issue).

The latch is the Owner-written repository variable SF_MERGE_GATE_CLEARANCE plus
the append-only commit-status context sf/merge-gate-latch, specified by
wp6/merge-gate (PR3). Commit statuses have create, list and combined-read
endpoints, with no update or delete. The dedicated latch writer has exactly
contents read and statuses write, no environment, no secrets, no OIDC or Azure
login. Every Azure login job has statuses read and the exact variable env line.
Every other decision derives from VM tags, default-branch files, Actions run
metadata, receipts or the host journal. See the
[statuses API](https://docs.github.com/en/rest/commits/statuses).

Ruleset audit at 0ff2be8: public-repo.json requires checks bound to integration
15368 (GitHub Actions), which GITHUB_TOKEN statuses can satisfy. Instance and
org rulesets have no required_status_checks. This PR does not worsen the public
context: reusable latch jobs use the instance token; a public branch writer
could already change checks. Here the only existing statuses writer is
release-notes-gate.yml notes, trusted default-branch code under
pull_request_target, posting release-notes-gate. Rule r asserts the tree-wide
writer restriction. No issues API decision exception exists.

## Supporting entry points and installation

Receipts expose naming, stop correlation, dead-man runtime accounting and
migration-map resolution; none makes pin/render records authoritative.
`dead_man` requires single-target input: callers supply only that target's
running intervals (start/end pairs), backups and stops. Missing or mixed target
names raise `ValueError` before accounting. Successful data backups with missing
or invalid completion times are excluded and returned in `invalid_backups`;
valid evidence still contributes, and no valid backup means all supplied runtime
counts. Invalid receipts cannot match stops or reset the runtime clock.
Time guards use aware timestamps, the 150-minute shutdown window in the
instance timezone, a 2-hour maintenance cap and 24-hour recovery cap.
User-delegation SAS permissions are exactly `acw`, `cw`, `r` or `rl`; `cw`
matches the kit backup credential contract. All other permission sets refuse.
`azure.py` signs the SAS itself (`_sign_delegation_sas`), with a
[user delegation key](https://learn.microsoft.com/en-us/rest/api/storageservices/get-user-delegation-key),
at service version `2023-11-03`: the kit refuses every other version, and the Azure CLI signs with a
newer one. SAS times are UTC `YYYY-MM-DDTHH:MM:SSZ`; timestamp tags retain ISO-8601 offsets.
SAS expires within [7 days](https://learn.microsoft.com/en-us/rest/api/storageservices/create-user-delegation-sas).
The key starts 5 minutes in the past, for hosts with a slow clock, so a 7-day SAS ends 5 minutes early.
Cost query/forecast and Retail Prices fail on authorization errors (401/403),
never treating them as zero. Query/forecast HTTP 204 returns `None` for no data,
which callers must distinguish from zero spend. When Azure is busy (HTTP 429), the
request is repeated after the longest wait that the retry headers of Cost Management
or `Retry-After` ask for, or after 15 seconds without one: at most 60 seconds for one
wait, 2 minutes for one run, and never past a known deadline of the run. A 429 that
stays is an error, never zero spend. Cost requests reject every HTTP
redirect, including HTTPS cross-host and HTTPS-to-HTTP redirects, so bearer
headers are never forwarded to another hop. Retail pagination requires the same
scheme, hostname, effective port and path; HTTPS `:443` is equivalent to an
omitted port. Different ports/hosts/paths, credentials and repeated links refuse. Headroom refuses invalid/negative/non-finite values.
See [query](https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage),
[forecast](https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage)
and [Retail Prices](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices).

push-branch accepts `--branch sf/<name> --files <JSON path-to-text object>`;
.github paths, traversal and existing branches without --refresh are refused.
It writes a branch through [Git data APIs](https://docs.github.com/en/rest/git/refs),
never opens a PR. No sfwf module calls a PR endpoint; the gate evidence readers below are GET only.
Refresh replaces the branch tree from the trusted configuration commit plus
only the supplied files; omitted branch edits revert to trusted content (and
branch-only files disappear). The existing branch tip remains the new commit's
parent, and the ref update is non-force, so a concurrent branch update refuses.

`install age|terraform|nmap` maps one to one to
`bash sf/ci/install-host-tools.sh <destination> --only <tool>`.
These installers live apart from `ci/install-tools.sh`, which stays unchanged:
the release-notes gate runs that script as part of its trusted base, so any
change to it needs the operator.
Empty signing-key validity records refuse with a clear diagnostic before the
two-file signature awk runs.
Opt-in age is v1.2.1 with the supplied hash. Terraform reads the repository's
exact .terraform-version from the script location, validates the HashiCorp
signature (exactly one VALIDSIG whose primary fingerprint is the pin, made by a
key that is neither expired nor revoked) and the archive checksum, then installs
only the binary. Nmap requires noble and its exact release-pocket package version.

## Azure CLI snapshot

No CI job signs in to Azure, so nothing there runs the real Azure CLI. `tests/fixtures/azure-cli.json` holds the
option names, aliases and required options of every `az` command that `bootstrap.py`, `sfwf/` and the scripts in
this directory use, with the CLI version it was read from. `tests/azure_cli_calls.py` reads the commands out of the
source, and `test_azure_cli.py` fails for a command or option that the snapshot does not have. The fake CLIs
refuse such a command too. Option values and answers are not checked.

After a change that adds an `az` command, or to follow a new CLI version, write the snapshot again from the
repository root. It needs no Azure login:

```sh
docker run --rm -v "$PWD:/repo" -w /repo/hosting/paperclip-hermes/tools/tests python:3.12-slim \
  sh -c "pip install --quiet azure-cli==2.94.1 && python azure_cli_snapshot.py"
```

The command stops when the real CLI does not know a command. Then run `test_azure_cli.py`.

## Additional assumptions and follow-ups

L-pin gates merging the provenance predicate as final. The operator must verify
[Activity Log](https://learn.microsoft.com/en-us/rest/api/monitor/activity-logs/list)
operationName.value, status.value, category.value, resourceId, eventTimestamp,
claims.appid; Contributor's RG-scoped read, including a cross-tenant deploy twin;
VM child resourceIds; background writers and event lag. B2 now queries through
the real clock after S1/recipient/S2 and requires successful deploy runCommands/write
events for this invocation's recipient and final status reads. Those reads use
unpredictable per-call resource-name suffixes and explicitly select deploy, so
old reads and another session cannot satisfy the watermark. The checker makes up to 40 queries,
30 seconds apart (20 minutes), then fails closed. Missing read
watermarks return `refused` with reason `read-watermark-missing` at every VM age,
with guidance to leave the host intact and investigate ingestion latency using
L-pin. This outcome never prescribes replacement, teardown or automatic re-entry:
fresh markers on every invocation mean a later run is not guaranteed to help.
No marker state is persisted. A missing creating event retains the separate
30-minute retry-later bound, followed by recipient-unproven.
L-pin must establish whether observing both own events is a sufficient ingestion
watermark for intervening foreign writes; this is not an asserted Azure ordering
guarantee. No new external watermark protocol or persistent state is introduced.
If Azure exposes this attempt's reads before an earlier disqualifying write,
the predicate can accept an ineligible host. This ordering dependency remains
an operator-verified L-pin assumption, not a guarantee established by PR2.
Offline synthetic pages
cannot establish those facts. No L-pin evidence was supplied.

apply_vm_id comes from vm_show immediately after this job's successful apply,
not a prior job or receipt. The live probe must confirm vmId and timeCreated
presence in the VM listing response and this ordering. Managed Linux Run Command
named protected-parameter environment delivery and complete instanceView output also
need confirmation; unavailable/malformed output fails closed.

Follow-ups outside WP6: orphan import needs a plan-guard change; agent status
needs to distinguish absent last.json from unreadable; bootstrap README step 1
must distinguish fresh from speculative resume rendering, and step 3's receipt
digest is superseded for pinning by digest extraction from accepted bytes.
PR8 made those ADR edits: decision 9's recipient line (98), First deployment steps 2-4
(about 463-466) and the sfctl list (about 690), in the fixed edit order.

Installer pin audit: age archive SHA-256 is
`7df45a6cc87d4da11cc03a539a7470c15b1041ab2b396af088fe9990f7c79d50`;
HashiCorp primary fingerprint is `C874011F0AB405110D02105534365D9472D7468F`,
expiring 2030-03-01; nmap is `7.94+git20230807.3be01efb1+dfsg-3build2` from
noble Release. The shell rejects missing/unknown opt-in targets before downloads,
invalid Terraform versions, absent/expired/revoked signatures, absent/duplicate
checksum lines, mismatched hashes and wrong distribution/package versions.

Canonical caller permission keys are alphabetical. Probe jobs pass the nonce
through `SF_NONCE: ${{ inputs.nonce }}` and execute only self-verification and
public-claim logging. Normal paths require the explicit probe exclusion or a
resolve dependency that is itself excluded; always() cannot bypass that skip.
Rule q rejects expression interpolation as well as shell operators in CLI run
blocks. The fragment itself is checked against selfref.CHECK and its exact env.

Host runtime details: SF_IDENTITIES is whitespace-separated. Azure sessions use
separate private directories for each identity/side login; GITHUB_ENV records
only directory and public client ID so later CLI processes can select the same
session. A reloaded directory must be absolute, owned by this user and mode
0700. The CLI stores the GitHub assertion of its login, which lives 300 seconds, and needs it again
for each new token. So a session older than 3 minutes signs in again, with a new assertion and in a new
directory, before its next use (`azure._renewed`). Every Azure job therefore needs `id-token: write`
until its end. VM/tag operations always recheck host kind and target. Host state is read
as typed Terraform JSON, so orphan detection does not guess an AVM resource
address from the VM name.

Merged-code conflict: plan-guard at 0ff2be8 rejects VM delete-and-create even with
--override-replace; its override permits VM delete-only. The runtime preserves
that refusal. Saved-plan classification recognizes replacements, and synthetic
pin tests cover B1 replacement evidence, but a successful replacement apply
cannot be demonstrated through the merged guard. Resolving that is outside this
PR's authorized files. No guard bypass was added.

Merged recipient stdout is one line ending in LF (sf-host-agent recipient uses
print). The runtime removes exactly that delimiter, then fullmatches the contract
pattern. Extra newlines or whitespace refuse; this follows merged behavior over
the brief's literal whole-stdout wording.

Notification API boundaries are exercised against a local HTTP server, including
closed-alert rewriting, duplicate collapse, independent Status sections and pin
refusal. Cost authorization and branch publication use the same offline fake API
pattern. Public alert/Status writers return None and never expose issue state.

Renovate fixtures cover the fragment and a ph-fixture reusable workflow beside
the ordinary action fixture. For patch/minor/major streams they require one
ordinary checkout branch containing all three with equal version/digest, and a
separate gate stream containing no fragment. Manager patterns add to Renovate's
defaults; the instance preset inherits the shared setting.

Malformed accepted resume bytes retain the operation-specific recovery guidance
when digest extraction refuses. The no-PR audit also inspects Python API call
arguments, including method keywords and post methods, while allowing read-only
PR metadata calls required by later gate code.

Positive policy workflow fixtures also run through actionlint. They declare the
resolve output explicitly, use a real output step ID and serialize concurrency
cancellation as a YAML boolean, so the policy tests cannot accept an otherwise
invalid workflow merely because BaseLoader normalizes scalar types.

## Review hardening of workflow authoring

The generic checker refuses workflow env/defaults, job defaults/containers/services,
step shell/working-directory and all step env except the canonical self step (or
an exact registered gate opening). This prevents execution before the self check.
In sf-merge-gate.yml, rule t refuses `continue-on-error`, any step `if` and any job
`if` except the gate job's own, and the gate job must end with ref-bump-check. It
also requires the unfiltered `pull_request` trigger, exactly the `classify` and `gate`
jobs, and the gate job's `needs` and the classify output that its `if` reads.
Job env is a closed set: SF_JOB_KIND, SF_IDENTITIES, SF_WORKFLOW, GITHUB_TOKEN,
SF_TARGET, SF_NONCE and SF_RECEIPT_ACCOUNT. The target is the resolved output for
host jobs, otherwise a literal target or inputs.target; nonce is inputs.nonce on
probes only; receipt account is a literal storage account or vars.SF_RECEIPT_ACCOUNT.
Clearance, job context and Azure session variables cannot be authored in job env.
See [env precedence and workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#env).

Only the opening checkout action is currently registered. Later actions, including
another checkout, are refused; their inputs are also scanned for Tailscale and
protocol state. A future action needs an explicit policy registration. Probes use
exactly the canonical three steps plus print-claims. Resolve exports only its
single resolve step's target output. Dependent jobs use implicit success with no
condition or an exact inputs.phase equality; status functions cannot override the
probe skip ([status checks](https://docs.github.com/en/actions/reference/workflows-and-actions/expressions#status-check-functions)).
Template callers pin callers.SOURCE, use exactly three run-name fields, and accept
only inputs.target and inputs.action expressions in their respective name fields.
The runtime PR API scan resolves literal endpoint/method call arguments, including
split string constants, and permits read-only PR metadata operations. Unknown
operations on PR endpoints refuse; GraphQL createPullRequest remains forbidden.
Parsed job permissions reject PR write grants regardless of YAML quoting/flow
syntax. Invalid job/env/permissions/steps containers return syntax findings before
probe scans. Workflow and fragment reads preserve CRLF for rejection. The
canonical checkout independently requires the verified repository and SHA,
`path: sf`, and `persist-credentials: false`, even if all copies change together.

Terraform signature verification requires one VALIDSIG with the pinned primary
fingerprint, and rejects bad, errored, expired or revoked signatures. GnuPG's colon
key listing ties expiry/revocation to the actual signing fingerprint: KEYEXPIRED
for an unused historical subkey does not reject a valid current signer. No key
or version pin changed. The default four-tool installation path is unchanged.

Step a persists only its four checked workflow fields as SF_JOB_CONTEXT and the
repository clearance as SF_GATE_CLEARANCE through GITHUB_ENV. Later self-verify
and login steps inherit them. Clearance uses a fresh multiline delimiter so its
contents cannot inject additional environment records. See [environment files](https://docs.github.com/en/actions/reference/workflow-commands-for-github-actions#setting-an-environment-variable).

Activity Log bearer requests always use `https://management.azure.com` and require
same-origin HTTPS pagination. Process environment cannot choose an ARM endpoint;
local API tests redirect only the patched transport.

### Terraform session authentication

Every Terraform child, including version, init, state, show, plan, apply and
output, receives an explicitly selected `azure.login(identity, side)` session.
The low-level `tf` helper requires target and identity, and `tailnet_plan`
requires target, identity and side. Host operations default to plan, deploy or
restore identity for their corresponding environment, on the target side;
callers can select identity and side explicitly.

The child uses `AZURE_CONFIG_DIR` for that private Azure CLI session and
`ARM_SUBSCRIPTION_ID` / `ARM_TENANT_ID` from the selected target or vault.
Ambient `ARM_*` and `AZURE_*` values are removed before the CLI authentication
settings are added. Terraform logging and ambient CLI arguments are also
removed, so they cannot record sensitive output or change authentication.
Terraform's error output is withheld. Only two parts of it are printed: at most
three Azure error codes, and Tailscale's text under `Invalid ACL`.
This follows the documented
[azurerm CLI authentication](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/guides/azure_cli),
[azuread CLI authentication](https://registry.terraform.io/providers/hashicorp/azuread/latest/docs/guides/azure_cli)
and [azurerm backend authentication](https://developer.hashicorp.com/terraform/language/backend/azurerm).
Backend init reconfigures CLI authentication, overriding the stacks' OIDC
defaults before plans or host state reads. Only the storage account, resource
group, container and key are retained from the initialized backend's state
address; cached credentials are discarded. See
[backend initialization](https://developer.hashicorp.com/terraform/language/backend#initialization).

Join-key issuance guards and applies the saved plan before reading its
sensitive state output directly into encryption. An unknown planned output is
expected for first issuance and rotation; a rejected plan never reaches apply.

## Cost guard dispatch interface

Only `ph-cost-guard.yml` may add the hostless `dispatch` job. Its exact condition
is `${{ !inputs.probe_only && needs.host.outputs.park == 'true' }}`, with
`needs: [resolve, host]`, permissions `{actions: write, contents: read}`, no
environment or OIDC, the two canonical opening steps, and a single
`python3 -I sf/hosting/paperclip-hermes/tools/sf-workflow.py cost-dispatch` step.
The condition consumes a [job output](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idoutputs).
Its env is the standard hostless context plus
`SF_TARGET: ${{ needs.resolve.outputs.target }}`. The host exposes only
`park: ${{ steps.cost.outputs.park }}` from the step with `id: cost` running
`sf-workflow.py cost-guard`. All other host dependencies, output forms and
expression-bearing run blocks remain refused. PR7 implements both commands;
static policy does not require a CLI stub.

The guard sets `park` only while `restore.STAGED_FETCH` and `deploy.REAUTHORIZE_RESTORED` are both True,
because without them no workflow can bring a parked host back into service (`ops.park_reversible`). Until
then, a forecast above 95 % of `monthly_credit` stops the VM instead, with the normal pre-stop backup, and
opens `cost-forecast`. The guard runs once a day, when the host is normally off, so `ph-ops` repeats the
forecast check for a VM that is on and stops it again. `override_cost` does not switch this off. A forecast
that cannot be read, or that holds only the cost so far, opens an alert and fails the run in both workflows.
It never counts as low.

### Caller permission union limitation

Residual risk (C6): the permission union uses the called workflow in the supplied
working tree, not its pinned revision. GitHub runs the revision named by `uses`
([reusable workflow references](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#calling-a-reusable-workflow)).
CI uses checkout's default single-commit history
([fetch-depth](https://github.com/actions/checkout#usage)); arbitrary caller pins
are unavailable to this offline checker, and tests do not read git history.
A future revision-aware source contract is needed. Until then, reviewers must
compare permissions with the pinned workflow when its jobs differ from the tree;
C6 can otherwise reject a valid caller or accept insufficient permissions.

## Merge gate

The required workflow runs `ref-bump-check.py` from the source SHA returned by the
active organization rules rule. It never checks out or executes instance or PR
content. Its classify hook uses job context plus complete rules readback; its gate
hook pins source checkout from that readback. Hooks are resolved at check time
against the checked root's self-checkout fragment, so an ordinary synchronized
checkout pin bump needs no gate-module edit. Neither hook uses strict
selfref.CHECK, whose suffix rule does not cover directly defined workflow jobs.

`sfwf.gate` exposes `trusted_base_sha`, `read_blob`, `load_receipt`, `read_receipt`,
`gate_rule`, `self_sha`, `rule_active(instance, receipt, get)`, `codeowners_mode`,
`gate_missing`, `window_open`, `format_clearance`, `parse_clearance`, `latch_statuses`, `latched`,
`latched_without_history`, `mark_latched`, `refuses_login` and `verify_self`.
GitHub readers accept a GET callable; workflows use `rest_get`. Collection pages
must end with a short page. History comparison pages instead require an exact
match to the post-anchor count, with the clearance anchor as merge base. History
never traverses commits before the anchor; a fresh clearance has an empty interval.
Receipts use payload stems, never display names.
`gate.register_history(fn)` installs decision-11 evidence; the default None refuses
carve-out logins. Both CLIs register `gate_history.gate_runs_cover` at startup;
ref-bump-check.py keeps its answers for the life of the process. A complete readback
with a gate rule on a movable ref raises `AlteredGateError`, which `gate_missing`
counts as positive evidence; other errors stay evaluation errors.

`gate_history.py` and `ref-bump-check.py` sit outside sfwf because rule h forbids
PR endpoint tokens inside the runtime. Both are standard library and GET only;
AST tests guard their transport. No gate decision reads an issue or comment.
The ref checker emits one compact SF_GATE_VERDICT line and a job summary. Reviews
must approve the event head; re-run after approval, or close and reopen the PR.
Every PR file must qualify for a mechanical verdict, including nongated files.
The gate's self step exports the SHA it checks out as SF_GATE_SHA; the checker blocks
if the rule pins another SHA by then. `callers.uses_only`, shared with sf-approve.py,
accepts only changed `jobs.<id>.uses` pins in the non-ops callers. It refuses a caller
with a block scalar, or with quotes or brackets that it cannot read as closed on one line.
Caller diffs use the PR merge base; config, reviews and ops handoffs use the event
base. Source main is resolved to a branch SHA before checking release ancestry.
CODEOWNERS is UTF-8 and approving owners need current write, maintain or admin
permission; unavailable permission reads do not count as approval.
Canonical ops parsing uses the caller basename's exact with keys. Live checks
require sf-approved-sha, never sf-recovery-sha, and credentials on every used ops
identity. Monitor bumps require a matching base ops handoff and no other changes.

On pull_request events gate, latch and history instance-file reads use validated
base SHA through trees/blobs. PR2's `context.trusted_config_sha()` validates and
returns the reachable PR base SHA for every pull_request config read, including
azure.login client-ID and tenant reads through the contents API.

`sf-workflow.py gate-latch` does no Azure login or issue operation. Its ordered
SF_GATE_LATCH keys and GITHUB_OUTPUT keys are window_open, clearance_valid, latched,
posted. The latched value excludes decision-11 history because latch jobs have only
contents read and statuses write; it cannot authorize login. It posts only with an
open window, canonical clearance and positive missing-gate evidence from
`gate_missing`. Read errors keep login checks closed without appending a latch.
Existing latch statuses are reused without a POST; posted=true means a latch
status is present. Exit 1 means the POST failed; exit 2 means evaluation or output
failed, with the SF_GATE_LATCH line still printed. Invalid clearance already
latches, so it exits 0 without posting. No workflow operation
clears a latch; the Owner uses `sf-bootstrap.sh gate-clear` (see the bootstrap README).

### Cross-PR open items

Every login job in PR6, PR7, PR8 (ph-deploy, ph-rotate-age and ph-selftest) and later needs `contents: read`, `statuses: read`,
`actions: read` and `pull-requests: read` for the full latch predicate. Missing
permissions refuse non-ops logins in carve-out mode. PR6 latch jobs must retain
rule r's exact contents-read/statuses-write permissions and use gate-latch; the
monitor must never interpret its latched=false as permission to log in. PR6 must
report exit 2 as an evidence/runner error, reserving latch-write-failed for exit 1.
`sf-approve.py --repo OWNER/REPO --pr NUMBER` verifies mechanical bumps, the exact source/pin's newest successful
completed run, gate job and verdict, files/uses context, current head and live
refuses_login immediately before machine approval; dry-run is default, `--apply` approves. A green
gate from before a latch is stale. The merger refreshes ops evidence before
merging; after an ops handoff or other ops evidence change, start a fresh
pull_request event (close and reopen the PR, or push), because a re-run keeps
the original event's base SHA.

The canonical ops caller stanza in callers.parse grants no actions or PR reads;
the bootstrap stanza also lacks statuses read. Ops gate_window_open therefore
fails closed into permanent deallocate-only mode in carve-out mode until PR2 or
PR7 grants actions, pull-requests and statuses read in callers. PR3 does not edit
callers.py. Bootstrap's if/permission/with stanza is canonical and reparsed with callers.parse.

Renovate no longer groups the monitor: `renovate/instance.json` disables `ph-host-monitor.yml`
like the ops entries (PR13), so the monitor ref advances only through the handoff's monitor
follow-up, which the gate verifies only at a handed-off ops SHA; any other monitor ref change
requires CODEOWNER approval.

### Merge-gate live assumptions

The [ruleset probe checklist](../rulesets/README.md#assumptions-for-live-probes)
records P2, P7, P8, P12, P15, P16, P17 and P23, plus new P24 (squash-commit PR
association) and P25 (plan VM/federation reads). None is established by offline
fixtures. Rules readback determines the self SHA; source-naming context or claims
with another SHA refuse. Unavailable vars, statuses, history or Azure reads fail
closed. Required-workflow OIDC and job-context suffix shapes are not assumed.
The supported API contracts are linked in that checklist; no documentation or live
service was fetched during implementation.

## Red, then green

A test that passes whatever the code does proves nothing. [red-green.py](red-green.py) runs the test files that a pull
request adds or edits twice: against the source of the base commit, and against the head. At least one test must fail
on the base ("red"), and every one must pass on the head ("green"), unless it is skipped on both sides. This is item c of
[ADR 0002](../../../docs/adr/0002-change-risk-tiers.md#decision-3-evidence-items). Only a CI run counts as proof.

[sf-red-green.yml](../../../.github/workflows/sf-red-green.yml) is the reusable workflow:

```yaml
red-green:
  if: ${{ github.event_name == 'pull_request' }}
  permissions:
    contents: read
  uses: agenticcodingops/software-factory/.github/workflows/sf-red-green.yml@<40-character SHA> # vX.Y.Z
  with:
    adapters: '[{"adapter":"pytest","globs":["tests/**/test_*.py"]}]'
    setup: python3 -m pip install -r requirements.txt
```

| Input | Content |
| --- | --- |
| `base-sha`, `head-sha` | Default: the two commits of the pull request. The base of the comparison is their merge base |
| `risk-map` | Path of the [risk map](../../../risk-map/README.md). It is read from the merge base, never from the change |
| `adapters` | JSON list. Each entry has `adapter` (`unittest`, `pytest` or `bats`) and `globs`. The first entry that matches a file wins. Optional: `args` (a list, for pytest and Bats) and `root` (`true` runs the tests with `sudo`). Default: unittest for `**/tests/test_*.py` and Bats for `**/*.bats` |
| `timeout-minutes` | Limit for the tests of each side. Default 15, at most 45 |
| `fail-on-not-judged` | `true` fails the job when a changed test file has no runner, or when no test was selected: see [strict mode](#strict-mode). Default `false` |
| `setup` | Bash commands that install what the tests need. They run in a checkout of the head, on both sides. They must not install the calling project itself: see [the limits](#what-it-does-not-protect-against). Files that they create inside that checkout are not visible to the tests, which run in a clean worktree |
| `python-version`, `node-version`, `terraform-version-file` | Tools for the tests. Node.js and Terraform are installed only when you set them |

| Output | Content |
| --- | --- |
| `result` | `pass`, `fail`, `unproven`, `not-judged` or `not-applicable`. Empty when the judge could not run: treat that as a failure. `not-judged` is no proof |
| `test_ids` | The tests that were red on the base, one on each line |
| `summary_json` | The path of the JSON result in the artifact `red-green`, which GitHub keeps for 14 days |

### Verdicts

| Result | When |
| --- | --- |
| `pass` | At least one selected test is red on the base, all pass on the head except those that are skipped on both sides, and nothing is unproven. For a [refactor](#one-test): every selected test passes on both sides |
| `fail` | No test failed on the base; or a test failed on the head, or was skipped only there; or a test of a refactor failed on the base |
| `unproven` | A file cannot be imported or loaded; setup, teardown, a cleanup, a fixture or a decorator of the test failed; a test passed although it was marked as an expected failure; an attempt failed and a rerun of the same test did not; the runner has no result for a test, for example with `--setup-only`; a test of a refactor was skipped on the base; a time limit, a signal or an unexpected exit status ended a run; no test ran, or not all of them; two Bats tests have the same name; a test has a result on one side only; the tool cannot read a result; or the caller's `adapters` give a changed test file to a runner that the tool does not know |
| `not-judged` | No test was selected: the change adds or edits no test file, only deletes tests, or changes only test files that no adapter matches. The job is green, because it found nothing about a test. It is no proof. With `fail-on-not-judged: true`, the result is `unproven` instead |
| `not-applicable` | The change is T0 or T1; or the risk map of the base excludes `red-green` for its paths; or the event is not `pull_request` |

The job succeeds only for `pass`, `not-judged` and `not-applicable`. When tests were selected and none of them ran, the result is
`unproven`, and the job is red.

#### Strict mode

By default, the job is green when something was not judged. A required check cannot refuse that, because it sees whether the job
passed, not its outputs. So a caller that requires the job sets the input `fail-on-not-judged: true`. Two kinds of change are then
`unproven`, and the job is red:

- **No test was selected.** By default this is `not-judged`.
- **A changed test file has no runner,** also when other tests of the change are good. By default the good tests make it `pass`.

A `fail` stays `fail`, and `not-applicable` stays green. Files that the base risk map excludes from `red-green` do not count, so add
those exclusions before you turn strict mode on. Strict mode knows a test file only by its name. It does not fail for a file in the
list of other files in a test folder. It also does not fail for a deleted, moved or renamed test when another test of the change is a
proof: the summary names the old path, and a [test-count floor](../../../docs/test-count-guard.md) notices a lost test.

#### Change for existing callers

Since issue 263, some results that were red are green by default. A caller that moves to a newer commit of `sf-red-green.yml` gets this:

| Change | Before | Now, by default | With `fail-on-not-judged: true` |
| --- | --- | --- | --- |
| It adds or edits no test, or only deletes tests | `fail`, red | `not-judged`, green | `unproven`, red |
| All its test files have no runner | `unproven`, red | `not-judged`, green | `unproven`, red |
| It has a good test, and a test file without a runner | `unproven`, red | `pass`, green. The summary lists the file | `unproven`, red |

Tests that change the umask, the user or the folder of the report also made the job red. Now the job reads the report, and the
result is what the tests show. `unproven` stays red when a selected test did not run or could not start.

If the job is required, or if something reads its result, set `fail-on-not-judged: true` in the same change that moves the commit.

#### What to do about a result

| Result | What the author does |
| --- | --- |
| `pass` | Nothing. Look at "Not judged" in the summary, if it is there: these test files need other evidence |
| `fail`: no test failed on the base | Make a test check what the change does, so that it fails without the change. If the change only adds tests for code that is already there, no test can fail on the base. Say so in the pull request |
| `fail`: tests did not pass on the head | Fix the code or the test. A test must not be skipped only on the head |
| `unproven`: tests share one reason outside the test body | The summary has one line with the reason, the place and the number of tests. Let the shared `setUp`, fixture or import work on the base: import or patch the new name inside the tests that need it, or patch it with `create=True` (`raising=False` for `monkeypatch`). Then each test shows on its own what it proves |
| `unproven`: a report is empty or cannot be read | The message names the file, its mode and its owner. Look in the log of that side for what ended the run, such as `os._exit` |
| `unproven`: another reason | Fix what the reason names. For an unknown runner, correct `adapters` in the calling workflow |
| `unproven`: `fail-on-not-judged` is on | The same as for `not-judged`, but the job stays red until a test that it can run is there, or the risk map of the base excludes the file |
| `not-judged` | Add a test that this job can run. When that is not possible, name the other evidence in the pull request, such as the job that runs a container test. The reviewer decides. [ADR 0002](../../../docs/adr/0002-change-risk-tiers.md#decision-3-evidence-items) still asks a T2 or T3 change for a test |
| `not-applicable` | Nothing |

#### One test

The judge looks up each selected test in this table, which is `VERDICTS` in the tool. "Red" is a failure or an exception in the
test body. "Unproven" includes a test with no result on that side.

| On the base | On the head: passed | red | skipped | unproven |
| --- | --- | --- | --- | --- |
| red | **proof** | fail | fail | unproven |
| passed | neutral | fail | fail | unproven |
| skipped | neutral | fail | neutral | unproven |
| unproven | unproven | fail | fail | unproven |

For a refactor:

| On the base | On the head: passed | red | skipped | unproven |
| --- | --- | --- | --- | --- |
| red | fail | fail | fail | fail |
| passed | **proof** | fail | fail | unproven |
| skipped | unproven | fail | unproven | unproven |
| unproven | unproven | fail | fail | unproven |

One "fail" makes the result `fail`. Otherwise one "unproven" makes it `unproven`. Otherwise it is `pass` when there is at least
one "proof", and `fail` when there is none. The details:

- **The tool selects files, not single tests.** All tests of a changed file run. Those that pass on both sides are listed as
  "not discriminating", which is allowed. Changed helpers and fixtures under a `test` or `tests` folder also go to the base.
  The summary and `support_files` in the JSON result always list them, also when no test was selected.
- **A test that is deleted, moved or renamed is named.** The summary and `deleted_tests` in the JSON result list each deleted path
  that an adapter matches or that has a usual test name. A renamed test can get a name that the tool does not know as a test. Then
  it no longer runs, and this list is the trace of it.
- **A test file that no adapter matches is not judged.** It can be in another language, or need containers. The summary names it
  and says why, and `not_judged` in the JSON result lists it. It makes the job red only in [strict mode](#strict-mode), and it
  hides nothing about the tests that did run. The tool knows the usual names, such as `FooTest.java`, `FooTests.cs` and `foo_test.rs`. It cannot know
  every name, so look at the list of copied files too.
- **An exception in the test body is red,** for example an `AttributeError` for a function that the change adds. It is
  labelled `error`, and `counts.red_by_assertion` leaves it out. An import error, a syntax error or a timeout is unproven, and
  so is every class that inherits from one of them.
- **An exception outside the test body is unproven.** Both Python adapters look for the test function in the traceback. A
  `patch` in `setUp`, or as a decorator, that fails on the base says nothing about the test. Patch a name that the change adds
  inside the test body instead. A decorator without `functools.wraps` hides the test function, so its errors count as the test's.
  A failed doctest has no test function, so it is unproven.
- **Tests that share such a reason are one line,** with the exception, the place in the code, the message and the number of
  tests. When the reason is shared by several files, the line names the first 10 of them and the number of the others. `tests` in the
  JSON result has every file. Tests share a reason when the same class of exception comes from the same line of the change. An import error counts
  for the whole file. The group stays `unproven`. It is not "new with the code under test": the tests did not run on the base,
  so nobody knows what they would have said, and tests that check nothing could hide among them. ADR 0002 decides the same for
  an import error. The grouping changes the summary and `problems`, never a verdict.
- **With Bats,** a command that ends with status 124, 126 or 127 is unproven. So is a failed `load`, `bats_load_library`,
  `source` or `.`, and a file that the shell of the test file cannot open. The tool reads this from the line of the failed
  command and from the messages. So a line such as `source lib.sh; [ "$x" = 1 ]` is unproven whichever part fails:
  put the two commands on two lines.
- **A test passes only when its runner reports that it passed.** An unknown report, or none, is unproven.
- **An expected failure (xfail) that fails counts as skipped.** One that passes is unproven, strict or not. One that fails with
  an exception that `raises` does not name is a normal failure.
- **Reruns.** With pytest-rerunfailures, a test is red only when every attempt fails. A test that fails once and then passes
  is unproven, on the base and on the head. Bats does not report its retries, so a file with `BATS_TEST_RETRIES` is unproven.
  The tool does not see that setting in a helper file.
- **A Bats test that calls `exit 0`** is unproven. Bats reports it as failed, but no check failed.
- **One unproven event spoils the test.** A test that fails on the base and then has an `ImportError` in `tearDown` is unproven,
  not red. Bats does not report a `teardown` that fails after the test itself has failed, so there the test stays red.
- **A skipped test did not pass,** unless it is skipped on both sides. Then it counts for nothing: it is no proof, and the
  summary lists it. In a refactor, a test that is skipped on the base is always unproven.
- **A path with no rule is T3.** Without a usable risk map on the base, every path is T3.
- **The job owns the report of a run.** It creates the file and keeps it open, and the runner opens it before it loads a test. So
  tests that change the umask or the user, or delete the folder, do not hide the report, and they get no more rights for it.
- **Refactor.** When the pull request title starts with `refactor:` or `refactor(scope):`, and the base map has
  `refactor_allowed` for every changed path, the tests must pass on both sides. A title that GitHub changes later counts from
  the next push. A refactor with no new or changed test is `not-judged`, because nothing checks the claim.
- **Dependency updates and comment-only edits** are not recognised. ADR 0002 lets them skip this check, but only when CI can
  prove what they are. Until then they are `not-judged` without a test.

The JSON result has `schema_version` 1, `subject_sha`, `baseline_sha`, `mode`, `tier`, `result`, `reason`, `self_modified`,
`counts`, `problems`, `not_judged`, `deleted_tests`, `notes`, `support_files`, and one entry in `tests` for each test: `test_id`, `file`, `runner_adapter`, `verdict`,
`baseline_outcome`, `baseline_detail`, `head_outcome`, `baseline_assertion_failed` and `fixed_assertion_passed`. Null means
unknown, never success.

### What it does not protect against

- **`self_modified: true`** means that the change edits red-green.py, sf-red-green.yml, the risk-map checker or the workflow
  that calls the gate. Code or settings under review then made the verdict: treat it as advice.
- **A test that lies.** Tests run code of the change, and that code reports its own outcome. It can find out which side it runs
  on and fail there on purpose. The two sides and the judge run on three machines. So the tested code cannot write
  the verdict, the summary or the artifact, but it can forge the result of its own side. The judge takes the
  list of tests, `not-judged` and the mode from Git and the caller's settings, never from a result. So a forged result of one
  side cannot undo what the other side shows. The gate finds weak tests, not hostile ones. A reviewer still has to read the tests.
- **A missing file.** An exception in the test body is red, also a `FileNotFoundError` for a file that the change adds. So a
  test that only opens a new file, or loads a new script by its path, is red on the base even when it asserts nothing. The
  same is true when a test starts a new script and looks at its exit status, for example `run bash new.sh` in Bats.
  `run source new.sh` also hides the reason. `counts.red_by_assertion` leaves out the exceptions, but not the exit statuses.
- **A `setup` that installs the calling project.** `setup` runs in a checkout of the head on both sides. After
  `pip install .` or `pip install -e .`, the base tests can import the code of the head. That happens when the package is not
  at the root of the repository, for example with a `src` layout. A good test then looks useless, and a false refactor claim
  passes. Install only the dependencies, and let the tests find the project in their own folder, for example with
  `pythonpath` in the pytest settings.
- **A test for something else.** Red shows that a test notices the change. It does not show that the test covers the acceptance
  criterion, or every changed line.
- **An old branch.** The merge base decides the risk map, so a branch that has not merged a newer map is judged by the older one.
- **What the tests can reach.** They get no token and no secret, only a short list of environment variables. They still have
  the network and, on GitHub's runners, `sudo`.

### Use the result

- **In a worker report,** link the check run `red-green / red-green` and quote its counts, such as "red 3 / selected 5". The
  summary lists every red test. Name the artifact `red-green` of the same run for the JSON file.
- **As a required check.** It is advice until you require it. With [sf-required](../../../gates/required/README.md), add
  `red-green` to `needs` and to `expected`, remove its `if:`, and set `fail-on-not-judged: true`. Other events then report
  `not-applicable`. Without that input the job is also green for what was not judged, which ADR 0002 does not accept as proof, and
  the required check cannot see it.
- **In this repository** `checks` does not need the job. The operator decides that.

On one machine, for a first look and not as proof:

```sh
python3 hosting/paperclip-hermes/tools/red-green.py --base-sha "$(git merge-base origin/main HEAD)" --head-sha "$(git rev-parse HEAD)"
```

## Post-deploy contract

See [Verify a deployment and roll it back](../../../docs/post-deploy.md) for the caller, permissions and result checker.
