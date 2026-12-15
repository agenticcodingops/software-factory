# ADR 0001: Deploying Paperclip and Hermes to Azure (revision 3)

- **Status:** Proposed, 2026-11-26. Revision 3 addresses the deployment, recovery and authorization review findings on revision 2.
- **Applies to:** `hosting/paperclip-hermes/` in `software-factory`. That directory was absent when revision 3 was written.
- **Implementation note (2026-12-06):** the kit was imported in commit `ba1b42f`, and the directory now also holds the Terraform modules and stacks, the bootstrap, the tools and the ruleset payloads. CI (`ci.yml`, `kit-e2e.yml`) runs their tests, and the Terraform and bootstrap tests run offline only. `ph-deploy`, `ph-selftest`, `ph-rotate-age`, `ph-restore`, `ph-teardown`, `ph-vault-move` and `ph-move` now exist and are tested offline only. Nothing has been deployed from this repository, so this ADR stays Proposed. The [README status table](../../README.md#status) tracks what exists.
- **Supersedes:** the portal steps of the original pilot runbook, and revisions 1–2 of this ADR.
- **Notation:** "[V]" marks a fact verified on 2026-11-26 against a primary source. "Open" marks something that still has to be tested; each Open item has a self-test or acceptance test, and either a documented fallback or, where stated, it blocks release.

## Context

Paperclip is an agent control plane and Hermes is an agent gateway. This ADR proposes running them together as a hardened Docker Compose kit on one Linux VM. Work package WP2 imports the kit into `hosting/paperclip-hermes/kit/` as one commit whose message records the private source repository and commit. That import is now present (commit `ba1b42f`), and this repository's CI runs the kit's unit tests and `kit-e2e`. This ADR does not yet link passing evidence for each control below, so all six stay **Open** here until that evidence is linked:

| Proposed control | Acceptance test before a deployment release |
|---|---|
| Pinned image digests | Reject every Compose image or Dockerfile base without a digest; inspect the running image IDs against the release manifest. |
| No public inbound ports | Terraform NSG assertions plus the external scan in self-test 9. |
| Containers blocked from IMDS and WireServer | Container probes to both endpoints fail and increment the host DROP counters. |
| No VM managed identity | Assert empty managed identities in both the plan and the deployed VM's ARM response. |
| Encrypted nightly backup with a write-only upload credential | Run the timer, decrypt and restore its blob in a drill, and prove the upload SAS cannot read, list or delete. |
| Fenced restore with messaging off | Restore a seeded backup and assert that no messaging service starts or sends until an explicit unfence. |

The repository layout, scripts, workflows and tests below are implementation requirements. WP2 imports the kit into `hosting/paperclip-hermes/kit/` as one commit whose message records the private source repository and commit. Evidence for every control above comes from this repository's own unit tests and `kit-e2e` CI, which must exist and pass before release. The controls remain Open until that CI exists and supplies passing evidence. Until then, bootstrap and deployment are unavailable; there is no deployable fallback.

This ADR specifies a reusable deployment for adopters whose private repositories can enforce the required approvals. An adopter connects GitHub to an Azure subscription, runs one bootstrap script once, and then runs workflows. They get Paperclip, Hermes or both. Day-2 work is automated: upgrades, backups, credential rotation, cost guards and subscription moves.

**Constraints that shape the design:**

- **Release pace.** Paperclip ships a stable CalVer release every 1–2 weeks. Hermes ships 1–2 semver releases a week, plus daily canaries [V]. Paperclip v2026.1117.0 is declared a "rollback floor": after its migrations, an older image cannot run against the database [V]. **So rollback must restore data, not only swap the image.**
- **Spending limit.** On a subscription with a spending limit, running out of credit stops and deallocates every VM and makes storage read-only until the next billing period [V]. **So backups and Terraform state must not live in that subscription by default.**
- **Budget data lag.** Cost data lags 8–24 hours and can lag up to about 72 hours. For Visual Studio offers it is a retail estimate with no credits applied [V]. **So a budget alert is a coarse guard, not a precise one.**
- **GitHub OIDC subjects.** Repositories created after 2026-07-15 use immutable OIDC subjects (`repo:<owner>@<id>/<repo>@<id>:…`) [V]. An Azure identity holds at most 20 federated credentials, and they accept no wildcards [V]. A reusable workflow's `sub` describes the caller, not the called workflow [V].
- **Tailscale policy file.** `tailscale_acl` overwrites the whole tailnet policy file. It must be imported first [V].
- **Run command.** It needs a running VM, and whether it echoes protected parameters is unverified (Open). **So no plaintext secret ever travels through it** (decision 9).

## Decisions

1. **Public repository plus private instance repository.**
   - The public repo holds the modules, root stacks with their lock files, the kit, the reusable workflows, the bootstrap script, a Renovate preset, the merge-gate workflow and the docs.
   - Each adopter creates a private instance repo from `templates/instance/`. It holds only settings, the tailnet policy, thin caller workflows and run history.
   - *Why:* strangers write no Terraform; personal IDs never reach the public repo; upgrading means bumping one ref.
   - Private instance repos require **GitHub Enterprise** with required environment reviewers. Free, Pro and Team are unsupported for this approval model [V]; see [GitHub's reviewer availability](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/review-deployments). Operator merges alone do not replace deployment approval gates.

2. **Three failure boundaries, with a single-subscription mode for small adopters.**
   - The *target* subscription runs the VM.
   - The *vault* holds backups, Terraform state, the Key Vault and the identities. It survives the loss of the target.
   - The *tailnet* is the third boundary.
   - `vault_mode = separate-subscription` is the default. `same-subscription` puts the vault in its own resource group in the target subscription. The bootstrap refuses that mode when the target's `subscriptionPolicies.spendingLimit` is `On`, unless `--accept-vault-risk` is passed, and the quickstart documents the risk of losing backups with the subscription.
   - *Why:* losing the target subscription, or having it disabled by its spending limit, leaves backups, state and the ability to move intact. Adopters with one subscription still have a path.

3. **Privileged resources are applied only with the operator's Owner login, through the reviewed bootstrap script.**
   - `sf-bootstrap.sh` creates the state storage account with `az`. This is the only resource made outside Terraform, because of the chicken-and-egg problem with the backend.
   - It then applies the **`trust` stack** under the operator's own login. That stack is Terraform in the public repo and holds:
     - identities, federated credentials, custom roles and role assignments, including read-only Cost Management Reader for `id-sf-ops` on each target subscription (on its target-tenant twin when tenants differ);
     - the workload resource group (in resource-group scope mode);
     - the backup storage account, with its WORM policy, lifecycle rules and locks;
     - the Key Vault.
   - The bootstrap-created vault RG, state account, container and deletion lock are imported into the stack, so everything is IaC with drift detection.
   - No workflow identity can apply `trust`. `ph-plan` plans it read-only every night. A pending diff, such as an AVM bump in a new release, opens an `ops-alert` asking the operator to run `sf-bootstrap.sh trust --apply`.
   - *Why:* a deploy identity must never be able to widen its own rights or delete backups. The cost is an operator run only when the trust stack changes, which is rare.

4. **Resource-group-scoped trust by default.**
   - In resource-group scope mode, the `trust` stack owns the empty workload RG, and the `host` stack references it with a data source (`var.rg_managed_by = "trust"`). No `import` block is needed.
   - With `--scope subscription`, the `host` stack creates the RG (`rg_managed_by = "host"`). Before full trust apply, the Owner initializes only the target role definitions in trust, records the deallocator role ID in private host inputs, then applies only the host-owned RG in the host backend. The trust composition reads that existing RG before assigning RG-scoped roles. See the [initialization sequence](../../hosting/paperclip-hermes/terraform/README.md#backend-and-target-boundaries). No subscription-wide Contributor grant is needed.
   - The deploy identity gets Contributor on that RG only, plus Cost Management Contributor at subscription scope for the subscription budget.

5. **No stored cloud secret anywhere.**
   - Azure uses GitHub OIDC with user-assigned identities.
   - Tailscale uses workload identity federation (`oauth_client_id` plus `audience`) [V].
   - All IDs are non-secret configuration in the private instance repo.
   - *Why:* nothing in GitHub can be leaked and replayed.

6. **Terraform state holds no long-lived secret.**
   - No `random_password`, no `tls_private_key` and no SAS goes into state.
   - The VM module is called with `generate_admin_password_or_ssh_key = false` and a public key only.
   - The only secret in state is the Tailscale join key: single-use, preauthorized, and expiring after 3,600 s [V].
   - `terraform test` asserts that the plan contains no `tls_private_key` or `random_password` resource, and CI greps the mocked plan JSON for `private_key_pem`.

7. **The upload credential is a user-delegation SAS (amends the earlier stored-policy decision).**
   - Scope: `sr=c`, `sp=cw`, valid for at most 7 days, minted with OIDC [V].
   - Shared Key is off on every storage account.
   - The delegation-key action (`generateUserDelegationKey`) is granted **at storage-account scope**, because it is an account-level action. Data actions are granted at container scope. The SAS grants only the intersection, so it can neither read, list nor delete [V].
   - Stored-policy SAS credentials are unsupported. They require a service SAS, which [Azure rejects when Shared Key is off](https://learn.microsoft.com/en-us/azure/storage/common/shared-key-authorization-prevent); [stored policies cannot bind a user-delegation SAS](https://learn.microsoft.com/en-us/rest/api/storageservices/define-stored-access-policy) [V]. If delegation minting fails, keep the existing unexpired delegation SAS, alert and retry; once it expires, refuse operations requiring a fresh off-site backup. Never enable Shared Key as a fallback.

8. **Custody of the `age` key: the long-term private key never reaches the VM or a workflow by default.**
   - The key pair is generated on the operator's device by `sf-bootstrap.sh age-key`, and the private key is never written to disk.
   - `custody = operator` is the default and is recommended. The private key lives only in the operator's password manager.
     - Restores use **per-restore re-encryption**. The restore host generates an ephemeral age key in `/run` and returns only its public recipient. On the operator's device, `sf restore-assist` streams the chosen blob through `age -d` (with the long-term key) and `age -r <ephemeral>` into a `restore-staging` container.
     - The host restores from that blob and shreds its ephemeral key.
     - The long-term key never touches the VM, ARM or GitHub.
   - `custody = vault` (opt-in) stores the key as a Key Vault secret version that only the approval-gated restore identity can read. The same re-encryption then runs on a GitHub-hosted runner, so the plaintext key and the plaintext stream are briefly in runner memory. The run requires the input `accept_runner_exposure=true` on top of the `restore` approval, and the ADR states this deviation explicitly.
   - Every blob carries the recipient fingerprint as non-secret metadata.
     - Superseded keys are kept as password-manager entries or as **enabled** Key Vault secret versions readable only by the gated restore identity and the operator during authorized custody operations. Rotation stops using them for new backups; it does not disable or expire them while a retained backup needs them. [Disabled secret versions cannot be read, even by version ID](https://learn.microsoft.com/en-us/azure/key-vault/secrets/javascript-developer-guide-enable-disable-secret) [V].
     - Retire a key only after the last backup using it has passed both its retention and lifecycle period (45 days), and inventory confirms no retained blob, version or migration copy still needs it.
     - The restore picks the key by fingerprint, resolves the recorded exact secret version URI and verifies that its derived recipient matches. An unknown fingerprint or unreadable version stops the restore with an operator alert; the restore identity cannot change secret properties.
   - Rotation is no longer needed after a restore, because the long-term key never left custody. It is a scheduled or on-suspicion action (see "Backups and key custody", "Keys").

9. **Commands reach the VM through managed run command, and machine secrets travel only as envelope-encrypted ciphertext.**
   - On first boot, cloud-init generates a host **delivery key pair**: an age X25519 key in `/etc/paperclip-hermes/delivery.key`, root, mode 0600, never included in backups.
   - `ph-deploy` reads the public recipient through run command (`sf-host-agent recipient`) and records it as the VM tag `sf-delivery-recipient` in the form `<recipient>;vm=<vmId>`. Within the role model the tag writers (the deployment protocol's identities) are in-model; Activity Log checks of the writer are defence in depth.
   - Workflows encrypt the SAS and the join key to that recipient and pass only ciphertext, as named parameters. `sfctl` decrypts on the host.
   - A recipient that no longer matches the tag raises an alert, and nothing is delivered.
   - Every workflow deletes its run-command resources when it finishes.
   - *Why:* CI never joins the tailnet, so "only the operator reaches the VM" stays literally true. If run command echoes parameters in GET, the Activity Log or `/var/lib/waagent`, only ciphertext is exposed. Self-test 1 becomes defence in depth instead of a blocker, and no weekly manual fallback exists.
   - Human secrets never use this path (decision 12).

10. **Upgrades are detected by Renovate and deployed in a fixed order: off-site backup → Terraform apply → kit upgrade with a local rollback point → health check → automatic rollback.**
    - Existing VMs retain their creation-time bootstrap `custom_data`, with no release SHA. Every later kit SHA reaches the host only through the upgrade protocol.
    - To create the rollback point, stop application writers (Paperclip, Hermes, sandbox and Caddy), dump the still-running PostgreSQL with `pg_dump`, then stop PostgreSQL before archiving volumes. Skip the database steps when Paperclip is not installed.
    - Rollback restores the local plaintext rollback point (a database dump plus the volumes) after checking out the previous kit commit.
    - Terraform changes cannot be rolled back automatically. Destructive plans are therefore refused before apply (see "Upgrades").
    - Renovate rather than Dependabot, because it can share one preset across instance repos, update tag@digest pins and refresh lock files, and its Terraform support covers versions beyond 1.15 [V].

11. **Approval model and merge gate.**
    - **Environments.**
      - `production` and `restore` need the operator's approval and are limited to `main`.
      - `ops` is unattended and limited to `main`.
      - `plan` is unattended with **no branch restriction**, because its identities are read-only, so PR plans work.
    - **Self-review.** In single-operator mode, `init` leaves "prevent self-review" **off**, because GitHub would otherwise block the operator from approving any run they triggered. It is turned on only when `--reviewer` lists two or more people. The documented convention is that agents, not the operator, trigger the runs the operator approves.
    - **CODEOWNERS** in the instance repo:
      - The operator owns `.github/**` and `config/**`, including `config/tailnet/**`, and `.github/workflows/ph-*.yml` in operator-only mode.
      - In required-workflow mode bootstrap ends CODEOWNERS with the owner-less `.github/workflows/ph-*.yml` line, only after verifying the receipt, full org ruleset readback, branch rules, tag ruleset, instance ruleset and machine-user role. The gate requires current-head CODEOWNER approval for every other `.github/**` change, including caller additions, removals and target-input changes. See [last-match ownership](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners).
    - **`sf-merge-gate`** is an **organisation ruleset "required workflow"**. It comes from a repo the PR cannot change, at a SHA pinned in the ruleset; for agenticcodingops that is `software-factory` at a release SHA. The gate:
      - passes a PR that touches only `ph-*.yml` callers, where each change is only a `uses: …@<sha> # vX.Y.Z` line pointing to a tagged `software-factory` release;
      - also requires, for each **per-target ops-plane caller entry** (`ph-ops`, `ph-power`, `ph-cost-guard`, `ph-backup-verify`), that `<sha>` equals that entry's target VM tag `sf-approved-sha`, read with the plan identity; each entry has a fixed target input and its own literal `uses:` SHA;
      - for any other change to `ph-*.yml`, requires an approving review from a CODEOWNER.

      A PR that adds a job named like the gate does not satisfy it, because the ruleset binds the workflow file and its source repo, not a check name.
    - **Which code can reach root on the VM.** Renovate bumps only the nine grouped production-plane callers; the monitor and the ops entries advance only through the handoff. Terraform passes through all existing protocol tags unchanged (see "Terraform modules", "Details"); only the approved `ph-deploy` finish step publishes the new `job_workflow_sha`, after kit health and the port scan pass. For that target only, it first records the previous approved SHA in `sf-recovery-sha` with `sf-recovery-until` (24 h maximum), then writes the new approved SHA and **emits** a canonical manifest of that target's four ops-plane caller entries; it pushes nothing. Other targets' caller refs and approval tags stay unchanged. The previous SHA may run only the recovery commands defined under "Upgrades" during that target's handoff. After the Owner's trust step, an agent with its own `gh` login pushes `sf/ops-ref-<target>-<sha>` with `tools/sf-handoff.py` and opens the PR; the gate verifies the new SHA against that target. Under last-push approval the machine user pushes and the Owner approves, or the Owner pushes and the machine user approves through `tools/sf-approve.py`; after the merge, other open PRs need a fresh pull_request event (close and reopen, or push). No candidate SHA gains unattended root before a successful approved deploy.
    - **Without org required workflows.** If the Enterprise organisation cannot enforce the required workflow, there is no agent self-merge for `ph-*.yml` changes: the operator merges them. `init` detects this separately from deployment reviewer protection, which remains mandatory.
    - **Two-bot rule in the instance repo.** Each adopter decides; the recommended default is that a gate-verified ref bump is a mechanical carve-out, because the referenced code passed the two-bot rule in the public repo. One approval stays required; the machine user approves only through `tools/sf-approve.py`. After human review the approver re-runs the gate; after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA. Every other instance PR needs two bots or the operator. The template ships an optional `claude.yml` for adopters who want bot review there.

    ph-plan's merge-gate-missing failure is advisory: instance-repo.json has no required status check, because a same-named job could satisfy one. While the owner-less caller line is present and the org rule is inactive (repository renamed, disabled, evaluate mode or re-pinned), every workflow login except ops refuses and ops only deallocates. A credential-free latch job in ph-plan and the monitor appends a latch status no workflow token can remove. Logins stay latched after restoration until the Owner runs `sf-bootstrap.sh gate-clear`; closing, editing or deleting the merge-gate-missing issue changes nothing. Caller changes merged during the window stay on main and the open alert lists them; deleting a caller is detected but not undone.

    Recovery is operator-only, in this order: review and revert the listed commits; restore the rule or re-run `sf-bootstrap.sh init --apply` (which restages operator-only CODEOWNERS unless every carve-out condition verifies again); run `sf-bootstrap.sh gate-clear --confirm <head> --apply` last. A window shorter than the 15-minute monitor cadence with no ph-plan run inside it refuses live while open but is not latched afterwards; decision 11's history check still refuses uncovered caller commits. An org-level variable of the same name applies only after an admin deletes the repository variable. The machine user must have no Variables or Environments write credential; until P23 passes, treat the latch as advisory against that user. Humans can still approve during the window; the monitor detects it on its 15-minute check. sf-approve.py trusts only a ruleset run bound to the source repository and gate_sha, with the newest such run deciding (P15).

12. **Human secrets go over Tailscale SSH in check mode.**
    - Interactive form: `tailscale ssh -t admin@<host> sudo sfctl secret set <name>`. The `-t` allocates a TTY so the prompt does not echo.
    - Piped form: `<pm-cli read …> | tailscale ssh admin@<host> sudo sfctl secret set <name> --stdin`. `sfctl` refuses a non-TTY stdin without `--stdin`.
    - `sfctl` writes atomic 0600 files into the kit's `.secrets/` directory under names listed in `SECRET_FILES`, so backups carry them, encrypted. It then regenerates `compose.env` or the `*_FILE` mounts so each secret reaches only its service.
    - For a GitHub token, `sfctl` calls `GET https://api.github.com/` from the host and records the `github-authentication-token-expiration` header as the real expiry.
    - *Why:* the secret goes straight from the operator's device to the file over WireGuard, and check mode forces a fresh sign-in.

13. **Cost guards are layered and sized to real headroom and to the real billing period.**
    - **Headroom** = the monthly credit minus the forecast spend of the *other* resources in the target subscription, over the billing period set by `billing_period_start_day`.
    - Deploy refuses when the headroom is less than one week of the chosen run hours, unless `override_cost` is set.
    - The other layers:
      - auto-shutdown;
      - an enforced daily run time;
      - a 14-hour uptime cap;
      - budget-driven deallocation;
      - `ph-cost-guard`, which is authoritative and queries usage and forecast using `id-sf-ops` with read-only Cost Management Reader on each target subscription;
      - an approval-gated **park** tier for when deallocation is not enough.

14. **App selection.**
    - `apps = ["paperclip","hermes"]`, or either one alone, maps to Compose profiles.
    - The default size is `Standard_B4as_v2` for both apps and `Standard_B2as_v2` for one.
    - `vm_size`, `location` and the subscription are per-target settings.

15. **One host at a time, one operation at a time.**
    - All VM-touching operations share the GitHub concurrency group `sf-host-<target>` with `cancel-in-progress: false` and `queue: max`. [GitHub retains up to 100 pending entries and cancels additional arrivals](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) [V]. Hold the group once for the whole operation; nested jobs must not acquire the same group and deadlock their parent. Recheck state and shutdown deadlines when execution starts, since dispatch order is not guaranteed.
    - An automatic stop is bound to its session (issue 107): the monitor dispatches ph-power with `session`, the run id of the ph-power start it ends. Inside the host group, ph-power stops only when that session is still the current boot and the host is due (`stop_due`, waiting up to 15 minutes for a deadline that is that close). A session that a later stop or a newer boot has ended is skipped as superseded, never stopping the newer session; with no readable start receipt for the session it falls back to `stop_due`. An operator stop without a session is unchanged.
    - A separate completion monitor (ph-host-monitor), run every 15 minutes and on dispatch, outside the host group and with no VM credentials, alerts on cancelled host runs with a run link and the requested operation; it has no `workflow_run` trigger because the trusted-context table (`sfwf/context.py`) accepts only schedule, dispatch and push for it. The scheduled monitor also reconciles each session's stop against stop runs bound to that session (its own session, or an operator stop created after the start), separating in flight, verified (the host job succeeded) and failed; it retries a failed session stop up to 3 attempts, then leaves an outstanding-stop alert with ph-ops as the backstop. It surfaces queue overflow in the Status issue and retries an outstanding stop once capacity is available. A cancelled stop must never be reported as completed.
    - Acceptance (Open): hold a restore, queue a stop, then queue ops; both pending operations remain and the stop eventually runs. Fill all 100 pending slots and assert the extra cancelled run produces an alert and an outstanding stop is retried. Until this passes, unattended host operations are not released.
    - On the host, `upgrade.sh`, `backup.sh` and `restore.sh` hold `/run/paperclip-hermes/op.lock` and write `last-op.json`.
    - While a maintenance tag (`sf-maintenance-until`, hard cap 2 h) is unexpired or an operation holds the lock, every deallocate path waits up to 20 minutes and skips. The exceptions are the Logic App, but only at its hard threshold, and the expiry of the 2 h cap.
    - The next `ph-ops` run detects an interrupted upgrade from `last-op.json` and runs the rollback branch.
    - Residual risk: any workflow, including a pull request's copy of a caller, can join an `sf-host-<target>` group with `cancel-in-progress: true` or the default queue mode and cancel or displace a pending host run ([concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency); live probe P14). ph-host-monitor and ph-plan detect such runs (`group-squat-suspect`) by the content of the workflow file at the run's head, repository-wide, which can be noisy (issue 65); detection is not prevention. The kit lock and `last-op.json` recovery bound the damage of a displaced run.

## Architecture

```mermaid
flowchart LR
  subgraph GH[GitHub]
    PUB[software-factory public<br/>modules, stacks, kit,<br/>reusable workflows, preset, merge gate]
    INST[instance repo private<br/>config/targets/*.json, instance.tfvars.json,<br/>policy.hujson, caller workflows]
    INST -- "uses: …@sha" --> PUB
  end
  subgraph VAULT[Vault subscription or vault RG]
    ST[(tfstate<br/>Shared Key off)]
    BK[(backups<br/>versioning + WORM 30 d)]
    RS[(restore-staging<br/>1-day lifecycle)]
    KV[Key Vault<br/>age identities, vault custody only]
    ID[UAMIs plan, deploy, ops, restore, mint]
    DR[rg-sf-drill]
  end
  subgraph TGT[Target subscription]
    RG[rg-&lt;prefix&gt;: VM no MI, NSG no inbound,<br/>outbound IPv4, data disk,<br/>shutdown schedule, budgets,<br/>action group + Logic App deallocator]
  end
  TS[Tailnet<br/>tag:pcpilot, SSH check]
  OP[Operator device]
  INST -- OIDC --> ID
  INST -- "OIDC WIF (plan, production)" --> TS
  ID -- "ARM + run command (ciphertext only)" --> RG
  RG -- "write-only SAS" --> BK
  OP -- "WireGuard, SSH check" --> TS --> RG
  OP -- "restore-assist (re-encrypt)" --> RS
```

If the vault and the target are in different tenants, the `trust` stack creates a twin of each target-facing identity in the target tenant, with the same GitHub subject. The per-target configuration file names which client ID to use in each tenant. Terraform's `azurerm` backend authenticates with the vault-tenant identity (`use_oidc = true`, `use_azuread_auth = true`).

**WP4 release-blocking authorization amendment (issue #5 review).** The environment-only subjects
below are insufficient for unattended ops: release-controlled workflow code could add an `ops` job.
WP4 therefore creates no environment-only federated credentials. GitHub's generally available
custom subject template uses `["repo", "context", "job_workflow_ref"]`; each credential includes an
Owner-authorized exact reusable workflow path and full SHA in its subject, including tenant twins.
No preview flexible credential is used. The Owner must update this allowlist through `trust` until
a separately trusted controller implements automatic per-target handoff and approval-bound minting.
Candidate release jobs cannot authorize their own SHA. Bootstrap must configure and read back that
subject template before enabling federation. The offline mock-plan adversarial test verifies the
exact matching boundary; a live candidate-release token/run-command denial remains release-blocking
for the later instance/workflow package. See the [WP4 contracts](../../hosting/paperclip-hermes/terraform/README.md).
This amendment supersedes the environment-only subject statements in this revision, not the required
production/restore approvals, target-tag checks, recovery limits or minimum identity privileges.

**WP6 amendment (issue 7).** Operator decisions 1 and 4 (2026-11-28) separate approved production minting from unattended ops. `id-sf-mint` trusts only `production` and the exact production-plane refs in [the federation allowlist](../../hosting/paperclip-hermes/terraform/modules/trust/federation-allowlist.json). It has only SF Backup Writer and Storage Blob Data Reader on `backups`, and SF Delegation Key on the backup account; no VM/target grants or tenant twin. The single allowlist maps identity → file → environments and has a separate Tailscale section: plan permits `ph-plan`, `ph-tailnet-import`, `ph-selftest`; deploy permits `ph-deploy`, `ph-teardown`, `ph-move`, `ph-restore`, `ph-selftest` in production only. Deploy also trusts `restore` for `ph-restore`, `ph-move` and `ph-vault-move`: their approved restore jobs need maintenance tags and VM start/rebuild on the drill RG. Production-plane workflows have no ops job; minting and receipt writes use `id-sf-mint` within the approved production job. After successful deployment, `ph-deploy` publishes approval/recovery tags and a manifest of the four ops refs. Within the maximum 24 h recovery window the Owner explicitly authorizes those refs using `sf-bootstrap.sh trust`: each SHA needs all four files, a live active target's approved SHA or unexpired recovery SHA (deadline at most 24 h ahead), a published non-prerelease `vX.Y.Z` release whose tag peels to that commit, and compare `{sha}...main` ahead or identical. Stale SHAs must be pruned after finalization; alert text is never authority. Per-target ops isolation is enforced in approved code, not by Azure. P1 remains the operator's release-blocking live candidate-token/run-command denial test; offline success cannot waive it. Existing production/restore approvals, target-tag checks, recovery limits and minimum privileges remain required. See [OIDC](https://docs.github.com/en/actions/reference/security/oidc), [Entra limits](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-considerations), [release metadata](https://docs.github.com/en/rest/releases/releases#get-a-release-by-tag-name), [tag refs](https://docs.github.com/en/rest/git/refs#get-a-reference), [annotated tags](https://docs.github.com/en/rest/git/tags#get-a-tag) and [comparison](https://docs.github.com/en/rest/commits/commits#compare-two-commits).

**Identities.** Each exact ref/environment consumes one credential per identity, with a 20-credential cap: about 5 ops SHAs (4 each), 3 mint (6 each), 2 deploy (10 each), 5 plan (4 each) and 6 restore (3 each). Prune obsolete SHAs after handoff before adding a release. Primary environment names and Terraform addresses remain `github-${key}`; extra environments alone use `-${env}`.

| Identity | Env | Target-plane rights | Vault-plane rights | Worst case if its workflow is compromised |
|---|---|---|---|---|
| `id-sf-plan` | `plan` (any branch) | Reader on the workload RG(s) and tenant-twin trust RG; Cost Management Reader; custom `Microsoft.Authorization/*/read` at target subscriptions | Reader on `rg-sf-vault` and `rg-sf-drill`; custom `Microsoft.Authorization/*/read` at vault subscription; Blob Data Reader on `tfstate` | Reads configuration and state; the only state secret is an expired, single-use join key |
| `id-sf-deploy` | `production` or allowlisted `restore` (approval) | Contributor on the workload RG; Cost Management Contributor and read-only `SF Prerequisite Reader` (feature/provider state only) on the subscription; RBAC Administrator on the RG with an ABAC condition that allows only assigning `SF VM Deallocator` to service principals | Blob Data Contributor on `tfstate`; Contributor on `rg-sf-drill` | Changes the workload RG, after approval. **No rights on backups, the Key Vault or other identities** |
| `id-sf-ops` | `ops` | `SF Host Operator` on the workload RG (VM read, start, deallocate, `runCommands/*`; **no** VM write, **no** `tags/write`); Cost Management Reader on each target subscription (read-only usage and forecast queries) | `SF Backup Writer` on the `backups` container (blob add, create, write; no delete); Blob Data Reader on `backups` (ciphertext and metadata, for verification); `SF Delegation Key` on the backup **account** (`generateUserDelegationKey` only); `SF Drill Host Operator` on `rg-sf-drill` (VM read, start, deallocate, `runCommands/*`) | Root on each target VM through its own pinned caller at that target's `sf-approved-sha`; that target's previous approved SHA has a time-limited recovery path during handoff; reads subscription cost data; mints a write-only SAS; reads ciphertext, never a key |
| `id-sf-mint` | `production` (approval) | None; no target-tenant twin | SF Backup Writer and Storage Blob Data Reader on `backups`; SF Delegation Key on the backup account | Mints backup SAS and writes receipts inside approved production code; no VM access |
| `id-sf-restore` | `restore` (approval) | `SF Host Operator` | Blob Data Reader on `backups`; Blob Data Contributor on `restore-staging`; `SF Delegation Key` on the account; Key Vault Secrets User on the age secrets (vault custody only); `SF Drill Host Operator` on `rg-sf-drill` (VM read, start, deallocate, `runCommands/*`) | Under operator custody, reads ciphertext only. Under vault custody, can decrypt backups after approval plus `accept_runner_exposure` |

The former rejection of a separate verify identity no longer holds: mint now trusts approval-gated production refs, a different subject and code boundary from unattended ops. Splitting off those vault rights prevents a production release that adds an ops job from obtaining VM operator credentials.

The operator's own user gets Blob Data Reader on `backups` and Blob Data Contributor on `restore-staging` (for `restore-assist`), assigned by the `trust` stack.

**Temporary operator grants and deletion locks (WP4 audit amendment).** A storage account's `CanNotDelete` lock also blocks removing RBAC assignments on that account or its containers. Temporary data roles for bootstrap, pilot closure and vault migration must therefore be assigned at the unlocked parent vault RG and removed through the assignment ledger, with removal verified before workflows/uploads resume. This temporarily widens the operator's data scope across that RG; custom roles still retain their specified actions (including no WORM changes for migration), and no workflow receives these grants. Verify that the parent has no inherited lock before creating them. This supersedes the temporary storage-role scope statements in the bootstrap/migration procedures below; persistent workflow roles remain container/account scoped as specified. Account deletion locks and WORM are never removed for temporary-role cleanup. See [Azure lock inheritance and RBAC constraints](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/lock-resources).

**What a compromise reaches:**

- **A container:** the worker's GitHub token (one repository), the model key (with a hard limit), Paperclip's master key (accepted for the pilot), and the open internet. Not IMDS, not WireServer, no Azure credential, not the delivery key, not the backup settings file.
- **VM root:** all of the above, plus a write-only SAS (at most 7 days), the delivery private key (which decrypts only future deliveries to this host) and a node key for a tag that reaches nothing. Not the long-term `age` key.
- **The public repo:** before any approval, a merged but unapproved production-plane release runs its no-environment and plan-environment jobs unattended with the caller ceiling: `issues: write` in every production-plane caller (reaching PR labels and comments, and possibly title, body and state); `contents: write` in the callers whose reusable has a push job (ph-selftest and ph-vault-move; the ph-tailnet-import, ph-teardown and ph-move callers grant `contents: read`); and the read-only plan token once authorized. The ph-host-monitor caller is not moved by Renovate, and the merge gate verifies its ref only at a handed-off (approved) ops SHA, so its `actions: write` runs only approved code unless a CODEOWNER approves another ref. It can edit, close or forge ops-alert and Status issues (including closing merge-gate-missing, which releases the gate latch), relabel or comment on PRs, and create or delete unprotected branches, tags and releases. It cannot change workflow files or protected main, obtain a production, restore or ops token, or reach a VM. Alert kinds only production-plane workflows raise (merge-gate-missing, group-squat-suspect, trust-drift, host-run-cancelled, approval-hold-cancelled, queue-overflow, stop-outstanding, monitor-report-only, push-target-ambiguous, and `selftest-failed` from the plan-environment self-test job) can be suppressed by such a release; only ops-plane and approved-job alerts are re-raised by Owner-authorized code. Mitigations: issues, labels and comments are never decision inputs (except an open merge-gate-missing alert, which only refuses); merge decisions rely on required-workflow check status; branches take effect only through the merge gate or CODEOWNER review; `sf-handoff.py` refuses branches it cannot reproduce. A malicious release reaches a VM only after the operator approves a `production` run for that SHA (decision 11).

**Issue 55 amendment (Claude subscription agent).** A Paperclip container
compromise can also reach the operator's Claude subscription credential while
signed in, bounded by plan limits rather than a spend cap. The opt-in agent is
for one human operator's interactive, occasional work through the unmodified
CLI and its preflight wrapper; the dedicated credential volume is excluded
from off-site backups and local rollback points. Paperclip AI connections must
never receive this subscription credential. The operator-accepted setup-token
alternative can enter the database and backups if pasted into Paperclip; see
[the kit billing and sign-in contract](../../hosting/paperclip-hermes/kit/README.md#billing-path-per-agent).

## Repository layout

**Proposed public `software-factory` layout** (MIT; absent paths below are work to implement):

```text
LICENSE README.md SECURITY.md CODEOWNERS .terraform-version
hosting/paperclip-hermes/
  kit/                                         # WP2: one import commit; message records private source repository and commit
  terraform/modules/{trust,host,guardrails,tailnet}/
  terraform/stacks/{trust,host,tailnet}/       # exact pins, .terraform.lock.hcl (linux_amd64 + windows_amd64)
  terraform/tests/*.tftest.hcl                 # mock providers
  tools/{policy-lint.py,plan-guard.py,ref-bump-check.py,deny-list.py}
  bootstrap/sf-bootstrap.sh  bootstrap/sf      # sf = operator-device helper (restore-assist, age-key)
  bootstrap/tests/*.bats
  docs/{quickstart,architecture,threat-model,cost,upgrade,restore,move,vault-move,teardown,break-glass,runbooks/*}.md
  docs/adr/0001-azure-deployment.md  docs/adr/0002-pilot-security-model.md
  rulesets/{public-repo,instance-repo,org-merge-gate,org-release-notes-gate,public-release-tags}.json
  rulesets/org-release-notes-gate.pin.json
.github/workflows/ph-{plan,deploy,power,ops,host-monitor,cost-guard,backup-verify,restore,move,vault-move,teardown,tailnet-import,rotate-age,selftest}.yml
.github/workflows/{ci,kit-e2e,release,release-notes-gate,sf-merge-gate}.yml
renovate/{default,instance}.json
templates/instance/
deny-list/allow.txt
```

Reusable workflows must sit directly in `.github/workflows`, which is why they carry the `ph-` prefix.

**Instance template** (`templates/instance/`, copied by `sf-bootstrap.sh init`):

```text
config/instance.tfvars.json        # prefix, apps, daily_run_hours, shutdown_time, timezone,
                                   # billing_period_start_day, budgets, not_before, custody, vault_mode
                                   # pre_stop_backup_window_minutes=15, backup_runtime_threshold_hours=24
config/targets/<name>.json         # subscription, tenant, client IDs per plane, RG, location, vm_size,
                                   # status (active|fenced|decommissioning), written by the bootstrap
config/tailnet/policy.hujson       # the whole imported policy (contains logins, so private)
config/receipts/bootstrap.json     # non-secret receipt
.github/workflows/*.yml            # thin callers; ops-plane files have one statically pinned job per target
                                   # each job: fixed target input + uses: .../ph-*.yml@<target-sha> # vX.Y.Z
.github/CODEOWNERS                 # operator owns .github/** and config/**; ph-*.yml owner-less only in required-workflow mode
optional/claude.yml                 # optional bot review, inactive; copy into .github/workflows/ to enable
renovate.json                      # extends github>…/software-factory//renovate/instance#vX
```

There is no `kit_ref`. The kit commit on the VM is always the `job_workflow_sha` of the approved `ph-deploy` run.

The ops-plane caller matrix is materialized as separate static jobs, one entry per named target in each of `ph-ops`, `ph-power`, `ph-cost-guard` and `ph-backup-verify`. Each entry carries its own literal approved release SHA and fixed target input; targets may run different releases. The bootstrap adds entries when registering a target. A handoff changes only the four entries for the deployed target. Dispatch selects that target's entry; scheduled iteration runs every eligible target's entry independently. There is no instance-wide ops release ref or dynamically substituted reusable-workflow ref. Adding/removing entries or changing their target inputs requires CODEOWNER review; the mechanical merge-gate exception changes only existing `uses:` refs.

## Terraform modules

- **Terraform:** 1.17.2, read by `setup-terraform` from `.terraform-version`. Renovate updates that file through a `customManager` using the hashicorp datasource. The floor is 1.16, set by the VM module [V].
- **Root stacks** pin exact versions of:
  - `azapi` 2.x (at least 2.12);
  - `azurerm` 4.x (at least 4.81 because of the Key Vault resource shape; at least 4.21.1 for the Logic App module);
  - `tailscale/tailscale` 0.30.0;
  - `random`, `time` and `tls` within the VM module's ranges.

  The exact `azapi` and `azurerm` patches are fixed when the lock file is first generated.
- **Lock files** carry hashes for `linux_amd64` and `windows_amd64`. CI runs `terraform providers lock -platform=linux_amd64 -platform=windows_amd64` and fails if the committed file differs.
- **Reusable modules** declare provider ranges with upper bounds.

| Need | Stack | Source | Version |
|---|---|---|---|
| Workload RG (resource-group scope mode) | trust | `Azure/avm-res-resources-resourcegroup/azurerm` | 0.5.0 |
| UAMIs, federated credentials, outbound role assignments, including Cost Management Reader for `id-sf-ops` on each target subscription | trust | `Azure/avm-res-managedidentity-userassignedidentity/azurerm` | 0.6.0 |
| Custom roles (`SF Host Operator`, `SF VM Deallocator`, `SF Backup Writer`, `SF Delegation Key`) | trust | `azurerm_role_definition` (no AVM module) | — |
| Backup account: Shared Key off, versioning, version-level WORM, account `immutability_policy` 30 d; containers `backups` and `restore-staging`; `CanNotDelete` lock | trust | `Azure/avm-res-storage-storageaccount/azurerm` | 0.11.0 |
| Lifecycle rules: `backups/` prefix `baseBlob.delete` and `version.delete` after 45 d; `restore-staging/` after 1 d | trust | the storage module's management policy input, or `azurerm_storage_management_policy` | — |
| Container time-based policy | trust | `azapi_resource` `immutabilityPolicies`, used only if self-test 3 fails | — |
| Key Vault (RBAC, purge protection) | trust | `azurerm_key_vault` shaped to the AVM interfaces (the AVM module is Orphaned, not Available) | — |
| VNet and subnet | host | `Azure/avm-res-network-virtualnetwork/azurerm` | 0.23.0 |
| NSG, no inbound allow rules | host | `Azure/avm-res-network-networksecuritygroup/azurerm` | 0.7.0 |
| Outbound-only static IPv4 | host | `Azure/avm-res-network-publicipaddress/azurerm` | 0.3.0 |
| VM: Ubuntu 24.04, `managed_identities` empty, `generate_admin_password_or_ssh_key = false`, the operator's SSH public key, `shutdown_schedules`, `data_disk_existing_disks`, boot diagnostics; tag `expires`, plus the protocol tags passed through unchanged (see Details) | host | `Azure/avm-res-compute-virtualmachine/azurerm` | 0.22.1 |
| Data disk that outlives VM rebuilds, `prevent_destroy` by default; gated destruction only (see "Teardown") | host | the AVM disk module if the index lists it as Available at build time and supports the protection contract; otherwise `azurerm_managed_disk` shaped to the AVM interfaces | — |
| Action group | host (guardrails) | `Azure/avm-res-insights-actiongroup/azurerm` | 0.3.0 |
| Deallocator: Consumption Logic App in the **target RG**, whose system identity holds `SF VM Deallocator` on the RG | host (guardrails) | `Azure/avm-res-logic-workflow/azurerm` | 0.2.0 |
| Budgets (subscription and RG) | host (guardrails) | `azurerm_consumption_budget_*` (the AVM module is only Proposed) | — |
| Tailnet: `tailscale_acl` (imported), `tailscale_tailnet_settings` (imported), `tailscale_dns_preferences` (MagicDNS), `tailscale_tailnet_key` | tailnet | `tailscale/tailscale` | 0.30.0 |

**Details:**

- The `expires` tag is computed from `time_static` plus `time_offset` (30 days). That keeps it stable across applies, unlike `plantimestamp()`.
- Approval, delivery and maintenance tags (`sf-approved-sha`, `sf-recovery-sha`, `sf-recovery-until`, `sf-delivery-recipient`, `sf-maintenance-until`) are written only by the deployment protocol. Because the AVM VM module manages `tags` in full and a caller cannot add `ignore_changes` inside a module, `ph-deploy` and `ph-restore` read the VM's current protocol tags and live maintenance deadline with `az` after setting maintenance and before planning and pass them to the host stack unchanged (absent on a new VM). `plan-guard.py` fails any plan that changes or removes them, and a `terraform test` asserts that the pass-through preserves them.
- **The join key** is `reusable=false`, `ephemeral=false`, `preauthorized=true`, `expiry=3600`, `tags=["tag:pcpilot"]` and `recreate_if_invalid="never"`.
  - A `terraform_data` generation counter, not the VM, triggers its replacement.
  - It is delivered encrypted to the host delivery key through run command, never in `custom_data`.
- `custom_data` is creation-time configuration that cannot change after VM creation. It contains no secrets or release SHA: cloud-init prepares the data-disk mount, pinned Tailscale, age and the delivery key, and installs only a fixed bootstrap agent (`/usr/local/sbin/sf-host-agent`, owner `wp6/host-agent`, PR #25, issue 7) that fetches the kit when instructed through run command. Docker and the firewall come from the kit's prepare step through `sf-host-agent fetch <sha> --prepare-only`. Without a ready agent, first install, rebuild and move preparation refuse with `agent-unavailable`. It never checks out a release during cloud-init. Record the original bootstrap template and inputs per VM in the deployment receipt and reuse them byte-for-byte on later plans, even when a release changes the bootstrap template for new VMs. The initial approved kit SHA is delivered separately through run command; every later kit SHA is delivered exclusively through the upgrade protocol. `plan-guard.py` rejects any change to `custom_data` for an existing VM, including an unknown planned value; `override_replace` cannot bypass this guard. A rebuild creates a new VM through the approved restore/rebuild path.
- The host stack's `allow_disk_destroy` defaults to `false`. Ordinary upgrades, restores/rebuilds, move preparation/fencing/cutover and parking retain the data disk's `prevent_destroy`. Only the approved `ph-teardown mode=destroy` path (also used by move decommissioning) may apply `allow_disk_destroy=true` to remove protection before destroying the stack; its typed target confirmation and fresh verified backup are mandatory (see "Teardown"). The reviewed host-stack wrapper renders the validated variable into literal lifecycle settings before Terraform runs, retaining the same disk resource address; it must not put a variable expression inside `prevent_destroy`, remove the disk from state or replace it to switch protection.
- **`terraform test` with mock providers asserts these invariants:**
  - The NSG has no inbound rule with `access = Allow` other than the Azure defaults.
  - The NIC has exactly one public IP, and no load balancer, NAT rule or Bastion exists.
  - `managed_identities` is empty, and `generate_admin_password_or_ssh_key = false`.
  - The plan contains no `tls_private_key` or `random_password` resource.
  - All four current VM protocol tags and the live maintenance deadline pass through unchanged; they are absent on a new VM.
  - An existing VM's `custom_data` stays byte-for-byte unchanged across release/workflow SHA bumps, contains no release SHA, and is independent of the candidate kit SHA; plan-guard tests reject changed or unknown `custom_data` even with `override_replace`.
  - A shutdown schedule exists, set at least 45 minutes after the backup timer.
  - The data disk has `prevent_destroy` with `allow_disk_destroy=false`, including ordinary upgrades, moves before decommission and parked disks. The gated `true` configuration removes protection without deleting/replacing the disk during its preparatory apply; workflow acceptance tests enforce the authorization and backup checks in "Teardown".
  - Backup, staging and state accounts use explicit `Standard_GRS`, public network access with Allow network rules for hosted runners/operator devices, OAuth authentication, no anonymous blob access and Shared Key off. Private endpoints require network-connected runners and operator connectivity and are an alternative architecture.
  - Both lifecycle actions exist, with their prefix filters.
  - `id-sf-ops`, `id-sf-mint` and `id-sf-restore` hold the delegation role at account scope and their data roles at container scope.
  - `id-sf-ops` (or its target-tenant twin) holds Cost Management Reader on every target subscription, including a newly added target; it receives no cost-write role.
  - The RG budget is at least £5.
- **The policy invariant** runs against the instance's real policy, not a mock. `tools/policy-lint.py` runs before Terraform in `ph-plan` and `ph-deploy`. It runs in **enforcing mode** for the hardening PR, all later PRs, nightly drift and every deployment. The sole exception is the read-only baseline-import PR described under "Tailscale": `ph-plan` verifies that it preserves the live policy and settings with no resource diff, then runs the linter in **report-only mode**, listing findings without blocking on them. A label or caller input alone cannot select this exception; policy/settings edits or unrelated deployment changes disqualify it. There is no baseline apply or application of `tag:pcpilot` grants. Enforcing mode must pass before any host joins the tailnet. The linter expands every `grants` and `acls` entry and, in enforcing mode, fails when:
  - any `src` covers `tag:pcpilot` (the case-insensitive literal tag, `*`, `autogroup:tagged`, `autogroup:danger-all`, overlapping IPv4/IPv6 tailnet networks, or a host/group alias resolving to them);
  - any `dst` covering `tag:pcpilot` has a `src` other than the operator login.
  - IP-set references and unknown selector types are rejected until supported; host aliases cannot shadow reserved selectors, and omitting both grants and ACLs cannot inherit allow-all silently.

  The tailnet module also renders the `tests` and `sshTests` entries in the hardening PR (see "Tailscale"). Linter/workflow acceptance tests preserve an allow-all baseline without blocking, list its findings, reject a modified baseline or an attempt to apply it, fail the same allow-all policy in enforcing mode, and block host joins until hardening passes and is applied.

The trust home is an explicit immutable registered `role_home_target`, retained even when its host
is decommissioned. Target-map changes cannot move custom-role scope, tenant-twin RG or identities.
Terraform's persisted home guard prevents home key/subscription/region edits; plan-guard rejects
replacement/removal of target role definitions and twin resources. Existing deployments choose the
formerly first lexical target during adoption. Cross-tenant drift uses the plan twin's
`target_client_id` on both target providers and all generated subscription aliases.

EncryptionAtHost is an operator-registered, validated prerequisite: the later `ph-deploy` workflow
must run `hosting/paperclip-hermes/tools/check-azure-prerequisites.sh` with the target subscription
before host plan/apply. Deploy receives a narrow `SF Prerequisite Reader` role at each target subscription, limited to
`Microsoft.Features/providers/features/read` and `Microsoft.Resources/subscriptions/providers/read`.
The gate only reads provider and feature state and gives an explicit Owner
bootstrap error on an unmet prerequisite.

## Bootstrap script

`sf-bootstrap.sh` is bash plus `az`, `gh`, `terraform` and `age`. It is idempotent, `--dry-run` is the default and prints every call, and bats tests run it against stub `az`, `gh` and `curl`.

| Mode | What it does |
|---|---|
| `init --org O --instance-repo R --reviewer U[,U2]` | Requires GitHub Enterprise for private-repo reviewer gates; **refuses Free, Pro, Team and unknown/unverifiable capability**. Checks the org Actions policy (`gh api orgs/{org}/actions/permissions`) and prints the one setting to change only if it is wrong. Creates the private repo from `templates/instance/` and sets `use_immutable_subject`. Sets Actions workflow permissions read without PR approval. Computes merge mode before CODEOWNERS staging from the verified receipt and live org, branch, tag, instance and machine-role readbacks; publishes the receipt and CODEOWNERS in one bootstrap PR, then writes the first clearance once after merge. Creates the environments: `plan` with no branch restriction; `ops`, `production` and `restore` limited to `main`, with reviewers on `production` and `restore`. Prevent-self-review is on only when there are two or more reviewers. Reads back each protection rule and branch restriction and runs a harmless probe that must wait for review. Does not create Azure federation or issue a successful bootstrap receipt until gates are verified; a failed capability check leaves setup incomplete. |
| `trust --vault-subscription V [--vault-mode separate-subscription\|same-subscription] --target NAME --subscription S --scope resource-group\|subscription --resource-group G --location L [--apply]` | Registers `Microsoft.Compute`, `Microsoft.Network`, `Microsoft.Logic`, `Microsoft.Insights`, `Microsoft.Consumption`, `Microsoft.DevTestLab`, `Microsoft.ManagedIdentity`, `Microsoft.Storage` and `Microsoft.KeyVault` where used. In each target subscription the Owner runs `az feature register --namespace Microsoft.Compute --name EncryptionAtHost`, waits for `az feature show` to report `Registered`, then `az provider register -n Microsoft.Compute` and waits for registration. This is an operator-registered prerequisite validated by the deploy preflight, never a deploy write. Records the immutable `role_home_target` on the first trust apply and retains that registered home across target additions/removals. Reads `spendingLimit` and enforces the vault-mode rule. Creates the state account and container with `az` if absent: Shared Key off, TLS 1.2, versioning, soft delete, `CanNotDelete` lock named `state-cannot-delete` on the state account (container name `tfstate`). Assigns the signed-in operator **temporary** Blob Data Contributor on `tfstate` and Key Vault Secrets Officer, waits for propagation, then runs `terraform apply` of the `trust` stack under the operator's login (`use_azuread_auth = true`), importing the state account. Removes the temporary assignments. Writes `config/targets/<NAME>.json`. Prints the vCPU headroom (for the VM family and Total Regional) and the cost headroom. Repeated for each new target; `--remove-target` removes one. |
| `age-key [--custody operator\|vault] [--escrow-cmd "…"] [--rotate]` | Generates the key pair in memory and writes no file. The private key goes to `--escrow-cmd` (a password-manager CLI) through stdin, or is shown once on screen. Under vault custody it is also written to Key Vault with `az keyvault secret set --file /dev/stdin` under secret name `age-<fingerprint>`, never as `--value`; records the returned version URI in the fingerprint map. Sets the public recipient and its fingerprint as instance variables. `--rotate` keeps the old key enabled and readable by the gated restore identity until decision 8's retirement checks pass, and dispatches `ph-rotate-age` once per active target with `target` and `fingerprint`. |
| `vault-move --phase prepare\|state\|barrier\|backups\|keys [--apply]` | Operator-run data migration under the operator's own login; see "Moving the vault" for the barrier, temporary data roles, verification and cleanup. The deploy and restore identities never receive destination backup or key-write permissions; `ops` gets only its normal `SF Backup Writer` role on the destination `backups` container from `trust`. |
| `tailscale --token-stdin` | Reads a short-lived Tailscale API access token from stdin. Creates two federated identities through the API: `plan` (read scopes) and `production` (full scopes); any credential creation requiring the new tag ownership waits for the reviewed hardening PR. Does not edit the live policy, add `tagOwners` or apply `tag:pcpilot` grants during baseline import; those changes belong to the following hardening PR. Checks that MagicDNS and HTTPS certificates are on (`GET /tailnet/-/settings`, DNS preferences) and refuses if not. Stores the client IDs and audiences as variables, then revokes the token. |
| `tailscale --print-subject` | Prints the subjects, scopes and tags for the console fallback. |
| `rulesets [--release-team SLUG] [--apply] [--check]` | Manages public-repo, org-merge-gate, instance-repo, org-release-notes-gate and public-release-tags at the repository/org endpoints, with reviewed notes-workflow blob resolution and pinned gate SHAs. No release team skips tags; --check reads only and succeeds only for five matches. The operator runs it, because these are GitHub settings changes. After a re-pin it refreshes clearance only at a clean head with complete old-pin gate history (decision 10); otherwise the Owner must use gate-clear. |
| `gate-clear [--confirm SHA] [--apply]` | Owner only: instance admin, separate machine user below maintain, published receipt, active gate in carve-out mode, no environment shadow; review commits and old latch statuses, confirm the clean current head, then write and read back canonical clearance. Dry-run by default. |
| `--revoke` | Deletes the federated credentials and role assignments, through a `trust` destroy limited by `-target`. |

**Federated credential subjects** are read from `GET /repos/{o}/{r}/actions/oidc/customization/sub` and take the form `<sub_claim_prefix>:environment:<env>`. The script never builds the name-only form. It finishes with a non-secret JSON receipt.

Bats tests assert:

- the dry-run output and idempotence;
- subjects read from the API;
- the role scopes (RG by default; the delegation role at account scope; read-only Cost Management Reader for `id-sf-ops` on each target subscription, including target-tenant twins);
- the ABAC condition text;
- that no secret appears in argv or on disk;
- the self-review rule for one and for two reviewers;
- refusal on Free, Pro, Team, unknown capability and failed protection-rule readback; Enterprise acceptance only after the reviewer probe waits for approval;
- the vault-mode refusal on a spending-limited target;
- no policy/settings writes or tag grants during baseline tailnet import.

## Workflows

Shared rules:

- Each job sets minimal `permissions`, for example `id-token: write, contents: read`.
- Callers pass no secrets.
- Each job learns its own workflow SHA from the job context through `toJSON(job)` (`workflow_sha`) and checks out `software-factory` at that SHA, with no ref input. Jobs holding `id-token` also request an `sf-self` token and check its `job_workflow_sha` and `job_workflow_ref` against that context before credential use. Missing identity properties fail closed. See [job context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context) and [OIDC claims](https://docs.github.com/en/actions/reference/security/oidc).
- Ops-plane iteration selects each target's own statically pinned caller entry (see "Repository layout"), never a single reusable-workflow SHA for all targets. The shared SHA check is evaluated independently against that target's tags; one target's handoff or failure cannot block another target's ops jobs.
- VM-touching operations share `sf-host-<target>` with `cancel-in-progress: false`, `queue: max` and the cancellation monitor in decision 15.
- Every host plan/apply, including restore and move preparation, preserves the existing VM's original `custom_data` and runs the same plan-guard; changed or unknown `custom_data` is never allowed for an existing VM. Every host join, including restore/move hosts, requires reviewed hardening that passed enforcing policy-lint and was applied.
- `allow_disk_destroy=true` is rejected outside the approval-gated destroy path in "Teardown", including when `override_replace` is set. Ordinary host operations always apply `allow_disk_destroy=false`.
- Agents may dispatch `plan`, `power`, `ops`, `cost-guard`, `backup-verify` and the jobs the operator then approves. Agents never approve.

| Name | Trigger | Env | What it does |
|---|---|---|---|
| `ci` (public) | PR, push | none | fmt, validate, TFLint, `terraform test`, checkov; the lock-file platform check; kit pytest; shellcheck; bats; actionlint; zizmor; gitleaks; the deny-list; the Renovate config validator; every `uses:` pinned to a SHA; tests for `ref-bump-check.py`, `policy-lint.py` and `plan-guard.py` |
| `kit-e2e` (public) | PRs touching the kit or pins; weekly | none | Backup and restore e2e on the runner. **Upgrade-rollback e2e** (assert application writers stop before `pg_dump`, PostgreSQL stays running until the dump succeeds, and PostgreSQL stops before volume archives; force a failed health check and assert rollback). **Cross-version restore** (a backup made under the previous release restores through its own kit commit) |
| `release` (public) | push to `main` | none | release-please tag `vX.Y.Z`; kit tarball with its SHA-256 |
| `release-notes-gate` (public) | PRs to `main` (`pull_request_target`), any author | none | Org-required through org-release-notes-gate, which `sf-bootstrap.sh rulesets` applies at the blob-pinned commit. Fetches upstream release bodies between the old and new tags. If one says "breaking", "migration" or "rollback floor", it applies `needs-operator` and fails a required check that agents may not bypass |
| `sf-merge-gate` (org-required) | instance PRs | `plan` | Decision 11 rules, through `ref-bump-check.py` |
| `ph-plan` | instance PR on `config/**` or `.github/**`; nightly | `plan` | For a verified read-only baseline-import PR only (head branch `sf/tailnet-import` in the instance repository itself, changing only `config/tailnet/policy.hujson` and `config/tailnet/import.json`), reads the live tailnet again, plans `tailnet` with no resource diff and runs `policy-lint.py` in report-only mode, listing findings without blocking and performing no apply. For the hardening PR, all later PRs and nightly drift, policy-lint is enforcing before Terraform; plans `tailnet` and `host` for every active target, and `trust` for drift, all with `-lock=false`, preserving existing VM `custom_data` and passing through current protocol tags unchanged (see Details). Posts a redacted diff, image-pin changes with release notes, a Retail Prices estimate, the headroom and the projected spending-limit date. `plan-guard.py` flags any delete or replace of the VM, a disk, storage or `tailscale_acl`, and any change to the immutability or lifecycle rules; it fails any plan that changes or removes protocol tags or changes an existing VM's `custom_data` (unknown values also fail). Nightly drift or a pending `trust` diff opens an `ops-alert` |
| `ph-deploy` | push to `main`; dispatch(`target`,`stacks`,`allow_stale_backup`,`override_replace`,`override_cost`,`finalize_handoff`) | `production` | See "First deployment" and "Upgrades". Always runs policy-lint in enforcing mode; a baseline-import merge authorizes no apply or host join, and hardening must pass and be applied before joining any host. Refuses before `not_before`, below the headroom threshold, within 150 minutes of the scheduled shutdown, or when `plan-guard` flags a delete or replace without `override_replace`. A plan that changes or removes protocol tags or changes an existing VM's `custom_data` (including an unknown value) always fails, regardless of `override_replace`. Later kit SHAs travel only through the upgrade protocol. One target per run: a dispatch names `target`; a push resolves it from the changed files (one `config/targets/<t>.json` or `config/host-<t>.tfvars.json`, or `default_target` for instance-wide files) and otherwise fails with a `push-target-ambiguous` alert. After health and port-scan success, publishes this target's approval tags and **emits** the four-ref manifest of its ops caller entries (`SF_HANDOFF_MANIFEST=` log line, job summary and an `owner-trust-step` alert); it never pushes. The approved production job uses `id-sf-mint` for minting/receipts and deploy for host delivery. The Owner authorizes ops trust within the recovery window and an agent applies the manifest with `tools/sf-handoff.py`. `finalize_handoff` verifies this target's merged caller entries and health without another upgrade. Failures raise `deploy-failed`, `port-scan-open` or `rollback-failed` |
| `ph-power` | dispatch(`target`,`start`\|`stop`[,`session`]) | `ops` | Selects the requested target's pinned caller entry. Start: start the VM, re-mint the SAS if under 72 h remain, run the catch-up backup **after** the re-mint, run the health check, and schedule a stop at start + `daily_run_hours`. Stop: with a `session` (an automatic stop), first recheck under decision 15 that the session is current and due; then `backup.sh --reason pre-stop`, persist the correlated successful backup receipt, then deallocate and record the observed stop |
| `ph-ops` | every 2 h, 07:00–23:00; dispatch(`target`) | `ops` | Iterates non-decommissioned targets through their own pinned caller entries and applies the shared ops SHA check per target, including the bounded previous-SHA recovery path. If the VM is running: SAS re-mint under 72 h with a canary upload, health check, and pre-stop backup then deallocate when past 14 h or the scheduled stop. Dead-man check: accepts a successful pre-stop receipt completed within `pre_stop_backup_window_minutes` before the correlated stop while deallocated; alerts only for a stop without a matching receipt or VM runtime since the last successful backup exceeding `backup_runtime_threshold_hours` (see "Backups and key custody"). Interrupted-op recovery from `last-op.json`. Disk over 70 %. Worker-token expiry from the recorded header (alert at T-7 days). `expires` tag (alert at T-3, deallocate at expiry). WORM still Unlocked after the pilot end date. Rechecks pending decommissions and requests a new approved destroy run; never disables disk protection or destroys unattended. Maintains `ops-alert` issues and a pinned Status issue |
| `ph-host-monitor` | every 15 minutes; dispatch (no `workflow_run`: the trusted-context table accepts only schedule, dispatch and push for it) | none | Outside the host concurrency group. Renovate never moves this caller: the sf-merge-gate verifies a ph-host-monitor ref change only when the new SHA equals a `target-<name>` ops entry SHA already on main, and any other ref change needs CODEOWNER approval (decision 2); the monitor's own write gate (write mode only at an ops entry SHA) is defence in depth. Residual: with a single target, between the handoff merge and the merge of the monitor follow-up, the monitor only reports, does not reap any waiting production or restore run, does not retry or re-dispatch stops, and raises `monitor-report-only` throughout. Reads Actions run/job metadata, alerts on cancellations and reconciles stops per session under decision 15 (in flight, verified or failed; at most 3 attempts). A run whose target it cannot resolve from metadata (an unparseable push ph-deploy title, or an `all` title, with no `target-<name>` job) counts toward every target for alerts and queue accounting, but its approval-hold reaping is report-only: the monitor cancels a waiting run only when that run's job resolves to the blocked target. Minimal Actions read/write and issues write permissions for inspection, retry dispatch and alerts; no OIDC or VM credentials. Never executes code or artifacts from the observed run |
| `ph-cost-guard` | daily; dispatch | `ops` | The **authoritative** cost trigger. Iterates non-decommissioned targets through their own pinned caller entries, applying the shared SHA check per target before host commands. Uses `id-sf-ops` (its target-tenant twin when needed) with read-only Cost Management Reader on each target subscription to query subscription-wide usage through the Cost Management Query API from the last `billing_period_start_day` to now, plus the forecast to the end of the period. Runs a pre-stop backup with a stop-correlated receipt and deallocates above the thresholds. Above 95 % of the subscription forecast, opens an `ops-alert` and dispatches `ph-teardown mode=park`, which waits for approval |
| `ph-backup-verify` | weekly | `ops` | Uses each selected target's pinned caller entry. Metadata and header only: one blob per day the VM ran; the `age` header; size within 20 % of the previous blob; the oldest blob younger than 47 days; metadata keys present (`kit_commit`, digests, `schema`, `recipient_fp`, target/VM identity and completion time); stop/backup receipt correlation. Never decrypts |
| `ph-restore` | dispatch(`target`,`blob`,`phase=rebuild\|restore`,`unfence`,`accept_runner_exposure`) | `production` (phase=rebuild) + `restore` (phase=restore) | 1. Read blob metadata. 2. `phase=rebuild`: a production job with deploy sets maintenance, applies the host in restore mode, pins its delivery recipient and rejoins the tailnet with a production Tailscale join key; a rebuilt VM has a new OS disk. `phase=restore`: an approved restore job with deploy and restore identities covers steps 3–6, including maintenance and drill RG VM start/rebuild. 3. On the host: check out `kit-<kit_commit>`, generate an ephemeral key and return its recipient. 4. Under operator custody poll staging for up to 60 minutes for `sf restore-assist`; under vault custody re-encrypt on the runner only with `accept_runner_exposure`. 5. Fetch staging with a 1 h read SAS, run `restore.sh --fenced`, shred the ephemeral key and check health with messaging off. 6. Optionally upgrade to `sf-approved-sha`; unfencing still requires explicit approval. See [VM rebuild and tailnet enrolment](../../hosting/paperclip-hermes/kit/README.md). Implementation (offline-tested only): a rebuild applies only when no VM exists (park it first with `ph-teardown mode=park`) or resumes its own interrupted run, because plan-guard refuses a VM replacement; step 6 is deferred (upgrade through `ph-deploy` after the first `ph-ops` backup, with a `restore-pending` alert); a live restore and tailnet rejoin wait on the P-S (staged-blob fetch) and P-F (join-tailnet policy receipt) follow-ups, and both phases refuse by name until they land. See [Restore and teardown](../../hosting/paperclip-hermes/tools/README.md#restore-and-teardown). |
| `ph-move` | dispatch(`phase=prepare\|fence\|restore\|authorize\|release-source\|cutover\|decommission`,`from_target`,`to_target`,`drill`,`drill_target`,`blob`,`accept_runner_exposure`,`confirm`,`confirm_destroy`,`backup_receipt`) | `production` (prepare, fence, authorize, release-source, cutover, decommission) + `restore` (restore) | See "Moving subscriptions"; decommission uses the same gated destroy path and typed confirmation as `ph-teardown mode=destroy`. Seven host jobs, one per phase; `drill` applies to prepare, restore and authorize only. There is no ops job: minting and receipts use `id-sf-mint` only within the approved production jobs (prepare, fence, authorize and decommission). There is no push job: prepare, fence and cutover print manifests that the operator commits through review. See [Moving a target](../../hosting/paperclip-hermes/bootstrap/README.md#moving-a-target). |
| `ph-vault-move` | dispatch(`phase=fence\|barrier-check\|switch\|verify`,`drill`) | `production` + `restore` (verify in `restore`) | Fences each target onto the destination, checks the barrier, switches through a config-only branch and verifies only after validating the operator's migration receipt. Minting and receipts use `id-sf-mint` inside the approved production job; minting before approval remains a release-blocking defect. Switch mints no SAS. State, backup and key copies run in `sf-bootstrap.sh vault-move`, never under these workflow identities. See "Moving the vault" |
| `ph-teardown` | dispatch(`target`,`confirm=<rg>`,`mode=destroy\|park`,`confirm_destroy`,`backup_receipt`) | `production` | See "Teardown". Final backup, then: `park` deletes the VM, OS disk and public IP and keeps the data disk protected; `destroy` requires typed `DESTROY <target>` confirmation and a fresh verified backup, applies `allow_disk_destroy=true` without resource deletion/replacement, then destroys the host stack and deletes the tailnet device and outstanding keys. Backups are kept. Minting and receipts use `id-sf-mint` within the approved production job. Implementation (offline-tested only): the destroy receipt is emitted as a manifest in the job summary that the operator commits as `config/receipts/destroy-<target>.json` through review; there is no push job. See [Restore and teardown](../../hosting/paperclip-hermes/tools/README.md#restore-and-teardown). |
| `ph-tailnet-import` | dispatch, once | `plan` | Reads the live policy and tailnet settings in two read-only plans; the second must reproduce them with no resource diff, preserving existing allow-all rules. Runs policy-lint in report-only mode and lists all findings without blocking. Publishes the plan and the two baseline files with their SHA-256 hashes in the job summary: `config/tailnet/policy.hujson` (the live policy) and `config/tailnet/import.json` (the manifest from which `ph-plan` renders the `import {}` blocks for `tailscale_acl`, `tailscale_tailnet_settings` and `tailscale_dns_preferences`, with attributes copied from the live values). Pushes no branch and opens no PR (the job has `contents: read` only). Performs no apply, adds no `tag:pcpilot` grants and joins no host. The operator or an agent (the machine user) recreates the two files from the summary on the branch `sf/tailnet-import`, checks their hashes and opens the baseline PR, so `ph-plan` and the gate run on it (steps: [Importing the tailnet baseline](../../templates/instance/README.md#importing-the-tailnet-baseline)); a following operator-reviewed hardening PR must pass enforcing policy-lint before apply and any host join |
| `ph-rotate-age` | dispatch(`target`,`fingerprint`), both required, once per active target after `sf-bootstrap.sh age-key --rotate` | `production` | Refuses until the instance configuration carrying the new recipient is on main (`rotation-config-not-merged`). Delivers the new recipient to `backup.env` through the envelope path, runs a canary backup, and records a per-run fingerprint receipt. Minting and receipts use `id-sf-mint` within the approved production job. |
| `ph-selftest` | dispatch(`target`), required, per target | `plan` + `production` | Runs the gating tests listed below: tests 1, 8 and 9 in the host job, 2, 4 and 7 in a hostless production job, 3, 5 and 6 in a hostless plan job; fallback flips go through a push job. Failures raise `selftest-failed` (or `port-scan-open`) |

**What `ph-selftest` tests:**

1. A protected parameter carrying a dummy value is not echoed by GET, the Activity Log or `/var/lib/waagent`. This is now defence in depth, because the path carries only ciphertext. Reported `unavailable` (non-blocking) until a harmless protected-parameter command exists (P-G).
2. The kit requires `sp=cw` for Put Block and Put Block List with its pinned
   `x-ms-version: 2023-11-03`. Accepting `sp=c` alone requires a protocol update
   to `2026-04-06` or later and tests of both block operations.
3. The 30-day retention is inherited by the container.
4. The production federated identity can mint a key for `tag:pcpilot`. For now this is a speculative plan of the key with `tag:pcpilot` and does not prove a mint: a weakening, open until a live mint is shown, which live test (c) cannot do while the join-tailnet receipt writer (P-F) is missing.
5. The plan identity's read-only Tailscale scopes are enough for a `tailscale_acl` plan with validation.
6. The scope needed for `tailscale_tailnet_settings`.
7. Budget `time_grain = BillingMonth` is accepted by the offer. AzureRM 4.81.0 replaces the subscription budget on this switch; review the temporary gap. Budget creation/replacement uses the current apply month's first day (`timestamp()` with `ignore_changes` on the existing start), never a static `budget_start` input.
8. The mint identity inside approved production mints a delegation SAS (key at account scope), and the target's latest `ph-ops` canary receipt binds a canary upload within the SAS lifetime.
9. A TCP scan of the public IP from the runner (`nmap -Pn`, top 1,000 ports plus 22, 443 and 9443) finds nothing open. This scan also runs at the end of every `ph-deploy`.

Each failure flips its documented fallback in `instance.tfvars.json` through the push job; no fallback key exists yet (P-H), so every failure is mandatory.

The kit-control tests in "Context" and the deployment/recovery acceptance cases below are also release gates. Missing implementation or a failed mandatory gate blocks release; it is not converted into an enabled fallback.

**Shared ops SHA check.** For each selected target, invoke its own pinned ops-plane caller entry and check that reusable workflow's `job_workflow_sha` against **that target's** `sf-approved-sha` before run command. Never compare a common scheduler/caller SHA against all targets. A matching, unexpired `sf-recovery-sha` on that target permits only status/journal inspection, credential renewal with a canary, pre-stop backup, and the journal-directed rollback to the recorded previous kit. It cannot install a candidate release, unfence messaging or publish tags. Any other mismatch raises a target-specific alert; ARM deallocation remains allowed and other targets' jobs continue independently. Production-plane minting and receipt writes use `id-sf-mint` inside the approved production job, without an existing host tag; deploy handles host commands. Only `ph-ops` and `ph-power` mint with `id-sf-ops`. Per-target ops checks are enforced in approved code, not by Azure.

**PRs proposed by workflows.** A workflow never opens a PR with `GITHUB_TOKEN`, because such PRs trigger no workflows. It pushes a branch and posts its own result to the job summary. In the operator's estate, an agent opens the PR as the machine user. For a stranger with no agent, the quickstart says to open the PR from the pushed branch by hand; a PR a human opens triggers `ph-plan`.

## First deployment

`trust` creates the workload RG in resource-group scope mode (the host stack creates it in subscription scope), never the VM. `ph-deploy` selects initial installation only for a fresh named target with a bootstrap receipt, no completed installation record and no existing application data. VM absence or a missing backup alone never selects this branch: a retained disk, prior installation receipt or ambiguous state requires approved restore/recovery.

1. Require the read-only baseline import and the following operator-reviewed hardening PR; run policy-lint in enforcing mode and apply the hardened tailnet before any host join. Run the same plan, cost and shutdown guards as an upgrade. Apply the host under `production`: create the VM with stable cloud-init that prepares the host and delivery key and installs the fixed bootstrap agent, without a release SHA or kit checkout in `custom_data`. Keep services and the backup timer off. There is no pre-upgrade backup or local rollback requirement because no previous installation exists.
2. Wait for cloud-init and run-command readiness. Inspect the disk and initialization journal before initializing anything. Persist the initial-install run ID and phase on the host and in the deployment receipt `receipts/<t>/install-<vmGuid>.json`, with one phase record per completed phase and the completion record `install-complete-<vmGuid>`. A retry resumes at the recorded phase without reformatting or overwriting existing data; disagreement between records stops for recovery (`install-records-disagree`).
3. Read and pin the delivery recipient through `pin_recipient` (precondition: the VM was created by this deployment and is unpinned) from `/usr/local/sbin/sf-host-agent`, whose contract has three commands: `recipient`, `fetch <sha> [--prepare-only]` and `status`. A retry resumes pinning under the instance-bound rule (`pinned-resume`). Within the role model, tag writers are in-model and Activity Log checks are defence in depth. Residual risks: (1) out-of-model principals with VM or tag write can write a CURRENT tag directly; (2) during the at most 168 h unpinned window, deploy, and for rebuild and move preparation also ops and restore, can run commands as root on the fresh host, so any principal holding those identities' rights is trusted; (3) the pristine predicate relies on agent and host integrity (an unreadable `last.json` can report null and a failed install scan can report empty checkouts; it is not tamper evidence); (4) tenants with Azure Policy DeployIfNotExists, Defender for Cloud auto-provisioning, Azure Monitor Agent (AMA) or Update Manager writing to VMs cannot resume an interrupted pin and recover through the fresh-creation paths. Deliver the initial approved `job_workflow_sha` through run command to the bootstrap agent, which fetches that kit in `--prepare-only` mode. Mint the SAS with `id-sf-mint` inside this approved production job, then deliver it and the production Tailscale join key as ciphertext using deploy. Verify that hardened policy is applied, join the tailnet and run the canary. Only then initialize and start the selected apps.
4. Run health, the public-port scan and the first encrypted off-site backup. Publish this target's `sf-approved-sha` only after all succeed, record installation completion (`install-complete-<vmGuid>`) and enable its normal schedules. Emit the manifest of only this target's four ops-plane caller entries for the handoff. A failure leaves an incomplete install with its data preserved, services stopped and an alert; rerun the approved deployment to resume. No ops run command is allowed on this target before its first approval tag exists; other targets keep their existing refs and access.

Acceptance (Open): from an empty RG and no backups, deployment reaches a healthy installation and a restorable first backup. Verify cloud-init contains no release SHA and the agent receives the initial kit SHA through run command. An allow-all baseline passes report-only planning with findings but cannot apply or join a host; hardening must pass enforcing lint and be applied first. Interrupt after VM creation and after initialization; both retries preserve data and resume. A missing VM with a retained application disk must choose restore/recovery and never initial installation. The bootstrap-agent item stays Open until live evidence exists; the join step waits for a host writer of the join-tailnet policy receipt (P-F), so a first install currently stops with `tailnet-join-receipt-unavailable`.

## Upgrades

1. **Detection.** Renovate, through the free Mend hosted app, with the shared preset. It covers:
   - compose `tag@sha256` pins and the `Dockerfile.hermes` FROM line;
   - AVM modules and providers, with monthly `lockFileMaintenance` (plus the CI platform check);
   - `.terraform-version`;
   - SHA-pinned actions;
   - in the instance repo, the reusable-workflow SHA of the **nine production-plane callers only** (depType `workflow`), grouped into one PR per release. `ph-host-monitor.yml` and every per-target ops-plane caller entry are excluded (`enabled: false` by `matchFileNames`); `ph-deploy` bumps only the deployed target's entries after approval, and the monitor follows through the handoff.
2. **Version filters**, which also protect security:
   - Paperclip: `allowedVersions: /^\d{4}\.\d{3,4}\.\d+$/`. GHCR holds more than 8,000 tags, including nightly, beta, canary and `-cloud` [V].
   - Hermes: `/^v0\.\d+\.\d+$/`. This blocks the stale CalVer tag `v2026.9.24`, which sorts above `v0.23.4` and would look like an upgrade [V]. It also excludes `rc`, `canary`, `-desktop` and per-architecture tags.
   - PostgreSQL stays on 17.
   - `minimumReleaseAge: 3 days` for images, with the missing-timestamp behaviour set explicitly. WP7 tests that a GHCR Paperclip update passes after 3 days.
3. **Commit types.** The preset sets `semanticCommitType: fix` with scope `deps` for docker, dockerfile and terraform updates, so release-please cuts a release. Actions-only updates stay `chore`.
4. **Public repo merges.** CI, `kit-e2e` and `release-notes-gate` must be green, and two review bots must have reviewed the current head. Then agents merge:
   - digest pins, image patches, Actions and `.terraform-version` patch PRs.

   These stay with the operator (`needs-operator`, no automerge):
   - provider bumps;
   - **AVM 0.x minor bumps**, which the preset treats as major;
   - Paperclip and Hermes version PRs that the notes gate flags.
5. **Instance merges.** Renovate bumps the production-plane `@sha # vX.Y.Z` (the nine grouped callers). The merge gate passes, the machine user approves only through `tools/sf-approve.py`, an agent merges (subject to operator decision (e)), and `ph-deploy` waits for one operator approval. Then:
   1. **Guards.** Run policy-lint in enforcing mode. Refuse within 150 minutes of the scheduled shutdown. Refuse when `plan-guard` flags a delete or replace and `override_replace` is not set. Always refuse a plan that changes or removes protocol tags or changes an existing VM's `custom_data` (unknown values also fail), regardless of `override_replace`. Refuse below the headroom threshold or before `not_before`.
   2. **Prepare.** Start the VM if it is deallocated and remember its previous power state. Set `sf-maintenance-until` = now + 2 h.
   3. **Re-mint.** Use `id-sf-mint` inside the approved production job to mint the SAS and encrypt it to the pinned delivery recipient; deploy delivers it. No ops job exists in this production workflow. Minting before production approval is a release-blocking defect.
   4. **Off-site backup.** `backup.sh --reason pre-upgrade`. If it fails, the run stops before changing anything, unless `allow_stale_backup` was passed (approval only). That input accepts an off-site blob younger than 24 hours, skips the health requirement for an unhealthy stack, and still takes the local rollback point.
   5. **Terraform apply,** tailnet then host. Preserve the existing VM's original bootstrap `custom_data`; no candidate kit SHA is passed into it. Read the current VM protocol tags with `az` before planning and pass them to the host stack unchanged (see Details); the candidate is not yet approved for unattended ops. If the apply fails: raise an alert, leave the kit untouched, restore the power state and stop. The documented recovery is re-running an approved `ph-deploy` at the previous release. The existing ops callers still pass the SHA check.
   6. **Kit upgrade** (`upgrade.sh` on the host, under `op.lock`):
      1. Check free space against the volumes plus the dump estimate. It must be at least 2× that, plus 10 %; otherwise refuse.
      2. Create the rollback point under `/data/rollback/<run>` (root, 0700) in this order: stop the application writers (Paperclip, Hermes, sandbox and Caddy, as installed); leave PostgreSQL running and take `pg_dump`; only after the dump succeeds, stop PostgreSQL; then archive the stopped services' volumes and record the previous kit SHA and digests. For Hermes-only installs, skip the absent PostgreSQL/dump steps. A dump failure aborts before PostgreSQL shutdown, volume archiving or candidate installation; preserve the previous kit and report the failure.
      3. Receive the new kit SHA (`job_workflow_sha`) exclusively through the upgrade command over run command, check it out, pull by digest, and run `compose up --wait`; `custom_data` remains unchanged.
      4. Run `health.sh`. It prints one JSON line of at most 4 KB covering compose health, Paperclip `/api/health` through Caddy, Caddy→Hermes returning 401 with TLS verified, the IMDS and WireServer DROP counters, the migration journal and Tailscale Serve.
      5. On failure: **check out the previous kit SHA first**, restore the rollback point, then run the health check again. If that also fails, the stack stays stopped and an `ops-alert` names the off-site blob for an approved `ph-restore`.
   7. **Finish and handoff.** Run the port scan. On success, write a durable `healthy-awaiting-handoff` journal entry, then publish the previous SHA and a maximum 24 h expiry in this target's recovery tags **before** advancing its `sf-approved-sha` to the new workflow SHA. Read back the tags and **emit** the canonical manifest of this target's four ops-plane caller entries with an `owner-trust-step` alert; other targets' refs and tags remain unchanged. The Owner authorizes the four ops refs with `sf-bootstrap.sh trust` within the 24 h window; then an agent with its own `gh` login pushes `sf/ops-ref-<target>-<sha>` with `python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo OWNER/NAME --run-id RUN_ID --apply` and opens the PR, which merges under the pairing (the machine user pushes and the Owner approves, or the Owner pushes and the machine user approves through `sf-approve.py`); other open PRs then need a fresh pull_request event (close and reopen, or push), because a gate re-run keeps the original base SHA. ph-host-monitor follows with `python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo OWNER/NAME --target <target> --apply`. Tag writes and the manifest are idempotent; a retry preserves the original recovery deadline and emits byte-identical manifest bytes. Clear the maintenance tag and restore the previous power state, taking a stop-correlated pre-stop backup if deallocating. A failed health check or rollback never advances approval.
   8. **Pruning.** The rollback point is pruned after 6 successful `ph-ops` health checks or 24 hours of VM uptime, not after wall-clock time.
6. **Disk snapshots are not used:** a snapshot is a plaintext copy that a Contributor can export with a SAS.

**Interrupted operations and the caller handoff.** Handoff state, caller refs, approval/recovery tags and upgrade blocking are per target. Before publication, that target's old ops caller entries retain normal access. If the journal says an upgrade was interrupted before health succeeded, they check out the recorded previous kit and restore its rollback point. Release compatibility tests must prove that the previous ops release can read the new journal and invoke that recovery path; a release failing this test cannot be deployed automatically. The `journal-compat` CI job, part of the required `checks` aggregate, extracts the previous `v*` tag's kit and proves it reads every journal phase the current kit writes and treats each recovery phase as unresolved.

After publication, that target's old callers use only the shared recovery command set while its recovery tags are valid. A `healthy-awaiting-handoff` journal means the upgrade succeeded: report it and resume the branch handoff through an approved deployment, rather than rolling back a healthy stack. A production recovery that rolls back (an approved `ph-deploy` at the recovery SHA before `sf-recovery-until`) runs `sfctl rollback` and health, restores that target's `sf-approved-sha` and reads it back; if the forward handoff already merged, it emits a manifest for the recovery SHA so the caller entries return to the previous SHA the same way; then it clears the recovery tags. Keep the rollback point throughout an unresolved handoff, even if the normal pruning threshold is met. Block another upgrade of this target until handoff or rollback is complete; other targets remain independent.

`ph-ops` alerts for the affected target when handoff is pending for an hour and before its deadline. After the target-specific ops-caller PR merges and that target's run at the new SHA passes health, an approved `ph-deploy target=<name> finalize_handoff=true` verifies those facts (the four entries at the approved SHA, health, the journal's candidate) and resolves the `owner-trust-step` and handoff alerts. It is the step after the Owner's trust step (the four ops refs authorized through `sf-bootstrap.sh trust` within the 24 h recovery window) and the handoff PR. Marking the journal complete awaits a kit command (P-E) and removing the recovery tags awaits a writer-checked `azure.py` helper (P-L); until then it stops before both with a `NOTICE` and an alert. Ops never writes tags. Expiry closes only that target's previous-SHA exception; if handoff is still incomplete, raise an urgent alert and require an approved deployment to resume it. There is no indefinite recovery authorization.

Acceptance (Open): bump the workflow/kit SHA and assert the existing VM's `custom_data` is unchanged and the new SHA is delivered only through the upgrade command; deliberately change `custom_data` or make it unknown and assert plan-guard rejects it even with `override_replace`. Assert application writers stop before `pg_dump`, PostgreSQL remains running until the dump succeeds and stops before archives begin; inject a dump failure and prove no archive or candidate install occurs. Cover both Paperclip and Hermes-only profiles. Interrupt after host apply, during upgrade, between recovery-tag and approved-tag writes, and after approved-tag publication but before branch creation. In each case the previous caller can inspect the journal and renew credentials; interrupted upgrades roll back, healthy upgrades resume handoff. Force a failed health check and assert the approved SHA stays unchanged. Verify recovery expiry, successful finalization, and rejection of new-install/unfence commands on the previous-SHA path. With targets A and B at different approved releases, upgrade/finalize or roll back A and prove B's tags and all four caller refs stay unchanged, and B's health checks, credential renewal and pre-stop backups still pass; a mismatch on A must not cancel B's ops/cost iteration. Until these pass, upgrades remain operator-run with an approved restore available.

## Backups and key custody

- **Storage.**
  - Container `backups` in the vault, with Shared Key off and versioning.
  - Version-level WORM with a 30-day time-based policy. It is **Unlocked** only while `pilot_end_date` is in the future. At that date, the operator pauses uploads under the instance lock, applies trust to lock the account default and fallback policy, then runs `tools/lock-backup-versions.py --account <backup-account> --pilot-end <RFC3339> --apply` using the operator's Entra session and a temporary Storage Blob Data Owner grant on the unlocked vault RG. The tool enumerates all pages/versions, locks every still-unexpired Unlocked version without changing its retention deadline, and rereads the complete inventory. Already expired or Locked policies need no change. Changing the account default alone is insufficient for existing versions. Record the closure receipt, remove the temporary role on success or failure, and resume uploads only after verification; partial runs are retried idempotently. `ph-ops` alerts on overdue or failed closure. See the [tested pilot-closure procedure](../../hosting/paperclip-hermes/terraform/README.md#pilot-closure-operator-at-pilot_end_date). New accounts must first create an Unlocked policy, then transition to Locked with uploads paused if the intended pilot end is already past.
  - The `trust` stack (Owner only) owns the account, the policy, the lifecycle and the `CanNotDelete` lock. No workflow identity can change them.
  - Lifecycle rules: `baseBlob.delete` and `version.delete` after 45 days on the `backups/` prefix. Every backup is a uniquely named base blob, so the base-blob rule is what actually ages backups out.
  - Teardown of the account waits for retention to expire.
- **Blob metadata** (non-secret, written at upload): `kit_commit`, the image-pin and schema SHA-256 digests (`image_digests`, `schema`) with counts (`image_count`, `schema_count`), `recipient_fp`, `target`, `vm_id`, `backup_id`, `completed_at` and `reason` (`nightly`, `pre-stop`, `pre-upgrade`, `canary` or `final`). Backups immediately preceding a stop also carry `stop_operation_id` and `pre_stop=true`, including a final backup used by teardown or move fencing.
- **Upload credential.**
  - `id-sf-mint` in approved production, or `id-sf-ops` in `ph-ops` and `ph-power`, mints a 7-day user-delegation SAS (`sr=c`, `sp=cw`; create-only requires the protocol update in self-test 2).
  - It is encrypted to the host delivery key and decrypted by `sfctl set-backup-credential` into `/etc/paperclip-hermes/backup.env` (root, 0600, mounted into no container).
  - It is re-minted by `ph-power start`, by `ph-ops` when less than 72 h remain, and by `ph-deploy` using `id-sf-mint` inside its approved production job before its backup, then proved by `backup.sh --canary`.
  - Revocation: remove the role, or revoke the delegation keys [V]. A role removal can take effect only after a delay ([RBAC propagation](https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting), live probe P13), so the vault-move barrier relies on live denial evidence, not a wait (see "Moving the vault").
- **When backups run.**
  - Every workflow-driven stop runs `backup.sh --reason pre-stop` first, or a `final` backup explicitly marked `pre_stop=true` for teardown/move fencing. Before deallocation, persist a successful upload receipt with the target, VM resource ID, backup blob/version and hash, completion time and unique `stop_operation_id`; after ARM confirms deallocation, persist a stop receipt with the same operation ID and observed stop time. Require `0 <= stopped_at - completed_at <= pre_stop_backup_window_minutes` (default **15 minutes**); if the window expires before stopping, take another pre-stop backup. The move fence keeps 5 minutes of the window for the deallocation, so it needs a window of more than 5 minutes; it refuses a window of 5 minutes or less before it touches the VM. Keep application writers stopped between this backup and deallocation.
  - The nightly timer runs at `shutdown_time − 45 min` and is a safety net only.
  - `Persistent=true` is replaced by `ph-power start`, which runs the catch-up backup after the re-mint.
  - **Dead-man check.** A successful pre-stop backup receipt matching the target, VM and stop operation, completed within the configured window **before** that observed stop, satisfies the check for as long as the VM stays deallocated. No backup newer than the stop is required. Alert only if an observed stop has no matching successful pre-stop receipt (including emergency, platform or out-of-band stops), or if cumulative VM runtime since its last successful data backup exceeds `backup_runtime_threshold_hours` (default **24 hours**). Count only running intervals, including runtime after a subsequent start; deallocated time adds nothing. A credential canary does not reset this data-backup clock. A later successful backup resolves the runtime alert; a subsequent properly backed stop resolves the current unmatched-stop alert while retaining its history.
- **Status.** `backup.sh` writes `last-backup.json` and `last-op.json`. Successful backup and observed stop receipts are also persisted as unique non-secret objects under `receipts/<target>/` in the vault's `backups` container, readable by ops without host access; retain the latest relevant receipts while a target remains stopped. Runner-side receipt writes in the ops plane use `id-sf-ops`; production operations use `id-sf-mint` inside their approved production job, without granting deploy backup-write rights. These objects are distinct from encrypted archives under `backups/`. Reconcile VM start/stop observations from ARM/Activity Log with the receipts, so the dead-man check works on a deallocated VM and detects stops outside workflows.
- **Backup-check acceptance (Open).** A successful receipt completed 10 minutes before its correlated stop passes while deallocated for weeks; a failed upload, wrong target/VM/operation or receipt outside the 15-minute window fails. A stop without a receipt alerts. Starting the VM resumes runtime accumulation and catch-up backup resets it; crossing 24 running hours without a successful data backup alerts, while deallocated time and canary uploads do not reset or advance that clock. Receipt access must work without starting the VM.
- **Keys.** See decision 8.
  - Deep verification (decrypt, check the manifest hashes, `pg_restore`) happens only inside a restore or drill.
  - Rotation (`age-key --rotate` then `ph-rotate-age`) is yearly or on suspicion, and keeps old keys until retention plus lifecycle has passed.
  - Acceptance (Open): back up under key A, rotate to B, then restore A's retained blob by fingerprint under the gated restore identity without any secret-property write permission. Both source and migrated vault copies must pass; a failure blocks rotation/retirement and leaves A enabled.

## Moving subscriptions

Targets are named, so a move addresses two targets: `config/targets/<name>.json` gives each target its subscription, tenant, client IDs, RG, location, size and status. `ph-ops` and `ph-cost-guard` iterate over every target whose status is not `decommissioned`, invoking each target's own pinned caller entry and checking its SHA against that target's tags. Preparing or upgrading the destination never advances the source's caller refs. The source data disk keeps `prevent_destroy` through preparation, fencing, restore and cutover; only approved decommissioning may disable it through the destroy path below.

1. The operator runs `sf-bootstrap.sh trust --target <new> --subscription <new> … --apply`, including read-only Cost Management Reader for `id-sf-ops` on the new target subscription (its target-tenant twin when needed). Verify usage and forecast access before preparing the host.
2. **`phase=prepare`** applies the host stack for `to_target` under the state key `<instance>/<to_target>/host.tfstate`, with `restore_mode=true` and the backup timer off. The new host joins the tailnet with a fresh key as `<hostname>-next`.
3. **`phase=fence`** stops application writers, runs a final backup on the old host marked `pre_stop=true`, persists its successful backup receipt, deallocates within the pre-stop window, then records the correlated observed stop, removes its schedules and sets status `fenced`. The matching pre-stop receipt satisfies the dead-man check while it stays deallocated. If the old subscription is disabled or gone, this phase is skipped, `fence_skipped=true` is recorded, and the newest successful data backup in the vault (any reason except canary; a newer pre-stop or pre-upgrade backup loses less data than the last nightly one) is used; an observed stop without a matching receipt still alerts.
4. **`phase=restore`** (approval) runs `ph-restore` of that exact blob, under the backup's own kit commit, with the **final** configured hostname baked into the configuration. Messaging stays off.
5. **`phase=authorize`** (`production` approval) runs the deferred upgrade of the destination to the source's approved SHA, publishes its approval tags and prints the handoff manifest. The Owner step follows: `sf-bootstrap.sh trust` for the destination, then `sf-handoff.py`, review and merge.
6. **`phase=release-source`** (`production` approval) checks that the source is still fenced and deallocated, with no start since the fence. It then deletes the single source-owned tailnet device by node ID. While no device helper exists it records `operator-pending`.
7. **`phase=cutover`** (`production` approval):
   - checks that no other device holds the configured hostname;
   - runs `sfctl set-hostname` and renames the tailnet node;
   - asserts that the MagicDNS name equals the configured name, and checks health;
   - turns messaging on and checks health again;
   - opens a checklist issue for re-sign-ins (Codex device code; bot tokens that need the operator);
   - prints the cutover manifest `config/receipts/move-cutover-<to>.json`, which the operator commits with `default_target`. It pushes nothing.
   - refuses after a skipped fence until secret rotation exists.
8. **`phase=decommission`**, after N days (default 7), invokes the same `ph-teardown target=<from_target> mode=destroy` protocol under `production` approval, with typed `confirm_destroy=DESTROY <from_target>` and a fresh verified backup receipt for the old host. Only then apply `allow_disk_destroy=true` to that host stack before destroying it (see "Teardown"); never disable protection during earlier move phases or use an unconditional destroy. A week-old fence backup alone does not meet the freshness gate: collect and verify a fresh final backup, starting the old host only under approved maintenance with messaging fenced and application writers stopped. If the old subscription is unreachable or a fresh verified backup cannot be obtained, keep disk protection, mark the target `decommissioning` and raise an `ops-alert`. `ph-ops` rechecks daily and requests another approval-gated run; it cannot remove protection or destroy. Run operator `--remove-target` only after verified destruction; remove its caller entries through a reviewed change. An unexpected old-host start is deallocated on sight, attempting a correlated pre-stop backup when possible; a stop without one alerts.

The secrets delivered with `sfctl` live in the kit's `.secrets/` under `SECRET_FILES`, so they travel with the backup. Only the Codex device code needs a new sign-in. After a skipped fence the rotated bot tokens will need them too, once secret rotation exists.

**Drill.** `drill=true` runs prepare and restore into `rg-sf-drill` in `drill_target`. That defaults to the vault subscription at `Standard_B2as_v2`, with a 3-hour cap under the maintenance tag, and its cost is included in the headroom check. The drill records the recovery point, the time taken and the hostname assertion. Cleanup uses the same approved destroy path below, with typed confirmation naming the drill target and a fresh verified backup; it cannot bypass disk protection by deleting the RG directly. Pending cleanup deallocates the drill host and alerts while retaining disk protection. Ops and restore reach a drill host in the vault subscription through `SF Drill Host Operator`, and drill targets are never trust targets.

**Implementation (`ph-move`, offline-tested only).** Each phase is a separate approved run of one host job. The job holds `sf-host-<target>` for the target it touches: the destination for prepare, restore, authorize and cutover, the source for fence, release-source and decommission. Python reads every input from the dispatch event. The workflow never writes configuration, and it has no push job.

- **Prepare** works through the host agent. It pins the new host's delivery recipient, also when it resumes an interrupted run. Its only `id-sf-mint` use is the render record: it mints no SAS, takes no backup and writes no canary. It prints the prepare manifest `config/receipts/move-prepare-<to>.json`, which the operator commits. Until issue 83's join-receipt writer lands, prepare refuses `tailnet-join-receipt-unavailable` before any Azure change, so it never leaves a VM it created or started running. A drill prepare also refuses `restore-fetch-unavailable` before any change until the staged fetch lands, because a drill VM has no staged `ph-ops` or `ph-power` caller to stop it before authorize. The follow-up that lifts these gates must first give the drill host a stop owner (issue 97).
- **Fence** first checks the move prerequisites: a committed prepare manifest, the staged fetch, a Tailscale device helper, and the two host commands cutover needs (the upgrade journal completion, P-E, and a tailnet node rename). If any is missing it refuses `move-prerequisites-unavailable`, so a live source is never fenced for a move that cannot finish. It refuses `vault-move-in-progress` while a vault move is `fencing` or while the source and destination select different backups accounts, because the fence writes its backup through the source's selection and the restore reads it through the destination's. It refuses an uninitialized source and a second fence. A committed manifest counts as absent only when GitHub answers 404; any other read failure refuses `move-manifest-unreadable`, so a transient error cannot hide a committed skipped fence. It then reads the source subscription's state with `GET subscriptions/{id}`. It skips only for `Disabled`, `Deleted` or `SubscriptionNotFound`: it records `fence_skipped` and the observed state, and uses the newest successful data backup in the vault (any reason except canary; a newer pre-stop or pre-upgrade backup loses less data than the last nightly one). `Enabled`, `Warned` and `PastDue` mean a normal fence, and a normal fence that cannot reach the VM refuses rather than skipping. Any other reading refuses `subscription-state-unknown`. A normal fence turns the source's messaging off, takes the final `pre_stop` backup, deallocates, and prints the fence manifest `config/receipts/move-fence-<from>.json` for the operator to commit together with the `fenced` status.
- **Restore** refuses `vault-move-in-progress` like the fence, then runs the `ph-restore` flow for the manifest's blob onto the destination, keeping the deferred upgrade (`restore-pending`). Until issue 83's staged fetch lands it stops at the staged-fetch refusal.
- **Authorize** (decision 7) reads `S`, the source's approved SHA, from main's four ops caller entries at main's head, and refuses unless the job's SHA equals `S`. It takes the pre-upgrade backup, upgrades the destination to `S`, and publishes the approval tags with no recovery tags. It then prints the handoff manifest for the Owner step: `sf-bootstrap.sh trust` for the destination, then `sf-handoff.py`.
- **Release-source** checks that the source is still fenced and deallocated, that the Activity Log, read from the fence's final backup to the current time, shows no start since that backup (a backup older than the log's 90-day retention refuses `source-state-unknown`; the instance-view deallocation time is still compared with the fence time), that the instance view read after it shows exactly one power state and that it is `deallocated`, that the instance view carries an operation time (`ProvisioningState` or the deallocation) and, when the latest one is after the fence, that it is at least 30 minutes old, the Activity Log's lag, and that the fence itself is at least that old, so a restart that ended before the fence is in the log (otherwise it refuses `source-state-unknown`, and a retry later can pass), and that the source's approved SHA matches the fence manifest. After a skipped fence it checks instead that the source subscription now reads `Disabled`, `Deleted`, `Warned` or `SubscriptionNotFound`; with `Warned` the source VM must also be absent or deallocated, because a skipped fence never turned its messaging off. In both cases the destination's four caller entries on main must name the source's approved SHA. It then deletes the single source-owned tailnet device by node ID; this step moved here from cutover. It refuses `device-ambiguous` when ownership is unclear, and records `operator-pending` when no device helper exists. We accept one race: nothing can lock out a direct Azure start between the final instance-view read and the device delete. The window is seconds, and cutover checks the hostname owner again before any change. After a normal fence the source also comes up with messaging off; after a skipped fence (`Warned`) it does not, so that case relies on the seconds-long window alone. Abort after release-source is not supported in this revision: `ph-power` does not rejoin the tailnet (issue 97).
- **Cutover** requires that no other device holds the configured hostname, and refuses `tailnet-device-list-unavailable` until a Tailscale device helper exists, and `cutover-host-commands-unavailable` until the two host commands exist: `sfctl set-hostname` only rewrites `TAILSCALE_HOSTNAME` and restarts Compose, so the node and its Serve config need a separate rename, and `set-hostname` and messaging need a completed upgrade journal, which no kit command writes yet (P-E). It refuses `handoff-unresolved` while the destination's upgrade journal is unresolved. It sets the hostname, renames the node, asserts the MagicDNS name and checks health, then turns messaging on and checks health again. If messaging on or the health check after it fails, it prints no manifest and tries to turn messaging off. If that also fails it raises a `deploy-failed` alert, and the operator must turn messaging off on the destination before starting the source. A failed cutover is not proof that messaging is off. It opens the re-sign-in checklist and prints the cutover manifest `config/receipts/move-cutover-<to>.json` instead of pushing a branch. The operator commits the manifest and `default_target`. After a skipped fence, cutover refuses until secret rotation exists.
- **Decommission** runs N days after the recorded cutover, and only when the committed `default_target` and the destination's caller entries on main show that the cutover took effect. It refuses `move-prerequisites-unavailable` until the move host commands and a target-scoped recovery hold for the destroy window exist (issue 97), and refuses `secret-rotation-unavailable` after a skipped fence. It reads the vault fence receipt and passes the fenced VM's resource ID and `vmId` to the `ph-teardown` destroy protocol, which refuses before any backup or deallocation if the VM is not that instance.
- **Drill.** A drill target is config only: `sf-bootstrap.sh target --drill <name> --apply` writes its target file, in the vault subscription and `rg-<prefix>-drill`, and the target never enters trust. `drill=true` applies to prepare, restore and authorize. Prepare estimates the drill's cost as the retail price times 12 hours, the runtime `ph-ops` permits: the 3-hour cap, plus the longest gap between `ph-ops` runs (8 hours overnight), plus 1 hour for the stop itself. It refuses when the headroom cannot be read. `ph-ops` stops a drill host after 3 hours of uptime, with its pre-stop backup, only when the target passes the same drill check as `ph-move` (the `drill_target` name, `is_drill: true`, active, the vault subscription and `rg-<prefix>-drill`). Cleanup is `ph-teardown mode=destroy` on the drill target.
- **Follow-ups:** issue 83's refusals (the join receipt, the staged fetch and the upgrade journal completion, P-E), a Tailscale device read and delete helper, and a host command that renames the tailnet node and its Serve config.

## Teardown

`ph-teardown` holds `sf-host-<target>` for the whole operation and requires `production` approval. `mode=park` takes the final backup and removes the VM, OS disk and public IP while retaining the data disk with `allow_disk_destroy=false` and `prevent_destroy`. Ordinary upgrades and all move phases before decommission use that same protected configuration.

For **`mode=destroy`**, including old-host destruction in move decommissioning:

1. Require `confirm=<rg>` and the exact typed input `confirm_destroy=DESTROY <target>` naming the selected target. No wildcard, boolean confirmation, `override_replace` or `allow_stale_backup` bypasses this gate.
2. Stop application writers and take a fresh final off-site backup, or select `backup_receipt` for that target/VM completed within the last **24 hours**, with evidence that no application writes occurred afterwards. If the VM is running, take its final pre-stop backup and deallocate within the pre-stop window, persisting the correlated receipts before continuing. Verification requires a successful complete data-backup receipt (not a canary), matching target/VM identity, exact off-site blob/version, completion time, size and recipient fingerprint, plus a ciphertext hash recomputed from the vault blob that matches the receipt. Record this verification in the receipt; deep decrypt/restore verification remains in approved restores/drills. A parked target must be restored to a fenced maintenance host to produce a fresh backup if its retained receipt is too old. Missing confirmation, a stale/mismatched receipt or failed verification stops before protection changes; there is no stale-backup exception.
3. Present the target, disk ID and verified backup receipt for `production` approval of protection removal and destruction. Under the same run and lock, apply the host stack with `allow_disk_destroy=true`, preserving the disk resource address, all resources and existing protocol tags. This preparatory apply removes the disk's `prevent_destroy` protection; reject any resource delete/replace or unrelated change. The stack variable is accepted only with the validated typed confirmation and fresh verified receipt bound to this target and run. Revalidate backup freshness immediately before this apply and before destruction.
4. Generate and inspect the destroy plan for that target's host stack, then destroy with the same unprotected configuration and `allow_disk_destroy=true`. Delete its tailnet device and outstanding join keys, verify target resource removal and record completion. Keep off-site backups, custody keys and the vault/state infrastructure; their retention rules still apply.
5. If interrupted or destruction fails with the disk still present, reapply `allow_disk_destroy=false` to restore protection before releasing the lock, using the surviving-resource configuration without recreating deleted resources, and verify it. If that cleanup cannot complete, raise an urgent alert and block ordinary operations until an approved recovery reapplies protection or resumes the gated destroy path with revalidated confirmation and backup. Never leave an unprotected retained disk as a successful parked/decommissioned result. The temporary `true` value is never committed as the target's default.

Acceptance (Open): an installed protected disk rejects ordinary destruction; park and all pre-decommission move phases retain protection. Missing/wrong-target typed confirmation, stale or unverified backup and attempts to enable `allow_disk_destroy` from deploy/ops are rejected. A valid approved destroy first applies protection removal without deleting/replacing resources, then removes the host stack including its disk. Exercise the identical path for old-host decommissioning; unreachable targets remain protected and pending. Inject failure between the preparatory apply and destroy, and during partial destruction, and verify protection is restored on a surviving disk without recreating resources, or an urgent blocked-recovery state is recorded. Until these pass, full destruction and move decommissioning are unavailable; parked disks remain protected.

## Moving the vault

The data copies run locally as **`sf-bootstrap.sh vault-move` under the operator's own login**, in five phases: `prepare`, `state`, `barrier`, `backups` and `keys`. `ph-vault-move` fences, checks the barrier, switches and verifies (`phase=fence|barrier-check|switch|verify`); it never copies data. The deploy and restore identities keep their existing rights; neither gets permission to write destination backups or keys. For destination backup writes, `ops` and `mint` get only their normal backup data/delegation roles on the destination `backups` container from `trust`. The operator run order with full commands is in [the bootstrap README](../../hosting/paperclip-hermes/bootstrap/README.md#vault-migration).

**The selector.** Every mint, receipt and blob call selects its vault from the `vault_move` block of `config/instance.tfvars.json` (`config.vault_for(name, purpose="backups")`); Terraform backends and logins keep `purpose="state"`. With no block or `state` `none` it returns the source. With `fencing` the job decides: the ph-vault-move fence job writes to the destination; barrier-check, switch, ph-restore and the ph-backup-verify delegation probe read the source; every other job uses the destination only once a valid fence manifest for its target, naming the destination account, is committed. With `switched` it returns the destination. Receipts stay on the source until the switch. Code without the selector would undo a fence, so `prepare` and `barrier` refuse until every recovery SHA, open handoff and caller SHA on main is selector-capable. Source and destination must share one tenant: a cross-tenant destination is refused (a follow-up, because the workflow login would need to pass the identity to the selector).

1. **Trust on the destination.** The operator runs `sf-bootstrap.sh trust --vault-subscription <new> ... --apply` to create the destination vault with its normal workflow roles, then fills `vault_move.destination` (account, container, subscription, tenant, state account, staging account and the real client IDs of the five identities) with `state` still `none`, through review.
2. **`--phase prepare`** refuses while a destination client ID is a placeholder and runs every barrier precondition (selector-capable recovery, handoff and caller SHAs; the main ph-backup-verify caller declares the `delegation_probe` input; the main ph-vault-move caller has exactly one `uses` line) before any grant is removed. It stages `vault_move.state = "fencing"` for review.
3. **Fence, per active target.** `ph-vault-move phase=fence target=<t>` (with `drill=true` when `<t>` is the configured drill target) runs in `production` under the host group. It sets maintenance, starts the VM if needed and refuses `host-uninitialized` on a host awaiting restore; then it mints a destination SAS with the destination mint, delivers it encrypted, proves a canary lands in the destination, restores the power state (a stop takes its pre-stop backup in the destination), writes the fence receipt in the destination and prints the fence manifest. The operator commits `config/receipts/vault-fence-<t>.json` through review the same day: until then ph-ops defers that target's re-mint once its SAS has less than 72 h left and raises `backup-failed` with the expiry time. Emergency stops keep working throughout.
4. **`--phase state`** migrates each stack backend with `terraform init -migrate-state`, using Entra authentication in both tenants, under the pause. Verify state lineage, serial and resource inventory, and write the backend-switch receipt before workflows resume. A partially migrated instance stays paused; resume from the per-stack receipt rather than writing to both backends. The Terraform-writing workflows (ph-deploy, ph-restore, ph-teardown, ph-tailnet-import) stay paused from this phase until the switch merge, because a later source write leaves the copy stale; a rerun copies a newer serial of the same lineage over its own verified copy and refuses any other source change.
5. **`--phase barrier`.** A dry run prints `PRECONDITIONS PASSED; ...` when every precondition holds. The Owner then applies the source trust with `backup_writers_enabled` set to the JSON boolean `false` (any other non-boolean value refuses before Terraform), which removes the ops and mint writer and delegation-key grants; `trust` re-runs the same preconditions and refuses before Terraform if one fails. Repeated `--phase barrier --apply` runs are a resumable stage machine recorded in `config/receipts/vault-move.json`: `probe-before-revoke`, `revoke`, `probe-after-revoke`, `complete`. Each round dispatches ph-vault-move `phase=barrier-check` (mint) and ph-backup-verify with `delegation_probe=true` (ops, every active target) on main, finds each run by event, branch, creation time and the caller SHA recorded before the dispatch, and accepts only runs of the expected file and SHA whose every `SF_BARRIER_PROBE` record reads `denied` for a source client ID. A pending run prints a `NEXT` line; a run reporting `allowed`, a rejected dispatch, two matching runs or a missing record make the round not denied, and the next run probes again. After a denied round it revokes the source account's delegation keys (never any other account), probes again, and revokes again if a key was issued in between. It completes only when no source object was created after the final revocation, records that time as `barrier_at` and prints `BARRIER COMPLETE` with the evidence run IDs. Each barrier run has its own limit of `barrier_probe_limit_hours` (at most 24 h) and fails closed when it passes.
6. **`--phase backups`** streams ciphertext through the operator process with Entra-authenticated source reads and destination writes; no account keys or service SAS. Archives are copied to `backups/migrated/<sha256>.age` and receipts under `receipts/<target>/` keep their names, with metadata preserved, hashes compared from both byte streams and destination retention verified before each copy is accepted. Unexpected objects, receipt-name collisions and ambiguous versions are refused. `config/migration/map.json` records `barrier_at`, every source-to-destination name and the source ETags; a fresh listing must be fully copied, and any object newer than `barrier_at` (by server Creation-Time) is recorded as `post_barrier`. Source objects are never overwritten or deleted.
7. **`--phase keys`** (vault custody) reads each required source secret version into memory and creates an enabled destination version over stdin, with no plaintext files, argv values or logs, under the pause. Azure assigns new version IDs: record each fingerprint's new exact version URI, verify its derived recipient, and retain the source map for rollback. Historical keys remain enabled under decision 8.
8. Each data phase assigns the operator temporary data roles in each tenant: Blob Data Contributor on source/destination `tfstate` containers (for state leases and migration), Blob Data Reader on source `backups`, a custom add/create/write/read/list role with no delete on destination `backups`, Key Vault Secrets User on the source age secrets and Key Vault Secrets Officer on the destination vault (vault custody only). The new vault contains only this instance's age secrets. No temporary role grants permission to alter WORM or Shared Key settings. Bootstrap uses an assignment ledger, waits for propagation, proves access before copying, removes them in a cleanup handler on success or failure, verifies their removal and reports any cleanup failure. The pause applies only to `state` and `keys`; `prepare`, `barrier` and `backups` run while workflows continue, except the Terraform-writing workflows, which stay paused from `state` until the switch merge (step 4). The operator commits `config/receipts/vault-move.json` and `config/migration/map.json` through review.
9. **`ph-vault-move phase=switch`** under `production` re-lists the source by server time (`max(creationTime, lastModified)`) and ETag. Any object under `backups/` or `receipts/` newer than `barrier_at`, changed since the copy or missing from the map makes it refuse without pushing, raise `barrier-leak` and print each blob path and server time with the recovery: `sf-bootstrap.sh vault-move --phase barrier --apply`, then `sf-bootstrap.sh vault-move --phase backups --apply`, then `dispatch ph-vault-move phase=switch target=<t>`. It then reads each source host and tailnet Terraform state with the source deploy identity (lineage and serial only) and refuses `vault-move-state-changed`, printing `STATE CHANGED <backend> serial=<n> copied=<n>`, when one differs from the receipt; the recovery is `--phase state` again under the pause, a new committed receipt and another switch. The switch job holds `deploy` on both sides only for this lineage and serial read, because `plan` has no `ph-vault-move` federation; the job stays in `production` and pinned to its workflow SHA. One trust has one deploy principal per side, so the dispatched target's login reads every host backend. Trust is not compared, because the barrier applies the source trust on purpose. The check runs once per switch run, so between it and the merge only the pause protects the states. Otherwise a credential-free push job pushes the config-only branch `sf/vault-switch` (`state` `switched`). Switch mints no SAS and delivers nothing; that moved to the fence. The pushed `config/instance.tfvars.json` drops `backup_writers_enabled`, so the destination trust keeps its ops and mint writer grants. After the merge the operator sets the `SF_RECEIPT_ACCOUNT` repository variable to the destination account.
10. **`ph-vault-move phase=verify target=<t> blob=backups/migrated/<64 hex>.age`** (with `drill=true` when `<t>` is the configured drill target) runs in `restore` after the switch. It first checks the destination object against the migration receipt's version and sha256 and the map against the destination listing, then restores that blob from the destination onto a rebuilt or drill target, never over an initialized host, with a historical key under vault custody (`accept_runner_exposure=true`), and prints the verify manifest the operator commits as `config/receipts/vault-move-verify-<t>.json`. Live verify is blocked until issue 83's restore gaps land.

If the switch refuses after a post-barrier write, rerun the barrier, then backups, then dispatch switch again. Reruns are operator-driven; each re-applies every precondition with no shortcut, has its own limit, writes a later `barrier_at` and appends to, never replaces, the earlier evidence. Switch keeps refusing until a rerun succeeds. If verification fails, keep the source backup configuration active; do not reverse already migrated state backends implicitly.

**What the barrier proves.** Only that the source delegation keys are denied to ops and mint, and revoked. Removing ops' direct OAuth receipt-writer role can take effect later ([RBAC propagation](https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting), live probe P13), and no fixed wait is taken as proof. That gap is closed by the backups completeness proof, the switch re-list and, after the switch, the destination dead-man check, which alerts on any observed stop without a matching destination receipt and never falls back to the source. Residual risk: a rollback to a release without the selector during fencing cannot refuse itself; the switch re-list detects its writes.

**After cutover.** ph-restore reads the source while fencing and the destination after the switch. After the switch merge and the variable change, the operator runs `sf-bootstrap.sh vault-move --phase backups` (dry run, the post-switch source check) and continues only on `SOURCE QUIESCENT`. Source data stays read-only until retention and restore verification allow retirement: `ph-ops` raises `old-trust-destroy` only when `state` is `switched`, a committed verify manifest is valid, every active host's `deallocator_role_id` is the destination trust's own deallocator role (recorded in `config/receipts/trust-deallocator-roles.json`; the source role cannot be deleted while an assignment uses it) and 30 days have passed since `barrier_at`. ph-ops reads only the committed host input, so before the destroy the operator confirms that a ph-deploy run with the destination deploy identity has succeeded for each repointed active host (it replaces the guardrail assignment); the operator then destroys the old trust and sets `vault_move.old_trust_destroyed` to `true` through review. A failed switch resumes from the receipt while retaining the source; it never deletes source backups or keys.

Acceptance (Open): copies succeed with exactly the temporary roles above in each supported tenant layout; normal deploy/restore identities are denied destination backup/key writes. A pre-stop backup written during cutover appears in the destination (live test f), and a restore from a copied historical-key blob succeeds, with temporary roles, historical keys and barrier denial evidence recorded (live test l). Until these pass, vault moves are unavailable and the source remains authoritative.

**Assumptions for live probes.** Each fails closed until a live probe in a private test instance confirms it.

- P13: how long ops and mint can still obtain a delegation key after the grants are removed ([propagation](https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting)); the barrier relies on live denial evidence, not a wait.
- GitHub rejects a `workflow_dispatch` with an undeclared input with 422; a rejected dispatch counts as not denied.
- A boolean dispatch input sent as the string `"true"` arrives as `true`.
- The workflow-runs list filtered by `event=workflow_dispatch`, `branch=main` and `created>=` shows a dispatched run within minutes, and exactly one run per dispatch matches when no one else dispatches the file meanwhile; more than one match counts as not denied.
- `actions/runs/{id}/attempts/{n}/logs` returns that attempt's logs.
- `az storage blob list` returns `properties.creationTime` (fallback `properties.lastModified`) and `properties.etag` for every blob.
- Overwriting a blob keeps its Creation-Time and changes its Last-Modified and ETag, so switch compares `max(creationTime, lastModified)` and the ETag.
- `az role assignment list --scope <scope> --include-inherited` returns custom roles' `roleDefinitionName` with the instance prefix.
- `az storage account revoke-delegation-keys` invalidates every outstanding user delegation SAS of that account.
- A fenced host's kit canary through `sfctl set-backup-credential` writes to the account named in the delivered SAS URL.
- The destination trust's mint can mint a user delegation SAS and write receipts on the destination `backups` container with no source rights, and its restore identity can read the destination after the switch and holds the staging grants on the destination staging account.
- A 403 from Get User Delegation Key is not identity-specific (an authentication or network-rule failure also reads `denied`); the live probe records each denial's error code and confirms it is the authorization failure of the source identity named by the record's `client_id`.

## Tailscale

- **Credentials** are federated identities created by `sf-bootstrap.sh tailscale` through the API, so the operator does no console click-ops beyond creating one short-lived API token.

  | Identity | Subject | Scopes |
  |---|---|---|
  | `plan` | `<sub_claim_prefix>:environment:plan:job_workflow_ref:<allowlisted-ref>` | `policy_file:read`, `devices:core:read` (raised by self-test 5 if validation needs full `policy_file`) |
  | `production` | `<sub_claim_prefix>:environment:production:job_workflow_ref:<allowlisted-ref>` | `policy_file`, `devices:posture_attributes`, `devices:core:read`, `auth_keys`, `devices:core` (plus the settings scope if self-test 6 needs it) |

  - The `production` identity uses the tag `tag:pc-deployer`, which owns `tag:pcpilot`.
  - Every job that touches Tailscale runs in `plan` (read) or `production` (write). That includes `ph-move release-source`, which deletes the source's device in its `production` job; `ph-move cutover` only reads the device list.
  - Fallback: an OAuth client ID and secret as `production` environment secrets.
- **Ownership of the policy file and settings.**
  1. The baseline PR is a **read-only baseline import** carrying the live policy and settings with their `import {}` blocks. `ph-tailnet-import` only publishes its two files and their SHA-256 hashes in the job summary; the operator or an agent (the machine user) creates the branch `sf/tailnet-import` from that summary, checks the hashes and opens the PR ([Importing the tailnet baseline](../../templates/instance/README.md#importing-the-tailnet-baseline)). The plan must show **no resource diff** for both, preserving even existing allow-all rules. Policy-lint runs in **report-only mode**, listing findings without blocking on them. Neither this workflow nor a merge of the baseline PR applies Terraform, edits the policy/settings, applies `tag:pcpilot` grants or joins a host. `ph-plan` verifies this narrow baseline exception against the live values: it reads the live tailnet again on the PR, so the summary hashes are a copy check, not the authority; any hardening or unrelated deployment delta requires enforcing mode.
  2. A second hardening PR, reviewed by the operator under CODEOWNERS:
     - adds the `tagOwners`;
     - adds a grant from the operator's login to `tag:pcpilot`;
     - **removes or narrows every existing grant or ACL whose `src` or `dst` is `*`, `autogroup:member` or `autogroup:tagged` in a way that covers `tag:pcpilot`**;
     - adds no grant with `tag:pcpilot` as its source;
     - adds the SSH rule `{action:"check", src:[operator], dst:["tag:pcpilot"], users:["admin"]}`;
     - adds `tests`: the operator is accepted to `tag:pcpilot:22,443,9443`; `tag:pcpilot` is **denied** to a sample of every other tag, user and host:port in the file; a configured real non-operator login is denied to `tag:pcpilot` (omit this test if there is no second user; autogroups are invalid test sources);
     - adds `sshTests` for the check rule.

     `policy-lint.py` must pass in **enforcing mode** on this PR before apply. Its approved apply imports the resources into state and applies the reviewed hardening; no host may join until that hardened policy is applied. Every later PR, nightly drift and deployment uses enforcing mode; the report-only exception never applies to deployment or host joins.
  3. In the hardening PR, set `tailscale_tailnet_settings.acls_externally_managed_on = true` to lock the console editor and `reset_acl_on_destroy = false`; the baseline copies the live settings unchanged.
  4. MagicDNS is managed by `tailscale_dns_preferences`. HTTPS certificates are managed by the settings resource if provider 0.30.0 exposes them; otherwise the bootstrap and `ph-deploy` verify them as a precondition.
- **Break-glass** (`docs/break-glass.md`): turn off "externally managed" in the console, edit, then re-run `ph-tailnet-import` and open a new read-only no-diff baseline PR from its summary, followed by an operator-reviewed hardening PR with enforcing lint; block new host joins until hardening is applied again.
- **Revocation.** Teardown deletes outstanding keys, because revoking a credential does not revoke them [V].

## Secrets and the manual sign-ins

| Item | Delivery path |
|---|---|
| Owner login for the bootstrap | The operator's own `az` and `gh` sessions; never stored |
| Tailscale API token (short-lived, for the bootstrap only) | Piped on stdin to `sf-bootstrap.sh tailscale --token-stdin`, then revoked by the script |
| `age` private key | Generated by `sf-bootstrap.sh age-key` into the password manager (and Key Vault under vault custody); never on disk, never on the VM |
| Paperclip claim URL | `tailscale ssh -t admin@<host> sudo sfctl claim-url`, opened in a browser over the tailnet |
| Claude subscription sign-in | Interactive in the unmodified CLI through `claude-subscription`; never stored by the kit or backed up; never through a Paperclip AI connection, which stores it in the database and backups. Operator-managed setup-token exposure is documented in the kit. |
| Codex device code | Paperclip's OpenAI connector in the browser, approved on the operator's phone |
| OpenAI API key (hard limit) | `sfctl secret set openai-api-key`, by TTY or `--stdin` pipe; only Hermes receives it |
| Worker GitHub token (fine-grained, one repository, 30 days) | `sfctl secret set github-token` (records the real expiry header), plus the Paperclip connector in the browser. A GitHub App with 1-hour tokens replaces it later (issue 149) |
| SAS, join key | Workflows only, as ciphertext encrypted to the host delivery key |

## Cost guardrails

These are UK retail estimates for `Standard_B4as_v2`: about £0.142 an hour, plus about £15.2 a month for the disks and IPv4. Benefit credits are not reflected in the cost data [V].

| Usage | Approx. £/month |
|---|---|
| 24/7 (also breaks dev/test credit terms such as a 120-hour continuous cap) | 118.6 |
| 12 h/day | 66.9 |
| 8 h/day | 49.7 |
| 6 h, weekdays (~130 h) | 33.7 |
| `B2as_v2` (one app), 12 h/day | ~41 |
| Deallocated | 15.2 |
| Parked (VM, OS disk and IPv4 deleted; data disk kept) | ~4–5 |
| Torn down (off-site backup only) | 0 in the target |
| Target guardrails (budgets, action group, Consumption Logic App, a few runs a month) | ~0 |
| Vault (storage, state, Key Vault) | under 3 |
| Restore drill in the vault subscription (`B2as_v2`, 3 h cap; priced at 12 h, the latest ph-ops stop) | ~0.3 per drill, ~1 at most |

**Defaults:**

- `daily_run_hours = 8`, with on-demand starts through `ph-power`.
- Auto-shutdown at 22:00 local time; the backup timer at 21:15. The test enforces a gap of at least 45 minutes.
- 14-hour uptime cap.
- `billing_period_start_day` = 17 for this operator.
- **RG budget:**
  - amount = max(£5, min(`pilot_monthly_cap` (£35), headroom)), or `pilot_monthly_cap` when `override_cost` is set;
  - e-mail at 50 % actual, deallocate at 80 % and 100 % actual, e-mail at 100 % forecast.
- **Subscription budget** = the credit:
  - e-mail at 70 % actual; deallocate *only the pilot VM* at 85 % and 100 % actual; e-mail at 100 % forecast;
  - Monetary threshold comparison allows half a penny plus floating-point slack for rounded Azure amounts; RG budgets round down to whole pounds with a five-pound minimum. The 100% override remains exact and runs before maintenance parsing. Only a valid future maintenance expiry within two hours can suppress the lower thresholds; malformed or farther-future tags deallocate through a handled parsing scope. ARM managed-identity HTTP actions specify audience `https://management.azure.com/`.
  - `time_grain = BillingMonth` if self-test 7 passes; otherwise `Monthly`, with the budget used for e-mail only.
- The Logic App rechecks `sf-maintenance-until` with a second ARM GET immediately before its deallocate POST, with automatic POST retries disabled. This narrows the read-then-deallocate race; it does **not** provide atomic exclusion or a shared lease. Maintenance written after that GET but before Azure accepts the POST can still lose the race. The actual 100% notification overrides maintenance; subscription deallocation remains gated on verified billing months. Live acceptance must exercise the residual window.
- `ph-cost-guard` is the authoritative trigger, on the real billing period. The operator-applied `trust` stack grants `id-sf-ops` read-only Cost Management Reader on each target subscription so usage and forecast queries run at their queried scope. Its thresholds are lowered by 4 days × the daily run rate to cover data lag.
- Above 95 % of the forecast, the approval-gated park tier runs.
- `ph-plan` and `ph-deploy` print the projected date on which the subscription hits its spending limit.
- Code never changes the spending limit.

**On a subscription whose other resources already forecast the whole credit, the headroom is about zero, so deploy refuses.** The operator must cut other spend, set `override_cost` knowingly, or pick another target. Even with deallocation, the deallocated floor still accrues, which is why the park tier exists.

Acceptance (Open): authenticate as `id-sf-ops` (or the target-tenant twin) and successfully query subscription-wide usage and forecast for every target, including a newly added target; assert cost writes are denied. An authorization failure raises an `ops-alert` and leaves cost evaluation failed, never a successful below-threshold result. This access check gates deployment to that target.

## Required kit implementation

These are proposed files and changes, not files present in this revision. WP2 imports the kit into `hosting/paperclip-hermes/kit/` as one commit whose message records the private source repository and commit. Control evidence comes from this repository's own unit tests and `kit-e2e` CI, which must exist and pass before release; the controls in "Context" remain Open until that evidence exists.

1. **`backup-restore.py`:**
   - The validator accepts only a user-delegation SAS: `skoid`, `sktid`, `ske` at most 7 days ahead, `sp` in {`c`,`cw`}, `sr=c`, no `si`. Reject stored-policy, service and account SAS forms; test rejection with Shared Key disabled.
   - Writes the blob metadata and durable successful-backup receipts listed under "Backups and key custody", including target/VM identity, completion time and stop-operation correlation for pre-stop/final backups.
   - Adds `rollback-point create|restore`, `--canary`, `--reason`, the status files, `--verify-only`, and restore from a re-encrypted staged blob with an identity file in `/run`.
   - `rollback-point create` stops the installed application writers (Paperclip, Hermes, sandbox and Caddy), dumps the still-running PostgreSQL with `pg_dump`, then stops PostgreSQL before archiving volumes. Hermes-only skips the absent database. A failed dump prevents archives and candidate installation.
   - Restore runs under the backup's own kit commit, so the byte-for-byte kit check and the image-pin check pass.
2. **New scripts:**
   - `upgrade.sh`, including the free-space check and `op.lock`;
   - `health.sh`, which prints JSON;
   - `sfctl`, with the commands `status`, `secret set`, `claim-url`, `set-backup-credential`, `delivery-recipient` (kept in the kit; no workflow calls it, because `runcmd` does not allowlist it and workflows read the recipient through `sf-host-agent recipient`), `restore-key-ephemeral`, `set-hostname`, `messaging on|off`, `upgrade` and `rollback`;
   - `join-tailnet.sh`, which requires evidence that the reviewed hardening passed enforcing policy-lint and was applied before it decrypts the key, runs `--ssh --advertise-tags=tag:pcpilot` and configures Serve; a report-only baseline never authorizes a join.
3. **`bootstrap.sh`:**
   - `--non-interactive` and `--prepare-only`;
   - generates missing random values on the host;
   - sets the time zone from config;
   - enables the backup timer only once `backup.env` exists;
   - schedules the timer from config, without `Persistent`.
4. **`compose.yaml`** gets the profiles `paperclip` and `hermes`, a Caddy route for Hermes alone, and per-service secret files. A pytest checks that a secret reaches only its intended service.
5. **Installation.** The kit installs as root-owned checkouts `/opt/software-factory/kit-<sha>`, with a `current` symlink.
6. **`tailscale-policy.hujson`** becomes a documented fragment that the tailnet module renders.
7. **README** portal steps are replaced by references to the workflows.

## What stays manual

Each item is allowed by R11 or reserved to the operator by R12 and the operator's rules.

1. Running the bootstrap: `init`, `trust`, `age-key`, `tailscale`, `rulesets` and vault-move data-copy phases. `trust` is re-run when a release changes the `trust` stack or when a target is added. Finalizing a target's ops-caller handoff also needs a production approval. Full teardown and move decommissioning require production approval, typed target confirmation and a fresh verified backup before disk protection is removed (see "Teardown").
2. Creating one short-lived Tailscale API token for `sf-bootstrap.sh tailscale`. This replaces the OAuth client.
3. Installing the Renovate app, a GitHub-settings change reserved to the operator. `rulesets --apply` is the other.
4. Storing the `age` private key in the password manager, prompted by the bootstrap.
5. Approving `production` and `restore` runs, and running `sf restore-assist` during a restore under operator custody.
6. Claiming Paperclip.
7. Codex device-code sign-in.
8. Creating the OpenAI key with a hard limit and delivering it.
9. Creating the worker token and delivering it.
10. Claude subscription sign-in through the wrapper, and re-sign-in after restore.

## Risks and open questions

1. **Protected parameters.** Only ciphertext travels this way; self-test 1 is defence in depth.
2. **Uploads with `sp=c` alone** require a newer upload API version; the kit requires `cw`.
3. **Retention inheritance** is untested; the `azapi` fallback is ready.
4. **Tailscale.** Three items are unverified:
   - minting keys for an owned tag through a federated identity;
   - creating federated identities through the API with an access token;
   - the read-only scopes and the settings scope.

   Self-tests 4–6 cover them, and the console path (`--print-subject`) is the fallback. An imported baseline may retain allow-all rules only during the read-only report-only phase; enforcing hardening and its approved apply are mandatory before any host joins. Baseline/hardening acceptance tests gate that transition.
5. **Budgets.** Whether forecast alerts drive action groups, and whether `BillingMonth` works for this offer, are unverified. `ph-cost-guard` is authoritative regardless, with read-only Cost Management Reader for `id-sf-ops` on every queried target subscription; successful usage/forecast queries gate deployment, and authorization failures alert rather than report a safe cost result.
6. **`ops` has unattended root through run command** at each target's `sf-approved-sha`, plus that target's bounded previous-SHA recovery exception during handoff. Per-target pinned caller entries, the shared check against that target's tags, the merge gate and Renovate exclusion of all ops-plane entries enforce this protocol. Flexible federated credentials that bind `job_workflow_ref` stay off until that preview reaches GA.
7. **Vault custody** puts the long-term key in runner memory during a restore. It is opt-in and gated twice.
8. **Paperclip image provenance** and tag immutability are unconfirmed. The mitigations are digest pins and `minimumReleaseAge`.
9. **Approval fatigue** at upstream cadence. Renovate groups releases on a weekly schedule; deployment and handoff finalization each need production approval.
10. **Open versions.** The exact patches of `azapi` and `azurerm`, and whether an AVM disk module is Available, are fixed at implementation time.
11. **Org required-workflow capability** is checked separately within the supported Enterprise setup. If unavailable, `init` requires operator merges; required deployment reviewers remain mandatory.
12. **The `trust` stack is applied only by the operator**, so AVM bumps in it are not automated. That is deliberate.
13. **Implementation is absent.** The six kit controls, initial-install path, per-target recovery handoff, stop-correlated backup check, gated disk destruction and vault migration remain Open until the acceptance evidence specified above exists. Stable creation-time `custom_data` and the writer-stop → live PostgreSQL dump → PostgreSQL-stop → volume-archive sequence are mandatory upgrade gates, covered by plan-guard and upgrade-rollback tests. This ADR alone supplies no operational protection.

---
