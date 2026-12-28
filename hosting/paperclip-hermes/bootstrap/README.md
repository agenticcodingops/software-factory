# Operator bootstrap (WP5)

Run `sf-bootstrap.sh` on the operator's Linux device using their own `az login`
and `gh auth login`. Install Bash, Python 3.11+ with PyYAML, Azure CLI, GitHub CLI, Terraform
at `.terraform-version`, curl and age. No cloud login is performed by tests.
`sf` delegates `age-key` and `restore-assist` to the same implementation.

All modes default to dry-run. Add `--apply` to mutate anything, including local
configuration or key generation. Calls are printed; bodies, CLI diagnostics and
secret responses are withheld. Python's standard library handles JSON and pipes
behind the Bash entry points; PyYAML locates caller job boundaries without rewriting other targets. Disable terminal/session recording when using
password-manager commands. The scripts disable tracing and core dumps. Existing
operator login caches belong to the operator's CLI sessions.

Use `--instance-dir /absolute/private/directory` or `SF_INSTANCE_DIR`. This must
resolve outside the public checkout. It holds only configuration, public claims,
receipts, an assignment ledger and a storage-lock recovery ledger. Rendered Terraform trees and temporary 0600 JSON
var-files are removed in every exit path, after role cleanup. Never put
credentials in configuration, CLI arguments, Terraform variables or backend
settings. No private key, SAS, bearer token, plan or pulled state is written by
bootstrap. Terraform itself can write `errored.tfstate` when a backend save fails.
Bootstrap detects that file, moves it to a private 0600 `recovery/STACK-ID/errored.tfstate`,
names the stack and blocks further work while the file is there. The operator stops and reports it.
A person who knows Terraform recovers it with `terraform state push` against the backend of that stack in
`bootstrap.json`, then deletes it securely. That needs a temporary data role on the state account.
`cleanup` remains available. This explicit recovery exception preserves the only copy of unsaved state.
An interrupt (Ctrl+C, a closed terminal) goes to Terraform as one SIGINT. Terraform then has 10 minutes to save
its state and release the state lock. A killed run leaves the lock, a blob lease without an end: the next
run names the state blob and the lock ID. The steps to remove it are in
[A8 of the first install](../../../docs/operator/first-install.md#when-a-terraform-state-is-locked).
Bootstrap refuses a private JSON file with a syntax error or with the same key twice, and names the file and the
place or the key. Subprocess failures intentionally hide diagnostics that could contain
request bodies. Decrypted archives pass directly between the two age processes.
Ciphertext is held in memory during copying; provision memory for the largest blob.

## Configuration and modes

`bootstrap.json` supplies reusable CLI defaults: `org`, `instance_repo`,
`operator_login` (or `--operator-login LOGIN`; the bare GitHub login checked against `gh api user`, never the
tailnet operator, which is `tailnet_operator_login` in `config/instance.tfvars.json`), `source_repo`, `release_sha`, and, for custody operations, `subscription`,
`key_vault_id`, `key_vault_name`. These names and resource IDs belong only in the
private instance directory. `config/instance.tfvars.json` extends the instance
skeleton with WP4's `prefix`, `location`, `state_account_name`, `pilot_end_date`,
`monthly_credit`, immutable `role_home_target`, and Owner-authorized `workflow_refs`. Prefixes match the trust root: 1-17 lowercase alphanumeric characters. Trust and host initialization pass only variables
accepted by the corresponding root; backend authentication explicitly uses the
operator CLI, Entra authentication and `use_oidc=false`. Every subprocess receives an environment allowlist: `PATH`, `HOME`, `LANG`,
`LC_ALL`, `LC_CTYPE`, `TZ`, plus `XDG_CONFIG_HOME` and `AZURE_CONFIG_DIR` for CLIs.
Escrow/key adapters and age receive only the first six variables; configure adapters
through local files or non-secret arguments. Shell tokens, GitHub host overrides,
Terraform arguments and cloud credential overrides are never inherited. GitHub is
fixed to github.com and `gh api user` must identify the configured human operator
before the first write. Terraform receives only bootstrap-controlled ARM settings.

1. `init --operator-login LOGIN --org ORG --instance-repo REPO --reviewer LOGIN[,LOGIN] --source-repo SOURCE --release-sha SHA --apply`
   requires a verifiable Enterprise organization and an Actions policy allowing
   the pinned reusable workflows. It refuses before any write unless `--source-repo`
   and `--release-sha` name a published, non-prerelease `vX.Y.Z` release of the source
   repository, and it resolves that tag again immediately before staging, refusing if it
   changed. It creates a private repository, copies missing
   files from `templates/instance/` with the release SHA, its verified tag and the source
   substituted into the ten callers and `renovate.json` (existing files are never
   overwritten), writes CODEOWNERS, configures immutable OIDC
   claims and environment gates, then dispatches a harmless probe on `main`.
   Template, CODEOWNERS and probe changes are committed to a deterministic branch
   and opened as a PR. Bootstrap compares every staged file with one pinned main
   commit and creates the branch from that commit, so a file that lands on main
   after the check makes the PR conflict instead of being replaced. When nothing
   needs staging but main has moved since that commit, bootstrap re-checks every
   file at the new head and refuses (rerun) if CODEOWNERS, the rulesets receipt or
   a template file changed; the first clearance is anchored only at the re-checked
   head. An existing bootstrap branch whose copy of a template file differs from
   the template, or was inherited from an older main instead of added by the
   branch, is refused with the branch name to delete before rerunning. The same
   refusal applies to an equal CODEOWNERS or rulesets receipt the branch inherited
   instead of proposing (changing) it relative to its merge base with main. For example, from
   `sf-bootstrap.sh init --operator-login <login> --org <org> --instance-repo <repo> --reviewer <login> --source-repo agenticcodingops/software-factory --release-sha <sha> --apply`.
   Merging that PR starts a push ph-deploy run (the template's push filter includes the
   caller): on a fresh instance it refuses `default-target-missing` and raises one
   `push-target-ambiguous` alert; where a `default_target` already exists, it is a
   production deploy of that target at the staged release awaiting `production`
   approval, to be rejected unless intended. With a public fork as `--source-repo`, a new
   host installs and fetches its kit from that fork. Four parts still fail closed there:
   the merge gate, the monitor's write gate, the caller parser and the Renovate
   instance preset recognise only this repository, so bumps need CODEOWNERs, the
   monitor only reports, and `rulesets` needs `--external-source` (without it, a
   notice says so): the merge gate would refuse every pull request. Merge it with the required reviews, then rerun the same
   command; bootstrap never writes files directly to main, and only
   `rulesets --solo-operator` adds a bypass actor. Once rulesets are active, another
   listed CODEOWNER must approve the operator's PR; configure enough reviewers for that
   approval to be possible, or use that option if the operator works alone.
   A probe nonce stays pending across this review and the dispatched request records
   the reviewed caller commit on main. Initial setup may require two such PRs.
   Existing instance settings are preserved. The initial invocation deliberately
   returns incomplete. Inspect the run ID and rerun with `--probe-run RUN` while
   **both** production and restore are waiting for review. This verifies approval
   enforcement without approving anything. Only then does bootstrap write its
   successful gate receipt. Awaiting a PR preserves the previous gate receipt;
   live environment/template readbacks still guard every federation. A successfully
   dispatched new reviewer probe marks setup incomplete until its gates are verified.
   One reviewer permits self-review; two distinct reviewers prevent it. `plan`
   has no branch restrictions; the other environments allow only `main` branches.
   Admin bypass is explicitly disabled and read back for production, restore and ops.
   Operator-only mode keeps every CODEOWNERS pattern owned, including callers.
   Required-workflow mode ends with the owner-less `.github/workflows/ph-*.yml`
   line only when the stem-keyed receipt, source ID, full org/tag/instance ruleset
   readbacks, active branch rule and machine-user role all verify. Supply
   `--machine-user LOGIN`; its role must be exactly write and it must differ from
   the operator and every reviewer. With read or triage its approval would not count,
   so init stays operator-only and names the role in its `MERGE MODE` line. The login
   is saved in private bootstrap.json.
   When init is operator-only, a `NOTICE` names each open bootstrap pull request of an
   earlier run that still removes the code owner of the callers. Do not merge it: close
   it, or correct the reason in the `MERGE MODE` line and rerun init. Init does not close
   it, because a failed read also gives operator-only.
   [CODEOWNERS uses the last matching pattern, including an empty owner list](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners).
   Init first sets [Actions workflow permissions](https://docs.github.com/en/rest/actions/permissions#set-default-workflow-permissions-for-a-repository)
   to read and can_approve_pull_request_reviews false and verifies the readback;
   an organization/enterprise policy blocking it must be fixed by the operator.
   In either mode it stages a valid private rulesets receipt with CODEOWNERS in
   one bootstrap PR. Without a receipt logins still refuse.
   After merge it writes the first canonical clearance only if absent and never
   initialized before; an existing, deleted or mismatched clearance needs gate-clear.
   It records clearance_initialized before that write and only creates the variable.
   If the write fails or is interrupted, repeat init: it either finds the clearance or
   names gate-clear, and never writes a second first clearance.
   It prints the machine-user token notice: fine-grained, Variables read-only,
   no Variables, Environments or Administration write; confirm with live probe P23.
2. Approve the harmless run yourself. `oidc-probe --probe-run RUN --apply`
   collects the real claims from its GitHub logs. It checks the dispatch commit,
   referenced reusable workflows, nonce, issuer, audience, environment, immutable
   repository IDs and exact `job_workflow_ref`. Only these selected public claims
   are logged by `.github/workflows/sf-oidc-probe.yml`; tokens are never logged.
   For each actual workflow ref in `workflow_refs`, run `oidc-probe --apply` and
   collect that run after approval with `oidc-probe --probe-run RUN --apply`.
   The [single allowlist](../terraform/modules/trust/federation-allowlist.json) expands each ref into its allowed environments; the probe calls each distinct environment/ref once. Each probe caller job grants `contents: read`, `id-token: write` and `statuses: read` plus every permission the called file declares at its pinned SHA (top-level and every job, including jobs `probe_only` skips), the higher level winning. A called workflow can only downgrade the caller's token, and GitHub is reported to check every called job's request when the run starts (live probe P2 is to confirm this, issue #87) ([reusing workflow configurations](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations)). Before reading any file it refuses an `ops`, `mint` or `deploy` ref that does not name the `source_repo` recorded in `bootstrap.json`, as `trust` does. A `plan` or `restore` ref may name another repository, but then its caller job gets only the baseline: the probe refuses if that file requests anything more. Once `bootstrap.json` records `source_repo`, every command that reads it (`init`, the probe, `trust`, `rulesets`, gate-claim collection and `vault-move`) refuses a `--source-repo` that differs from it, so a per-run flag can neither rewrite the recorded source nor widen any check. Bootstrap compares the probe caller with the file at one pinned main commit and records that commit as `caller_sha`. With `--apply` it refuses to dispatch if main moved after that check; rerun. The dispatch API takes a branch, not a commit, so a commit that lands just after the check gives the run another head SHA, and collection refuses it. Bootstrap reads the file through the contents API and refuses the probe if it cannot be read or parsed, if it has a duplicate key, an anchor or an alias, if a job calls a nested workflow without explicit permissions, if a job declares no permissions while the file has no top-level `permissions`, if a scope or its level is not one GitHub documents (`id-token` and `copilot-requests` take only `write` or `none`, `vulnerability-alerts` only `read` or `none`), or if anything requests `write-all`; `read-all` adds read on every readable scope. `sf-oidc-probe.yml` is never federated. `sf-merge-gate.yml` is a PR required workflow, not reusable: it is excluded from the probe caller and its metadata/claim counts. Collect its real public claims with `oidc-probe --gate-run RUN --apply`, pinned to gate_sha and source_repository_id in the private rulesets receipt, before adding the gate ref to workflow_refs.plan. A prior reusable-probe oidc.json is required. The collector verifies PR run metadata, exactly one claim and the immutable subject; it records distinct verbatim SF_JOB_CONTEXT JSON payloads as evidence only, ignoring echoed script markers. Probe collection retains existing plan gate claims and gate_run_id/gate_job_context only for still-requested refs and the same immutable prefix; missing evidence refuses federation and names `--gate-run`. See [reusable workflow requirements](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows) and [OIDC claims](https://docs.github.com/en/actions/reference/security/oidc).
   Without `--apply`, `oidc-probe` describes the PR and dispatch steps without
   creating a branch, writing a nonce or reading a planned branch that does not exist.
   Workflows must implement the probe-only interface (`environment`, `nonce`,
   `probe_only`) with no cloud operations. Missing workflows or probes cannot be
   replaced by synthesized subjects or an environment-only federation.
3. `trust --vault-subscription VAULT --target NAME --subscription TARGET --resource-group RG --location REGION --apply`
   registers all nine namespaces documented by WP4, registers `Microsoft.Compute/EncryptionAtHost` in every target subscription, waits for `Registered` and re-registers Compute before Terraform. Pending/failed registration stops initialization. It checks the vault boundary and bootstraps hardened state storage (`Standard_GRS`, OAuth, public Enabled/Allow, Shared Key and anonymous access off, TLS 1.2, versioning, blob/container soft delete of seven days),
   imports the vault RG, state account, `tfstate` container and `CanNotDelete` lock named `state-cannot-delete` through WP4 trust, refreshes with a no-diff plan and checks federation
   outputs against the probe. Resource-group scope is the default. For
   `--scope subscription`, an absent host-owned RG is created by a targeted Owner
   apply of `module.host.module.workload_rg[0]`, using private
   `config/host-NAME.tfvars.json` and `bootstrap.json`'s `backends.host-NAME`. Before creating that RG, bootstrap targets only `module.trust.azurerm_role_definition.target` and records its `deallocator_role_id` in the private host inputs. Host inputs must match the final root variables (there is no `budget_start`); original `bootstrap_custom_data` and all five live `protocol_tags`, including `sf-maintenance-until`, pass through unchanged. Only the RG is applied here; later VM plans must read live tags under the target lock and run plan-guard.
   This establishes the RG before trust's RG-scoped grants. No host is created.
   Before it creates anything, and also in the dry run, it refuses if somebody else has the name of a storage
   account or of the key vault that does not exist yet. A dry run skips this check while the vault subscription has
   not registered `Microsoft.Storage` or `Microsoft.KeyVault`. `location` in `config/instance.tfvars.json` needs a
   [paired region](https://learn.microsoft.com/en-us/azure/reliability/regions-list), because the storage is `Standard_GRS`.
   Before its first change, and also in the dry run, `trust` asks Azure for the paired region. It refuses if there is none,
   or if Azure does not answer.
   After the trust apply it runs `terraform init` for the
   `tailnet` and `host` backends: the first init writes the empty state, which the read-only plan identity cannot do.
   It leaves out a backend in another storage account or in another tenant.
   Cost forecast input is in private `cost-query.json` (Azure Forecast API body), which `settings` writes.
   A missing or failed forecast fails the operation, as its last step: Azure has none before about a week of
   charges (first-install.md, step A8). The command prints
   vCPU family/Total Regional and credit-minus-forecast headroom. Repeated targets
   extend the same trust state and retain existing entries. Every trust initialization uses `render-trust.py` with the full inventory and subscription aliases; removal retains old aliases for that apply. New trees exclude state, plans, tfvars and provider caches. Bootstrap refuses source symlinks that escape the source tree and private output parents that escape the instance directory. When ops refs exist, bootstrap selects the target's live `sf-approved-sha` for static caller additions in the private directory for CODEOWNER review. A missing approved tag refuses staging; existing entries remain for the reviewed deployment handoff. Other targets' literal refs are preserved byte-for-byte. Each file uses the shared `sfwf.callers.header()` with its ADR schedule (ph-power is dispatch-only), followed by independent `target-NAME` jobs with `if: inputs.target == '' || inputs.target == 'NAME'`, the reusable workflow's permission union, a full SHA and `# vX.Y.Z`, and the shared `with` fields (`action` or `delegation_probe` where required). Caller refs must use the configured `source_repo`; forks are supported. An outdated header is restaged in full for CODEOWNER review, while existing target entries retain their exact bytes; this is how an existing instance gets the ph-power `session` input that binds automatic stops to their session (issue 107). An old-format entry or invalid source/release is refused with the file and entry name. It never pushes these caller edits to main. More than one foreign
   target tenant requires a separately reviewed root composition.
   `--vault-mode same-subscription` requires identical subscriptions. It reads the spending limit from Azure
   Resource Manager, because `az account show` never has it. With a
   spending limit On, it additionally requires `--accept-vault-risk`: exhausted
   credit can make backups and state unavailable with the VM.
   The first apply records its home target; `--role-home-target NAME` can explicitly select it. Adopting existing targets requires that explicit input (select the formerly first lexical target). Its key, subscription and region cannot change; decommissioned home targets remain registered. Omitted `--scope` preserves an existing target's RG ownership.
   `--remove-target` requires `config/receipts/destroy-NAME.json` with that target
   and `destroyed=true`, from the approved teardown package, and refuses the last
   target or the trust home, or while a VM exists in the target's resource group (the receipt names the target, so it could be older than a reinstalled host). Caller entry removal still requires review.
   Decision 4: for each release, after `ph-deploy` publishes approval/recovery tags and its four-ref manifest, the Owner authorizes the four ops refs through `trust --apply` within the maximum 24 h recovery window. Every SHA group must include all four ops files, equal an active target's live approved SHA or unexpired recovery SHA (at most 24 h ahead), and resolve to a published non-prerelease `vX.Y.Z` release with a peeled commit on main (compare ahead or identical). Stale refusals list each SHA and exact `workflow_refs.ops` entries to remove after finalization/expiry. Never copy SHAs from alert text. See [VM reads](https://learn.microsoft.com/en-us/cli/azure/vm#az-vm-show), [releases](https://docs.github.com/en/rest/releases/releases#get-a-release-by-tag-name), [tag refs](https://docs.github.com/en/rest/git/refs#get-a-reference), [tag objects](https://docs.github.com/en/rest/git/tags#get-a-tag) and [comparison](https://docs.github.com/en/rest/commits/commits#compare-two-commits).
   Ops, mint and deploy refs must name the configured `source_repo`; the check runs before release lookups. A parked, decommissioned or absent VM approves no SHA. A destroyed target is removed from the approval inventory before validating surviving refs. A new target without a VM completes trust and reports `no live sf-approved-sha`; its callers are staged only after deployment publishes approval tags. Multiple VMs or unreadable inventory still refuse. Missing releases (HTTP 404) on one matching tag do not prevent checking other tags; other HTTP errors fail closed. See [resource-group existence](https://learn.microsoft.com/en-us/cli/azure/group#az-group-exists), [VM listing](https://learn.microsoft.com/en-us/cli/azure/vm#az-vm-list) and [HTTP response headers](https://cli.github.com/manual/gh_api).
   Trust prints every identity's expanded credential count and refuses above 20 with pruning guidance. Mint has only backup writer/reader and delegation rights, no VM grants or target twin. Production workflows have no ops job. Restore deploy credentials exist only for the three allowlisted restore/move files; ph-restore rebuilds and rejoins under production before approved restore steps. Per-target ops isolation is enforced in approved code. P1 remains the operator's live denial probe, due before real data goes on the server ([steps](../../../docs/operator/live-checks.md#p1-a-workflow-that-is-not-approved-gets-no-azure-access)).
4. `age-key --custody operator --escrow-cmd COMMAND --apply` creates an in-memory
   key. The escrow adapter takes the key on stdin, stores it, reads it back and
   returns **only its public recipient** on stdout as readback. Its arguments must
   contain no secrets. No screen-print fallback is
   provided, following the WP5 requirement that secrets never be printed.
   `key-file.py` is the supplied adapter and needs no password-manager CLI:
   `--escrow-cmd "/path/key-file.py store FILE"` encrypts the key with a passphrase
   (`age --passphrase`, which asks on the terminal), writes only that new file, and
   opens it again with the passphrase entered once more. The operator then puts the file and the
   passphrase in the password manager. `--key-cmd "/path/key-file.py read FILE"` is the
   matching reader; it writes the key only into a pipe, never to a terminal or a file.
   `key-file.py check FILE [RECIPIENT]` proves at any time that a stored copy opens. The
   steps are in [A9 of the first install](../../../docs/operator/first-install.md#a9-create-the-backup-key-age-key).
   Bootstrap withholds an adapter's stderr, so an adapter must report failures on
   `/dev/tty`, as `key-file.py` does with fixed messages.
   `--custody vault` also acquires and verifies temporary Key Vault Secrets Officer
   access on the instance vault, writes `age-FINGERPRINT` through `/dev/stdin`,
   verifies the enabled exact version and derived recipient, and removes the role.
   Public values are read back from GitHub variables. A failed publication resumes
   the existing recipient without generating a key. Before escrow, a pending public
   fingerprint is saved in `config/age-pending.json`; after an uncertain escrow response, use `--key-cmd` to
   retrieve that exact key and resume (the adapter can use the pending fingerprint),
   or give the key up with `age-key --discard-pending --apply`. That removes the file only
   while the key is in no `age-keys.json` entry, instance configuration or repository
   variable, so no backup can depend on it.
   `--rotate` retains every old
   map entry enabled (give `key-file.py store` a new file name and keep the old file) and dispatches `ph-rotate-age` once per active target (sorted
   by name; active means a `targets` key whose private `config/targets/<key>.json`
   status is `active` or absent) with inputs `target` and `fingerprint`; with no
   active target it prints `NOTICE no active targets: no ph-rotate-age dispatch`.
   Merge the instance configuration carrying the new recipient and fingerprint to
   main first: until then each run refuses `rotation-config-not-merged`, so
   dispatch `ph-rotate-age` again for each active target after merging. Each run
   needs its own production approval. No key retirement is offered.
   Retirement still needs the ADR's 45-day inventory/retention checks.
5. `tailscale --token-stdin --apply` consumes a short-lived API token through stdin,
   verifies HTTPS/MagicDNS and creates exact plan/production federations from probe
   claims. The scopes and the reason for each are in
   [ADR 0001](../../../docs/adr/0001-azure-deployment.md#tailscale). It reads back each subject,
   workflow claim rule, scope, tag and generated audience, and names every field that differs,
   then stores only non-secret IDs/audiences. Creation uses the upstream
   keys API with `keyType=federated`. Both inventory checks fetch each key's details
   before filtering descriptions: the [upstream list contract](https://github.com/tailscale/tailscale-client-go-v2/blob/v2.12.0/keys.go#L192-L209)
   supplies identifiers only. The token is revoked on success and failure;
   HTTP 401 is required as revocation readback. A cleanup failure explicitly requests
   console revocation. Only currently Owner-authorized refs are used, even when
   the probe receipt also contains older claims. Managed descriptions are reconciled:
   changed claims are deleted and recreated, withdrawn refs and their repository
   variables are deleted, and the remaining managed key inventory is read back. This mode never writes policy,
   settings or tag ownership and never joins a device. If creation needs reviewed
   tag ownership, define the tags in the Tailscale console first and retry: `ph-deploy`
   applies the hardening PR with the production identity, which itself needs
   `tag:pc-deployer` to exist (steps: the first-install guide, A10). `tailscale
   --print-subject` (or top-level `--print-subject`) prints claims, scopes and tags
   for the console path without reading an API token.
   Bootstrap imports no tailnet baseline either. Once bootstrap is complete,
   dispatch `ph-tailnet-import`: it publishes the two baseline files and their
   SHA-256 hashes in its job summary and pushes nothing. The operator or an agent
   creates the branch `sf/tailnet-import` from that summary, checks the hashes and
   opens the baseline PR, which `ph-plan` re-verifies against the live tailnet
   (steps: the instance template README, "Importing the tailnet baseline"). The
   operator-reviewed hardening PR must then pass enforcing policy-lint and be
   applied before any host joins.
6. `rulesets --source-repo SOURCE --release-sha SHA --release-team SLUG --apply`
   (`--source-repo` only before `bootstrap.json` records `source_repo`; a different value is refused)
   manages public-repo, org-merge-gate, instance-repo, org-release-notes-gate and
   public-release-tags at their repository/organization endpoints. It requires a
   tagged release containing the merge gate and a numeric source ID. The notes
   gate resolves the newest main commit touching its workflow, verifies the
   reviewed blob pin and checks that commit is contained in the release. Its
   source selector replaces the template include and unions existing includes,
   retaining exclusions; excluding the source refuses. The merge gate unions
   instance includes and excludes the source. Notes gate and team use the source
   owner's organization. A configured release team slug must resolve to a
   positive integer ID; invalid or unknown teams refuse before any write.
   Without a slug, `SKIPPED public-release-tags` explains how to supply it once
   the dedicated team exists; the other four payloads still apply.
   All bodies, listings and full existing objects are rendered and checked before
   any write. Same-named hand-applied rulesets are adopted; full readbacks must
   match including IDs, rule parameters and arrays. Only after all pass is the
   stem-keyed config/receipts/rulesets.json saved with gate_sha,
   source_repository_id and rulesets IDs. The release_team slug is then stored in
   bootstrap.json so subsequent runs need no flag. An apply with another
   `--release-team` overwrites the stored slug. Dry-run writes nothing.
   `NOTICE org-merge-gate re-pinned from <old> to <new>` identifies the re-pin.
   After saving the receipt, apply refreshes an outdated carve-out clearance only
   when CODEOWNERS is still carved out, both anchors have no latch status, and
   gate_runs_cover proves complete old-pin coverage from the old anchor to head.
   Missing coverage or a latch requires the Owner's gate-clear; malformed clearance
   also produces that notice. Operator-only, absent and already-current clearances
   are untouched. Dry-run and --check never access or write clearance.
   If the refresh fails or is interrupted after its write, apply puts the previous
   clearance back, which refuses logins, and refuses. It leaves a value that another
   writer set meanwhile as it is. After a kill -9 or power loss right after the write,
   private bootstrap.json still names the unchecked refresh: the next
   `rulesets --apply` finishes the check, and `init --apply` refuses until then. If you
   run gate-clear instead, it reviews from the clearance that the refresh replaced and
   shows the latch statuses of both anchors.
   Apply notices when the published receipt differs: repeat init to publish it.
   Until that bootstrap PR merges the monitor may latch the anchor, requiring
   gate-clear afterwards.
   `rulesets --check` reuses resolution and reads only: each target reports match,
   disabled, drift, receipt-id-mismatch, unreadable, or tags skipped without a team.
   `receipt-id-mismatch` means that the content matches but the live ruleset's ID is
   not the one in the receipt, for example after it was deleted and created again:
   rerun `rulesets --apply`, then `init --apply`. Without a receipt the IDs are not
   compared, and a notice says so. It exits 0 only for five matches and otherwise 1
   after every status. It changes neither receipt nor configuration and rejects
   --check with --apply before requests.
   Before the first gate release use the three documented by-hand fallback
   blocks and follow the operator [rollout](../rulesets/README.md#rollout).
   `rulesets --external-source --solo-operator --apply` is an opt-in for an operator who
   works alone. The instance ruleset then has one bypass actor, the operator's own account
   (`User`, mode `pull_request`); see [Working alone](../rulesets/README.md#working-alone).
   It refuses before any request without an external source (given now or recorded), and
   unless the reviewer that `init` recorded is exactly the operator. bootstrap.json keeps
   `solo_operator: true` and the receipt keeps the account ID, so later runs need no flag
   while both agree. If they differ, `--apply` refuses until you give one of the two flags,
   so that a change to one file alone never turns the bypass on;
   `--check` takes no such flag and adds a `solo-operator` line that must match.
   `--no-solo-operator --apply` removes the bypass and both records. When `init` records
   other reviewers it prints a NOTICE to do that, and does not refuse: the PR that adds
   the second CODEOWNER still needs the bypass.
   `actions-policies [--check|--apply]` manages the source repository's committed
   [Actions policy](../actions-policies/README.md). A public repository needs it for
   the release-notes gate to start, so run it before `rulesets --apply` makes that
   gate required. It needs admin of the source repository, even to read. Apply
   updates its own policy by name, otherwise accepts an equivalent active policy
   with another name without a write, otherwise creates the policy, and reads back
   what it wrote. `--check` only reads: it reports match, drift, missing or
   unreadable, then whether the newest completed gate run started, and exits 0 only
   when the policy matches, no other active policy blocks the event and that run
   started. It writes no receipt.
7. `sf restore-assist --backup-account ACCOUNT --staging-account STAGING --blob backups/NAME --version VERSION --staging-blob restore/UNIQUE --ephemeral-recipient RECIPIENT --key-cmd EXECUTABLE --apply`
   reads the recorded fingerprint before retrieving a key, with `--version` from a listing, because
   `az storage blob show` cannot read a version. The adapter returns
   the key on stdout into an anonymous pipe (`key-file.py read FILE`). Bootstrap verifies
   the recipient, then streams decryption directly into encryption for the host's
   ephemeral recipient. Upload uses Entra authentication, a unique create-only
   staging blob in the **separate** `<prefix>staging` account and ciphertext hash readback. Backup-account staging is refused, avoiding the backup account's WORM default; the staging container is `restore-staging` and expires after one day. No account key, SAS or plaintext
   archive is persisted. Unknown fingerprints and failed age processes stop upload.
8. `--revoke --apply` destroys only enumerated federated-credential and role-assignment
   leaf addresses in the existing private trust backend, then verifies removal.
   It first acquires temporary Blob Data Contributor access on the unlocked vault RG
   and waits for data-plane propagation before initializing that backend. Dry-run
   describes the state checks without reading an uninitialized backend.
   Azure [deletion locks also prevent RBAC assignment deletion](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/lock-resources#considerations-before-applying-your-locks),
   including assignments under storage containers. Revocation inspects role scopes
   and their inherited locks, refuses locks other than account `CanNotDelete` locks,
   and records each affected lock's ID, level and notes in private `locks.json`
   before removing it. Cleanup restores and verifies those locks on success or failure.
   A failed restoration retains the recovery ledger and blocks further work until
   `cleanup --apply` succeeds. Storage resources and their Terraform lock addresses
   are never targeted for destruction.
   It never targets entire identity modules, resource groups, vaults or disks.
   Normal resources and data retention remain intact.
9. `cleanup --apply` restores unfinished storage-lock ledgers, then retries
   unfinished assignment ledgers before any new work.
   Each temporary assignment ID is durably recorded **before** creation. Success,
   failure, lost grant responses and INT/TERM/HUP all attempt removal and verify it.
   Output is best effort after terminal loss. The signal handler raises once;
   INT/TERM/HUP are blocked during token, lock, assignment and working-tree cleanup.
   Failed cleanup retains the ledger and blocks subsequent operations. SIGKILL or
   power loss cannot run handlers; the next invocation requires ledger cleanup.

10. `gate-clear [--confirm SHA] [--apply]` is the Owner's clearance recovery command.
    It requires an instance admin using their own gh login, a distinct configured
    machine user below maintain, a valid published receipt, and an active matching
    gate in carve-out mode. Only in operator-only mode may the machine user be
    absent; one that is configured is checked in both modes. It refuses
    environment-variable shadows. Review its commit list, all five old latch-status
    fields and the reminder that the API cannot identify who last wrote the old
    variable. The list holds every commit between the old anchor and the head that
    touches `.github/workflows` or a CODEOWNERS file, and an incomplete answer
    refuses. Without a usable old anchor on main it covers the whole history and a
    notice says so. Dry-run prints the current head to confirm. Apply requires that
    exact head without latch statuses and a variable that did not change during the
    review; it records clearance_initialized, POSTs/PATCHes the canonical value and
    verifies the readback. Deleted variables are restored only here.
11. `target --drill NAME [--apply]` registers the config-only drill target `NAME`
    (`sf-bootstrap.sh target --drill drill --apply` for the default name). `NAME`
    must equal the instance `drill_target` (default `drill`); set another name
    there through review first. It refuses a name in the instance `targets` map,
    an existing `config/targets/NAME.json` without `is_drill: true`, and an
    instance that `trust` has not set up (`vault_subscription_id`,
    `vault_tenant_id`, `prefix`, `role_home_target` and `location`). The drill
    resource group `rg-<prefix>-drill` is in the instance `location`, which trust
    already created, so `--location` is optional and must match it. Bootstrap
    reads the five vault-tenant client IDs live (`az identity show` in
    `rg-<prefix>-vault`) and refuses unless they equal the trust home's
    `client_ids.vault`. It writes only `config/targets/NAME.json`: `status`
    `active`, `is_drill: true`, the vault subscription, `rg-<prefix>-drill`, the
    location, `rg_managed_by: trust`, the vault `tenant`, the vault-tenant IDs as
    both `client_ids.vault` and `client_ids.target` (mint excluded from the
    target side, even for a cross-tenant instance), `role_home_target`,
    `plan_inputs` and `ops_workflow_refs`. It never runs Terraform and never
    writes `config/instance.tfvars.json`, `bootstrap.json` or trust state. With
    ops refs and a live `sf-approved-sha` on the drill VM, it also stages the
    drill's four caller entries for review; with no live tag it prints `Target
    NAME has no live sf-approved-sha; callers cannot be staged` and succeeds.
    `trust` refuses a drill target (`drill targets are config only`), and the
    ops-SHA check of `trust --apply` counts a SHA approved on a valid drill target.

### Settings that the bootstrap knows

`settings` writes values that `init`, `trust` or the operator has already given in another place
([how to use it](../../../docs/operator/first-install.md#a5-fill-in-the-instance-configuration)):

| Command | Writes | Source |
| --- | --- | --- |
| `settings --vault-subscription V --subscription S`, before the first `trust` | `workflow_refs` | `source_repo` and `release_sha` in `bootstrap.json` |
| the same | `vault_mode` | the two IDs |
| `settings`, at any time | `cost-query.json` | `billing_period_start_day` and today's date in UTC |
| `settings --target NAME`, after `trust` | `config/host-NAME.tfvars.json` | `config/targets/NAME.json`, `config/receipts/trust-deallocator-roles.json` and `config/instance.tfvars.json` |
| the same | the repository variable `SF_RECEIPT_ACCOUNT` | `prefix`, or `vault_move` after its switch |

- `SET` names each new value. `FILL IN` names a value that the bootstrap does not know. It never guesses one.
- A value that is there and differs is not replaced: the command names both values, refuses and writes nothing. It also
  only creates the repository variable, it never changes it. One exception: `init` writes `vault_mode` as
  `separate-subscription` from the template. With one subscription for both, and before the first `trust`, `settings` changes it.
- When `trust` has registered a target, `settings` no longer changes `workflow_refs` and `vault_mode`. An
  [upgrade](../../../docs/operator/upgrade.md) changes the refs, and you do that by hand. With the two IDs, `settings` still
  prints a `NOTICE` if `vault_mode` does not fit them.
- `pilot_monthly_cap` and `backup_time` in the host file may have any value that the workflows accept, so `settings` only adds them.
  `backup_time` is 45 minutes before `shutdown_time`, when the host starts its backup.
- The files go to `main` through your reviewed pull request, as before. This command has offline tests only.

#### Settings by hand

For a release up to v0.11.0, or if you do not want to use the command. Replace each `<...>`
([values](../../../docs/operator/first-install.md#values-you-will-use)).

1. In `config/instance.tfvars.json`, **replace** the empty `"workflow_refs": {}` by the entry below. Each key may be in the file
   only once. If you use one subscription for both, also change `vault_mode` to `same-subscription`.

   ```json
   "workflow_refs": {
     "plan": {
       "phPlanR1": "<source-repo>/.github/workflows/ph-plan.yml@<release-sha>",
       "phTailnetImportR1": "<source-repo>/.github/workflows/ph-tailnet-import.yml@<release-sha>"
     },
     "deploy": {
       "phDeployR1": "<source-repo>/.github/workflows/ph-deploy.yml@<release-sha>",
       "phTeardownR1": "<source-repo>/.github/workflows/ph-teardown.yml@<release-sha>"
     },
     "mint": {
       "phDeployR1": "<source-repo>/.github/workflows/ph-deploy.yml@<release-sha>",
       "phTeardownR1": "<source-repo>/.github/workflows/ph-teardown.yml@<release-sha>"
     }
   }
   ```

   Check it with `jq '.workflow_refs | map_values(keys)' "$SF_INSTANCE_DIR/config/instance.tfvars.json"`. Expected: `plan`,
   `deploy` and `mint`, each with its two names. `{}` means that the old empty entry is still there: delete it.

   Entry names must start with a letter and contain only letters, digits, `_` and `-`. In `plan` and `deploy`, use no `_` and at
   most 36 characters, because Tailscale does not allow more.
2. Create `cost-query.json` at the top of the instance directory, not under `config/`. Set `from` to the first day of your
   current billing period and `to` to its last second. This is a period that starts on the 1st:

   ```json
   {
     "type": "Usage",
     "timeframe": "Custom",
     "timePeriod": {"from": "2027-01-01T00:00:00+00:00", "to": "2027-01-31T23:59:59+00:00"},
     "dataset": {"granularity": "Daily", "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}}},
     "includeActualCost": true,
     "includeFreshPartialCost": false
   }
   ```

   `trust` sends the file unchanged to the
   [Forecast API](https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage) of the target subscription. With
   `includeActualCost` the rows hold the cost so far and the forecast for the rest of the period, so the period must be the
   whole current one. The answer must have exactly one column with the name `Cost`, `TotalCost` or `PreTaxCost`. Otherwise
   `trust` refuses `Forecast must identify exactly one cost amount column`.
3. After `trust`, create `config/host-<target>.tfvars.json`:

   ```json
   {
     "$schema": "../schemas/host.tfvars.schema.json",
     "name": "<target>",
     "resource_group_name": "<target-rg>",
     "subscription_resource_id": "/subscriptions/<target-subscription-id>",
     "location": "<region>",
     "rg_managed_by": "trust",
     "ssh_public_key": "ssh-ed25519 AAAA... you@example",
     "deallocator_role_id": "<deallocator_role_id from config/receipts/trust-deallocator-roles.json>",
     "operator_email": "<an inbox you read>",
     "tenant_id": "<target-tenant-id>",
     "alert_application": {"object_id": "<app-object-id>", "identifier_uri": "api://<app-id>", "monitor_application_id": "<azns-app-id>"},
     "headroom": 80,
     "monthly_credit": 150,
     "pilot_monthly_cap": 80,
     "timezone": "UTC",
     "shutdown_time": "2200",
     "backup_time": "2115"
   }
   ```

   `headroom`, `monthly_credit`, `timezone` and `shutdown_time` must be the same as in `config/instance.tfvars.json`.
   [A12](../../../docs/operator/first-install.md#a12-commit-the-instance-configuration) says what the other values mean.
4. Set the repository variable:

   ```sh
   gh variable set SF_RECEIPT_ACCOUNT --repo <org>/<instance-repo> --body <prefix>backups
   ```

### The check before the setup

`check` reads everything that would stop the first install later and reports it together
([how to use it](../../../docs/operator/first-install.md#check-before-you-create-anything)). It takes its values only from
options, because no configuration file exists yet. It has no `--apply`, writes no file, registers no provider and grants no
role. A failed point does not stop the other points. The exit code is 1 if a point is `FAILED`. A point without an answer is
`NOT KNOWN`, which alone does not change the exit code.

| Point | Read | Who may do it |
| --- | --- | --- |
| GitHub plan | [organization](https://docs.github.com/en/rest/orgs/orgs#get-an-organization), as in `init` | an organization owner with the scope `admin:org` |
| GitHub organization owner | [your membership](https://docs.github.com/en/rest/orgs/members#get-an-organization-membership-for-the-authenticated-user) | the same login |
| Azure Owner role | `az role assignment list`, as in `trust` | everybody with a role on the subscription |
| Subscription type | [subscription](https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/get). Some types have [no cost data](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data#supported-microsoft-azure-offers) | Owner |
| Cost data, cost forecast | [query](https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage) and [forecast](https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage). Both are a `POST` that only reads | Owner. In an Enterprise Agreement, also the setting [Account owners can view charges](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/assign-access-acm-data) |
| VM size, vCPU quota | [SKUs](https://learn.microsoft.com/en-us/rest/api/compute/resource-skus/list) (a restriction of zones only is `OK`, because the host uses no zone) and [usage](https://learn.microsoft.com/en-us/rest/api/compute/usage/list) | Owner |
| Paired region, names | as in `trust` | Owner |
| Budget | [Azure Retail Prices](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices), with the limits that `ph-plan` uses. With 24 hours it counts with `override_cost` true, as [the cost page](../../../docs/operator/cost.md#budget-for-a-server-that-runs-24-hours-a-day) says | everybody, no login |

`--override-cost` counts the budget as `override_cost` in the host file does: `pilot_monthly_cap` alone. `--hours 24` always does.
`--no-budget-webhook` adds a `NOTICE` that says which protection is missing. `trust` prints the same line for each active
target whose host file has `budget_webhook` false. The bootstrap itself creates nothing in Entra for the webhook: that is
`tools/alert-app.py`.

Most `az` commands [register a missing provider](https://github.com/Azure/azure-sdk-for-python/blob/main/sdk/core/azure-mgmt-core/azure/mgmt/core/policies/_base.py)
by themselves, also when they only read; `az rest` does not. So `check` uses `az rest` for every provider that Azure does not
[register by default](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/azure-services-resource-providers).
The one exception, `az storage account list`, runs only after `az provider show` says that `Microsoft.Storage` is registered.

### The audit after the setup

`audit` finds what stayed behind ([how to use it](../../../docs/operator/live-checks.md#look-for-roles-and-tags-that-stayed-behind)). It
only reads, needs only `Reader`, and refuses `--apply`. While another bootstrap command holds the local lock, it stops before it asks Azure.
The exit code is 1 if a point is `FOUND` or `NOT KNOWN`.

| Point | `FOUND` | Source of what is right |
| --- | --- | --- |
| Interrupted bootstrap runs | an entry in `assignments.json` or `locks.json` | both files are empty after each run |
| Roles, for each subscription | in our resource groups: every other role assignment. Elsewhere: one for an identity of the trust, or one of a custom role of this instance | `role_assignment_ids` in `config/receipts/trust-deallocator-roles.json`: `trust --apply` writes there the ID of every role assignment in the Terraform state. A change of a role that Terraform knows shows up in the next `trust` |
| The role of the budget webhook | no Logic App in the resource group has this principal | the Logic Apps in Azure |
| Tags, for each target and the drill | a recovery window that ended, half of the recovery tags, a malformed value, or a date later than `tools/sfwf/timeguard.py` allows | the tag writers in `tools/sfwf/azure.py` |

It does not read the Activity Log, so it does not say who wrote a tag. It has offline tests only.

## Deploy handoff

`ph-deploy` (per target; `target` required on dispatch, resolved from the changed
files on a push) upgrades one host and publishes `sf-approved-sha` plus the 24 h
recovery tags. It never edits callers: it **emits** a canonical four-ref manifest as
its `SF_HANDOFF_MANIFEST=` log line and job summary, and opens an `owner-trust-step`
alert. The handoff is then, per release and per target, in this order:

1. Within the 24 h recovery window, the Owner authorizes the four ops refs at the
   new SHA: add them to `workflow_refs.ops`, run `sf-bootstrap.sh oidc-probe`, then
   `sf-bootstrap.sh trust --apply`.
2. Outside Actions, with your own `gh` login (the machine user's or the Owner's),
   push the caller change and open its PR. The tool is dry-run by default and
   refuses any branch it cannot reproduce:
   `python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo OWNER/NAME --run-id ID --apply`
   (or `--manifest FILE` with the saved manifest in place of `--run-id ID`).
3. Pairing: under last-push approval the pushing account cannot approve. Either the
   machine user pushes with `sf-handoff.py` and the Owner approves, or the Owner
   pushes and the machine user approves through `sf-approve.py`. An Owner with
   `rulesets --solo-operator` merges it without an approval. Merge. Then start
   a fresh pull_request event on other open PRs (close and reopen, or push): a gate
   re-run keeps the original event's base SHA.
4. Move ph-host-monitor to the release the same way:
   `python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo OWNER/NAME --target T --apply`.
5. Dispatch `ph-deploy` with `target=T finalize_handoff=true` and approve it. It
   verifies that the four ops entries of the target are at the approved SHA, that
   the host is healthy and that the journal's candidate is the approved SHA. It
   then removes `sf-recovery-sha` and `sf-recovery-until` through the
   writer-checked `azure.clear_recovery_tags` (issue 83 P-L; it re-reads the
   tags, the four entries at main's live head (not the dispatch commit, so a
   rollback manifest merged while the run waited refuses `tags-changed`) and
   health right before the delete and reads the tags back), then completes the
   upgrade journal with `sfctl complete-upgrade` and reads it back (P-E). Every
   finalize, with or without recovery tags, re-reads the four entries at main's
   live head before the completion and refuses `tags-changed` unless all four
   still name the approved SHA. With no recovery tags that refusal writes
   nothing; with recovery tags it comes after their removal, so the tags may
   already be gone and the journal still awaits handoff. Only then does it resolve
   `owner-trust-step`, the `handoff-*` alerts and two `deploy-failed` keys: a
   failed earlier finalize's (finalize runs key their alerts
   `finalize-<sha>`) and the pre-PR14 `recovery-tags-<sha>` key. It never
   closes a `deploy-failed` alert keyed to the bare approved SHA (a reapply's
   host apply or port scan failure), which finalize does not prove fixed. A
   failed finalize leaves all of them open. A stop between the
   two steps leaves no tags and a journal still awaiting handoff; rerun finalize
   to complete it. Last, finalize stores the public address of the server for the
   weekly port scan of `ph-ops`, in the tag `sf-public-ip`. If that write fails, the
   finalize is still green. A partial state with only `sf-recovery-until` left (one lost
   delete) is removed the same way. After a first install (no upgrade journal), or once a backup
   has overwritten a completed journal, finalize requires no recovery tags and
   proves the approved kit through the host agent's `current` SHA; a rerun is a
   clean no-op. An unreadable `sfctl status` (non-zero exit or not exactly one
   JSON object) refuses `finalize-unverified`; it never counts as "no journal".

Known limit (fails closed): if the host turns unhealthy after the recovery tags
are removed and before `sfctl complete-upgrade`, that finalize run refuses
`deploy-failed` (journal completion failed); a rerun refuses
`finalize-unverified` while the host stays unhealthy, and the next upgrade
dispatch refuses `previous-upgrade-unresolved` with guidance to dispatch
`finalize_handoff=true` at the approved SHA. Rerun finalize once the host is
healthy again. With no recovery tags no workflow can roll it back (the kit
could, by hand); if the host never recovers, the remedy is
`ph-teardown mode=park` plus `ph-restore`.

Rollback is an approved `ph-deploy` run at the previous release (the recovery SHA)
before `sf-recovery-until` passes: `sfctl rollback`, health, `sf-approved-sha`
restored and read back. A run uses the release that its caller pins, so a rollback
first needs a reviewed PR on main that pins the instance's `ph-deploy` caller (SHA
and version comment) back to the recovery SHA. If `ph-deploy` at that SHA has no
`vm_size` input, the same PR removes the `vm_size` lines from the caller:
[GitHub refuses](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onworkflow_callinputs)
a caller that passes an input which the called workflow does not have. The deploy trust for that ref must
still be in place: keep it in `workflow_refs` until the handoff is finished. Merge
the PR and approve the run before `sf-recovery-until`. If the run stops after the kit
rollback but before it restored `sf-approved-sha`, dispatch it again in that time: it does not
run `sfctl rollback` a second time, but it checks the health and goes on. Its end states:

- The four caller entries are already at the recovery SHA (the forward handoff
  never merged): it removes the recovery tags with the same health re-check and
  readback, resolves the stale forward `owner-trust-step` alert and succeeds.
- The forward handoff already merged: it emits a manifest for the recovery SHA and
  stops refused `rollback-handoff-pending`, keeping the recovery tags. Hand the
  manifest off with the same steps but with `--manifest FILE` (the saved
  `SF_HANDOFF_MANIFEST=` value); `--run-id` accepts only a successful run. Then
  re-dispatch `ph-deploy` at the recovery SHA without `finalize_handoff` (the
  rollback manifest's summary says so) to clear the recovery tags. That
  rerun only removes authority and runs no `sfctl rollback`, so it is allowed
  after `sf-recovery-until`; a rollback that still needs the kit rollback
  refuses `recovery-expired` after the deadline. After the removal it resolves
  the `owner-trust-step`, `deploy-failed` and `rollback-failed` alerts keyed to
  the recovery SHA that the `rollback-handoff-pending` run or a failed clean-up
  opened. If that run stops after the
  removal and before those alerts close, the next dispatch at the recovery SHA
  re-applies it and closes them after the port scan (no approval tag write, no
  `sfctl rollback`).

An unhealthy host at the re-check before the removal stops the rollback
clean-up refused `rollback-failed` (alerted) with the recovery tags kept.

Known limit (fails closed), first upgrade from a pre-PR14 release (v0.7.x): a
rollback runs the `ph-deploy` code at the recovery SHA, so rolling back to a
v0.7.x release runs the old clean-up, which still stops at "Recovery tag removal
needs a writer-checked azure.py helper" (a `deploy-failed` alert keyed
`recovery-tags-<sha>`). The recovery tags stay, and every later dispatch at
another SHA refuses `handoff-unresolved`, a forward upgrade to a PR14 or later
release included. The way out is an operator step: confirm that the four ops
caller entries at main's head all name `sf-approved-sha` (the recovery SHA) and
that the host is healthy, then remove `sf-recovery-sha` and `sf-recovery-until`
by hand and close that alert. The next upgrade is then an ordinary upgrade.

If recovery tags are still present beside a completed journal (for example
after a manual `sfctl complete-upgrade`), a dispatch at the recovery SHA refuses
`handoff-finalized` and runs no `sfctl rollback`. After a normal finalize no
recovery SHA exists, and going back to the previous release is an ordinary
upgrade. `ph-deploy` of v0.11.0 or older refuses it (`plan-refused`) while the
VM has the tag `sf-public-ip`.

Operator actions this release depends on (never run by agents):

- Set the repository variable `SF_RECEIPT_ACCOUNT` to the instance's backups storage
  account, by hand or with `settings --target` (ph-deploy, ph-rotate-age and ph-selftest read it); `sf-bootstrap.sh trust
  --apply` for the production-plane refs (mint and deploy for the three workflows,
  plan for ph-selftest); add the production entries to `config/tailnet/federation.json`
  for ph-deploy and ph-selftest. The callers for the three workflows are in
  [templates/instance/](../../../templates/instance/README.md).
- Approve each production run promptly: the reaper cancels a run that waits past
  `approval_hold_minutes` while it blocks its target. A run whose target the monitor
  cannot resolve (a push ph-deploy, ph-move) is only reported in the Status issue.
  ph-selftest needs two production approvals per run.
- After `age-key --rotate`, merge the configuration first, then dispatch
  `ph-rotate-age` per active target and approve each run.

## Instance approvals and gate-window recovery

Agents approve only through `tools/sf-approve.py`, which defaults to dry-run:

```sh
python3 hosting/paperclip-hermes/tools/sf-approve.py --repo OWNER/REPO --pr NUMBER
python3 hosting/paperclip-hermes/tools/sf-approve.py --repo OWNER/REPO --pr NUMBER --apply
```

Every other `.github/**` PR needs CODEOWNER approval of the current head followed
by a gate re-run; after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA.
Under last-push approval the pushing account cannot approve: either the machine
user pushes and the Owner approves, or the Owner pushes and the machine user
approves through sf-approve.py (live probe P10). Refresh the gate before merge;
after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA.

ph-plan's merge-gate-missing failure is advisory: instance-repo.json has no required status check, because a same-named job could satisfy one. While the owner-less caller line is present and the org rule is inactive (repository renamed, disabled, evaluate mode or re-pinned), every workflow login except ops refuses and ops only deallocates. A credential-free latch job in ph-plan and the monitor appends a latch status no workflow token can remove. Logins stay latched after restoration until the Owner runs `sf-bootstrap.sh gate-clear`; closing, editing or deleting the merge-gate-missing issue changes nothing. Caller changes merged during the window stay on main and the open alert lists them; deleting a caller is detected but not undone.

Recovery is operator-only, in this order: run `sf-bootstrap.sh gate-clear` without `--confirm`, review the commit list it prints, and revert what you did not approve. Do not review from the alert: it starts at the newest CODEOWNERS commit, so it misses a caller commit made before that one. The list is printed even while the window is open, and the command then refuses until the gate is back. Next restore the rule or re-run `sf-bootstrap.sh init --apply` (which restages operator-only CODEOWNERS unless every carve-out condition verifies again). If the latched anchor is still the head of main, merge a reviewed commit first, because gate-clear refuses a head that carries a latch. Run `sf-bootstrap.sh gate-clear --confirm <head> --apply` last. A window shorter than the 15-minute monitor cadence with no ph-plan run inside it refuses live while open but is not latched afterwards; decision 11's history check still refuses uncovered caller commits. An org-level variable of the same name applies only after an admin deletes the repository variable. The machine user must have no Variables or Environments write credential; until P23 passes, treat the latch as advisory against that user. Humans can still approve during the window; the monitor detects it on its 15-minute check. sf-approve.py trusts only a ruleset run bound to the source repository and gate_sha, with the newest such run deciding (P15).

The operator reviews and merges PR5 through the OrganizationAdmin PR bypass:
the release-notes gate flags its rulesets docs and adds needs-operator. The label
is no authorization. Cut a draft then immutable published release containing PR5
only when every included change should ship. The release-please credential and
the release team's sole membership belong to the operator account. Follow the
[rulesets rollout](../rulesets/README.md#rollout), including P27 before enforcement,
P2/P12/P15 scratch PR evidence, P8, P10 and live acceptance (h), token rotation
and P23's two 403 checks, receipt PR merge, repeat init, and gate-clear after a
latch, mode mismatch or unrefreshable re-pin. From then on the machine user
approves only through sf-approve.py; it does not merge or hold Azure credentials.

## Vault migration

`vault-move --phase prepare|state|barrier|backups|keys [--apply]` moves the backup
vault in five phases (ADR 0001 "Moving the vault"). Every phase is dry-run unless
`--apply` is given. `prepare` stages the fence, `barrier` proves that the source
stopped accepting backup writers, `state`, `backups` and `keys` copy data, and
the approval-gated `ph-vault-move` workflow fences, checks the barrier, switches
and verifies. The pause applies only to `state` and `keys`, except that the
Terraform-writing workflows stay paused from `state` until the switch merge.

The data phases use private `migration.json`:
`paused=true`, the active `lock_id`, and `source`/`destination` objects with
`prefix`, `subscription`, `state_account`, `state_scope`, `backup_account`, `backups_scope`,
`key_vault_id`, `key_vault_name`, and `backends` for `trust`, `host` (or a separate `host-NAME` for each target), and `tailnet`. Multiple registered targets require every named host backend. Each backend runs in an isolated private Terraform directory.
Each backend supplies `storage_account_name`, `resource_group_name`,
`subscription_id`, `tenant_id`, `key`. Credential/backend override fields are refused.
A host backend has the `subscription_id` and the `tenant_id` of its target, as in
`config/targets/<t>.json`, also in `destination`. With other values, switch refuses
`vault-move-host-backend` before it pushes.

Pause state-changing workflows and acquire an instance migration blob lease first.
Bootstrap requires the remote lease to be locked and renews that exact lease ID;
local processes also share an exclusive lock. Temporary source vault-RG Blob Data Contributor access maintains this lease in each phase. The container IDs in `state_scope` and `backups_scope` remain validated inventory boundaries; temporary storage grants use their unlocked parent vault RG because account deletion locks prevent cleanup of child-scoped assignments. Bootstrap reads subscription locks and refuses RG/inherited locks before granting. It never removes any lock. This temporarily widens operator data access across that RG; workflows keep their narrow persistent scopes. Further temporary roles are:

| Phase | Source | Destination |
| --- | --- | --- |
| State | Blob Data Contributor on unlocked vault RG | Blob Data Contributor on unlocked vault RG |
| Backups | Blob Data Reader on unlocked vault RG | `<destination-prefix> SF Backup Migration Writer` on unlocked vault RG (read/add/write, no delete) |
| Keys | Secrets User on each required age secret | Secrets Officer on the dedicated instance vault |

All custom display names include the instance prefix. The destination no-delete copy role is defined by the Owner's trust stack and is
never assigned to a workflow identity. Temporary roles grant no WORM or Shared Key
management. Trust's normal ops writer remains unchanged until the barrier.

### Run order

Prerequisites: an instance `ph-vault-move.yml` caller with workflow refs for it
(mint: production; deploy: production and restore; restore: restore) applied with
`sf-bootstrap.sh trust --apply`, and an Owner-authorized `ph-backup-verify` caller
entry per target at a release that contains the vault move (the barrier dispatches
it with `delegation_probe=true`).

1. First read `targets` in `config/instance.tfvars.json`. If a target there has
   `rg_managed_by` `trust`, which is the default, or no `rg_managed_by`, stop here:
   this release cannot move that vault. The destination trust starts with an empty
   Terraform state, so it would create the resource group of that target. But the
   group exists already, with the running host in it: the apply would fail when a
   part of the destination exists. Do not import the group, because then two trusts
   would own it. Issue #93 tracks this case.
   If every target has `host`, make a separate instance directory for the
   destination: a private copy of the instance directory. In the copy, set a new `prefix` and a new
   `state_account_name` in `config/instance.tfvars.json`. Rerun the ordinary full
   `trust` command with `--instance-dir` naming the copy, `--vault-subscription`
   naming the destination subscription and `--apply`, so the destination vault
   exists with its normal workflow roles. Do not run it in the directory of the
   running instance: `trust` writes the vault that it creates into
   `bootstrap.json`, `config/instance.tfvars.json` and `config/targets/<t>.json`, so
   the configuration would name the new vault without a move. Use the copy only
   for the destination `trust`; every later step uses the directory of the running
   instance. There, fill `vault_move.destination` in
   `config/instance.tfvars.json` (account, container `backups`, subscription,
   tenant, state account, staging account and the real client IDs of `plan`, `ops`,
   `deploy`, `restore` and `mint`, which are under `client_ids.vault` in
   `config/targets/<t>.json` of the copy) with `state` still `none`, through review. The
   destination must be in the same tenant as the source and as every active
   target: switch refuses `vault-move-target-tenant` for a target in another
   tenant, whose target-side identities belong to the source trust (a follow-up).
   Every `trust` apply records the `deallocator_role_id` inputs of the hosts
   whose target is not decommissioned (as switch and step 10 skip a
   decommissioned target) as
   `host_deallocator_role_ids` in `config/instance.tfvars.json`, and the deploy
   identity's RBAC Administrator condition accepts those roles besides its own.
   It accepts only an `<prefix> SF VM Deallocator` custom role in a registered
   target subscription with exactly the deallocator's permissions, read from
   Azure; any other role ID refuses before Terraform. Each apply also records,
   under its state account in `config/receipts/trust-deallocator-roles.json`,
   that trust's own deallocator role and the roles its condition accepts. Each
   host's guardrail assignment keeps the source trust's deallocator role until
   the repoint in step 10, and the destination deploy identity can delete it
   only if the destination trust accepted it. Add the destination's entry from the
   receipt in the copy to the receipt of the running instance, and merge it with
   the destination block; switch refuses `vault-move-deallocator-role` while an
   active host's role is not accepted by the destination trust's entry (the
   source trust's list in `config/instance.tfvars.json` does not count).
2. `sf-bootstrap.sh vault-move --phase prepare --apply`. It refuses while a
   destination client ID is a placeholder, and runs the barrier preconditions
   before any grant is removed: every recovery SHA, open handoff and caller SHA on
   main must be selector-capable, the main `ph-backup-verify` caller must declare
   the `delegation_probe` input, and the main `ph-vault-move` caller must have
   exactly one `uses` line. Merge the staged `vault_move.state = "fencing"`.
3. For each active target, approve `ph-vault-move phase=fence target=<t>` promptly,
   adding `drill=true` when `<t>` is the configured drill target. The run prints a `FENCE MANIFEST` line and the canonical JSON; commit it as
   `config/receipts/vault-fence-<t>.json`, exactly as printed, through review the
   same day. Until then ph-ops defers that target's re-mint once its SAS has less
   than 72 h left and raises `backup-failed` with the expiry time. A host awaiting
   restore refuses `host-uninitialized` and gets no manifest.
4. `sf-bootstrap.sh vault-move --phase state --apply` under the pause, as before.
   Keep ph-deploy, ph-restore, ph-teardown and ph-tailnet-import paused from here
   until the `sf/vault-switch` merge: they write the source host and tailnet
   states, and a later write leaves the copy stale. The switch (step 7) refuses
   such a copy; rerunning this phase then copies the newer serial of the same
   lineage over its own verified copy and refuses any other source change.
5. Barrier. Run `sf-bootstrap.sh vault-move --phase barrier` (dry run) and continue
   only when it prints `PRECONDITIONS PASSED; ...`. Set `backup_writers_enabled`
   to the JSON boolean `false` (a string refuses) in `config/instance.tfvars.json` through review and rerun the
   ordinary full source `trust` command with `--apply`: it re-runs the same
   preconditions and refuses before Terraform if one fails. Then repeat
   `sf-bootstrap.sh vault-move --phase barrier --apply`, approving the
   `ph-vault-move` barrier-check run and the `ph-backup-verify` run it dispatches,
   until it prints `BARRIER COMPLETE barrier_at=<time>` and the `EVIDENCE` lines.
   This can take hours.
6. `sf-bootstrap.sh vault-move --phase backups --apply`, then
   `sf-bootstrap.sh vault-move --phase keys --apply` (vault custody) under the
   pause. Commit `config/receipts/vault-move.json` and `config/migration/map.json`
   through review.
7. Dispatch `ph-vault-move phase=switch target=<any active target>` and approve it.
   Review and merge the `sf/vault-switch` branch it pushes, then set the
   repository variable `SF_RECEIPT_ACCOUNT` to the destination account. The pushed
   `config/instance.tfvars.json` drops `backup_writers_enabled`, so the destination
   trust keeps its ops and mint writer grants; never set it to `false` again after
   the switch (`trust` refuses it outside the barrier). The branch also moves each
   active target's `client_ids.vault` and `client_ids.target` to the destination
   identities: in the vault's tenant the source trust's identities are the
   target-side logins too, and the old trust destroy deletes them.
   Before pushing, switch reads each source host and tailnet state with the
   source deploy identity (lineage and serial only; trust is not compared,
   because the barrier applies the source trust on purpose). If one differs
   from the receipt it prints `STATE CHANGED <backend> serial=<n> copied=<n>`
   and refuses `vault-move-state-changed`: rerun step 4 with those workflows
   paused, commit the new `config/receipts/vault-move.json`, then dispatch switch
   again. The check runs once per switch run; from then until the merge only
   the pause protects the states.
   Switch also refuses `vault-move-no-restorable-archive` when no copied backup
   with data comes from a kit of v0.10.0 or later: verify (step 8) could not restore
   any of them. A canary holds no data and does not count. So take a good backup with such a kit before step 3. After the fence, new
   backups go to the destination, and verify does not accept them.
   The switch job holds `deploy` on both sides only for this lineage and serial
   read, because `plan` has no `ph-vault-move` federation; the job stays in
   `production` and pinned to its workflow SHA. One trust has one deploy
   principal per side, so the dispatched target's login reads every host
   backend.
   It sets `bootstrap.json` `backends` to the destination backends the receipt
   verified (`states.<key>.backend`); ph-plan and ph-deploy read them there.
   It also sets the `bootstrap.json` vault coordinates (`subscription`,
   `vault_subscription`, `key_vault_id`, `key_vault_name`, `backup_account`,
   `staging_account`) to the receipt's recorded `migration.json` destination, so
   a later `age-key --rotate` writes the key to the destination Key Vault; pull
   the merged branch before any later `sf-bootstrap.sh` command (under vault
   custody `age-key` refuses a `bootstrap.json` whose `subscription` is not the
   switched `vault_subscription_id` or whose `key_vault_id` is not the receipt's
   destination vault, which catches a destination in the source's subscription
   too). `migration.json` keeps the source.
   Under vault custody it sets each `config/age-keys.json` `version_uri` to the
   receipt's `destination_version_uri`; the receipt keeps the source versions
   for rollback.
8. Dispatch `ph-vault-move phase=verify target=<t> blob=backups/migrated/<64 hex>.age`
   (add `drill=true` when `<t>` is the configured drill target, and
   `accept_runner_exposure=true` under vault custody) onto a rebuilt or drill
   target; verify never restores over an initialized host. It prints a
   `VERIFY MANIFEST` line; commit it as `config/receipts/vault-move-verify-<t>.json`
   through review. Live verify is blocked while `restore.STAGED_FETCH` is False:
   issue 83's staged fetch (P-S) is implemented, disabled until its operator
   step, and verify refuses `restore-fetch-unavailable` until then.
9. Post-switch source check: `sf-bootstrap.sh vault-move --phase backups` (dry run
   after the switch). Continue only on `SOURCE QUIESCENT`; a `POST-BARRIER` or
   `UNCOPIED` line means a source object changed after the barrier.
10. Old trust: ph-ops raises `old-trust-destroy` only after the switch, a valid
    committed verify manifest, every host repointed to the destination trust's
    deallocator role, and 30 days after `barrier_at`; until then it prints
    `old trust retained: ...`. To repoint, set each active host's
    `deallocator_role_id` in `config/host-<t>.tfvars.json` to the destination
    entry's `deallocator_role_id` in `config/receipts/trust-deallocator-roles.json`
    through review, then run ph-deploy for that target and confirm it succeeded
    before the next `trust` apply and before the old trust destroy: the
    destination deploy identity replaces the guardrail assignment, and its
    condition still accepts the source role for the delete. ph-ops reads only the
    committed host input, so the alert can appear before that run. Azure refuses
    to delete the source role while an assignment uses it, and a rebuild after the
    destroy would name a deleted role. When the alert appears and every repointed
    active host has had a successful ph-deploy, run step 9 again. Then stop:
    this release cannot retire the old vault. `terraform destroy` of the old
    (source) trust stack stops at the plan and deletes nothing.
    These resources in `terraform/modules/trust/main.tf` have `prevent_destroy`:
    `azurerm_role_definition.target`, `terraform_data.trust_home` and, when the
    targets are in another tenant than the vault,
    `azurerm_resource_group.target_identities`. Do not remove this protection: the
    same stack owns the resource group of each target with `rg_managed_by`
    `trust`, so the destroy would include the group of a running host. Keep the
    old trust, leave the alert open and do not set
    `vault_move.old_trust_destroyed` to `true`. The old vault still costs money.
    Issue #93 tracks a way to remove only the old vault.

### The barrier stage machine

`--phase barrier --apply` is resumable; every step is saved to
`config/receipts/vault-move.json` before it acts. The stages are
`probe-before-revoke`, `revoke`, `probe-after-revoke` and `complete`.

- Each probe round reads main's SHA, records the round, then dispatches
  `ph-vault-move phase=barrier-check` (the mint identity) and `ph-backup-verify`
  with `delegation_probe=true` (the ops identity, every active target). It prints
  `NEXT approve the ph-vault-move barrier-check run and the ph-backup-verify run,
  then rerun sf-bootstrap.sh vault-move --phase barrier --apply`.
- The next run finds each run by event, branch `main`, creation time and the
  recorded caller SHA. A run still pending leaves the round open, whatever the other run says:
  approve it, or reject it to end it. When a run cannot be
  found one hour after the dispatch, the round is not denied. A round is denied
  only when exactly one run of each file ran at the expected SHA and every
  `SF_BARRIER_PROBE` record reads `denied` for a source client ID. A rejected
  dispatch, two matching runs, a missing or invalid record, or an `allowed` record
  make it not denied. After such a `probe-before-revoke` round it prints `NEXT rerun
  sf-bootstrap.sh vault-move --phase barrier --apply for a new probe round`.
- After a denied `probe-before-revoke` round it revokes the delegation keys of the
  source backup account only, then probes again. After a `probe-after-revoke` round
  that is not denied, the same run revokes again, dispatches a new round and prints the
  `NEXT approve ...` line, because a key may have been issued in between. This is also so
  when a run failed and its records do not count.
- After a denied `probe-after-revoke` round it lists the source; no object may be
  newer than the final revocation. It records that revocation time as
  `barrier_at` and prints `BARRIER COMPLETE`.
- Each barrier run has its own limit, `vault_move.barrier_probe_limit_hours`
  (1-24; the template sets 24). Past it the run fails closed with "Barrier evidence limit
  reached" and keeps the expired run in `barrier_history`.

The evidence proves only that the source delegation keys are denied and revoked.
Removing ops' direct receipt-writer role can take effect later (live probe P13),
so the backups completeness check, the switch re-list and the destination
dead-man check after the switch close that gap.

### Backups, the map file and reruns

Backups list versions with their metadata (`--include vm`) and read each version's immutability policy with the
List Blobs REST call, because the Azure CLI cannot list it. A version without a policy refuses the copy. They
require every version to carry `recipient_fp`, stream only ciphertext, preserve metadata,
use unique destination names and compare both hashes and destination WORM expiry.
Archives are copied to `backups/migrated/<sha256>.age`; receipts under
`receipts/<target>/` keep their names. ph-selftest's test objects
(`selftest/<target>-<run>-<attempt>.bin`) are not backups: backups, its
completeness check and the post-switch source check skip them, and the receipt
lists them under `backups.selftest`. Other unexpected objects, receipt-name
collisions and ambiguous versions are refused. `config/migration/map.json` holds
`barrier_at`, `entries` (source name to destination name) and `source_etags`. A
fresh listing must be fully copied; objects with a server Creation-Time after
`barrier_at` are recorded as `post_barrier` and printed as `POST-BARRIER` lines
with the recovery commands. Source blobs are never overwritten or deleted.

If switch refuses with `POST-BARRIER ...`, recover in this order:

```text
sf-bootstrap.sh vault-move --phase barrier --apply
sf-bootstrap.sh vault-move --phase backups --apply
dispatch ph-vault-move phase=switch target=<t>
```

Reruns are operator-driven. Each barrier rerun re-applies every precondition with
no shortcut, has its own 24 h limit, writes a later `barrier_at` and appends to,
never replaces, the earlier evidence. Switch keeps refusing until a rerun succeeds.

State migration uses `terraform init -migrate-state` with Entra authentication.
Because [`-force-copy` automatically confirms migration questions](https://developer.hashicorp.com/terraform/cli/commands/init#backend-initialization),
the first attempt initializes the destination with `-reconfigure` and inspects it
before copying. Azure's [state manager initializes an empty serial-zero snapshot](https://github.com/hashicorp/terraform/blob/v1.17.2/internal/backend/remote-state/azure/backend_state.go#L104-L138)
when first accessed; a snapshot is empty only with no resources, outputs or check results.
Only an empty destination can receive a copy; an identical state
is adopted without copying, and any nonempty mismatch is refused.
Before migration a pending per-stack receipt records lineage, serial and resource
inventory hash. Readback must match before that backend is verified. Retries first
inspect the recorded destination. An empty pending destination permits retry only
after the source still matches every recorded field. A nonempty mismatch or a
changed source keeps workflows paused. Verified destinations are never migrated
backwards. Dry-run describes these checks without running state pull/list.

Keys copy every mapped exact historical version in memory, write enabled destination
versions through stdin and verify their recipients. The receipt retains both maps
for rollback. No source version is disabled. Receipts never claim a switch succeeded:
`ph-vault-move phase=switch` validates them and the source listing, and
`phase=verify` runs the historical-key restore.

### Fence and verify manifests

Workflows never push to main, so the fence and verify jobs print manifests the
operator commits through review:

- `config/receipts/vault-fence-<t>.json`: `target`, `destination_account`, `blob`
  (the fence receipt written in the destination), `fenced_at`, `run_id`,
  `attempt`, `workflow_sha` and `vm_id`. While fencing, a target's jobs use the
  destination only once this file is committed and names the destination account.
- `config/receipts/vault-move-verify-<t>.json`: `target`, `blob` (a migrated name
  from the map), `destination_account`, `verified_at`, `run_id`, `attempt` and
  `workflow_sha`. ph-ops needs one valid verify manifest before it raises
  `old-trust-destroy`.

## Moving a target

`ph-move` moves a target to another subscription, one approved phase at a time
(ADR 0001, "Moving subscriptions"). Each phase holds the host group of the target
it touches. Workflows never push: prepare, fence, release-source and cutover
print manifests (`config/receipts/move-prepare-<new>.json`, `move-fence-<old>.json`,
`move-release-<old>.json`, `move-cutover-<new>.json`) that you commit through review.

**Never do:** do not run a live fence, or any real-move phase after prepare, until
issue 83's staged fetch is enabled (P-S: implemented, disabled while
`restore.STAGED_FETCH` is False until its operator step), the move's wiring to
the kit's join-receipt writer and upgrade journal completion (P-E; the kit
commands exist, the move does not call them yet), a Tailscale device helper and
a tailnet node rename command have landed, and a prepare has completed and its manifest is committed. The fence
enforces this (`move-prerequisites-unavailable`). At this release no move runs
end to end. While `move.JOIN_RECEIPT_WRITER` is False (the flag-flip follow-up;
issues 97, 98 and 99 must close first), prepare refuses `tailnet-join-receipt-unavailable` before it changes anything,
so it creates and starts no VM. A drill prepare also refuses `restore-fetch-unavailable`
before any change while `restore.STAGED_FETCH` is False.

Prerequisites: an instance `ph-move.yml` caller pinned at the release to
authorize; its workflow refs (mint: production; deploy: production and restore;
restore: restore) applied with `sf-bootstrap.sh oidc-probe --apply` and
`sf-bootstrap.sh oidc-probe --probe-run RUN --apply`, then the full `trust`
command with `--apply`; the production Tailscale federation entry for the
ph-move ref in `config/tailnet/federation.json`; `SF_RECEIPT_ACCOUNT` set; and
the instance keys `tailnet_hostname` and `tailnet_domain`.

Real move, in order:

0. Upgrade the old target to a release whose kit records restore evidence
   (`last-restore.json`, PR15) before its fence. The move restore runs the fence
   backup's own kit, so the fence refuses `restore-evidence-unsupported` before it
   changes messaging when the old host's `sfctl status` has no `last-restore` key.
   That kit must also know `restore-activate`, else the fence refuses
   `restore-activate-unsupported` at the same point.
1. `sf-bootstrap.sh trust --vault-subscription VAULT --target NEW --subscription NEW_SUBSCRIPTION --resource-group RG --location REGION --role-home-target HOME --apply`.
   A real target may add at most one foreign tenant: a second refuses
   (`Multiple foreign target tenants require an Owner-reviewed root composition`).
   Confirm the printed usage and forecast headroom. Supply private
   `config/host-NEW.tfvars.json` and `bootstrap.json` `backends.host-NEW` through
   review.
2. `dispatch ph-move phase=prepare from_target=OLD to_target=NEW` and approve it
   (production). While `move.JOIN_RECEIPT_WRITER` is False (the flag-flip
   follow-up; issues 97, 98 and 99 must close first) it refuses
   `tailnet-join-receipt-unavailable` before any change; once it completes,
   commit the printed prepare manifest.
3. `dispatch ph-move phase=fence from_target=OLD to_target=NEW` (production), only
   once the never-do conditions above hold. It turns the old host's messaging
   off, takes one final backup and deallocates. Commit the fence manifest and the
   `fenced` status the same day, before any scheduled start. While the old host
   stays deallocated, a second fence re-prints the same manifest (see "Retrying
   the move after an abort"). If the final backup fails or leaves too little of
   the backup window, the fence deallocates and refuses `fence-backup-failed`:
   dispatch the fence again (a second backup cannot run on the same start). Do
   not start a vault move between the fence and cutover: the fence and restore
   refuse `vault-move-in-progress` while a vault move is fencing.
4. `dispatch ph-move phase=restore from_target=OLD to_target=NEW blob=BLOB`
   (restore), with the fence manifest's blob. The new host's kit records the
   restored backup in `last-restore.json`; the restore refuses `restore-failed`
   ("restore evidence not recorded") if it does not, and then the new target
   needs a rebuild (`ph-teardown mode=destroy`, prepare and restore again). It
   refuses `restore-evidence-unsupported` before restoring anything when the
   backup's kit records no evidence (see step 0).
5. `dispatch ph-move phase=authorize from_target=OLD to_target=NEW` (production),
   from a caller pinned at the old target's approved release. It refuses
   `move-manifest-invalid` unless the committed fence manifest names the newest
   trusted fence receipt, `fence-receipts-invalid` when a fence receipt cannot be
   checked (see "Only trusted receipts count" below), and `move-restore-unproven`
   unless the new host's `last-restore.json` names the fence backup on this VM;
   then rebuild the new target (`ph-teardown mode=destroy`, prepare and restore
   again). Within 24 h of the new target's `sf-approved-sha`, do the decision-4 Owner step for its four ops
   refs: `sf-bootstrap.sh oidc-probe --apply`, then
   `sf-bootstrap.sh trust --vault-subscription VAULT --target NEW --subscription NEW_SUBSCRIPTION --resource-group RG --location REGION --role-home-target HOME --apply`
   (it stages the callers), then `sf-handoff.py` with the manifest, review and
   merge (see "Deploy handoff").
6. `dispatch ph-move phase=release-source from_target=OLD to_target=NEW`
   (production), about 30 minutes after the fence: inside the Activity Log's lag
   it refuses `source-state-unknown`, and so it does for 30 minutes after any VM
   tag write on the old host; a later retry passes. Dispatch it two times:
   - The first run proves that the old host did not start and prints the RELEASE
     manifest (`config/receipts/move-release-OLD.json`). It deletes nothing.
     Commit the manifest through review.
   - The second run finds the manifest on main, checks everything again and
     deletes the single device the old target owns, by node ID. It refuses
     `device-ambiguous` when that is not clear. If this run stops after the
     deletion, go on with cutover: nothing is lost.

   Follow the `next:` line of each run. When the old target has no device, it
   sends you to cutover after the first run. Do not delete the device by hand:
   that skips the second check. A run more than 89 days after the fence refuses
   `source-state-unknown`, because the Activity Log no longer covers it. While
   no device helper exists it records `operator-pending` and prints no manifest;
   re-run release-source once the helper exists.
7. `dispatch ph-move phase=cutover from_target=OLD to_target=NEW` (production). It
   refuses `move-manifest-missing` until the RELEASE manifest is committed, and
   `move-release-invalid` when it names another fence, backup or source release
   than the committed fence manifest, or comes from the fence's own run: commit
   the manifest release-source printed for this fence. It also refuses
   `tailnet-device-list-unavailable` until a Tailscale device helper
   exists, `old-device-present` when the old target still has its device (do the
   second run of step 6), or when another device, or more than one device, holds
   the configured hostname, and `cutover-host-commands-unavailable` while
   `move.CUTOVER_HOST_COMMANDS` is False: the kit's journal completion exists, but
   the move's wiring to it and the node rename command do not yet (the flag-flip
   follow-up; issues 97, 98 and 99 must close first). A resumed cutover whose new
   host already holds the hostname continues. Afterwards commit the cutover
   manifest and `default_target`, and do the re-sign-ins on the checklist issue.
8. After N days (default 7), once the cutover manifest and `default_target` are
   committed: `dispatch ph-move phase=decommission from_target=OLD to_target=NEW confirm=OLD_RG confirm_destroy=DESTROY OLD`
   (production), with no `backup_receipt` while the old VM exists. Give
   `backup_receipt` only when it no longer exists. Commit the destroy manifest,
   run `sf-bootstrap.sh trust --vault-subscription VAULT --target OLD --subscription OLD_SUBSCRIPTION --resource-group OLD_RG --location REGION --remove-target --role-home-target HOME --apply`,
   and remove the old target's caller entries through review. If the old
   subscription is unreachable, set its status to `decommissioning` through
   review.

**Abort after a fence** (a later phase cannot finish). First restore the source
service: revert the committed fence manifest and the `fenced` status through
review. Before the old host starts, check in the Tailscale admin console (or
`tailscale status`) that no device of the new target holds the configured
hostname; if one does, stop here, keep destination messaging off and raise it
with the operator (this revision has no supported recovery for it). Then start
the old host with `ph-power`. Its messaging stays off; turning it back on is an
operator decision. If cutover ran, check its log first. Cutover only tries to
turn destination messaging off after a failure, and a `deploy-failed` alert
means it could not. Confirm that destination messaging is off, or turn it off,
before starting the old host. A later retry of the move needs a rebuilt new
target when the restore ran (see below).

**No abort after release-source.** This revision does not support an abort
once release-source has deleted the old host's tailnet device. `ph-power`
starts the VM but does not rejoin the tailnet, and after cutover's rename the
configured hostname can still point at the new host, so the old host is not
reachable under it. Do not start the old host as a recovery. Keep destination
messaging off, leave every receipt in place, and raise it with the operator.
The recovery hold is a follow-up issue the orchestrator files; it blocks the
flag flip.

**Retrying the move after an abort.** Every fence receipt stays in the vault
(never delete or rename one). The newest trusted receipt is the fence of
record until Azure shows the old host started after it: a fence re-prints its
manifest while the old host stays deallocated with no start in the Activity
Log, and runs a fresh fence (a new final backup and a new receipt) once the old
host is running or a start is logged. To retry:

1. Revert the fence manifest and the `fenced` status through review (the abort
   above), with the hostname check.
2. Start the old host with `ph-power`. For a fence older than 89 days this start
   is required: the Activity Log no longer covers it, so a fence on a
   deallocated old host refuses `source-state-unknown`.
3. If the restore ran, rebuild the new target, because the restore, the kit and
   prepare all refuse a used destination: `dispatch ph-teardown target=NEW mode=destroy`,
   then prepare again and commit the new prepare manifest.
4. Wait 30 minutes after the start (inside the Activity Log's lag the fence
   refuses `source-state-unknown`), then dispatch the fence again.

Only trusted receipts count: one whose oldest blob version is a complete fence
record of the old target and whose run GitHub shows as a successful ph-move
fence for the same two targets. GitHub writes the targets in the name of a job
of that run (`run / resolve OLD to NEW`), so a host cannot forge them. Hosts can write receipts (the backups SAS), so a receipt that is
shown to be false or out of date is ignored, stays in the vault and raises a
`deploy-failed` alert keyed `fence-receipt-untrusted-<name>`: investigate it as
a possible host compromise. A receipt for another destination refuses
`phase-finished`: finish or abort that move first.

The fence, authorize and decommission refuse `fence-receipts-invalid` in two
cases. The text of the refusal says which one it is:

- **A receipt cannot be checked** ("may be the newest one and cannot be
  checked"): its blob or its GitHub run is unreadable, or its content is invalid.
  Dispatch the phase again, because GitHub or Azure may have been unreachable for
  a moment. If it refuses again, investigate that receipt as a possible host
  compromise. To continue without it, give up the earlier fences: do the steps of
  "Retrying the move after an abort", with the hostname check before the old host
  starts, and fence again. The fence ignores that receipt when the old host runs,
  and every phase ignores it when a trusted fence is newer. After release-source
  there is no abort: raise it with the operator.
- **Two trusted receipts disagree**: stop and investigate both receipts and their
  runs with the operator, since a real fence needs a running old host.

Drill, in order. Drill targets are config only: they live in the vault
subscription in `rg-<prefix>-drill`, never enter `trust` and never count as a
foreign tenant.

1. Set `drill_target` in `config/instance.tfvars.json` through review if it is not
   `drill`.
2. `sf-bootstrap.sh target --drill drill --apply`, and merge the target file.
   Supply `config/host-drill.tfvars.json` (vault subscription, `rg-<prefix>-drill`,
   `Standard_B2as_v2`) and `backends.host-drill`.
3. `dispatch ph-move phase=prepare from_target=OLD drill=true drill_target=drill`,
   then `phase=restore` with `blob=BLOB` and `phase=authorize`, with the same
   inputs. Prepare refuses when the drill's cost headroom cannot be read. Prepare
   refuses before any change, so no drill VM is created or started:
   `tailnet-join-receipt-unavailable` while `move.JOIN_RECEIPT_WRITER` is False
   (the flag-flip follow-up; issues 97, 98 and 99 must close first), and
   `restore-fetch-unavailable` while
   `restore.STAGED_FETCH` is False. Restore also refuses
   `restore-fetch-unavailable`.
4. `sf-bootstrap.sh target --drill drill --apply` again, to stage the drill's ops
   callers, and merge them. ph-ops then runs there and stops the drill host after
   3 h of uptime.
5. Cleanup: `dispatch ph-teardown target=drill mode=destroy confirm=rg-<prefix>-drill confirm_destroy=DESTROY drill`.

## Plan identities and pilot closure

Target receipts preserve `client_ids.vault` and `client_ids.target` for all four
identities, resolve twins in the immutable home's subscription and include
`role_home_target`. Their `plan_inputs.vault.client_id` selects the vault plan
identity for the default providers; `plan_inputs.target.target_client_id` feeds
the trust root's `target_client_id` and every generated target alias. Owner bootstrap
uses CLI authentication with `target_client_id=null`, without persisting a plan
twin selection into Owner inputs. WP4 grants plan Reader on vault, drill, workload
and twin trust RGs, plus subscription authorization-reader roles; these grants
remain managed by Terraform and are inspected in actual same/cross-tenant mock plans.

At `pilot_end_date`, pause uploads and state-changing workflows and hold the
instance `migration.lock` blob lease. Put `paused=true` and the actual `lock_id`
in private `pilot-closure.json`, then rerun the ordinary full `trust` command with
`--close-pilot --apply`. An early date, absent pause or lost lease fails closed.
The full trust apply locks account defaults and the optional fallback container
policy using WP4's ETag-bound POST action. Bootstrap then grants temporary Blob Data
Owner on the unlocked vault RG, renews/verifies the lease, and calls WP4's
`lock-backup-versions.py` implementation to enumerate all pages and versions, lock
unexpired Unlocked policies without changing expiry, and recheck the complete
inventory. It removes and verifies **all** temporary grants before publishing
`config/receipts/pilot-closure.json` (`account`, `pilot_end_date`, `versions_locked`,
`inventory_verified`, `temporary_roles_removed`, `lock_id`). Uploads remain paused
on any failure; cleanup and idempotent reruns are safe. The operator resumes only
after inspecting that completion receipt. A previous closure receipt is invalidated
before each new closure attempt.

For a new backup account after pilot end, keep uploads paused, initialize trust
with a temporary future end date (Azure creates only Unlocked account policies),
restore the intended date, then run `trust --close-pilot --apply`. No bootstrap
receipt substitutes for the later live deployment/restore acceptance gates.

## Acceptance evidence

Run `bash ci/check.sh`; it includes shellcheck of both entry points and every Bats
file, the WP5 stub suite, WP4 mock Terraform tests, actionlint, zizmor, gitleaks and
LF/identifier checks. Every external CLI in Bats is a fail-closed local fake,
including `az`, `gh`, `terraform`, `curl`, `tailscale`, age and escrow. Unexpected
commands fail. Fixture IDs are symbolic; secret sentinels are generated only at
runtime and assertions scan output, argv and all temporary files for leakage.

| Requirement | Bats test name (in `tests/bootstrap.bats`) |
| --- | --- |
| Verified carve-out and receipt published in one PR | `init carve-out requires every readback and otherwise stages operator-only CODEOWNERS`, `init names an open carve-out pull request when its conditions no longer hold`, `init computes merge mode before staging and stages the receipt and carve-out in one run` |
| Actions settings and no receipt | `init sets Actions workflow permissions read without PR approval and refuses a mismatch`, `init publishes no receipt and names step A11 without a rulesets receipt` |
| Clearance once, Owner recovery, guarded re-pin | `init writes the first clearance only when absent`, `gate-clear refuses unsafe operators, windows, shadows and anchors`, `gate-clear works without a machine user in operator-only mode alone`, `gate-clear writes the exact clearance and reads it back`, `gate-clear lists every touching commit since the old anchor and refuses an incomplete list`, `rulesets apply rewrites the clearance after a re-pin only at a clean anchor` |
| Interrupted and concurrent clearance writes | `init interrupted while it reads the merge mode stages no operator-only CODEOWNERS`, `init never repeats an interrupted first clearance or replaces one written meanwhile`, `rulesets apply keeps logins refused when a latch lands on the old anchor during the clearance refresh` |
| All five payloads managed; absent team explicitly skips tags | `rulesets manage every committed payload and announce none as not applied`, `rulesets release tags are skipped without a team and require a resolvable nonzero team` |
| Plan before writes, notes pin and readback safeguards | `rulesets notes gate refuses a blob mismatch and a non-ancestor commit`, `rulesets notes gate renders the resolved commit, source ID and selector union`, `rulesets port the by-hand apply safeguards` |
| Read-only rulesets health | `rulesets check is read-only and reports match, drift, disabled and unreadable` |
| Opt-in for an operator who works alone; strict by default | `rulesets --solo-operator adds only the operator as a pull request bypass and records the choice`, `rulesets --check reports solo operator drift in either direction`, `rulesets --apply needs a flag when the two records of the solo operator choice differ`, `rulesets --solo-operator refuses other setups before any write`, `rulesets --no-solo-operator restores the strict ruleset when a second person joins`, `rulesets --external-source manages only the instance repository of someone who does not own the source` |
| Actions policy for the release-notes gate | the five `actions-policies ...` tests; `test_actions_policies.py` compares the payloads with the workflows |
| Receipt-pinned gate evidence and retention | `WP6 gate-run accepts only the receipt-pinned gate claim`, `WP6 gate-run then probe then trust keeps the gate claim without Tailscale` |
| Dry-run and idempotence | `dry-run is default...`, `trust applies WP4 variables...`, `rulesets apply all five payloads in order and write the stem-keyed receipt`, `rulesets dry-run renders all five payloads and writes nothing` |
| Probe caller grants the called workflow's permission union (#87) | `#87 probe caller grants the union of every called job permission, skipped jobs included`, `#87 probe refuses an unreadable, unparseable or write-all called workflow before writing the caller`, `#87 probe refuses a privileged ref outside source_repo, an undocumented level or a duplicate key before writing the caller` |
| Actual immutable subjects and exact workflow refs | `environment-scoped probe collects real sub...`, `probe refuses wrong sub...`, `trust refuses changed subject template...`, `tailscale federates exact probe claims...` |
| Role scopes and WP4 names | `trust applies WP4 variables...`, `subscription scope sets host RG ownership`, all three `vault ...` phase tests |
| RG grants, account delegation, ops cost reader/twins, ABAC write/delete constraint | WP4 `trust.tftest.hcl` mock assertions and `test_terraform_contract.py`, also run by `check.sh`; bootstrap passes these exact stacks and preserves all targets |
| Secrets never in argv/output/disk | `age-key vault custody...`, `operator custody...`, `restore-assist streams...`, `vault keys copy...`, `tailscale federates...` and injected-failure tests |
| One/two reviewers | `single reviewer disables...`, `two distinct reviewers enable...` |
| Instance template substituted from a verified release | `init substitutes the release SHA, tag and source into the template callers and renovate.json`, `init refuses without a tagged release before any write`, `init re-verifies the release tag immediately before staging the template`, `init keeps existing instance callers and still stages CODEOWNERS` |
| Create-only enforced at the bootstrap branch base (#108) | `#108 init bases the bootstrap branch on the commit it checked, so a caller added on main meanwhile is not replaced`, `#108 init refuses an existing bootstrap branch whose create-only file differs from the template`, `#108 init refuses an existing bootstrap branch that inherits a create-only file instead of proposing it`, `#108 init refuses an existing bootstrap branch that inherits an equal CODEOWNERS instead of proposing it`, `#108 init revalidates a nothing-to-stage decision against the live main before writing the first clearance` |
| Unsupported/unknown capability and invalid Actions policy | `init refuses Free Pro Team...`, `init reports only the wrong...`, `init names the missing admin:org scope...`, `init refuses a selected Actions policy...` |
| Protection-rule readback and reviewer wait | `init refuses failed protection...`, `single reviewer disables...` |
| Spending-limited same-subscription refusal | `spending-limited same-subscription vault...` |
| No baseline policy/settings/tag-owner writes or device joins | `tailscale federates exact probe claims...`, `tailscale creation failure...` |
| Temporary age write role and cleanup | `age-key vault custody...`, `age-key refuses missing escrow...`, `lost grant response and SIGTERM...`, `cleanup failures retain crash ledger...` |
| Migration verification and all cleanup paths | `every migration phase cleans...`, `vault migration refuses lost lease...`, all three successful phase tests |
| Historical key preservation/selection | `key rotation preserves enabled...`, `vault keys copy...`, `restore-assist refuses unknown...` |
| Static caller isolation | `static target caller additions preserve...` |
| Interrupted migration and retry | `state migration inventory failure...`, `backend migration init failure...`, `vault state migration isolates...` |
| Grant propagation and token cleanup failures | `age-key cleans after failed grant...`, `tailscale reports token cleanup...` |
| Target removal and authorization-only revocation | `target removal requires...`, `revoke targets only...` |

These are offline implementation checks, not live approval, token exchange, restore
or cloud authorization evidence. This repository still lacks the later deployment,
trusted teardown, migration-switch and rotation workflows and the implemented merge
gate. Bootstrap refuses unresolved workflow refs and ruleset releases; no stub,
fallback subject or bootstrap receipt waives the ADR's live release gates.

The API contracts are documented in [GitHub OIDC customization](https://docs.github.com/en/rest/actions/oidc),
[GitHub token claims](https://docs.github.com/en/actions/reference/security/oidc),
and the [Tailscale v2 keys client](https://pkg.go.dev/tailscale.com/client/tailscale/v2#KeysResource.CreateFederatedIdentity).

## WP4 port contract regressions

Ported from `b6b019e` against final WP4 (`574d9d3`), preserving its existing guards,
provider/module pins and seven prefixed role definitions. The WP5 migration role
is also prefixed and grants read/add/write blob data only.

| Bootstrap side <-> final Terraform contract | Regression evidence |
| --- | --- |
| Vault RG, state account, `tfstate`, `state-cannot-delete` IDs <-> all four root import blocks | Bats `bootstrap calls and receipts match parsed WP4...` invokes `verify_contracts.py`, parsing the real blocks and comparing executed resource/lock calls |
| State GRS/network/OAuth/TLS/shared-key settings and seven-day blob/container soft delete <-> `module.state` | Same parsed-contract test, unsafe-storage tests and `trust_storage_and_authorization` Terraform mock |
| Complete target inventory <-> rendered subscription providers, RG readiness and moved addresses | Parsed-contract Bats; `trust home survives...`; WP4 renderer and workload RG mocks |
| Shared trust/revoke input allowlist <-> every declared and required root variable, including `role_home_target` and `target_client_id` | `test_allowlist_equals_actual_trust_root_variables`; parsed-contract Bats; `revoke targets only...` |
| Explicit stable home and twin lookup <-> persisted home guard and home-bound target aliases | `trust home survives...`; `trust_home`/missing-home/earlier-target Terraform tests; target-removal Bats |
| Prefixed migration role lookup <-> `${var.prefix} SF Backup Migration Writer`; other role names and ABAC remain WP4-owned | `vault backups stream...`; Terraform migration permission/name assertion and second-prefix role test |
| Vault/target plan client receipt <-> `target_client_id` on default target and generated aliases; plan read grants | Cross-tenant/parsed-contract Bats; WP4 `trust_read_findings` on actual same/cross-tenant plans |
| Owner provider/feature registration <-> registration-disabled providers and read-only deploy prerequisite gate | `Owner registers all final namespaces...`; WP4 preflight/provider tests |
| Owner role creation -> recorded deallocator ID -> host RG only -> full trust <-> host-owned RG data read before grants | `host-owned RG initialization...` parses host variables and verifies ordering |
| Original bootstrap and five protocol/maintenance inputs <-> host pass-through; obsolete budget start omitted | Same host initialization Bats; WP4 host upgrade and plan-guard tests |
| Separate staging account, container and receipt <-> WORM-free `module.staging` and one-day lifecycle | `restore staging account and receipt...`; WP4 staging storage/lifecycle mocks |
| Temporary storage roles on unlocked vault RG <-> account deletion locks; ledger cleanup | `temporary storage roles refuse inherited RG locks...`; all migration/cleanup Bats |
| Pilot closure receipt <-> Locked account/fallback defaults plus complete version locks | Two `pilot closure...` Bats, WP4 fallback-lock mocks and paginated/partial-failure/expiry-preservation tool tests |
| Fresh private rendered trees <-> renderer containment and literal disk protection | Parsed-contract Bats; `test_renderers_reject_source_symlink_escapes_before_execution`, `test_private_parent_symlinks_cannot_write_outside_instance`, WP4 renderer regressions |
| No tailnet baseline mutations <-> three-import no-diff baseline, real non-operator deny source and strict policy lint | Existing tailnet Bats; retained WP4 tailnet/policy suites (bootstrap owns no policy/deny-test inputs) |

All acceptance checks are offline. The probe workflow must still run in the private
instance and the operator must verify live approvals, token exchanges, RBAC, WORM,
restore and migration-switch evidence before release.

Tailscale federation uses only allowlisted identity/file pairs in plan or production; restore deploy claims, vault move, rotation, merge gate and mint receive no key. Descriptions and managed inventory use `sf-plan-` and `sf-production-` plus the entry key; withdrawals retain those prefixes. `--print-subject` prints only eligible claims. See [Tailscale federation and scopes](https://tailscale.com/docs/features/workload-identity-federation) and [API](https://tailscale.com/api).
