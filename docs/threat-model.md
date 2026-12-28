# Security around the agents

This page is the threat model of the project. It lists what can go wrong at each trust boundary, what the project does against it, and which test proves that.
The design is in [ADR 0001][adr]. To report a hole that is not on this page, use the private way in [SECURITY.md][security].

## For a first reader

**What the system is.** GitHub workflows create and manage one Azure server for each target. On the server, Docker runs
Paperclip and Hermes: programs that let AI agents work. The operator opens them through Tailscale, a private network.

**What is protected:**

- control of the server and of the Azure subscriptions;
- the secrets on the server: the agents' GitHub token, the model key, the keys of the applications, the AI sign-ins;
- the backups, and the `age` key that opens them;
- the right to approve a deployment;
- the code of this repository, because its releases run as root on every server.

**Which attackers count here:**

- somebody who opens a malicious pull request, here or in an instance repository;
- somebody who steals the token of one workflow run, or an account with write access;
- an agent that follows a hostile text, for example from an issue or a web page;
- a stranger on the internet;
- somebody who holds another device in the tailnet;
- somebody who controls an upstream image, package or action.

**What is not defended against:**

| Danger | What can happen, and what limits it |
| --- | --- |
| A misled agent | It can use everything that its container holds, and send it anywhere: outbound traffic to the internet is open. The GitHub token is for one repository, and the model key has a spend limit where the provider has one. |
| A misled coding agent in Paperclip reaches more | It runs in the Paperclip container, not in the sandbox. There it can also read Paperclip's master key, its signing secrets and the AI sign-ins (Claude, ChatGPT), which have no spend cap ([kit README][kit-signin], [ADR 0001][adr]). |
| Code in the sandbox that talks to Hermes | It reaches the API and the dashboard of Hermes without Caddy. Treat the code of the pilot as trusted ([kit README][kit-readme]). |
| Root on the server | It reads all secrets there. It can also add a forged backup, because backups are encrypted and not signed ([kit README][kit-readme]). It cannot open old backups. If it writes over one, Azure keeps the old version until that is 30 days old. |
| The operator | Nothing here stops somebody with the operator's accounts or device. With `--solo-operator`, no second person looks at a change. Many approvals can also make a person careless. |
| Another person with write rights on the server in Azure | The rules for the server's tags assume that only the identities of the design have them. |
| A bad release that was reviewed and approved | It gets root. The ops workflows run unattended with the approved release. |
| An upstream that publishes a malicious version | A pin proves which bytes run, not that they are good. Docker and Tailscale on the server also update by themselves. |
| Loss of the `age` key | Then nobody can read the backups. |

The full lists are in [ADR 0001, Risks][adr-risks] and in [Limits][limits].

If you want to install the product, you can stop here and go on with [Choose your budget](operator/cost.md). The rest of this page is for
reviewers and maintainers.

## How to read the tables

STRIDE is a list of six kinds of threats. The letter after each threat is its class: **S** spoofing (a false identity), **T** tampering (a changed thing),
**R** repudiation (nobody can prove who did it), **I** information disclosure, **D** denial of service, **E** elevation of
privilege (more rights than allowed).

**No test has run on a real server.** This is what the test column shows:

| Mark | Meaning |
|---|---|
| no mark | Runs the real code offline. Azure, GitHub, Tailscale and the server are fakes |
| (plan) | A Terraform test with fake providers. It shows what Terraform asks for, not what Azure does |
| (text) | Only compares the text of a file in the repository. It does not run the control |
| (container) | Runs real containers in CI |
| **Live: open** | Tested only offline. The check on the real service has not been run |
| **Open** | No test proves this control |

Change the row in the same pull request when you change a control or rename its test. When a live check has passed, replace
**Live: open** with a link to its result.

## 1. OIDC federation and its claims

OIDC is a way to sign in without a stored password. GitHub gives each job a signed token. Azure exchanges it for an identity only if the subject in the token is on the list.

| Threat | Control | Test |
|---|---|---|
| A changed or unreviewed workflow gets the unattended `ops` identity (S, E) | The subject names the exact workflow file and commit, and all entries come from one source repository | (plan) [trust.tftest.hcl][trust]: `reject_unpinned_ops_workflow`, `reject_mixed_source_repositories`, `trust_storage_and_authorization`. **Live: open**, check [P1][p1] |
| A production workflow gets the `ops` identity, or the other way round (E) | Two separate lists of workflow files | (plan) [trust.tftest.hcl][trust]: `reject_production_file_in_ops`; [test_terraform_contract.py][contract]: `test_plane_boundary_rejects_cross_plane_allowlist_entries` |
| Another repository calls the same public workflow at the approved commit (S) | The subject starts with the name and the fixed ID of the owner and of the instance repository. This prefix stops it, because file and commit are the same | [test_terraform_contract.py][contract]: `test_committed_allowlist_keeps_every_key_name_and_subject`; [bootstrap.bats][bats]: `environment-scoped probe collects real sub and workflow claims`. **Live: open**: check P1 does not try another repository, [issue 274][i274] |
| Trust is given before GitHub is known to send the expected claims (S) | A probe reads a real token first, and never gets trust itself | [bootstrap.bats][bats]: `probe refuses wrong sub workflow nonce and issuer and never federates`, `trust refuses changed subject template and unprobed workflow SHA` |
| An old approved commit stays trusted (E) | The bootstrap refuses old entries and names each one to remove. A recovery entry lives for 24 hours at most | [bootstrap.bats][bats]: `WP6 trust after finalize lists each stale SHA and exact entries to remove`, `WP6 trust refuses expired or over-24-hour recovery SHAs with pruning entries` |
| A job signs in with an identity that is not meant for it (E) | Each job declares its identities, and the sign-in refuses any other. The policy check accepts only what the list of trusted workflows has. Azure compares the subject | [test_sfwf_azure.py][azure]: `test_login_config_dirs_and_identity_refusal`; [test_workflow_policy.py][policywf]: `test_rules_a_to_s` (rule j). **Live: open** |
| A pull request, or a workflow of another commit, signs in (E) | A pull request can get only the `plan` identity. The workflow checks its own file and commit | [test_sfwf_context.py][context]: `test_login_table`; [test_sfwf_selfref.py][selfref]: `test_claim_mismatch` |
| An identity has more rights in Azure than its task needs (E) | Fixed roles, scopes and conditions | [test_terraform_contract.py][contract]: `test_target_grant_keys_roles_scopes_and_conditions_in_both_tenant_modes`, `test_write_capable_builtins_are_rejected_outside_reviewed_grants`. **Live: open**, audit in [issue 43][i43] |
| A branch that nobody reviewed uses the `plan` identity (I) | Accepted. It can only read settings and state, and the only secret in state is a join key for one use | (plan) [trust.tftest.hcl][trust]: `drill_grants_exclude_mint_and_data`; [test_terraform_contract.py][contract]: `test_target_grant_keys_roles_scopes_and_conditions_in_both_tenant_modes` |
| Somebody changes the trust module and its checker together (T, E) | Only the review by the code owner. Only the operator applies this stack | **Open**: a person decides, no test can |

## 2. Mint identity and SAS delegation

A SAS is a signed web address that gives limited access to storage. The server uses one to upload backups.

| Threat | Control | Test |
|---|---|---|
| The identity that makes the SAS also controls a server (E) | It has only rights on the backups in the vault | (plan) [trust.tftest.hcl][trust]: `mint_has_only_vault_data_grants_same_tenant`, `mint_has_only_vault_data_grants_cross_tenant`; [test_terraform_contract.py][contract]: `test_mint_compute_action_is_rejected_at_every_scope` |
| A SAS gives more rights or lives longer than planned (E) | The code accepts only fixed sets of rights, and 7 days at most. The server checks this again | [test_sfwf_azure.py][azure]: `test_sas_exact_permission_allowlist_includes_kit_cw`, `test_sas_and_maintenance_caps`; [test_backup_restore.py][backup]: `test_rejects_broad_permissions_malformed_or_non_container_urls`; [test_wp3.py][wp3]: `test_sas_signed_lifetime_is_at_most_seven_days` |
| A stolen upload SAS reads, lists or deletes backups (I, T) | The SAS has only the rights create and write | **Open**: no test tries these actions on real storage, [issue 274][i274] |
| A stolen upload SAS writes over a backup (T) | The SAS allows it. Azure keeps the old version until that is 30 days old, see 12 | (plan) [trust.tftest.hcl][trust]: `trust_storage_and_authorization`. **Live: open**: no test writes over a backup, [issue 274][i274] |
| A storage key goes around all of this (E) | Shared Key and anonymous access are off on each account | (plan) [trust.tftest.hcl][trust]: `trust_storage_and_authorization` |
| A SAS or a storage token appears in an error or a log (I) | Error texts name no secret | [test_sfwf_azure.py][azure]: `test_sas_key_failures_name_no_token_key_or_signature`; [test_backup_restore.py][backup]: `test_put_streams_ciphertext_and_never_logs_signed_url_on_error` |

## 3. Approval of the production environment

| Threat | Control | Test |
|---|---|---|
| A run changes a server without an approval (E) | GitHub waits for a required reviewer. `init` starts a probe, and refuses if it does not wait | [bootstrap.bats][bats]: `init refuses failed protection readback and a probe that does not wait`. **Live: open**, seen in [live test (c)][livec] |
| An administrator skips the approval (E) | `init` refuses while administrators can bypass it | [bootstrap.bats][bats]: `admin bypass true or missing refuses init and federation` |
| The GitHub plan does not enforce reviewers (E) | `init` refuses each plan except Enterprise | [bootstrap.bats][bats]: `init refuses Free Pro Team and unknown capability without changing settings` |
| The person who starts a run also approves it (R) | Self-review is off when two different reviewers exist | [bootstrap.bats][bats]: `two distinct reviewers enable self-review prevention`. With one reviewer it stays possible, and this is accepted |
| The machine user approves its own work (E) | It cannot be the operator or a reviewer | [bootstrap.bats][bats]: `init carve-out requires every readback and otherwise stages operator-only CODEOWNERS` |
| A merge during the wait changes what the approval meant (T) | Before the upgrade and before each tag write, the run reads `main` again | [test_ph_deploy.py][deploy]: `test_a_merge_on_main_after_the_run_was_started` |

## 4. Merge gate and CODEOWNERS

In an instance repository, a gate lets agents merge only version bumps that it can verify. All else needs a code owner.

| Threat | Control | Test |
|---|---|---|
| An agent merges a change of a workflow (E) | The gate blocks it without the approval of a code owner | [test_ref_bump_check.py][refbump]: `test_other_github_change_is_blocked_without_codeowner` |
| A bump points to a commit that is not a reviewed release (T) | The commit must be on `main`, and the tag must point to it. Ops workflows accept only an approved commit | [test_ref_bump_check.py][refbump]: `test_off_main_sha_blocked`, `test_tag_must_peel_to_sha`, `test_ops_bump_to_unapproved_sha_rejected` |
| New commits arrive after the approval (T) | An approval of an older head does not count | [test_ref_bump_check.py][refbump]: `test_stale_head_approval_ignored` |
| A run with the same name as the gate pretends to be the gate (S) | The approval tool checks the identity of the workflow, not its name | [test_sf_approve.py][approve]: `test_forged_same_named_gate_run_refused` |
| The gate runs code of the pull request (E) | It never checks out the head | (text) [test_merge_gate_workflow.py][gatewf]: `test_head_never_checked_out`, `test_trigger_and_permissions` |
| Text from outside becomes a command in the handoff (T, E) | The input is checked before use | [test_handoff.py][handoff]: `test_injection_table_never_reaches_commands_paths_or_diff` |
| The gate rule is removed for a short time (T) | Production sign-ins stop. This stays so until an Owner clears it, also when the alert issue is closed | [test_sfwf_context.py][context]: `test_login_refused_while_gate_window_open`, `test_login_refused_while_latched`; [test_sfwf_gate.py][gate]: `test_latch_survives_rule_restore` |
| GitHub behaves differently from what the gate expects (S, E) | Missing or odd answers block the merge | **Live: open**: the [assumptions of the gate][gate-live] were not checked on GitHub, [issue 279][i279]. P27 comes first: without it, no approval of a code owner counts |

## 5. Reusable workflows and pinned commits

| Threat | Control | Test |
|---|---|---|
| A tag or branch of an action moves to other code (T) | Each `uses:` needs a full commit, and a comment with the version | [test_repository_checks.py][repo]: `test_unpinned_action_fails`, `test_reusable_workflow_references_require_sha_and_version` |
| A value from a pull request runs as shell code (E) | Privileged workflows have no expressions in commands, and only listed commands | [test_workflow_policy.py][policywf]: `test_rule_q_commands`, `test_rules_a_to_s` |
| A caller gives a workflow too many rights or all secrets (E) | A caller has a fixed shape and exact permissions, and never `secrets: inherit` | [test_workflow_policy.py][policywf]: `test_callers_c1_to_c6_and_permission_union` |
| An ops workflow of another release uses a server (E) | Its commit must match the tag of that server. If not, it can only switch the server off | [test_opscheck.py][opscheck]: `test_sha_mismatch_allows_only_deallocate`, `test_recovery_window`; [test_ph_ops.py][ops]: `test_refuses_run_command_on_sha_mismatch` |
| A workflow joins the queue of a server and pushes out a waiting run (D) | Found and reported, not prevented | [test_ph_host_monitor.py][monitor]: `test_squat_detection`; [test_ph_plan.py][plan]: `test_squat_on_pr` |
| A merged release that is not approved yet closes or forges alert issues (R, D) | Accepted. It cannot reach a server, and the gate reads no issue | (text) [test_sfwf_gate.py][gate]: `test_no_issue_read_in_gate` |

## 6. Terraform state and plan guard

| Threat | Control | Test |
|---|---|---|
| A plan deletes the server, its disk or the backups (T, D) | The guard refuses it before the apply. Only the destroy path can allow a disk | [test_terraform_guards.py][guards]: `test_protected_provider_resource_types`, `test_override_cannot_delete_non_vm_protected_resources`, and `test_release_blocking_fixtures` of `PlanTests`; (text) [test_ph_teardown.py][teardown]: `test_allow_disk_destroy_only_on_destroy_path`; (plan) [host-negative.tftest.hcl][hostneg]: `reject_ungated_disk_destroy` |
| Somebody destroys a target by mistake (D) | A typed confirmation, and a final backup from the last 24 hours that was checked | [test_ph_teardown.py][teardown]: `test_destroy_requires_typed_confirmation`, `test_destroy_requires_fresh_verified_receipt` |
| A plan of a pull request changes something, or signs in with values of the pull request (E) | It never applies. Its sign-in values come from the base branch | [test_ph_plan.py][plan]: `test_applies_nothing`, `test_credentials_from_trusted_base` |
| State or a plan shows a secret (I) | No secret resources. The plan as JSON is not kept. Only the join key is in state: it works once, for one hour | [test_terraform_contract.py][contract]: `test_secret_resource_and_pem_rejections`; [test_sfwf_terraform.py][tf]: `test_guard_does_not_persist_sensitive_plan_json`, `test_tailnet_unknown_join_key_applied_then_encrypted` |
| Terraform changes the tags that say which release is approved (T, E) | The guard and the module refuse it | [test_terraform_guards.py][guards]: `test_all_protocol_tags_changes_removals_and_unknown`; (plan) [host-negative.tftest.hcl][hostneg]: `reject_protocol_tag_injection` |
| A temporary role stays after the bootstrap (E) | The bootstrap removes it, also after an error, and checks | [bootstrap.bats][bats]: `trust refuses unsafe storage, apply failure and drift with grant cleanup`. The [audit command][audit] finds one that stayed: `audit accepts exactly the roles that trust --apply recorded, and changes nothing`. **Live: open**, audit in [issue 43][i43] |

## 7. Run command

Run command is the Azure function that starts a program on the server as root. It is the only way in for the workflows.

| Threat | Control | Test |
|---|---|---|
| A workflow starts any command it likes (E) | Only listed commands and arguments go to Azure. This rule is in our code: Azure itself would allow more | [test_sfwf_runcmd.py][runcmd]: `test_kit_allowlist`, `test_plaintext_and_disallowed_commands_before_az` |
| A secret stays in a log of Azure or of the server (I) | Only text that is encrypted for this server is sent | [test_sfwf_envelope.py][envelope]: `test_encrypt_only_pinned_age_and_ciphertext_type`. [test_ph_selftest.py][selftest]: `test_test1_finds_an_echo_in_each_place`. **Live: open**, [self-test 1][selftests] looks for an echo on a real server, [issue 275][i275] |
| A secret is encrypted for the wrong server (S, I) | The public key is tied to the ID of the server, and checked before each secret | [test_sfwf_envelope.py][envelope]: `test_check_recipient_requires_current_binding`; [test_ph_deploy.py][deploy]: `test_recipient_checked_before_every_envelope`. **Live: open**, `L-pin` in [the later checks][live-later] |
| The server runs code that is not a release (T, E) | The agent on the server checks the source, the commit and the release tag before it runs the kit | [test_host_agent.py][agent]: `test_fetch_requires_release_tag`, `test_fetch_verifies_before_execution`, `test_git_hardening` |
| A failed upgrade counts as approved (T) | The tag of the approved release is written last | [test_ph_deploy.py][deploy]: `test_failures_never_advance_approved_sha` |

## 8. Tailnet policy and join keys

| Threat | Control | Test |
|---|---|---|
| Another device or user in the tailnet opens the server (E) | The policy check accepts access to the server only for the operator | [test_terraform_guards.py][guards]: `test_release_blocking_fixtures` of `PolicyTests`. **Live: open**, no connection was tried, [issue 274][i274] |
| A hacked server attacks other devices of the tailnet (E) | A rule with the server as its source is refused. The server cannot offer routes or Funnel | [test_terraform_guards.py][guards]: `test_release_blocking_fixtures` of `PolicyTests`; [test_review_regressions.py][regress]: `test_policy_cannot_publish_route_through_or_delegate_pilot` |
| Somebody opens a new SSH connection from the operator's device (S) | Tailscale asks for a sign-in when the last one is more than 12 hours old. Do not expect this to end an open session | [test_policy_lint.py][lint]: `test_ssh_check_period`; [test_terraform_guards.py][guards]: `test_ssh_requires_check_and_admin`. Both check only the policy file. **Live: open** |
| A server joins while the policy is still open (E) | The live policy must equal the checked file before a join key exists. The server checks the receipt again | [test_ph_deploy.py][deploy]: `test_policy_unverified_before_any_receipt_or_key`; [test_wp3.py][wp3]: `test_join_rejects_report_only_unreviewed_or_unapplied_before_decrypt`. **Live: open**, check [Q-D][qd] |
| A stolen join key adds a foreign device (S) | The key works once, for one hour, and only for the tag of the server | (plan) [tailnet.tftest.hcl][tailnet]: `hardened_tailnet`. **Live: open**: self-test 4 only plans a key; [live test (c)][livec] makes a real one |
| The Tailscale identities get more rights than needed (E) | The bootstrap compares the rights, and replaces or refuses the identity | [bootstrap.bats][bats]: `tailscale accepts a credential as Tailscale shows it and refuses other rights` |
| The device of a deleted server stays in the tailnet (S) | The operator deletes it by hand. The automatic delete is switched off | **Open**, [issue 125][i125] |

## 9. Network without a public port

| Threat | Control | Test |
|---|---|---|
| A stranger connects to the server (E) | No inbound rule in the network, no password sign-in | (plan) [host.tftest.hcl][host]: `new_host_invariants`; [test_terraform_contract.py][contract]: `test_network_intermediaries_and_inbound_are_rejected` |
| A later change opens a port (E) | Each deployment scans the public address and fails on an open port, or when the scan is not complete. `ph-ops` repeats the scan about once a week while the server is on. After an upgrade from v0.12.0 or older, it starts only when the upgrade is finalized. Root on the server can stop the weekly scan with forged records for as long as it writes them, and the Status issue then shows a false date; it cannot change the address. The scans of `ph-deploy` and `ph-selftest` do not use these records | [test_ph_deploy.py][deploy]: `test_failures_never_advance_approved_sha`; [test_ph_selftest.py][selftest]: `test_test9_open_port_fails`; [test_ph_ops.py][ops]: `test_an_open_port_opens_the_alert_and_the_next_run_scans_again`. **Live: open**, [issue 39][i39] |
| An application listens on all addresses of the server (E) | Compose publishes two ports, both only on `127.0.0.1` | (text) [test_wp3.py][wp3]: `test_compose_publishes_two_ports_and_only_on_the_loopback_address` |
| Tailscale Serve sends to a wrong address, or without HTTPS (I) | The health check compares each address and the HTTPS setting | [test_wp3.py][wp3]: `test_health_checks_exact_routes_for_selected_profiles`. **Live: open** |

**Open**: before the first public release, the operator reviews the Caddyfile and the SSH configuration by hand ([issue 39][i39]).

## 10. Agent sandbox and outbound traffic

The sandbox is the container in which Hermes runs its commands. The coding agents of Paperclip (Codex, Claude) do not run
there, but in the Paperclip container.

| Threat | Control | Test |
|---|---|---|
| A container asks Azure for a token or for the settings of the server (E, I) | The firewall drops the metadata address and the two WireServer ports. The server has no Azure identity | (container) [new_host.py][newhost]: `test_bootstrap_on_a_new_host`; (plan) [host.tftest.hcl][host]: `new_host_invariants`. **Live: open**, not tried on our server, [issue 274][i274] |
| A coding agent reads Paperclip's master key, its signing secrets or the AI sign-ins (I) | None: the agents share the container with Paperclip. Use one operator and one test repository ([kit README][kit-signin]) | **Open**: accepted for the pilot |
| Hermes or the sandbox reaches Paperclip through Caddy (E) | Caddy listens only on a network that they do not have | (container) [test_containers.py][e2e]: `test_caddy_sites_reject_hermes_and_sandbox_sni_host_requests` |
| Another container pretends to be Caddy, the way from Paperclip to Hermes (S) | TLS with a private CA | (container) [test_containers.py][e2e]: `test_caddy_tls_probe_supports_private_ca_and_rejects_untrusted_ca`. It tests the health check, not the connection from Paperclip |
| A changed setting takes Hermes out of the sandbox, or sends its key to another provider (T, I) | A fixed baseline is checked at each start | [test_runtime_scripts.py][runtime]: `test_policy_weakening_sandbox_or_provider_is_rejected` |
| Sandbox code uses the API or the dashboard of Hermes (E) | Hermes asks for a key or a sign-in. The way to it is open, and this is accepted. Without a key it tells its version and status, by design | (container) [test_containers.py][e2e]: `test_caddy_sites_reject_hermes_and_sandbox_sni_host_requests`, from the sandbox to the real Hermes with fake keys |
| An agent sends its token, its key or the data to a stranger (I) | None. Outbound traffic is open; only what a container holds is limited, see 11 | **Open**: accepted for the pilot, so there is nothing to test |
| One application takes all memory of the server (D) | Memory limits for each application | (container) [test_containers.py][e2e]: `test_memory_limit_stops_a_process_of_the_same_application_only`. **Live: open**, [issue 213][i213] |

## 11. Secrets on the server

| Threat | Control | Test |
|---|---|---|
| A container sees a secret that it does not need (I) | Each secret has a fixed list of containers. No container gets the backup settings or the delivery key | (text) [test_wp3.py][wp3]: `test_secret_to_service_isolation_and_capabilities` |
| Hermes gets the keys of providers that are not in use (I) | Only the key of the chosen provider is mounted and exported | [test_wp3.py][wp3]: `test_compose_mounts_only_the_key_of_the_chosen_provider`; [test_runtime_scripts.py][runtime]: `test_only_the_key_of_the_chosen_provider_is_exported` |
| Another user of the server reads a secret file (I) | Files have mode 0600. Secrets come through standard input, not as an argument | [test_wp3.py][wp3]: `test_non_tty_refused_without_stdin_and_atomic_secret_with_stdin` |
| The settings that create the server hold a secret or a release (I, T) | Terraform refuses them | (plan) [host-negative.tftest.hcl][hostneg]: `reject_release_in_cloud_init`, `reject_lower_age_identity_in_receipt` |
| The GitHub token of the agents expires and nobody notices (D) | The server records the real end date, and `ph-ops` opens an issue before it | [test_wp3.py][wp3]: `test_github_expiry_recorded_from_real_header`; [test_ph_ops.py][ops]: `test_token_expiry` |

## 12. Backups and the age key

| Threat | Control | Test |
|---|---|---|
| Somebody deletes or changes a backup (T, D) | Azure keeps each version for 30 days. After the pilot, the rule is locked | (plan) [trust.tftest.hcl][trust]: `trust_storage_and_authorization`; [bootstrap.bats][bats]: `pilot closure locks versions with unchanged expiry only after full trust and verifies cleanup before receipt`. **Live: open**: no test tries to delete one, [issue 274][i274] |
| Somebody who can read the storage reads a backup (I) | Encrypted on the server for a public key. The long-term private key does not go on the server | (container) [test_containers.py][e2e]: `test_cross_version_restore` |
| The `age` key leaks from the bootstrap (I) | It is never printed or put in an argument. With operator custody it never goes to Azure | [bootstrap.bats][bats]: `operator custody never writes vault or prints keys; helper delegates age-key`, `restore-assist streams plaintext only between age processes and verifies staged hash` |
| The key is in the memory of a runner during a restore (I) | Only with vault custody, and only after the operator accepts it | [test_ph_restore.py][restore]: `test_vault_custody_requires_runner_exposure` |
| An archive changes the code or writes outside its folder (T, E) | Code comes only from the kit. Hashes and names of all files are checked | [test_backup_restore.py][backup]: `test_archived_code_or_policy_differing_from_this_kit_is_refused`; [test_restore_fuzz.py][fuzz]: `test_bundle_is_refused_after_any_change_and_never_writes_outside`, `test_volume_archive_never_writes_outside_the_volume` |
| A hacked server uploads a forged backup, and somebody restores it (S, T) | None in code: backups are not signed. The operator compares name and time with the nightly runs | **Open**: accepted in the [kit README][kit-readme] |
| A hacked server writes false receipts of a move or a backup (S, T) | A move accepts a fence receipt only when GitHub confirms its run and names the same two targets. Backup and stop receipts have no such proof | [test_ph_move.py][move]: `test_forged_receipt_without_real_run_is_ignored`, `test_overwritten_receipt_uses_oldest_version`, `test_a_fence_that_fences_nothing_takes_its_receipt_name`. **Open** for backup and stop receipts, [issue 280][i280] |
| Backups stop and nobody notices (D) | `ph-ops` compares the stops and the running time with the backup receipts. The server can write these itself, so this finds a fault, not a hacked server | [test_ph_ops.py][ops]: `test_dead_man`. **Live: open**, drill in [issue 42][i42] |
| A backup cannot be restored (D) | CI restores into real containers. The workflow for it is still switched off ([issue 123][i123]) | (container) [test_containers.py][e2e]: `test_cross_version_restore`. **Live: open**, [restore drill][drill] |
| The Claude sign-in leaves the server in a backup (I) | It is not in the list of files | (text) [test_backup_restore.py][backup]: `test_claude_auth_is_never_an_offsite_payload_or_secret` |

## 13. Updates and supply chain

| Threat | Control | Test |
|---|---|---|
| A tag of an image moves to other content (T) | Each image has a digest. The gate compares it with the registry | [test_scan_vulnerabilities.py][scan]: `test_compose_uses_all_digest_pins_and_rejects_unpinned_services`; [test_release_notes_gate.py][notes]: `test_digest_mismatch_and_registry_errors_fail_closed` |
| A malicious new image comes in on its first day (T) | Renovate waits 3 days for container images, also when the date is missing | [check.cjs][renovate]: scenarios `young` and `missing`, for the Paperclip image only |
| A malicious new action, Terraform version, provider or npm package comes in on its first day (T) | No waiting time ([Renovate README][renovate-readme]). For actions, a gate checks that the commit is that of the tag, and two reviews look at the change | **Open**: no control for the age, [issue 280][i280] |
| The Paperclip image was not built from its public source (T) | None. The digest only fixes the bytes. Upstream signs its `master` images, not its release images (checked 2026-12-27) | **Open** until upstream signs releases: ADR risk 8, [issue 278][i278] |
| An image or package has a known critical hole (E) | CI fails when a fix exists | [test_scan_vulnerabilities.py][scan]: `test_job_reports_all_scans_and_fails_only_on_critical_fixes` |
| A changed kit archive is downloaded (T) | A checksum, a signed attestation, and a build that gives the same bytes again | [test_release_workflow.py][release]: `test_documented_commands_find_a_changed_or_other_archive`; (text) `test_the_tested_archive_is_attested` |
| Code in the archive uses the release token (E) | It runs in a job that can only read | (text) [test_release_workflow.py][release]: `test_only_the_read_only_job_runs_the_archives_code` |
| A release tag moves (T) | After publishing, the immutable release of GitHub locks the tag. Between the last check and publishing, only the [rule for `v*` tags][ci-tags] prevents it; the job then finds it too late. A [weekly job][ci-watch] opens an alert while that rule is off. Someone who can push can still create a new `v*` tag | [test_release_workflow.py][release]: `test_a_tag_moved_while_publishing_fails_the_job`; [test_rules_watch.py][watch]: `test_each_missing_rule_is_named`. **Live: open**, an administrator turns the rule on, [issue 277][i277] |
| A daily update of Docker or Tailscale breaks the server (D) | It runs under the lock, checks the health, and leaves a record. Nothing goes back to the old version | [test_wp3.py][wp3]: `test_an_update_runs_under_the_lock_and_checks_the_health_after_it`, `test_a_failure_stays_visible_until_a_run_ends_well`. **Live: open** |

## 14. CI of this repository

| Threat | Control | Test |
|---|---|---|
| A pull request gets a token that can write (E) | Each job must state its permissions, and `write-all` is refused | [test_repository_checks.py][repo]: `test_each_job_needs_permissions` |
| The gate with write rights runs code of the pull request (E) | It checks out only the default branch, and reads the pull request as data | (text) [test_release_notes_gate.py][notes]: `test_workflow_uses_default_branch_code_only` |
| Another workflow uses the same dangerous trigger (E) | Each use of `pull_request_target` must be in the committed policy | (text) [test_actions_policies.py][actions]: `test_policies_and_workflows_agree`, `test_planted_mismatches_are_reported` |
| A pull request weakens the gates that check it (T) | The release notes gate goes red when a workflow, a ruleset or the gate itself changes | [test_release_notes_gate.py][notes]: `test_workflow_changes_fail_including_deletions_and_renames`, `test_gate_trust_base_changes_require_operator` |
| A pull request with red tests is merged (T) | One status, `checks`, covers all required jobs. GitHub must be told to require it, with a [rule][ci-rules]. A [weekly job][ci-watch] opens an alert when the rule is off. It cannot see who may bypass it | (text) [test_kit_e2e_scope.py][scope]: `test_ci_requires_the_suite_through_checks`; [test_rules_watch.py][watch]: `test_the_status_must_come_from_github_actions` |
| Tests are removed or skipped without notice (T) | A minimum number of tests for each suite | [test_count_tests.py][count]: `test_must_run_tests_may_not_be_skipped_or_missing`, `test_no_suite_runs_without_the_count` |
| A hostile text makes the review agent post or run something else (E) | A hook allows only listed commands, on this pull request only | [test_claude_review_workflow.py][review]: `test_the_other_rules_do_not_change_after_the_agents` |
| A stranger starts the Claude workflow from an issue (E) | Only two named accounts can start it, on issues that they opened | (text) [test_claude_workflow.py][claude-tests]: `test_only_the_named_accounts_start_it_and_only_on_what_they_opened` |
| A secret or personal data is committed (I) | Gitleaks reads all commits, with the settings of the base branch. The deny-list finds IDs and mail addresses. Neither proves that a tree is clean | [test_deny_list.py][deny]: `test_each_kind_is_found_on_its_line_in_any_case`; [gitleaks.bats][gitleaks-tests]: `the scan finds a secret that a later commit removes`, `a pull request cannot allow its own secret with a configuration` |

## 15. Budget webhook and cost

An Azure budget can stop the server without GitHub. It calls a small program in Azure, a Logic App. The address of the Logic
App is on the internet. With [`budget_webhook: false`][no-webhook] there is no Logic App.

| Threat | Control | Test |
|---|---|---|
| A stranger calls the Logic App to stop the server (S, D) | A call with a token needs one of the right tenant, for the app of this webhook, that Azure Monitor asked for. The Logic App also has a [signed address (SAS)][sas] that works without a token, because the code does not switch it off. The project never reads or stores that address. Somebody with enough rights on the Logic App in Azure can read it | **Open**: no test checks the token rule, offline or on Azure, and the signed address still works |
| A call with a valid token or the signed address stops the server without a reason (T, D) | Only a check of the form: the call must name a budget of this server, and the amounts in it must reach the limit for a stop. The Logic App takes these amounts from the call and does not check the real cost, so a caller who knows the names can stop the server at any time. The stop deletes nothing, but it takes no backup | [test_terraform_contract.py][contract]: `test_budget_payload_thresholds_respect_maintenance`. **Live: open** |
| Somebody uses the identity of the Logic App for something else (E) | It can only read and switch off servers, in the resource group of this server. `trust` refuses a role in the host file that has other rights | [bootstrap.bats][bats]: `trust refuses a host deallocator role that is not an SF VM Deallocator custom role`. **Live: open** |
| The cost goes on while GitHub Actions does not run (D) | The budgets call the Logic App. Without it they only send mails, and only the daily stop of Azure is left. So `always_on`, which has no daily stop, is then refused | (plan) [host.tftest.hcl][host] and [host-no-webhook.tftest.hcl][hostnowebhook]: `billing_month_and_override_budget`; [test_always_on.py][alwayson]: `test_the_settings_that_it_needs`. **Live: open**, no budget has stopped a real server yet |

**Next:** [See all the steps](operator/README.md)

[actions]: ../hosting/paperclip-hermes/tools/tests/test_actions_policies.py
[adr]: adr/0001-azure-deployment.md
[adr-risks]: adr/0001-azure-deployment.md#risks-and-open-questions
[agent]: ../hosting/paperclip-hermes/tools/tests/test_host_agent.py
[alwayson]: ../hosting/paperclip-hermes/tools/tests/test_always_on.py
[approve]: ../hosting/paperclip-hermes/tools/tests/test_sf_approve.py
[azure]: ../hosting/paperclip-hermes/tools/tests/test_sfwf_azure.py
[audit]: operator/live-checks.md#look-for-roles-and-tags-that-stayed-behind
[backup]: ../hosting/paperclip-hermes/kit/tests/test_backup_restore.py
[bats]: ../hosting/paperclip-hermes/bootstrap/tests/bootstrap.bats
[ci-rules]: ci.md#require-green-checks-before-a-merge
[ci-tags]: ci.md#block-moving-and-deleting-release-tags
[ci-watch]: ci.md#watch-the-rules
[context]: ../hosting/paperclip-hermes/tools/tests/test_sfwf_context.py
[contract]: ../hosting/paperclip-hermes/tools/tests/test_terraform_contract.py
[count]: ../ci/tests/test_count_tests.py
[deny]: ../hosting/paperclip-hermes/tools/tests/test_deny_list.py
[deploy]: ../hosting/paperclip-hermes/tools/tests/test_ph_deploy.py
[drill]: operator/live-checks.md#restore-drill-can-you-open-a-real-backup
[e2e]: ../hosting/paperclip-hermes/kit/e2e/test_containers.py
[envelope]: ../hosting/paperclip-hermes/tools/tests/test_sfwf_envelope.py
[fuzz]: ../hosting/paperclip-hermes/kit/tests/test_restore_fuzz.py
[gate]: ../hosting/paperclip-hermes/tools/tests/test_sfwf_gate.py
[gate-live]: ../hosting/paperclip-hermes/rulesets/README.md#assumptions-for-live-probes
[gatewf]: ../hosting/paperclip-hermes/tools/tests/test_merge_gate_workflow.py
[guards]: ../hosting/paperclip-hermes/tools/tests/test_terraform_guards.py
[handoff]: ../hosting/paperclip-hermes/tools/tests/test_handoff.py
[host]: ../hosting/paperclip-hermes/terraform/tests/host.tftest.hcl
[hostneg]: ../hosting/paperclip-hermes/terraform/tests/host-negative.tftest.hcl
[hostnowebhook]: ../hosting/paperclip-hermes/terraform/tests/host-no-webhook.tftest.hcl
[i39]: https://github.com/agenticcodingops/software-factory/issues/39
[i42]: https://github.com/agenticcodingops/software-factory/issues/42
[i43]: https://github.com/agenticcodingops/software-factory/issues/43
[i123]: https://github.com/agenticcodingops/software-factory/issues/123
[i125]: https://github.com/agenticcodingops/software-factory/issues/125
[i274]: https://github.com/agenticcodingops/software-factory/issues/274
[i275]: https://github.com/agenticcodingops/software-factory/issues/275
[i277]: https://github.com/agenticcodingops/software-factory/issues/277
[i278]: https://github.com/agenticcodingops/software-factory/issues/278
[i279]: https://github.com/agenticcodingops/software-factory/issues/279
[i280]: https://github.com/agenticcodingops/software-factory/issues/280
[claude-tests]: ../ci/tests/test_claude_workflow.py
[gitleaks-tests]: ../ci/tests/gitleaks.bats
[i213]: https://github.com/agenticcodingops/software-factory/issues/213
[kit-readme]: ../hosting/paperclip-hermes/kit/README.md
[kit-signin]: ../hosting/paperclip-hermes/kit/README.md#private-https-and-operator-sign-in
[limits]: site/limits.md
[lint]: ../hosting/paperclip-hermes/tools/tests/test_policy_lint.py
[live-later]: operator/live-checks.md#live-checks-that-can-wait
[livec]: operator/live-checks.md#live-test-c-install-finalize-upgrade-rollback
[monitor]: ../hosting/paperclip-hermes/tools/tests/test_ph_host_monitor.py
[move]: ../hosting/paperclip-hermes/tools/tests/test_ph_move.py
[newhost]: ../hosting/paperclip-hermes/kit/e2e/new_host.py
[no-webhook]: operator/first-install.md#install-without-the-budget-webhook
[notes]: ../ci/renovate/test_release_notes_gate.py
[ops]: ../hosting/paperclip-hermes/tools/tests/test_ph_ops.py
[opscheck]: ../hosting/paperclip-hermes/tools/tests/test_opscheck.py
[p1]: operator/live-checks.md#p1-a-workflow-that-is-not-approved-gets-no-azure-access
[plan]: ../hosting/paperclip-hermes/tools/tests/test_ph_plan.py
[policywf]: ../hosting/paperclip-hermes/tools/tests/test_workflow_policy.py
[qd]: operator/live-checks.md#q-d-tailnet-policy-read-back
[refbump]: ../hosting/paperclip-hermes/tools/tests/test_ref_bump_check.py
[regress]: ../hosting/paperclip-hermes/tools/tests/test_review_regressions.py
[release]: ../hosting/paperclip-hermes/tools/tests/test_release_workflow.py
[renovate]: ../ci/renovate/check.cjs
[renovate-readme]: ../renovate/README.md
[repo]: ../hosting/paperclip-hermes/tools/tests/test_repository_checks.py
[restore]: ../hosting/paperclip-hermes/tools/tests/test_ph_restore.py
[review]: ../ci/tests/test_claude_review_workflow.py
[runcmd]: ../hosting/paperclip-hermes/tools/tests/test_sfwf_runcmd.py
[runtime]: ../hosting/paperclip-hermes/kit/tests/test_runtime_scripts.py
[sas]: https://learn.microsoft.com/azure/logic-apps/set-up-security-permissions#disable-sas
[scan]: ../ci/tests/test_scan_vulnerabilities.py
[scope]: ../ci/tests/test_kit_e2e_scope.py
[security]: ../SECURITY.md
[selfref]: ../hosting/paperclip-hermes/tools/tests/test_sfwf_selfref.py
[selftest]: ../hosting/paperclip-hermes/tools/tests/test_ph_selftest.py
[selftests]: operator/live-checks.md#run-the-self-tests
[tailnet]: ../hosting/paperclip-hermes/terraform/tests/tailnet.tftest.hcl
[teardown]: ../hosting/paperclip-hermes/tools/tests/test_ph_teardown.py
[tf]: ../hosting/paperclip-hermes/tools/tests/test_sfwf_terraform.py
[trust]: ../hosting/paperclip-hermes/terraform/tests/trust.tftest.hcl
[watch]: ../ci/tests/test_rules_watch.py
[wp3]: ../hosting/paperclip-hermes/kit/tests/test_wp3.py
